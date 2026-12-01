"""The metrics listeners: private Unix socket, loopback TCP with a token, strict GET /metrics."""

import os
import socket
import stat
import threading
import time
from pathlib import Path

import pytest

from fafo.metrics import MetricsCfg
from fafo.metrics_server import MetricsServer

BODY = b"# TYPE fafo_procs gauge\nfafo_procs 3\n# EOF\n"
TOKEN = "A" * 40


@pytest.fixture
def sockdir(tmp_path):
    d = tmp_path / "s"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    return d


@pytest.fixture
def made():
    servers = []

    def make(cfg, path):
        srv = MetricsServer(cfg, path)
        servers.append(srv)
        return srv

    yield make
    for s in servers:
        s.close()


def _cfg(**kw):
    base = {"enabled": True, "socket": True, "tcp": False, "tcp_port": 0, "token_file": None,
            "max_connections": 4, "timeout_s": 1.0}
    base.update(kw)
    return MetricsCfg(**base)


def _token_file(tmp_path, text=TOKEN, mode=0o600):
    p = tmp_path / "tok"
    p.write_text(text)
    os.chmod(p, mode)
    return p


def _ask(connect, raw: bytes, *, read=True, timeout=3.0) -> bytes:
    s = connect()
    s.settimeout(timeout)
    try:
        if raw:
            try:
                s.sendall(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the server already ended the connection; read what it sent, if anything
        if not read:
            return b""
        out = b""
        while True:
            try:
                chunk = s.recv(65536)
            except (TimeoutError, ConnectionResetError):
                break
            if not chunk:
                break
            out += chunk
        return out
    finally:
        s.close()


def _unix(path):
    def connect():
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(path))
        return s
    return connect


def _tcp(addr):
    return lambda: socket.create_connection(addr, timeout=3.0)


def _status(resp: bytes) -> int:
    return int(resp.split(b" ", 2)[1]) if resp.startswith(b"HTTP/1.") else 0


GET = b"GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n"


# -- unix socket ------------------------------------------------------------------------------


def test_unix_get_metrics(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    assert srv.start()["socket"] is True
    srv.publish(BODY)
    resp = _ask(_unix(path), GET)
    assert _status(resp) == 200
    head, _, body = resp.partition(b"\r\n\r\n")
    assert body == BODY
    assert b"application/openmetrics-text" in head
    assert b"Connection: close" in head


def test_socket_and_directory_modes(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    st = os.lstat(path)
    assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
    assert st.st_uid == os.geteuid()


def test_umask_is_restored_after_bind(sockdir, made):
    before = os.umask(0o022)
    try:
        srv = made(_cfg(), sockdir / "m.sock")
        srv.start()
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_wide_open_umask_still_gives_0600(sockdir, made):
    before = os.umask(0)
    try:
        srv = made(_cfg(), sockdir / "m.sock")
        srv.start()
    finally:
        os.umask(before)
    assert stat.S_IMODE(os.lstat(sockdir / "m.sock").st_mode) == 0o600


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o705])
def test_directory_not_private_is_refused(tmp_path, made, mode):
    d = tmp_path / "open"
    d.mkdir()
    os.chmod(d, mode)
    srv = made(_cfg(), d / "m.sock")
    assert srv.start()["socket"] is False
    assert not (d / "m.sock").exists()


def test_symlinked_directory_is_refused(tmp_path, sockdir, made):
    link = tmp_path / "lnk"
    link.symlink_to(sockdir)
    srv = made(_cfg(), link / "m.sock")
    assert srv.start()["socket"] is False
    assert not (sockdir / "m.sock").exists()


def test_stale_socket_of_ours_is_replaced(sockdir, made):
    path = sockdir / "m.sock"
    dead = socket.socket(socket.AF_UNIX)
    dead.bind(str(path))
    dead.close()  # leaves the socket file behind, nobody listening
    assert stat.S_ISSOCK(os.lstat(path).st_mode)
    srv = made(_cfg(), path)
    assert srv.start()["socket"] is True
    srv.publish(BODY)
    assert _status(_ask(_unix(path), GET)) == 200


