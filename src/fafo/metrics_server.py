"""The metrics listeners: a private Unix socket and an optional loopback TCP port with a token.

What it serves: one pre-rendered body (render_metrics, published by the collector after each
snapshot), held in memory. A request never reads a transcript, a file or a command: the handler
only parses a small request and copies the bytes it was given.

Security rules, each tested:
- Unix socket: the directory is opened without following a symlink and checked on the descriptor
  (owned by this user, no group or other bits); the socket is bound under umask 0177 and checked
  again (a socket, ours, no group or other bits, the same inode through the directory descriptor
  and through the path). A stale socket is removed only when it is a socket owned by this user that
  nobody answers on; anything else at the path, or a live listener, is left alone and the listener
  is refused. Close and a failed post-bind check remove the entry only while it is still the inode we created
  (checked right before the unlink). Same-user race, documented residual: a stat followed by an
  unlink on a pathname is not atomic, so a process running as this user can swap the entry in that
  gap during stale cleanup, the failure path or close; that user can already kill the collector.
- TCP: 127.0.0.1 only (there is no address option). A bearer token is required: it is read once
  from a file that must be a regular file owned by this user with mode 0600 (opened with no-follow
  and non-blocking), never from argv, the environment or the config, compared with
  hmac.compare_digest, never logged or echoed. A missing or unsafe token file means no listener.
- HTTP: GET /metrics only (other methods 405, other paths 404); a request that carries a body or a
  transfer coding is 400 and is never read; request line, header bytes and header count are capped;
  one total deadline per connection (reading and writing; a write past it is abandoned); Connection: close; at most `max_connections` connections and
  threads at once (extra connections are closed unanswered); the response is capped.
- Nothing raises out of a thread; log lines carry exception class names only.
"""

from __future__ import annotations

import dataclasses
import hmac
import logging
import os
import re
import socket
import stat
import threading
import time
from pathlib import Path

from .balance_pace import BALANCE_HISTORY_NAME, read_balance_history
from .config import Config
from .metrics import (
    CONTENT_TYPE,
    MAX_BODY_BYTES,
    MAX_HEALTH_ROWS,
    MAX_PROC_ROWS,
    MAX_RUNNER_ROWS,
    MAX_SESSION_ROWS,
    MetricsCfg,
    render_metrics,
)
from .model import Snapshot
from .render.view import build_views, policy_from_config
from .store import ensure_private_dir
from .usage import UsageData

_log = logging.getLogger("fafo.metrics")

LOOPBACK = "127.0.0.1"
MAX_HEAD_BYTES = 8192
MAX_REQUEST_LINE = 1024
MAX_HEADER_LINES = 32
MAX_UNIX_PATH = 100  # sun_path holds 108 bytes on Linux; leave room
TOKEN_MAX = 512
_TOKEN_RE = re.compile(rb"[A-Za-z0-9._~+/=-]{32,512}")
_HEADER_NAME = re.compile(rb"[A-Za-z0-9-]{1,64}")
_METHOD = re.compile(rb"[A-Za-z]{1,16}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
_REASONS = {
    200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
    405: "Method Not Allowed", 408: "Request Timeout", 414: "URI Too Long",
    431: "Request Header Fields Too Large", 500: "Internal Server Error",
    503: "Service Unavailable",
}


class _Refused(Exception):
    """A listener was refused. Carries a fixed code, never a path or a value."""


def check_private_dir(directory: Path) -> int:
    """Open the directory (no symlink as the last part) and check it on the descriptor: owned by
    this user and no group or other permission bit at all. Returns the descriptor."""
    try:
        fd = os.open(directory, _DIR_FLAGS)
    except OSError:
        raise _Refused("dir-open") from None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
            raise _Refused("dir-not-private")
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_token(path: Path) -> bytes:
    """The bearer token from a regular, owner-only (0600-class) file; _Refused otherwise."""
    try:
        fd = os.open(path, _FILE_FLAGS)  # no-follow, non-blocking: a link or FIFO cannot hang us
    except OSError:
        raise _Refused("token-open") from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) & (stat.S_IRWXG | stat.S_IRWXO)
            or st.st_size > TOKEN_MAX + 8
        ):
            raise _Refused("token-file")
        data = os.read(fd, TOKEN_MAX + 9)
    except OSError:
        raise _Refused("token-read") from None
    finally:
        os.close(fd)
    if data.endswith(b"\n"):
        data = data[:-1]
    if not _TOKEN_RE.fullmatch(data):
        raise _Refused("token-shape")
    return data


