"""Source registry: turn the validated config into the list of enabled, constructed sources.

Fail fast: a misconfigured enabled source raises ConfigError naming it, with no values in the
message. A source whose optional dependency is missing is skipped with a reason. The GitHub
token is never read here: only the NAME of its environment variable and the path of its
file are passed on, and the client reads the value at call time. `env` is used only to check
that the variable is set.
"""

from __future__ import annotations

import importlib.util
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .activity import DEFAULT_ACTIVE_PCT, ActivityTracker
from .config import SOURCE_NAMES, Config, ConfigError, SourceCfg
from .ghapi import GhClient
from .model import DEFAULT_LLM_NAME
from .redact import sanitize_text
from .source import Source
from .sources.antigravity import (
    DEFAULT_ACTIVE_S as AGY_ACTIVE_S,
)
from .sources.antigravity import (
    DEFAULT_BRAIN_DIR as AGY_BRAIN_DIR,
)
from .sources.antigravity import (
    DEFAULT_MAX_BYTES as AGY_MAX_BYTES,
)
from .sources.antigravity import (
    DEFAULT_MAX_DIRS as AGY_MAX_DIRS,
)
from .sources.antigravity import (
    DEFAULT_RECENT_S as AGY_RECENT_S,
)
from .sources.antigravity import (
    AntigravitySource,
)
from .sources.api_balance import (
    DEFAULT_CRIT_BELOW as API_BALANCE_CRIT_BELOW,
)
from .sources.api_balance import (
    DEFAULT_CRIT_RUNWAY_HOURS as API_BALANCE_CRIT_RUNWAY_H,
)
from .sources.api_balance import (
    DEFAULT_STALE_AFTER_S as API_BALANCE_STALE_S,
)
from .sources.api_balance import (
    DEFAULT_WARN_BELOW as API_BALANCE_WARN_BELOW,
)
from .sources.api_balance import (
    DEFAULT_WARN_RUNWAY_HOURS as API_BALANCE_WARN_RUNWAY_H,
)
from .sources.api_balance import (
    ApiBalanceSource,
)
from .sources.claude import ClaudeSource
from .sources.codex import CodexSource
from .sources.codex_jobs import CodexJobsSource
from .sources.codex_sessions import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_FILES,
    DEFAULT_RECENT_S,
    CodexSessionsSource,
    RolloutReader,
)
from .sources.copilot import CopilotSource
from .sources.disk import DiskSource
from .sources.gemini import GeminiSource
from .sources.host import HostSource
from .sources.ledger import LedgerSource
from .sources.llm_leases import DEFAULT_STALE_AFTER_S as LEASES_STALE_S
from .sources.llm_leases import LlmLeasesSource
from .sources.ollama import OllamaSource, ServerSpec
from .sources.quota_antigravity import (
    DEFAULT_BINARY as AGY_QUOTA_BINARY,
)
from .sources.quota_antigravity import (
    DEFAULT_STALE_AFTER_S as AGY_QUOTA_STALE_S,
)
from .sources.quota_antigravity import (
    AntigravityQuotaSource,
)
from .sources.quota_claude import ClaudeQuotaSource
from .sources.quota_codex import DEFAULT_STALE_AFTER_S, CodexQuotaSource
from .sources.runners import RunnerHost, RunnersCfg, RunnersSource
from .sshro import SshError, SshHost, resolve_ssh_config

DEFAULT_TOKEN_ENV = "GITHUB_TOKEN"

Factory = Callable[[SourceCfg, Config, Mapping[str, str]], Source]


class Skip(Exception):
    """Raised by a factory: leave this source out and report why. Not an error."""


@dataclass
class BuildResult:
    sources: list[Source] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # name -> reason
    notes: dict[str, str] = field(default_factory=dict)  # name -> degraded-mode note


def _have_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _need(name: str, key: str, scfg: SourceCfg) -> Any:
    value = scfg.options.get(key)
    if value is None or value == "" or value == []:
        raise ConfigError(f"sources.{name}: '{key}' is required when the source is enabled")
    return value


def _path(text: str) -> Path:
    return Path(os.path.expanduser(text))


