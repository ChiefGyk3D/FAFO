"""Command line: `fafo run` (the collector) and `fafo doctor` (one self-test per source).

Output rules: nothing printed here ever carries a token, a key path, a config value or raw
exception text. Doctor details are the exception class name, plus the message only for the
two exception families whose messages are documented as sanitized (SshError, GhError); every
detail then goes through credential masking, control-character stripping, host aliases and a
length cap.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import fafo

from .collector import Collector
from .config import Config, ConfigError, SourceCfg, load_config
from .ghapi import GhError
from .redact import mask_credentials, sanitize_text
from .registry import Factory, build
from .source import Ctx, Source, SourceResult
from .sources.api_balance import REASONS as BALANCE_REASONS
from .sources.api_balance import ApiBalanceError
from .sources.quota_claude import REASONS, QuotaCacheError
from .sshro import SshError

DOCTOR_TIMEOUT_S = 5.0
DETAIL_MAX = 120
EXIT_OK, EXIT_ERROR, EXIT_CONFIG = 0, 1, 2
_STATUSES = ("ok", "absent", "down", "stale")
_SAFE_MESSAGE_ERRORS = (SshError, GhError, QuotaCacheError, ApiBalanceError)


def _safe(cfg: Config, text: object, cap: int = DETAIL_MAX) -> str:
    """One line, masked, stripped of control characters, hostnames aliased, capped."""
    flat = str(text).replace("\n", " ").replace("\r", " ").replace("\t", " ")
    cleaned = cfg.alias(sanitize_text(mask_credentials(flat), 1000))
    return sanitize_text(cleaned, cap)


def add_render_commands(subparsers: Any) -> None:
    """Extension point: registers table, json, sessions and tui (see render/commands.py)."""
    from .render import commands

    commands.add_render_commands(subparsers)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fafo", description="Read-only observer of AI agents.")
    p.add_argument("--version", action="version", version=f"fafo {fafo.__version__}")
    sub = p.add_subparsers(
        dest="command", required=True, metavar="{run,doctor,table,json,sessions,tui,events}"
    )
    run = sub.add_parser("run", help="run the collector until SIGINT or SIGTERM")
    run.add_argument("--config", type=Path, default=None, help="TOML config file")
    run.add_argument("--snapshot", type=Path, default=None, help="snapshot file to write")
    doc = sub.add_parser("doctor", help="run every enabled source once and report")
    doc.add_argument("--config", type=Path, default=None, help="TOML config file")
    add_render_commands(sub)
    return p


# -- run ---------------------------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace, factories: Mapping[str, Factory] | None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    cfg = load_config(args.config)
    if args.snapshot is not None:
        cfg = dataclasses.replace(cfg, snapshot_path=args.snapshot.expanduser())
    res = build(cfg, os.environ, factories)
    for name, why in res.skipped.items():
        print(f"fafo: skipping {name}: {_safe(cfg, why)}", file=sys.stderr)
    for name, note in res.notes.items():
        print(f"fafo: {name}: {_safe(cfg, note)}", file=sys.stderr)
    server, hook = _start_metrics(cfg)
    collector = Collector(cfg, res.sources, cfg.snapshot_path, on_snapshot=hook)

    def on_signal(signum: int, frame: object) -> None:
        collector.stop()

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        collector.run()
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        if hook is not None:
            hook.close()  # joins the publish worker
        if server is not None:
            server.close()
    return EXIT_OK


def _start_metrics(cfg: Config) -> tuple[Any, Any]:
    """(server, snapshot hook), or (None, None) when [metrics] is off or nothing could start.
    Prints fixed words only: never the socket path, the port or the token file."""
    if cfg.metrics is None:
        return None, None
    from .metrics_server import MetricsPublisher, MetricsServer, socket_path_for

    server = MetricsServer(cfg.metrics, socket_path_for(cfg))
    started = server.start()
    for kind, up in started.items():
        if cfg.metrics.socket if kind == "socket" else cfg.metrics.tcp:
            word = "listening" if up else "refused (see the log)"
            print(f"fafo: metrics {kind} listener {word}", file=sys.stderr)
    if not any(started.values()):
        server.close()
        return None, None
    return server, MetricsPublisher(cfg, server)


# -- doctor ------------------------------------------------------------------------------------


def _message_ok(exc: BaseException) -> bool:
    """A cache error shows only its fixed reason word; other allowlisted errors show their text."""
    if isinstance(exc, QuotaCacheError):
        return str(exc) in REASONS
    if isinstance(exc, ApiBalanceError):
        return str(exc) in BALANCE_REASONS
    return bool(str(exc))


def _error_detail(cfg: Config, exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, _SAFE_MESSAGE_ERRORS) and _message_ok(exc):
        return _safe(cfg, f"{name}: {exc}")
    return _safe(cfg, name)


def _summary(res: SourceResult) -> str:
    parts = []
    for label, n in (
        ("sessions", len(res.sessions)),
        ("procs", len(res.procs)),
        ("runners", len(res.runners)),
        ("llm", len(res.llms) or (1 if res.llm is not None else 0)),
    ):
        if n:
            parts.append(f"{label}={n}")
    parts.extend(_quota_jobs_ledger_parts(res))
    parts.extend(_lease_parts(res))
    if res.balances is not None and res.balances.accounts:
        parts.append(f"balances={len(res.balances.accounts)} accounts")
    return " ".join(parts) or "no rows"





def _quota_jobs_ledger_parts(res: SourceResult) -> list[str]:
    """Counts only (never titles or values) for the quota, jobs and ledger rows of a result."""
    parts: list[str] = []
    from .pace import FLAT_QUOTA_METADATA, quota_keys

    raw_quota = res.quota if isinstance(res.quota, dict) else {}
    quota = {key: raw_quota[key] for key in quota_keys(raw_quota)}
    if quota:
        wins = sum(
            1
            for w in quota.values()
            if isinstance(w, dict)
            for k in w
            if isinstance(k, str) and k not in FLAT_QUOTA_METADATA and not k.endswith("_resets_in_s")
        )
        parts.append(f"quota={len(quota)} providers {wins} windows")
    jobs = res.jobs
    if jobs is not None and any((jobs.running, jobs.done, jobs.failed, jobs.invalid, jobs.unread)):
        counts = (
            ("running", jobs.running),
            ("done", jobs.done),
            ("failed", jobs.failed),
            ("invalid", jobs.invalid),
            ("unread", jobs.unread),
        )
        parts.append("jobs=" + ",".join(f"{k}:{v}" for k, v in counts))
    ledger = res.ledger
    if ledger is not None and (ledger.entries_today or ledger.in_flight):
        parts.append(f"ledger=today:{ledger.entries_today},in_flight:{ledger.in_flight}")
    return parts


def _lease_parts(res: SourceResult) -> list[str]:
    """Counts only for the local model lease summary: leases in flight, and busy when non-zero."""
    lease = res.leases
    if lease is None or not (lease.in_flight or lease.busy):
        return []
    part = f"leases={lease.in_flight} in flight"
    if lease.busy:
        part += f" busy={lease.busy}"
    return [part]


class _Probe:
    """One source collected once in a daemon worker, abandoned on timeout."""

    def __init__(self, src: Source, scfg: SourceCfg) -> None:
        self.src = src
        self.done = threading.Event()
        self.result: SourceResult | None = None
        self.exc: BaseException | None = None
        self.timeout_s = max(DOCTOR_TIMEOUT_S, scfg.timeout_s)
        ctx = Ctx(cfg=scfg, clock=time.time, log=logging.getLogger("fafo.doctor"))

        def target() -> None:
            try:
                self.result = src.collect(ctx)
            except BaseException as exc:  # noqa: BLE001 - reported, never raised
                self.exc = exc
            finally:
                self.done.set()

        self.thread = threading.Thread(target=target, daemon=True, name=f"fafo-doctor-{src.name}")
        self.deadline = time.monotonic() + self.timeout_s
        self.thread.start()


def _judge(cfg: Config, probe: _Probe, timed_out: bool) -> tuple[str, str]:
    if timed_out:
        return "stale", f"timeout after {probe.timeout_s:g}s"
    if probe.exc is not None:
        return "down", _error_detail(cfg, probe.exc)
    res = probe.result
    if not isinstance(res, SourceResult):
        return "down", "bad result type"
    status = res.status or "ok"
    if status not in _STATUSES:
        return "down", "invalid status from source"
    note = getattr(probe.src, "note", "")
    if status == "ok" and isinstance(note, str) and note:
        return "down", _safe(cfg, note)  # e.g. ssh unreachable: not a pass
    extra = _attr_note(probe.src)
    return status, _summary(res) + (" " + extra if extra else "")


_ATTR_CODES = ("attributed", "no-paths", "no-repo", "below-min-hits", "split-share")


def _attr_note(src: object) -> str:
    """Why sessions did or did not get a repo from activity: fixed reason codes with counts, never
    a path or a name. Empty when the source has none."""
    reasons = getattr(src, "attr_reasons", None)
    if not isinstance(reasons, Mapping):
        return ""
    parts = [f"{c}:{reasons[c]}" for c in _ATTR_CODES if isinstance(reasons.get(c), int) and reasons[c] > 0]
    return "attribution=" + ",".join(parts) if parts else ""


def _autostart_command(argv: list[str]) -> tuple[int, str] | None:
    """Read at most 256 bytes, with a two-second deadline and no inherited secrets."""
    env = {key: os.environ[key] for key in ("PATH", "HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
           if key in os.environ}
    env["LC_ALL"] = "C"
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as proc:
            assert proc.stdout is not None
            deadline = time.monotonic() + 2.0
            data = b""
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            return None
                        chunk = os.read(proc.stdout.fileno(), 257 - len(data))
                        if not chunk:
                            break
                        data += chunk
                        if len(data) > 256:
                            return None
                code = proc.wait(timeout=max(0.001, deadline - time.monotonic()))
                return code, data.decode("ascii").strip()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None


def _print_autostart(path: Path) -> None:
    from .store import read_snapshot

    try:
        snap = read_snapshot(path)
        age = time.time() - snap.taken if snap is not None else -1
        freshness = "fresh" if 0 <= age <= 30 else "missing or stale"
    except Exception:  # noqa: BLE001 - diagnostic must not prevent doctor from running
        freshness = "unknown"
    prefix = f"collector autostart snapshot={freshness}; "
    user = os.environ.get("USER", "")
    if not user or user.startswith("-") or not user.isascii() or not all(
        c.isalnum() or c in "_.-" for c in user
    ):
        print(prefix + "autostart: unknown (no systemd user session)")
        return
    enabled = _autostart_command(["systemctl", "--user", "is-enabled", "fafo.service"])
    active = _autostart_command(["systemctl", "--user", "is-active", "fafo.service"])
    linger = _autostart_command(["loginctl", "show-user", user, "-p", "Linger"])
    enabled_states = {
        "enabled", "enabled-runtime", "linked", "linked-runtime", "alias",
        "masked", "masked-runtime", "static", "disabled", "indirect",
        "generated", "transient", "bad", "not-found",
    }
    active_states = {"active", "reloading", "inactive", "failed", "activating", "deactivating", "maintenance"}
    if (enabled is None or enabled[1] not in enabled_states
            or active is None or active[1] not in active_states
            or linger not in ((0, "Linger=yes"), (0, "Linger=no"))):
        print(prefix + "autostart: unknown (no systemd user session)")
        return
    unit = "not installed" if enabled[1] == "not-found" else "installed"
    print(prefix + f"unit={unit} enabled={'yes' if enabled[1] == 'enabled' else 'no'} "
          f"active={'yes' if active[1] == 'active' else 'no'} linger={linger[1][7:]}")
    if enabled[1] != "enabled" or active[1] != "active":
        print("From examples/systemd/ (adjust ExecStart for your install):\n"
              "  mkdir -p ~/.config/systemd/user\n"
              "  cp fafo.service ~/.config/systemd/user/\n"
              "  systemctl --user daemon-reload\n"
              "  systemctl --user enable --now fafo")
    if linger[1] == "Linger=no":
        print("Linger is disabled; to keep the user service running after logout:\n"
              '  loginctl enable-linger "$USER"')


def _cmd_doctor(args: argparse.Namespace, factories: Mapping[str, Factory] | None) -> int:
    cfg = load_config(args.config)
    res = build(cfg, os.environ, factories)
    lines: list[tuple[str, str, str]] = []
    probes = [_Probe(s, cfg.sources[s.name]) for s in res.sources]
    for p in probes:
        p.done.wait(max(0.0, p.deadline - time.monotonic()))
        timed_out = not p.done.is_set()
        lines.append((p.src.name, *_judge(cfg, p, timed_out)))
    for name, why in res.skipped.items():
        lines.append((name, "absent", _safe(cfg, why)))
    order = {n: i for i, n in enumerate(cfg.sources)}
    lines.sort(key=lambda t: order.get(t[0], len(order)))
    for name, status, detail in lines:
        print(f"{name} {status} {detail}".rstrip())
        if name == "disk":
            probe = next((p for p in probes if p.src.name == name), None)
            quota = probe.result.quota if probe and probe.done.is_set() and isinstance(probe.result, SourceResult) else {}
            rows = quota.get("disk") if isinstance(quota, dict) else None
            if isinstance(rows, list):
                for row in rows[:100]:
                    if not isinstance(row, dict):
                        continue
                    size = row.get("bytes")
                    free = row.get("free_bytes")
                    children = row.get("children")
                    size_text = str(size) if type(size) is int and 0 <= size <= 2**63 - 1 else "?"
                    free_text = str(free) if type(free) is int and 0 <= free <= 2**63 - 1 else "?"
                    count = min(len(children), 1000) if isinstance(children, list) else 0
                    print(f"  disk bytes={size_text} free_bytes={free_text} children={count}")
    _print_autostart(cfg.snapshot_path)
    sys.stdout.flush()
    return EXIT_OK if all(status in ("ok", "absent") for _, status, _ in lines) else EXIT_ERROR


# -- entry -------------------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, factories: Mapping[str, Factory] | None = None) -> int:
    """Entry point. `factories` is a test seam that overrides source construction."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "run":
            return _cmd_run(args, factories)
        if args.command == "doctor":
            return _cmd_doctor(args, factories)
        handler = getattr(args, "handler", None)
        if handler is not None:
            return handler(args)
        return EXIT_ERROR
    except ConfigError as exc:
        text = sanitize_text(mask_credentials(str(exc).replace("\n", " ")), 300)
        print(f"fafo: config error: {text}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:  # noqa: BLE001 - last resort: class name only, never the text
        print(f"fafo: error: {type(exc).__name__}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