def test_live_socket_is_not_taken_over(sockdir, made):
    path = sockdir / "m.sock"
    first = made(_cfg(), path)
    assert first.start()["socket"] is True
    second = made(_cfg(), path)
    assert second.start()["socket"] is False
    first.publish(BODY)
    assert _status(_ask(_unix(path), GET)) == 200  # the first one still serves


def test_regular_file_at_the_path_is_never_removed(sockdir, made):
    path = sockdir / "m.sock"
    path.write_text("precious")
    srv = made(_cfg(), path)
    assert srv.start()["socket"] is False
    assert path.read_text() == "precious"


def test_symlink_at_the_path_is_never_followed_or_removed(sockdir, made, tmp_path):
    target = tmp_path / "target"
    target.write_text("t")
    path = sockdir / "m.sock"
    path.symlink_to(target)
    srv = made(_cfg(), path)
    assert srv.start()["socket"] is False
    assert path.is_symlink() and target.read_text() == "t"


def test_close_removes_only_our_socket(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    srv.close()
    assert not path.exists()


def test_close_leaves_a_replaced_path_alone(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    os.unlink(path)
    path.write_text("someone else's")
    srv.close()
    assert path.read_text() == "someone else's"


def test_overlong_socket_path_is_refused_not_raised(tmp_path, made):
    d = tmp_path / ("d" * 120)
    d.mkdir(mode=0o700)
    srv = made(_cfg(), d / "m.sock")
    assert srv.start()["socket"] is False


# -- request handling -------------------------------------------------------------------------


@pytest.fixture
def served(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    srv.publish(BODY)
    return srv, _unix(path)


def test_no_body_before_first_publish_is_503(sockdir, made):
    path = sockdir / "m.sock"
    made(_cfg(), path).start()
    assert _status(_ask(_unix(path), GET)) == 503


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "get"])
def test_other_methods_are_405(served, method):
    _, connect = served
    resp = _ask(connect, f"{method} /metrics HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert _status(resp) == 405 and b"Allow: GET" in resp


@pytest.mark.parametrize("target", ["/", "/metrics/", "/metrics?x=1", "/METRICS", "/m", "//metrics",
                                    "/metrics%00", "http://x/metrics", "*"])
def test_other_paths_are_404(served, target):
    _, connect = served
    resp = _ask(connect, f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert _status(resp) == 404
    assert BODY not in resp


@pytest.mark.parametrize("raw", [
    b"GET /metrics HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\nhello",
    b"GET /metrics HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
    b"GET /metrics HTTP/9.9\r\nHost: x\r\n\r\n",
    b"GET /metrics\r\n\r\n",
    b"\x00\x01\x02\r\n\r\n",
    b"GET /metrics HTTP/1.1\r\nbad header line\r\n\r\n",
])
def test_malformed_or_body_carrying_requests_are_400(served, raw):
    _, connect = served
    resp = _ask(connect, raw)
    assert _status(resp) == 400
    assert BODY not in resp


def test_oversized_header_is_refused(served):
    _, connect = served
    resp = _ask(connect, b"GET /metrics HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n")
    assert _status(resp) in (400, 431) and BODY not in resp


def test_too_many_header_lines_is_refused(served):
    _, connect = served
    heads = b"".join(b"H%d: v\r\n" % i for i in range(200))
    resp = _ask(connect, b"GET /metrics HTTP/1.1\r\n" + heads + b"\r\n")
    assert _status(resp) in (400, 431)


def test_oversized_request_line_is_refused(served):
    _, connect = served
    resp = _ask(connect, b"GET /" + b"a" * 5000 + b" HTTP/1.1\r\n\r\n")
    assert _status(resp) in (400, 414, 431)


def test_slow_client_is_cut_off_and_server_keeps_serving(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(timeout_s=0.5), path)
    srv.start()
    srv.publish(BODY)
    s = _unix(path)()
    s.sendall(b"GET /metrics HT")  # never finishes
    t0 = time.monotonic()
    s.settimeout(5)
    data = s.recv(100)  # server closes (possibly after a 408)
    assert time.monotonic() - t0 < 3.0
    assert data == b"" or _status(data) in (400, 408)
    s.close()
    assert _status(_ask(_unix(path), GET)) == 200


def test_trickle_cannot_extend_the_deadline(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(timeout_s=0.6), path)
    srv.start()
    srv.publish(BODY)
    s = _unix(path)()
    t0 = time.monotonic()
    try:
        for ch in b"GET /metrics HTTP/1.1\r\nHost: x\r\nX-A: " + b"a" * 100:
            s.sendall(bytes([ch]))
            time.sleep(0.1)
            if time.monotonic() - t0 > 3:
                break
    except OSError:
        pass
    assert time.monotonic() - t0 < 3.0  # the server hung up inside its deadline
    s.close()


def test_connection_cap(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(max_connections=2, timeout_s=2.0), path)
    srv.start()
    srv.publish(BODY)
    held = [_unix(path)() for _ in range(2)]  # two idle connections fill the cap
    time.sleep(0.3)
    extra = _unix(path)()
    extra.settimeout(2)
    try:
        extra.sendall(GET)
        data = extra.recv(65536)
    except OSError:
        data = b""
    assert BODY not in data  # over the cap: dropped or refused, never served
    extra.close()
    for h in held:
        h.close()
    time.sleep(0.3)
    assert _status(_ask(_unix(path), GET)) == 200  # slots are released


def test_threads_are_bounded_and_joined_on_close(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(max_connections=3, timeout_s=0.5), path)
    srv.start()
    srv.publish(BODY)
    before = threading.active_count()
    conns = [_unix(path)() for _ in range(20)]
    time.sleep(0.2)
    assert threading.active_count() - before <= 3 + 1
    for c in conns:
        c.close()
    srv.close()
    time.sleep(0.2)
    assert threading.active_count() <= before


def test_publish_of_garbage_never_raises_and_oversize_is_not_served(served):
    srv, connect = served
    for junk in (None, 5, "str", b"x" * (2 * 1024 * 1024)):
        srv.publish(junk)
    resp = _ask(connect, GET)
    assert _status(resp) in (200, 503, 500)
    assert len(resp) < 1024 * 1024


# -- tcp --------------------------------------------------------------------------------------


def _tcp_server(tmp_path, made, sockdir, token=TOKEN, mode=0o600):
    tf = _token_file(tmp_path, token, mode)
    srv = made(_cfg(socket=False, tcp=True, tcp_port=0, token_file=tf), sockdir / "m.sock")
    return srv, srv.start()


def test_tcp_requires_the_token(tmp_path, made, sockdir):
    srv, started = _tcp_server(tmp_path, made, sockdir)
    assert started["tcp"] is True
    srv.publish(BODY)
    addr = srv.tcp_address
    assert addr[0] == "127.0.0.1" and addr[1] > 0
    assert _status(_ask(_tcp(addr), GET)) == 401
    bad = b"GET /metrics HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + b"B" * 40 + b"\r\n\r\n"
    assert _status(_ask(_tcp(addr), bad)) == 401
    good = f"GET /metrics HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n\r\n".encode()
    resp = _ask(_tcp(addr), good)
    assert _status(resp) == 200 and resp.endswith(BODY)


@pytest.mark.parametrize("auth", [
    "Bearer", "Bearer ", "bearer " + TOKEN, "Basic " + TOKEN, TOKEN, "Bearer  " + TOKEN,
    "Bearer " + TOKEN + "x", "Bearer " + TOKEN[:-1], "Bearer é" + TOKEN,
])
def test_tcp_malformed_authorization_is_401(tmp_path, made, sockdir, auth):
    srv, _ = _tcp_server(tmp_path, made, sockdir)
    srv.publish(BODY)
    raw = b"GET /metrics HTTP/1.1\r\nHost: x\r\nAuthorization: " + auth.encode("utf-8") + b"\r\n\r\n"
    resp = _ask(_tcp(srv.tcp_address), raw)
    assert _status(resp) == 401 and BODY not in resp


def test_tcp_never_echoes_the_token(tmp_path, made, sockdir):
    srv, _ = _tcp_server(tmp_path, made, sockdir)
    srv.publish(BODY)
    raw = b"GET /metrics HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + b"Q" * 40 + b"\r\n\r\n"
    resp = _ask(_tcp(srv.tcp_address), raw)
    assert b"Q" * 10 not in resp and TOKEN.encode() not in resp


def test_tcp_listens_on_loopback_only(tmp_path, made, sockdir):
    srv, _ = _tcp_server(tmp_path, made, sockdir)
    assert srv.tcp_address[0] == "127.0.0.1"
    for s in srv._listeners:  # the bound addresses, never anything but loopback
        if s.family == socket.AF_INET:
            assert s.getsockname()[0] == "127.0.0.1"
        else:
            assert s.family == socket.AF_UNIX


def test_unauthenticated_unix_needs_no_token(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    srv.publish(BODY)
    assert _status(_ask(_unix(path), GET)) == 200


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o666, 0o400 | 0o070])
def test_token_file_not_private_means_no_tcp_listener(tmp_path, made, sockdir, mode):
    srv, started = _tcp_server(tmp_path, made, sockdir, mode=mode)
    assert started["tcp"] is False and srv.tcp_address is None


def test_token_file_symlink_is_refused(tmp_path, made, sockdir):
    real = _token_file(tmp_path)
    link = tmp_path / "lnk"
    link.symlink_to(real)
    srv = made(_cfg(socket=False, tcp=True, token_file=link), sockdir / "m.sock")
    assert srv.start()["tcp"] is False


def test_token_file_fifo_does_not_hang(tmp_path, made, sockdir):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    srv = made(_cfg(socket=False, tcp=True, token_file=fifo), sockdir / "m.sock")
    t0 = time.monotonic()
    assert srv.start()["tcp"] is False
    assert time.monotonic() - t0 < 2.0


@pytest.mark.parametrize("text", ["", "short", "A" * 31, "A" * 513, "A" * 40 + "\n\n",
                                  "A" * 20 + " " + "A" * 20, "A" * 39 + "é", "A" * 40 + "\x00"])
def test_bad_token_contents_mean_no_tcp_listener(tmp_path, made, sockdir, text):
    _, started = _tcp_server(tmp_path, made, sockdir, token=text)
    assert started["tcp"] is False


def test_token_file_one_trailing_newline_is_accepted(tmp_path, made, sockdir):
    _, started = _tcp_server(tmp_path, made, sockdir, token=TOKEN + "\n")
    assert started["tcp"] is True


def test_missing_token_file_means_no_tcp_listener(tmp_path, made, sockdir):
    srv = made(_cfg(socket=False, tcp=True, token_file=tmp_path / "nope"), sockdir / "m.sock")
    assert srv.start()["tcp"] is False


def test_tcp_without_token_file_in_cfg_is_refused(made, sockdir):
    srv = made(_cfg(socket=False, tcp=True, token_file=None), sockdir / "m.sock")
    assert srv.start()["tcp"] is False


def test_nothing_listens_unless_enabled(sockdir, made):
    srv = made(_cfg(enabled=False), sockdir / "m.sock")
    assert srv.start() == {"socket": False, "tcp": False}
    assert not (sockdir / "m.sock").exists()


def test_token_is_never_logged(tmp_path, made, sockdir, caplog):
    caplog.set_level("DEBUG")
    srv, _ = _tcp_server(tmp_path, made, sockdir)
    srv.publish(BODY)
    raw = b"GET /metrics HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + b"Z" * 40 + b"\r\n\r\n"
    _ask(_tcp(srv.tcp_address), raw)
    _ask(_tcp(srv.tcp_address), b"garbage\r\n\r\n")
    text = caplog.text
    assert TOKEN not in text and "Z" * 10 not in text


def test_failing_body_lookup_is_a_500_and_the_server_lives(sockdir, made, monkeypatch):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    srv.publish(BODY)
    errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(srv, "_current_body", boom)
    assert _status(_ask(_unix(path), GET)) == 500
    monkeypatch.undo()
    time.sleep(0.2)
    assert errors == []
    assert _status(_ask(_unix(path), GET)) == 200


def test_any_failure_in_a_handler_stays_inside_its_thread(sockdir, made, monkeypatch):
    path = sockdir / "m.sock"
    srv = made(_cfg(), path)
    srv.start()
    srv.publish(BODY)
    errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(srv, "_respond", boom)
    assert _ask(_unix(path), GET) == b""  # closed unanswered
    monkeypatch.undo()
    time.sleep(0.2)
    assert errors == []
    assert _status(_ask(_unix(path), GET)) == 200  # the slot was released, the server lives


def test_header_flood_without_terminator_is_cut_at_the_cap(sockdir, made):
    path = sockdir / "m.sock"
    srv = made(_cfg(timeout_s=1.0), path)
    srv.start()
    srv.publish(BODY)
    t0 = time.monotonic()
    resp = _ask(_unix(path), b"GET /metrics HTTP/1.1\r\nX: " + b"a" * 30000)
    assert _status(resp) == 431
    assert time.monotonic() - t0 < 0.9  # answered at the cap, not at the deadline


def test_private_dir_helper_accepts_what_history_accepts(tmp_path):
    from fafo.metrics_server import check_private_dir

    d = tmp_path / "ok"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    fd = check_private_dir(Path(d))
    assert isinstance(fd, int)
    os.close(fd)


# -- F-3: the write never extends the deadline -------------------------------------------------


class _FakeConn:
    def __init__(self):
        self.timeouts, self.sent = [], 0

    def settimeout(self, v):
        self.timeouts.append(v)

    def sendall(self, data):
        self.sent += len(data)

    def shutdown(self, how):
        pass


def test_send_after_the_deadline_writes_nothing(sockdir, made):
    srv = made(_cfg(), sockdir / "m.sock")
    conn = _FakeConn()
    srv._send(conn, 200, {}, BODY, time.monotonic() - 0.01)
    assert conn.sent == 0 and conn.timeouts == []


def test_send_timeout_is_exactly_the_time_left(sockdir, made):
    srv = made(_cfg(), sockdir / "m.sock")
    conn = _FakeConn()
    srv._send(conn, 200, {}, BODY, time.monotonic() + 0.05)
    assert conn.sent > 0
    assert 0 < conn.timeouts[0] <= 0.05  # no 0.2 s floor


# -- F-2: a failed post-bind check removes the entry only while it is still ours ---------------


def _force_check_failure(monkeypatch, replace_with_file: Path | None):
    import fafo.metrics_server as ms

    real = os.lstat

    def lstat(p, *a, **k):
        if replace_with_file is not None and str(p).endswith("m.sock"):
            os.unlink(p)
            replace_with_file.write_text("someone else's")
        out = real(p, *a, **k)
        return type("St", (), {"st_dev": out.st_dev, "st_ino": out.st_ino + 1})()

    monkeypatch.setattr(ms.os, "lstat", lstat)


def test_failed_check_removes_our_own_socket(sockdir, made, monkeypatch):
    path = sockdir / "m.sock"
    _force_check_failure(monkeypatch, None)
    assert made(_cfg(), path).start()["socket"] is False
    assert not path.exists()


def test_failed_check_leaves_a_replaced_entry_alone(sockdir, made, monkeypatch):
    path = sockdir / "m.sock"
    _force_check_failure(monkeypatch, path)
    assert made(_cfg(), path).start()["socket"] is False
    assert path.read_text() == "someone else's"