def _unlink_if_ours(dfd: int, name: str, ident: tuple[int, int]) -> None:
    """Remove the entry only if it is still the inode we created, checked right before the unlink.
    Narrower than a bare unlink, not atomic: a process running as this same user can still swap
    the entry between the check and the unlink (a stat and an unlink on a pathname cannot be
    joined), and that user can already kill the collector. Never raises."""
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if (st.st_dev, st.st_ino) == ident and stat.S_ISSOCK(st.st_mode):
            os.unlink(name, dir_fd=dfd)
    except OSError:
        pass


class MetricsServer:
    def __init__(self, cfg: MetricsCfg, socket_path: Path | None) -> None:
        self._cfg = cfg
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._lock = threading.Lock()
        self._body: bytes | None = None
        self._stop = threading.Event()
        self._slots = threading.BoundedSemaphore(max(1, int(cfg.max_connections)))
        self._listeners: list[socket.socket] = []
        self._threads: set[threading.Thread] = set()
        self._conns: set[socket.socket] = set()
        self._token: bytes | None = None
        self._sock_id: tuple[int, int] | None = None  # (dev, ino) of the socket we created
        self._dfd: int | None = None
        self.tcp_address: tuple[str, int] | None = None

    # -- body -------------------------------------------------------------------------------

    def publish(self, body: object) -> None:
        """Replace the served body. Anything that is not bytes within the cap clears it (fail
        closed: the scraper sees 503, never a stale or oversized body). Never raises."""
        good = body if isinstance(body, bytes) and len(body) <= MAX_BODY_BYTES else None
        with self._lock:
            self._body = good

    def _current_body(self) -> bytes | None:
        with self._lock:
            return self._body

    # -- start and stop ---------------------------------------------------------------------

    def start(self) -> dict[str, bool]:
        """Open the configured listeners. Returns which ones are up; never raises."""
        started = {"socket": False, "tcp": False}
        if not self._cfg.enabled:
            return started
        if self._cfg.socket:
            started["socket"] = self._guarded("socket", self._start_unix)
        if self._cfg.tcp:
            started["tcp"] = self._guarded("tcp", self._start_tcp)
        return started

    def _guarded(self, kind: str, fn) -> bool:
        try:
            fn()
            return True
        except _Refused as exc:
            _log.warning("metrics %s listener refused: %s", kind, exc)
        except Exception as exc:  # noqa: BLE001 - a listener that cannot start must not stop us
            _log.warning("metrics %s listener failed: %s", kind, type(exc).__name__)
        return False

    def _start_unix(self) -> None:
        path = self._socket_path
        if path is None or len(os.fsencode(path)) > MAX_UNIX_PATH or not path.name:
            raise _Refused("socket-path")
        try:
            ensure_private_dir(path.parent)
        except OSError:
            raise _Refused("dir-create") from None
        dfd = check_private_dir(path.parent)
        sock: socket.socket | None = None
        try:
            self._clear_stale(dfd, path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)  # the socket is created 0600; restored at once
            try:
                sock.bind(str(path))
            finally:
                os.umask(old)
            made = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
            ident = (made.st_dev, made.st_ino)
            try:
                same = os.lstat(path)
                ok = (
                    stat.S_ISSOCK(made.st_mode)
                    and made.st_uid == os.geteuid()
                    and not stat.S_IMODE(made.st_mode) & (stat.S_IRWXG | stat.S_IRWXO)
                    and (same.st_dev, same.st_ino) == ident
                )
            except OSError:
                ok = False
            if not ok:
                _unlink_if_ours(dfd, path.name, ident)
                raise _Refused("socket-check")
            sock.listen(8)
            self._sock_id = ident
        except BaseException:
            if sock is not None:
                sock.close()
            os.close(dfd)
            raise
        self._dfd = dfd
        self._add_listener(sock, token=False)

    def _clear_stale(self, dfd: int, path: Path) -> None:
        try:
            st = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.geteuid():
            raise _Refused("path-occupied")  # never remove what is not our socket
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            os.unlink(path.name, dir_fd=dfd)  # nobody answers: stale
            return
        except OSError:
            raise _Refused("path-occupied") from None
        finally:
            probe.close()
        raise _Refused("socket-in-use")

    def _start_tcp(self) -> None:
        tf = self._cfg.token_file
        if tf is None:
            raise _Refused("token-missing")
        token = read_token(Path(tf))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((LOOPBACK, int(self._cfg.tcp_port)))  # the only address ever bound
            sock.listen(8)
        except BaseException:
            sock.close()
            raise
        self._token = token
        host, port = sock.getsockname()[:2]
        self.tcp_address = (host, port)
        self._add_listener(sock, token=True)

    def _add_listener(self, sock: socket.socket, *, token: bool) -> None:
        sock.settimeout(0.2)
        self._listeners.append(sock)
        t = threading.Thread(
            target=self._accept_loop, args=(sock, token), daemon=True,
            name="fafo-metrics-" + ("tcp" if token else "unix"),
        )
        with self._lock:
            self._threads.add(t)
        t.start()

    def close(self) -> None:
        self._stop.set()
        for s in self._listeners:
            try:
                s.close()
            except OSError:
                pass
        with self._lock:
            conns, threads = list(self._conns), list(self._threads)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)  # wakes a handler blocked in recv
            except OSError:
                pass
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout=2.0)
        self._remove_own_socket()
        self._token = None

    def _remove_own_socket(self) -> None:
        dfd, ident, path = self._dfd, self._sock_id, self._socket_path
        self._dfd = self._sock_id = None
        if dfd is None:
            return
        try:
            if ident is not None and path is not None:
                _unlink_if_ours(dfd, path.name, ident)
        finally:
            os.close(dfd)

    # -- accept and serve -------------------------------------------------------------------

    def _accept_loop(self, listener: socket.socket, need_token: bool) -> None:
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    self._stop.wait(0.05)  # e.g. out of descriptors: back off, keep going
                    continue
                self._spawn(conn, need_token)
        except Exception as exc:  # noqa: BLE001 - never raise out of the thread
            _log.warning("metrics accept loop ended: %s", type(exc).__name__)
        finally:
            with self._lock:
                self._threads.discard(threading.current_thread())

    def _spawn(self, conn: socket.socket, need_token: bool) -> None:
        if not self._slots.acquire(blocking=False):
            conn.close()  # over the cap: dropped unanswered
            return
        t = threading.Thread(
            target=self._serve, args=(conn, need_token), daemon=True, name="fafo-metrics-conn"
        )
        with self._lock:
            self._threads.add(t)
            self._conns.add(conn)
        try:
            t.start()
        except Exception:  # noqa: BLE001 - cannot start a thread: drop the connection
            self._release(conn, t)

    def _release(self, conn: socket.socket, t: threading.Thread) -> None:
        try:
            conn.close()
        except OSError:
            pass
        with self._lock:
            self._conns.discard(conn)
            self._threads.discard(t)
        self._slots.release()

    def _serve(self, conn: socket.socket, need_token: bool) -> None:
        deadline = time.monotonic() + float(self._cfg.timeout_s)
        try:
            status, extra, body = self._respond(conn, need_token, deadline)
            self._send(conn, status, extra, body, deadline)
        except Exception as exc:  # noqa: BLE001 - never raise out of the thread
            _log.debug("metrics connection ended: %s", type(exc).__name__)
        finally:
            self._release(conn, threading.current_thread())

    def _respond(
        self, conn: socket.socket, need_token: bool, deadline: float
    ) -> tuple[int, dict[str, str], bytes]:
        head = self._read_head(conn, deadline)
        if isinstance(head, int):
            return head, {}, b""
        lines = head.split(b"\r\n")
        if len(lines) - 1 > MAX_HEADER_LINES:
            return 431, {}, b""
        if len(lines[0]) > MAX_REQUEST_LINE:
            return 414, {}, b""
        parsed = _parse(lines)
        if isinstance(parsed, int):
            return parsed, {}, b""
        method, target, auth = parsed
        if need_token and not self._authorized(auth):
            return 401, {"WWW-Authenticate": "Bearer"}, b""
        if method != b"GET":
            return 405, {"Allow": "GET"}, b""
        if target != b"/metrics":
            return 404, {}, b""
        try:
            body = self._current_body()
        except Exception:  # noqa: BLE001 - fixed answer, no detail
            return 500, {}, b""
        if body is None:
            return 503, {}, b""
        return 200, {"Content-Type": CONTENT_TYPE}, body

    def _authorized(self, auth: bytes | None) -> bool:
        token = self._token
        if token is None or auth is None or not auth.startswith(b"Bearer "):
            return False
        return hmac.compare_digest(auth[len(b"Bearer "):], token)

    def _read_head(self, conn: socket.socket, deadline: float) -> bytes | int:
        buf = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return 408
            conn.settimeout(left)
            try:
                chunk = conn.recv(4096)
            except TimeoutError:
                return 408
            if not chunk:
                return 400
            buf += chunk
            end = buf.find(b"\r\n\r\n")
            if end >= 0:
                return buf[:end] if end <= MAX_HEAD_BYTES else 431
            if len(buf) > MAX_HEAD_BYTES:
                return 431

    def _send(
        self, conn: socket.socket, status: int, extra: dict[str, str], body: bytes, deadline: float
    ) -> None:
        if status != 200:
            body = f"{status} {_REASONS.get(status, 'Error')}\n".encode("ascii")
            extra = {**extra, "Content-Type": "text/plain; charset=utf-8"}
        head = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}"]
        head += [f"{k}: {v}" for k, v in extra.items()]
        head += [
            f"Content-Length: {len(body)}", "Connection: close", "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
        ]
        left = deadline - time.monotonic()
        if left <= 0:
            return  # the one total deadline has passed: abort without writing
        conn.settimeout(left)
        conn.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body)
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _parse(lines: list[bytes]) -> tuple[bytes, bytes, bytes | None] | int:
    """(method, target, authorization value) or an error status. Never reads a body."""
    parts = lines[0].split(b" ")
    if len(parts) != 3 or not _METHOD.fullmatch(parts[0]) or parts[2] not in (
        b"HTTP/1.1", b"HTTP/1.0"
    ):
        return 400
    if not parts[1] or any(b < 0x21 or b > 0x7E for b in parts[1]):
        return 400
    auth: bytes | None = None
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep or not _HEADER_NAME.fullmatch(name):
            return 400  # no colon, a folded line, or a bad name
        if any(b < 0x20 or b == 0x7F for b in value):
            return 400
        key = name.lower()
        value = value.strip(b" \t")
        if key == b"transfer-encoding" or (key == b"content-length" and value != b"0"):
            return 400  # a body is never read
        if key == b"authorization":
            if auth is not None:
                return 400
            auth = value
    return parts[0], parts[1], auth


