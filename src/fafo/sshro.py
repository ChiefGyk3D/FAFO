"""Read-only ssh helper: a fixed allowlist of remote commands, no shell, one deadline.

`ssh_ro` accepts an operation name, never a command. Each name maps to one fixed remote
command string; no caller data is interpolated into it. The local side is an argv list run
without a shell. ssh never prompts (BatchMode), never trusts a new or changed host key
(StrictHostKeyChecking=yes) and offers only the configured key (IdentitiesOnly). Its stderr
is discarded, so errors carry only a generic reason.
"""

from __future__ import annotations

import os
import re
import selectors
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .procutil import kill_and_reap, wait_exited_unreaped
from .redact import sanitize_text

MAX_OUTPUT = 64 * 1024
DEFAULT_TIMEOUT_S = 6.0
_ALIAS = re.compile(r"[A-Za-z0-9._@-]{1,100}")
_USER = re.compile(r"[A-Za-z0-9._-]{1,64}")

OPS: dict[str, str] = {
    "loadavg": "cat /proc/loadavg",
    "meminfo": "cat /proc/meminfo",
    "df": "df -P -k /",
    "workers": "ps -eo pid,etimes,comm,args --no-headers | grep -E '[R]unner.Worker|[R]unner.Listener'",
    # Keep-awake facts (read only, opt-in per runner host), one call, one line per fact:
    # the live logind HandleLidSwitch property (busctl prints `s "value"`), the Wi-Fi power
    # save state of the first wireless device that reports one, and the ActiveState of the
    # egress filter unit. Every line is written even when its fact is empty; the command exits 0.
    "keepawake": (
        'echo "lid=$(busctl get-property org.freedesktop.login1 /org/freedesktop/login1 '
        'org.freedesktop.login1.Manager HandleLidSwitch 2>/dev/null)"; '
        'echo "wifi=$(for i in $(iw dev 2>/dev/null | awk \'$1=="Interface"{print $2}\'); '
        'do iw dev "$i" get power_save 2>/dev/null; done | head -n 1)"; '
        'echo "egress=$(systemctl show -p ActiveState --value ra-runner-egress.service 2>/dev/null)"'
    ),
    # Runner status verb, sent only over the second, forced-command alias (runners `status_alias`).
    # The forced command answers with jobs=N and image=present|missing; the text is fixed here.
    "ping": "ping",
    # The same forced-command account's `status` verb (runners `status_verb`): one call, sectioned text.
    "status": "status",
}
# Ops where grep finding no line (exit 1, empty output) is a normal answer, not an error.
_NO_MATCH_OK = frozenset({"workers"})

_BASE_ARGV = (
    "ssh",
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=4",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "IdentitiesOnly=yes",
    "-o", "ClearAllForwardings=yes",
    "-o", "ControlMaster=no",
    "-o", "RequestTTY=no",
)  # fmt: skip


class SshError(Exception):
    """Connection, host key, auth, timeout or output problem. Message is short and sanitized."""


@dataclass(frozen=True)
class SshHost:
    alias: str
    key_path: str | None = None
    user: str | None = None


Runner = Callable[[Sequence[str], float, Mapping[str, str]], "tuple[int, bytes]"]


def _target(host: SshHost) -> str:
    alias = host.alias
    if not isinstance(alias, str) or not _ALIAS.fullmatch(alias) or alias.startswith("-"):
        raise ValueError("invalid ssh alias")
    if host.user is None:
        return alias
    if not isinstance(host.user, str) or not _USER.fullmatch(host.user) or host.user[0] == "-":
        raise ValueError("invalid ssh user")
    return f"{host.user}@{alias}"


def build_argv(host: SshHost, op: str) -> list[str]:
    """The local argv for one allowlisted op. Raises ValueError for anything else."""
    if not isinstance(op, str) or op not in OPS:
        raise ValueError("operation not allowed")
    target = _target(host)
    argv = list(_BASE_ARGV)
    if host.key_path is not None:
        if not isinstance(host.key_path, str) or not host.key_path or "\x00" in host.key_path:
            raise ValueError("invalid key path")
        argv += ["-i", host.key_path]
    argv.append(target)
    argv.append(OPS[op])
    return argv


def _env() -> dict[str, str]:
    env = {"LANG": "C"}
    for key in ("PATH", "HOME", "SSH_AUTH_SOCK"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def default_runner(argv: Sequence[str], timeout_s: float, env: Mapping[str, str]) -> tuple[int, bytes]:
    """Run argv; return (exit code, stdout capped at MAX_OUTPUT + 1 bytes).

    One monotonic deadline covers reads and the exit wait. The child's whole process group is
    killed before the reap, on every path including a normal exit. Raises FileNotFoundError, OSError or subprocess.TimeoutExpired.
    """
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=dict(env),
        shell=False,
        start_new_session=True,
        bufsize=0,
    )
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while len(buf) <= MAX_OUTPUT:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not sel.select(remaining):
                    raise subprocess.TimeoutExpired(list(argv), timeout_s)
                chunk = os.read(fd, min(65536, MAX_OUTPUT + 1 - len(buf)))
                if not chunk:
                    break
                buf += chunk
        if len(buf) > MAX_OUTPUT:
            return 0, bytes(buf)
        if not wait_exited_unreaped(proc, deadline - time.monotonic()):
            raise subprocess.TimeoutExpired(list(argv), timeout_s)
        kill_and_reap(proc)  # exited: kill any grandchild while the leader is unreaped, then reap
        rc = proc.returncode
        if rc is None:
            raise subprocess.TimeoutExpired(list(argv), timeout_s)
        return rc, bytes(buf)
    finally:
        kill_and_reap(proc)  # kill the group before the reap, never after
        if proc.stdout is not None:
            proc.stdout.close()


def _fail(reason: str) -> SshError:
    return SshError(sanitize_text(reason, 200))


def ssh_ro(
    host: SshHost, op: str, timeout_s: float = DEFAULT_TIMEOUT_S, runner: Runner | None = None
) -> str:
    """Run one allowlisted read-only op on `host`; return its stdout as text."""
    argv = build_argv(host, op)  # ValueError before anything runs
    run = runner or default_runner
    try:
        rc, out = run(argv, timeout_s, _env())
    except subprocess.TimeoutExpired:
        raise _fail(f"ssh {op} timed out after {timeout_s:g}s") from None
    except OSError:
        raise _fail("ssh could not be started") from None
    if len(out) > MAX_OUTPUT:
        raise _fail(f"ssh {op} output over {MAX_OUTPUT} bytes")
    if rc == 255:
        raise _fail("ssh connection, host key or auth failure (exit 255)")
    if rc == 1 and op in _NO_MATCH_OK and not out:
        return ""  # grep found no matching line (no runner process, no setting): a normal answer
    if rc != 0:
        raise _fail(f"ssh {op} exited with {rc}")
    return out.decode("utf-8", "replace")