def _disk(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    o = scfg.options
    return DiskSource(_need("disk", "entries", scfg), cfg.snapshot_path.parent / "disk_history.json",
                      max_entries_per_tree=o.get("max_entries_per_tree", 5000000),
                      max_seconds_per_tree=o.get("max_seconds_per_tree", 180.0),
                      max_children=o.get("max_children", 10),
                      free_space_warn_pct=o.get("free_space_warn_pct", 10.0))


def _host(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    if not _have_module("psutil"):
        raise Skip("missing optional dependency: psutil")
    return HostSource(zombies=scfg.options.get("zombies") is True)


def _claude(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    d = scfg.options.get("sessions_dir")
    return ClaudeSource(
        _path(d) if d else None,
        show_args=set(cfg.show_args),
        args_mode=cfg.args_mode,
        value_flags=cfg.show_value_args,
        task_labels=scfg.options.get("task_labels", "activity"),
        attribution_window=scfg.options.get("attribution_window", 40),
        attribution_min_hits=scfg.options.get("attribution_min_hits", 3),
        attribution_min_share=scfg.options.get("attribution_min_share", 70),
    )


def _claude_quota(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    return ClaudeQuotaSource(_path(_need("claude_quota", "usage_cache", scfg)))


def _codex(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    return CodexSource(
        tracker=ActivityTracker(scfg.options.get("active_cpu_pct", DEFAULT_ACTIVE_PCT)),
        show_args=set(cfg.show_args),
        args_mode=cfg.args_mode,
        value_flags=cfg.show_value_args,
        here_dir=cfg.snapshot_path.parent / "codex-here",
        strict_file_modes=scfg.options.get("strict_file_modes", False),
    )


def _codex_jobs(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    d = _need("codex_jobs", "jobs_dir", scfg)
    return CodexJobsSource(
        str(_path(d)),
        window_minutes=scfg.options.get("window_minutes", 60),
        show_titles=scfg.options.get("show_titles", False),
        strict_file_modes=scfg.options.get("strict_file_modes", False),
    )


def _codex_sessions(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    o = scfg.options
    home = o.get("codex_home") or env.get("CODEX_HOME") or "~/.codex"
    return CodexSessionsSource(
        RolloutReader(
            _path(home),
            task_labels=o.get("task_labels", "activity"),
            max_files=o.get("max_files_per_tick", DEFAULT_MAX_FILES),
            max_bytes=o.get("max_bytes_per_tick", DEFAULT_MAX_BYTES),
            recent_s=o.get("recent_s", DEFAULT_RECENT_S),
        )
    )


def _ledger(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    p = _need("ledger", "ledger_path", scfg)
    return LedgerSource(str(_path(p)), scfg.options.get("strict_file_modes", False))


def _llm_leases(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    p = _need("llm_leases", "state_path", scfg)
    return LlmLeasesSource(str(_path(p)), scfg.options.get("stale_after_s", LEASES_STALE_S))


def _codex_quota(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    home = scfg.options.get("codex_home") or env.get("CODEX_HOME") or "~/.codex"
    stale = scfg.options.get("stale_after_s", DEFAULT_STALE_AFTER_S)
    return CodexQuotaSource(_path(home), stale, live=scfg.options.get("live", False),
                            executable=scfg.options.get("live_executable", "codex"),
                            interval=scfg.options.get("live_interval_s", 300),
                            timeout=scfg.options.get("live_timeout_s", 10), env=env)


def _gemini(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    return GeminiSource(
        show_args=set(cfg.show_args),
        args_mode=cfg.args_mode,
        value_flags=cfg.show_value_args,
    )


def _antigravity(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    o = scfg.options
    d = o.get("brain_dir")
    return AntigravitySource(
        brain_dir=_path(d) if d else AGY_BRAIN_DIR,
        show_args=set(cfg.show_args),
        args_mode=cfg.args_mode,
        value_flags=cfg.show_value_args,
        max_dirs=o.get("max_dirs", AGY_MAX_DIRS),
        max_bytes=o.get("max_bytes", AGY_MAX_BYTES),
        recent_s=o.get("recent_s", AGY_RECENT_S),
        active_s=o.get("active_s", AGY_ACTIVE_S),
    )


def _antigravity_quota(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    o = scfg.options
    cache = o.get("usage_cache")
    return AntigravityQuotaSource(
        usage_cache=_path(cache) if cache else None,
        binary=o.get("binary", AGY_QUOTA_BINARY),
        stale_after_s=o.get("stale_after_s", AGY_QUOTA_STALE_S),
        timeout_s=scfg.timeout_s,
        env=env,
    )


def _api_balance(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    o = scfg.options
    cache = _need("api_balance", "balance_cache", scfg)
    return ApiBalanceSource(
        _path(cache),
        stale_after_s=o.get("stale_after_s", API_BALANCE_STALE_S),
        warn_below=o.get("warn_below", API_BALANCE_WARN_BELOW),
        crit_below=o.get("crit_below", API_BALANCE_CRIT_BELOW),
        warn_runway_hours=o.get("warn_runway_hours", API_BALANCE_WARN_RUNWAY_H),
        crit_runway_hours=o.get("crit_runway_hours", API_BALANCE_CRIT_RUNWAY_H),
    )


def _ollama(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    listed = scfg.options.get("servers")
    if listed is None:  # the single-server form: one server with the default name
        url = _need("ollama", "url", scfg)
        log = scfg.options.get("admission_log")
        specs = [ServerSpec(DEFAULT_LLM_NAME, str(url), _path(log) if log else None,
                            scfg.options.get("count_connections", False))]
    else:
        specs = [
            ServerSpec(
                s["name"], s["url"], _path(s["admission_log"]) if "admission_log" in s else None,
                s.get("count_connections", False)
            )
            for s in listed
        ]
    try:
        return OllamaSource(servers=specs)
    except ValueError:  # the message never carries a URL, so no credential can leak
        where = "servers" if listed is not None else "url"
        raise ConfigError(
            f"sources.ollama.{where}: a url is not an acceptable http or https URL"
        ) from None


def _client(scfg: SourceCfg, env: Mapping[str, str]) -> tuple[GhClient | None, str]:
    """A GhClient when a token file is configured or the token variable is set, else None.

    Returns (client, variable NAME). A configured token file always builds a client: an
    unreadable or refused file is reported by doctor and the collector at call time.
    """
    token_env = scfg.options.get("token_env", DEFAULT_TOKEN_ENV)
    token_file = scfg.options.get("token_file")
    if not token_file and not env.get(token_env):
        return None, token_env
    return GhClient(token_env, token_file=token_file), token_env


def _runners(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    repos = list(_need("runners", "repos", scfg))
    hosts: list[RunnerHost] = []
    ssh_config = scfg.options.get("ssh_config", "auto")
    try:
        resolve_ssh_config(ssh_config)  # an explicit path that is missing or unsafe fails the build
    except SshError as exc:
        raise ConfigError(f"sources.runners.ssh_config: {exc}") from None
    for h in scfg.options.get("hosts", []):
        if "key_path" in h and "ssh" not in h:
            raise ConfigError("sources.runners.hosts: 'key_path' needs an 'ssh' alias")
        if h.get("keepawake") and "ssh" not in h:
            raise ConfigError("sources.runners.hosts: 'keepawake' needs an 'ssh' alias")
        if h.get("status_verb") and (
            "ssh" not in h or h.get("keepawake") or "status_alias" in h
        ):
            raise ConfigError(
                "sources.runners.hosts: 'status_verb' needs an 'ssh' alias and excludes 'keepawake' and 'status_alias'"
            )
        ssh = None
        if "ssh" in h:
            kp = h.get("key_path")
            ssh = SshHost(
                alias=h["ssh"], key_path=os.path.expanduser(kp) if kp else None, ssh_config=ssh_config
            )
        status = SshHost(alias=h["status_alias"], ssh_config=ssh_config) if "status_alias" in h else None
        hosts.append(
            RunnerHost(
                name=h["name"],
                ssh=ssh,
                repos=h.get("repos"),
                keepawake=bool(h.get("keepawake")),
                status=status,
                status_verb=bool(h.get("status_verb")),
            )
        )
    gh, token_env = _client(scfg, env)
    rcfg = RunnersCfg(repos=repos, runners=hosts, token_env=token_env)
    return RunnersSource(rcfg, gh)


def _copilot(scfg: SourceCfg, cfg: Config, env: Mapping[str, str]) -> Source:
    repos = list(_need("copilot", "repos", scfg))
    gh, token_env = _client(scfg, env)
    if gh is None:
        raise Skip(f"environment variable {token_env} is not set")
    return CopilotSource(gh, repos, session_paths=frozenset(scfg.options.get("session_paths", [])))


SOURCE_FACTORIES: dict[str, Factory] = {
    "host": _host,
    "disk": _disk,
    "claude": _claude,
    "claude_quota": _claude_quota,
    "codex": _codex,
    "codex_jobs": _codex_jobs,
    "codex_sessions": _codex_sessions,
    "ledger": _ledger,
    "llm_leases": _llm_leases,
    "gemini": _gemini,
    "antigravity": _antigravity,
    "antigravity_quota": _antigravity_quota,
    "api_balance": _api_balance,
    "copilot": _copilot,
    "ollama": _ollama,
    "runners": _runners,
    "codex_quota": _codex_quota,
}


_NAME_OK = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _class_name(obj: object) -> str:
    return sanitize_text(type(obj).__name__, 40)


def _source_name(src: object) -> str | None:
    """The source's name if `src` looks like a Source, else None. Never raises."""
    try:
        name = src.name
        ok = isinstance(name, str) and _NAME_OK.fullmatch(name) is not None
        return name if ok and callable(getattr(src, "collect", None)) else None
    except Exception:  # noqa: BLE001 - a hostile or broken object is just "invalid"
        return None


def build(
    cfg: Config, env: Mapping[str, str], factories: Mapping[str, Factory] | None = None
) -> BuildResult:
    table: dict[str, Factory] = dict(SOURCE_FACTORIES)
    if factories:
        table.update(factories)
    for name in cfg.sources:
        if name not in table:
            raise ConfigError(f"unknown source '{name}'")
    res = BuildResult()
    seen: set[str] = set()
    built: list[tuple[str, str]] = []
    order = [n for n in SOURCE_NAMES if n in cfg.sources]
    order += [n for n in cfg.sources if n not in SOURCE_NAMES]
    for name in order:
        scfg = cfg.sources[name]
        if not scfg.enabled:
            continue
        failed = ""
        src = None
        try:
            src = table[name](scfg, cfg, env)
        except Skip as why:
            res.skipped[name] = str(why)
            continue
        except ImportError as exc:
            res.skipped[name] = f"missing optional dependency: {exc.name or 'unknown'}"
            continue
        except ConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - any factory failure is a config problem
            failed = type(exc).__name__  # the class name only: the text may hold a value
        if failed:
            # Raised outside the except block so the original exception is not chained.
            raise ConfigError(f"sources.{name}: invalid configuration ({failed})")
        ok_name = _source_name(src)
        if ok_name is None:
            raise ConfigError(f"sources.{name}: invalid source object ({_class_name(src)})")
        if ok_name in seen:
            raise ConfigError(f"duplicate source name '{ok_name}'")
        seen.add(ok_name)
        built.append((name, ok_name))
        res.sources.append(src)
        if name == "runners" and getattr(src, "gh", 1) is None:
            res.notes[name] = "GitHub token variable not set: job data unavailable, ssh only"
    for name, built_name in built:
        if built_name != name:
            raise ConfigError(f"sources.{name}: built a source with a different name")
    _link_codex_sessions(res.sources)
    return res


def _link_codex_sessions(sources: list[Source]) -> None:
    """Hand the rollout reader of the codex_sessions source to the codex source, so the process
    rows it finds can be tied to their sessions. Neither is required to exist."""
    reader = next((s.reader for s in sources if isinstance(s, CodexSessionsSource)), None)
    if reader is None:
        return
    for src in sources:
        if isinstance(src, CodexSource):
            src.attach_sessions(reader)


def build_sources(
    cfg: Config, env: Mapping[str, str], factories: Mapping[str, Factory] | None = None
) -> list[Source]:
    return build(cfg, env, factories).sources