SOCKET_NAME = "metrics.sock"


class MetricsPublisher:
    """The collector's per-snapshot callback. The call is a hand-off only: it stores the newest
    (snapshot, time, usage) in a one-slot mailbox and wakes one worker thread, so nothing queues
    and the collector never waits on rendering. The usage object is the collector's frozen
    UsageData (immutable tuples, a fresh object per tick), so the worker never races a writer.
    The worker renders from a row-bounded copy and gives the bytes to the server; any failure
    clears the served body (the scraper sees 503) and logs the exception class only.

    close() ends publishing at once: after it starts, nothing is handed to the server (the check
    and the publish share one lock) and the worker drops its snapshot as soon as its render
    returns. The join is bounded (_JOIN_S) on purpose: a render runs the same view code as the
    collector and is not provably bounded, so an unbounded join could hang shutdown. A worker
    still rendering at that point is abandoned (it is a daemon thread) and, being invalidated,
    publishes nothing."""

    _JOIN_S = 5.0

    def __init__(self, cfg: Config, server: MetricsServer) -> None:
        self._cfg = cfg
        self._server = server
        self._cond = threading.Condition()
        self._slot: tuple[Snapshot, float, UsageData | None] | None = None
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="fafo-metrics-publish")
        self._worker.start()

    def __call__(self, snap: Snapshot, now: float, usage: UsageData | None = None) -> None:
        with self._cond:
            if self._closed:
                return
            self._slot = (snap, now, usage)  # replaces any older, unrendered snapshot
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._slot = None
            self._cond.notify_all()
        if self._worker is not threading.current_thread():
            self._worker.join(timeout=self._JOIN_S)

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._slot is None and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                item = self._slot
                self._slot = None
            if item is not None:
                snap, now, usage = item
                item = None
                self._publish(snap, now, usage)
                del snap, usage  # do not hold the last snapshot while idle or closed

    def _give(self, body: bytes | None) -> None:
        with self._cond:  # the closed check and the publish are one step
            if not self._closed:
                self._server.publish(body)

    def _publish(self, snap: Snapshot, now: float, usage: UsageData | None) -> None:
        try:
            bounded = dataclasses.replace(
                snap,
                sessions=list(snap.sessions[:MAX_SESSION_ROWS]),
                procs=list(snap.procs[:MAX_PROC_ROWS]),
                runners=list(snap.runners[:MAX_RUNNER_ROWS]),
                health=list(snap.health[:MAX_HEALTH_ROWS]),
            )
            bal_hist = (
                read_balance_history(self._cfg.snapshot_path.with_name(BALANCE_HISTORY_NAME))
                if snap.balances is not None
                else None
            )
            if bal_hist is None:
                views = build_views(
                    bounded, now, helpers=policy_from_config(self._cfg), usage=usage
                )
                body = render_metrics(snap, now, views, usage=usage).encode("ascii")
            else:
                views = build_views(
                    bounded,
                    now,
                    helpers=policy_from_config(self._cfg),
                    usage=usage,
                    balance_history=bal_hist,
                )
                body = render_metrics(
                    snap, now, views, usage=usage, balance_history=bal_hist
                ).encode("ascii")
            del bounded, views
            self._give(body)
        except Exception as exc:  # noqa: BLE001 - fail closed: no body rather than a bad one
            self._give(None)
            _log.warning("metrics render failed: %s", type(exc).__name__)


def socket_path_for(cfg: Config) -> Path:
    """The socket lives beside the snapshot, in the same private directory."""
    return Path(cfg.snapshot_path).with_name(SOCKET_NAME)
