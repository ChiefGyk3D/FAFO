"""Codex quota source: windows from the newest rollout tail, privacy and hostile-input guards.

Every fixture is built by hand with made-up numbers; no real rollout content is used.
"""

import json
import logging
import os
import stat
from datetime import UTC
from pathlib import Path

import pytest

from fafo.config import SourceCfg
from fafo.registry import build
from fafo.source import Ctx
from fafo.sources import quota_codex
from fafo.sources.quota_codex import CodexQuotaSource

NOW = 1_800_000_000.0
# A credential-shaped canary that must never reach any output.
CANARY = "tok" + "-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def ctx(now=NOW):
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("fafo.test.cq"))


def iso(epoch):
    from datetime import datetime

    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%S.123Z")


def rec(ts, p=(300, 42.5, NOW + 7200), s=(10080, 7, NOW + 86400)):
    def win(w):
        if w is None:
            return None
        return {"window_minutes": w[0], "used_percent": w[1], "resets_at": int(w[2])}

    return json.dumps(
        {
            "timestamp": ts,
            "type": "event_msg",
            "payload": {"type": "token_count", "rate_limits": {"primary": win(p), "secondary": win(s)}},
        }
    )


def text_line(text):
    return json.dumps({"timestamp": iso(NOW), "payload": {"type": "message", "text": text}})


def make(home, lines, rel="sessions/2026/11/27/rollout-2026-11-27T10-00-00-abc.jsonl", mtime=None):
    path = Path(home) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def run(home, stale=1800, now=NOW):
    return CodexQuotaSource(home, stale).collect(ctx(now))


def test_fresh_rollout_gives_both_windows(tmp_path):
    make(tmp_path, [text_line("hello"), rec(iso(NOW - 60))])
    res = run(tmp_path)
    q = res.quota["codex"]
    assert res.status is None
    assert q["5h"] == 42.5 and q["wk"] == 7.0
    assert q["5h_resets_in_s"] == 7200 and q["wk_resets_in_s"] == 86400
    assert q["stale"] == 0
    assert q["as_of"] == int(NOW - 60)


def test_last_record_wins_and_null_window_is_omitted(tmp_path):
    make(tmp_path, [rec(iso(NOW - 600)), rec(iso(NOW - 30), p=(300, 90, NOW + 10), s=None)])
    q = run(tmp_path).quota["codex"]
    assert q["5h"] == 90.0 and "wk" not in q


def test_stale_keeps_original_as_of(tmp_path):
    make(tmp_path, [rec(iso(NOW - 4000))])
    q = run(tmp_path).quota["codex"]
    assert q["stale"] == 1
    assert q["as_of"] == int(NOW - 4000)
    assert q["5h"] == 42.5  # dims, never vanishes


def test_stale_after_option_is_used(tmp_path):
    make(tmp_path, [rec(iso(NOW - 100))])
    assert run(tmp_path, stale=50).quota["codex"]["stale"] == 1
    assert run(tmp_path, stale=500).quota["codex"]["stale"] == 0


def test_unusual_window_gets_a_minutes_label_and_past_reset_is_dropped(tmp_path):
    make(tmp_path, [rec(iso(NOW), p=(60, 5, NOW - 10), s=None)])
    q = run(tmp_path).quota["codex"]
    assert q["60m"] == 5.0 and "60m_resets_in_s" not in q


def test_missing_home_sessions_and_empty_are_clean_absent(tmp_path, caplog):
    for home in (tmp_path / "nope", tmp_path):
        res = run(home)
        assert res.status == "absent" and res.quota == {}
    (tmp_path / "sessions").mkdir()
    assert run(tmp_path).status == "absent"
    make(tmp_path, ["not json", text_line("no limits here")])
    assert run(tmp_path).status == "absent"


def test_newest_file_wins_and_only_it_is_opened(tmp_path, monkeypatch):
    old = make(tmp_path, [rec(iso(NOW), p=(300, 11, NOW + 5), s=None)],
               rel="sessions/2026/11/26/rollout-old.jsonl", mtime=NOW - 9000)
    new = make(tmp_path, [rec(iso(NOW), p=(300, 77, NOW + 5), s=None)],
               rel="sessions/2026/11/27/rollout-new.jsonl", mtime=NOW - 100)
    other = make(tmp_path, [rec(iso(NOW), p=(300, 33, NOW + 5), s=None)],
                 rel="sessions/2026/11/25/rollout-older.jsonl", mtime=NOW - 99999)
    opened = []
    real = os.open

    def spy(path, flags, *a, **kw):
        opened.append((os.fspath(path), flags))
        return real(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy)
    q = run(tmp_path).quota["codex"]
    assert q["5h"] == 77.0
    files = [n for n, f in opened if n.startswith("rollout-")]
    assert files == [new.name], (files, old.name, other.name)


def test_only_the_tail_is_read(tmp_path, monkeypatch):
    big = [text_line("x" * 900) for _ in range(400)]  # about 360 KB of filler
    make(tmp_path, big + [rec(iso(NOW - 5))])
    sizes = []
    real = os.pread

    def spy(fd, n, off):
        sizes.append((n, off))
        return real(fd, n, off)

    monkeypatch.setattr(os, "pread", spy)
    seen_read = []
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: seen_read.append(n) or real_read(fd, n))
    assert run(tmp_path).quota["codex"]["5h"] == 42.5
    # The reader reads TAIL_BYTES plus one lookbehind byte before the tail (see _read_tail): the
    # extra byte is the only allowance on each of these three bounds. Any larger read fails here.
    lookbehind = 1
    assert sum(n for n, _ in sizes) <= quota_codex.TAIL_BYTES + lookbehind
    assert max(n for n, _ in sizes) <= quota_codex.TAIL_BYTES + lookbehind
    assert seen_read == []
    size = next(tmp_path.rglob("rollout-*.jsonl")).stat().st_size
    assert size > 4 * quota_codex.TAIL_BYTES
    assert min(off for _, off in sizes) >= size - quota_codex.TAIL_BYTES - lookbehind


def test_half_written_last_line_is_skipped(tmp_path):
    path = make(tmp_path, [rec(iso(NOW - 20), p=(300, 25, NOW + 60), s=None)])
    with open(path, "a") as f:
        f.write(rec(iso(NOW - 1), p=(300, 99, NOW + 60), s=None)[:70])  # no newline, cut short
    assert run(tmp_path).quota["codex"]["5h"] == 25.0


def test_first_partial_line_of_the_tail_is_not_parsed(tmp_path):
    line = rec(iso(NOW - 5), p=(300, 66, NOW + 60), s=None)
    filler = [text_line("y" * 1000) for _ in range(120)]
    path = make(tmp_path, filler + [line])
    # Cut so that the tail begins inside the final record: its head is gone, nothing usable.
    data = path.read_bytes()
    path.write_bytes(data[: len(data) - len(line) // 2 - 1] + b"\n")
    assert run(tmp_path).status == "absent"


def _padded_record(length):
    """A rate-limit record of exactly `length` bytes (padding in a spare key)."""
    doc = json.loads(rec(iso(NOW - 5), p=(300, 66, NOW + 60), s=None))
    doc["pad"] = ""
    doc["pad"] = "z" * (length - len(json.dumps(doc)))
    line = json.dumps(doc)
    assert len(line) == length
    return line


def test_tail_starting_exactly_on_a_line_start_keeps_the_first_line(tmp_path):
    # The record is the only usable line and it is the first line of the tail: the byte before
    # the tail is a newline, so the first line is complete and must not be discarded.
    line = _padded_record(quota_codex.TAIL_BYTES - 1)
    path = make(tmp_path, [text_line("y" * 1000), line])
    data = path.read_bytes()
    assert data[-quota_codex.TAIL_BYTES - 1 : -quota_codex.TAIL_BYTES] == b"\n"  # precondition
    res = run(tmp_path)
    assert res.status != "absent"
    assert res.quota["codex"]["5h"] == 66.0


def test_oversized_record_is_refused_when_its_tail_is_whitespace_padded(tmp_path):
    # Leading whitespace pushes the record past MAX_LINE_BYTES; the 64 KB tail keeps only the
    # whitespace suffix plus the record, which looks small. The full line is over the cap.
    record = json.dumps(json.loads(rec(iso(NOW - 5), p=(300, 66, NOW + 60), s=None)))
    line = " " * (quota_codex.MAX_LINE_BYTES + 1000) + record
    assert len(line) > quota_codex.MAX_LINE_BYTES > quota_codex.TAIL_BYTES
    make(tmp_path, [text_line("y" * 1000), line])
    assert run(tmp_path).status == "absent"


def test_tail_starting_inside_a_line_still_drops_its_first_line(tmp_path):
    # Negative case: the record is longer than the tail, so the tail begins mid-record.
    line = _padded_record(quota_codex.TAIL_BYTES + 100)
    path = make(tmp_path, [text_line("y" * 1000), line])
    data = path.read_bytes()
    assert data[-quota_codex.TAIL_BYTES - 1 : -quota_codex.TAIL_BYTES] != b"\n"  # precondition
    assert run(tmp_path).status == "absent"


# -- hostile content ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        ('{"timestamp":"2026-11-27T10:00:00Z","payload":{"rate_limits":{"primary":'
        '{"window_minutes":300,"used_percent":NaN,"resets_at":1}}}}'),
        '{"payload":{"rate_limits":{"primary":{"window_minutes":300,"used_percent":Infinity}}}}',
        '{"payload":{"rate_limits":{"primary":{"window_minutes":300,"used_percent":' + "9" * 5000 + "}}}}",
        '{"payload":{"rate_limits":{"primary":{"window_minutes":' + "9" * 400 + ',"used_percent":5}}}}',
        '{"payload":{"rate_limits":{"primary":{"window_minutes":true,"used_percent":5}}}}',
        '{"payload":{"rate_limits":{"primary":{"window_minutes":300,"used_percent":"5"}}}}',
        '{"payload":{"rate_limits":{"primary":{"window_minutes":-5,"used_percent":5}}}}',
        '{"payload":{"rate_limits":[1,2,3]}}',
        '{"payload":{"rate_limits":null}}',
        '{"payload":"rate_limits"}',
        '["rate_limits"]',
    ],
)
def test_hostile_numbers_never_raise_or_yield_quota(tmp_path, raw):
    make(tmp_path, [raw])
    res = run(tmp_path)
    assert res.quota == {} and res.status == "absent"


def test_percent_is_clamped_and_resets_bounded(tmp_path):
    far = NOW + 10**12
    make(tmp_path, [rec(iso(NOW), p=(300, 250.0, far), s=(10080, -30, NOW + 5))])
    q = run(tmp_path).quota["codex"]
    assert q["5h"] == 100.0 and "5h_resets_in_s" not in q
    assert q["wk"] == 0.0 and q["wk_resets_in_s"] == 5


def test_future_timestamp_falls_back_to_mtime(tmp_path):
    make(tmp_path, [rec(iso(NOW + 10**7))], mtime=NOW - 40)
    q = run(tmp_path).quota["codex"]
    assert q["as_of"] == int(NOW - 40)


def test_deep_nesting_line_is_skipped(tmp_path):
    deep = '{"payload":{"rate_limits":' + "[" * 3000 + "]" * 3000 + "}}"
    good = rec(iso(NOW - 3))
    make(tmp_path, [good, deep])
    assert run(tmp_path).quota["codex"]["5h"] == 42.5  # the deep line is skipped, older good one wins


def test_one_megabyte_line_never_raises(tmp_path):
    make(tmp_path, [rec(iso(NOW - 3)), '{"payload":{"rate_limits":"' + "z" * 10**6 + '"}}'])
    res = run(tmp_path)
    assert res.status == "absent"  # the tail is wholly inside the huge line


def test_symlink_rollout_is_ignored(tmp_path):
    real = tmp_path / "elsewhere.jsonl"
    real.write_text(rec(iso(NOW)) + "\n")
    d = tmp_path / "sessions" / "2026" / "11" / "27"
    d.mkdir(parents=True)
    os.symlink(real, d / "rollout-link.jsonl")
    assert run(tmp_path).status == "absent"


def test_symlinked_day_directory_is_not_entered(tmp_path):
    target = tmp_path / "outside" / "27"
    target.mkdir(parents=True)
    (target / "rollout-x.jsonl").write_text(rec(iso(NOW)) + "\n")
    base = tmp_path / "sessions" / "2026" / "11"
    base.mkdir(parents=True)
    os.symlink(target, base / "27")
    assert run(tmp_path).status == "absent"


def test_symlinked_day_directory_loses_to_a_real_older_file(tmp_path):
    # The symlinked day folder holds the newest file; it must be skipped, not merely make the walk empty.
    outside = tmp_path / "outside" / "27"
    outside.mkdir(parents=True)
    (outside / "rollout-link-day.jsonl").write_text(rec(iso(NOW), p=(300, 88, NOW + 5), s=None) + "\n")
    real = make(tmp_path, [rec(iso(NOW - 50), p=(300, 33, NOW + 5), s=None)],
                rel="sessions/2026/11/26/rollout-real.jsonl", mtime=NOW - 9000)
    os.symlink(outside, tmp_path / "sessions" / "2026" / "11" / "27")
    assert run(tmp_path).quota["codex"]["5h"] == 33.0
    assert real.exists()


def test_symlinked_codex_home_is_read(tmp_path):
    # The configured home path itself may be a symlink: it is the user's own setting, resolved once.
    real_home = tmp_path / "real_home"
    make(real_home, [rec(iso(NOW - 60))])
    link_home = tmp_path / "link_home"
    os.symlink(real_home, link_home)
    q = run(link_home).quota["codex"]
    assert q["5h"] == 42.5 and q["wk"] == 7.0


def test_symlinked_sessions_folder_is_refused(tmp_path):
    # Everything below the home is opened without following links, so a linked sessions folder is absent.
    elsewhere = tmp_path / "elsewhere"
    make(elsewhere, [rec(iso(NOW - 60))])
    home = tmp_path / "home"
    home.mkdir()
    os.symlink(elsewhere / "sessions", home / "sessions")
    res = run(home)
    assert res.status == "absent" and res.quota == {}


def test_symlink_rollout_loses_to_a_real_older_file(tmp_path):
    # The symlinked rollout is newer; it must not be a candidate, so the real older file is chosen.
    real = tmp_path / "elsewhere.jsonl"
    real.write_text(rec(iso(NOW), p=(300, 88, NOW + 5), s=None) + "\n")
    make(tmp_path, [rec(iso(NOW - 50), p=(300, 33, NOW + 5), s=None)],
         rel="sessions/2026/11/26/rollout-real.jsonl", mtime=NOW - 9000)
    d = tmp_path / "sessions" / "2026" / "11" / "27"
    d.mkdir(parents=True)
    os.symlink(real, d / "rollout-link.jsonl")
    assert run(tmp_path).quota["codex"]["5h"] == 33.0


def test_fifo_rollout_does_not_hang(tmp_path):
    d = tmp_path / "sessions" / "2026" / "11" / "27"
    d.mkdir(parents=True)
    os.mkfifo(d / "rollout-fifo.jsonl")
    assert run(tmp_path).status == "absent"


def test_directory_named_like_a_rollout_is_not_a_candidate(tmp_path):
    d = tmp_path / "sessions" / "2026" / "11" / "27"
    (d / "rollout-dir.jsonl").mkdir(parents=True)
    (d / "rollout-dir.jsonl" / "rollout-inner.jsonl").write_text(rec(iso(NOW)) + "\n")
    assert run(tmp_path).status == "absent"


def test_fifo_swapped_in_after_listing_is_refused_by_fstat(tmp_path, monkeypatch):
    make(tmp_path, [rec(iso(NOW))])
    real = os.fstat
    monkeypatch.setattr(
        os, "fstat", lambda fd: _fake(real(fd), mode=stat.S_IFIFO | 0o600)
    )
    assert run(tmp_path).status == "absent"


def test_wrong_owner_is_refused(tmp_path, monkeypatch):
    make(tmp_path, [rec(iso(NOW))])
    monkeypatch.setattr(quota_codex, "_euid", lambda: os.geteuid() + 1)
    assert run(tmp_path).status == "absent"
    monkeypatch.undo()
    real = os.fstat
    monkeypatch.setattr(os, "fstat", lambda fd: _fake(real(fd), uid=os.geteuid() + 7))
    assert run(tmp_path).status == "absent"


def _fake(st, mode=None, uid=None):
    class S:
        st_mode = st.st_mode if mode is None else mode
        st_uid = st.st_uid if uid is None else uid
        st_size = st.st_size
        st_mtime = st.st_mtime

    return S()


# -- privacy ---------------------------------------------------------------------------------


def test_no_value_appears_in_logs(tmp_path, caplog):
    make(tmp_path, [text_line(CANARY), rec(iso(NOW - 1), p=(300, 61.3125, NOW + 4321), s=None)])
    with caplog.at_level(logging.DEBUG):
        run(tmp_path)
        run(tmp_path / "missing")
        make(tmp_path / "b", [text_line(CANARY), "garbage " + CANARY])
        run(tmp_path / "b")
    text = caplog.text
    for needle in (CANARY, "61.3125", "4321", str(tmp_path)):
        assert needle not in text


def test_canary_in_transcript_never_reaches_any_output(tmp_path, caplog):
    lines = [
        text_line(CANARY),
        rec(iso(NOW - 2)),
        json.dumps({"timestamp": iso(NOW), "payload": {"rate_limits": {"primary": {
            "window_minutes": 300, "used_percent": 12, "resets_at": int(NOW + 99),
            "note": CANARY}, "plan_type": CANARY}}}),
    ]
    make(tmp_path, lines)
    with caplog.at_level(logging.DEBUG):
        res = run(tmp_path)
    dump = json.dumps(res.quota) + repr(res) + caplog.text
    assert CANARY not in dump
    assert set(res.quota["codex"]) <= {"5h", "wk", "5h_resets_in_s", "wk_resets_in_s", "as_of", "stale"}
    assert all(type(v) in (int, float) for v in res.quota["codex"].values())


# -- wiring ----------------------------------------------------------------------------------


def _cfg(tmp_path, body):
    from fafo.config import load_config

    f = tmp_path / "wire.toml"
    f.write_text("[sources.codex_quota]\nenabled = true\n" + body)
    return load_config(f)


def test_registry_builds_it_with_defaults_and_options(tmp_path):
    cfg = _cfg(tmp_path, f'codex_home = "{tmp_path}"\nstale_after_s = 60\n')
    built = [s for s in build(cfg, {}).sources if s.name == "codex_quota"]
    assert built[0].codex_home == tmp_path and built[0].stale_after_s == 60
    plain = _cfg(tmp_path, "")
    got = [s for s in build(plain, {"CODEX_HOME": str(tmp_path)}).sources if s.name == "codex_quota"]
    assert got[0].codex_home == tmp_path
    home = next(s for s in build(plain, {}).sources if s.name == "codex_quota")
    assert home.codex_home == Path(os.path.expanduser("~/.codex"))
    assert home.stale_after_s == 1800


def test_config_parses_options_and_refuses_bad_ones(tmp_path):
    from fafo.config import ConfigError, load_config

    f = tmp_path / "c.toml"
    f.write_text('[sources.codex_quota]\nenabled = true\ncodex_home = "~/x"\nstale_after_s = 90\n')
    assert load_config(f).sources["codex_quota"].options == {"codex_home": "~/x", "stale_after_s": 90}
    for bad in ("stale_after_s = 0", "stale_after_s = -1", 'stale_after_s = "5"', "codex_home = 5", "bogus = 1"):
        f.write_text(f"[sources.codex_quota]\n{bad}\n")
        with pytest.raises(ConfigError):
            load_config(f)


def test_on_by_default():
    from fafo.config import load_config

    assert load_config(None).sources["codex_quota"].enabled is True


def test_opt_out_turns_it_off_and_it_is_not_built(tmp_path):
    from fafo.config import load_config

    f = tmp_path / "off.toml"
    f.write_text("[sources.codex_quota]\nenabled = false\n")
    cfg = load_config(f)
    assert cfg.sources["codex_quota"].enabled is False
    assert not [s for s in build(cfg, {}).sources if s.name == "codex_quota"]


def test_default_interval_of_quota_source_is_thirty_seconds():
    # Owner-visible cadence: the on-by-default quota source must not poll every 2 seconds.
    from fafo.config import load_config

    cfg = load_config(None)
    assert cfg.sources["codex_quota"].interval_s == 30
    assert cfg.sources["host"].interval_s == 2.0  # the other sources keep the general default


def test_explicit_quota_interval_wins_over_the_default(tmp_path):
    from fafo.config import load_config

    f = tmp_path / "iv.toml"
    f.write_text("[sources.codex_quota]\ninterval_s = 5\n")
    assert load_config(f).sources["codex_quota"].interval_s == 5


# -- newest rollouts are tried until one has a record -----------------------------------------


def _day(n):
    return f"sessions/2026/11/{n:02d}/rollout-{n}.jsonl"


def test_newest_without_a_record_falls_back_to_the_next_one(tmp_path):
    make(tmp_path, [text_line("short exec run, no limits")], rel=_day(27), mtime=NOW - 100)
    make(tmp_path, [rec(iso(NOW), p=(300, 33, NOW + 5), s=None)], rel=_day(26), mtime=NOW - 200)
    q = run(tmp_path).quota["codex"]
    assert q["5h"] == 33.0


def test_finds_record_behind_twenty_null_only_rollouts(tmp_path):
    for i in range(1, 21):
        make(tmp_path, ['{"payload":{"rate_limits":null}}'], rel=_day(i), mtime=NOW - i)
    make(tmp_path, [rec(iso(NOW - 7200), p=(300, 33, NOW + 5), s=None)],
         rel=_day(21), mtime=NOW - 5000)
    q = run(tmp_path).quota["codex"]
    assert q["5h"] == 33.0 and q["stale"] == 1


def test_weekly_record_in_an_older_file_is_labeled_wk(tmp_path):
    make(tmp_path, [text_line("none")], rel=_day(27), mtime=NOW - 100)
    make(tmp_path, [rec(iso(NOW), p=(10080, 21, NOW + 50), s=None)], rel=_day(26), mtime=NOW - 200)
    q = run(tmp_path).quota["codex"]
    assert q["wk"] == 21.0 and "5h" not in q


def test_fallback_row_keeps_the_stale_rule(tmp_path):
    make(tmp_path, [text_line("none")], rel=_day(27), mtime=NOW - 100)
    make(tmp_path, [rec(iso(NOW - 7200))], rel=_day(26), mtime=NOW - 7200)
    q = run(tmp_path).quota["codex"]
    assert q["stale"] == 1 and q["as_of"] == float(int(NOW - 7200))


def test_none_of_the_newest_files_has_a_record_is_absent(tmp_path):
    for n in range(1, 4):
        make(tmp_path, [text_line("none")], rel=_day(n), mtime=NOW - n)
    res = run(tmp_path)
    assert res.status == "absent" and res.quota == {}


def test_only_the_newest_N_files_are_tried(tmp_path, monkeypatch):
    n = quota_codex.MAX_ROLLOUTS
    for i in range(1, n + 1):
        make(tmp_path, [text_line("none")], rel=_day(i), mtime=NOW - 100 + i)  # newer = higher day
    make(tmp_path, [rec(iso(NOW))], rel=_day(n + 1), mtime=NOW - 5000)  # older than all N
    opened = []
    real = os.open

    def spy(path, flags, *a, **kw):
        opened.append(os.fspath(path))
        return real(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy)
    res = run(tmp_path)
    files = [x for x in opened if x.startswith("rollout-")]
    assert len(files) == n and f"rollout-{n + 1}.jsonl" not in files
    assert res.status == "absent"


def test_walk_returns_at_most_the_bound_newest_first_within_the_entry_budget(tmp_path, monkeypatch):
    for i in range(1, quota_codex.MAX_ROLLOUTS + 13):
        make(tmp_path, [text_line("x")], rel=_day(i), mtime=NOW - 1000 + i)
    root = os.open(tmp_path / "sessions", os.O_RDONLY | os.O_DIRECTORY)
    try:
        got = quota_codex._walk_newest(root)
        top = quota_codex.MAX_ROLLOUTS + 12
        assert [name for _rel, name in got] == [f"rollout-{i}.jsonl" for i in range(top, 12, -1)]
        monkeypatch.setattr(quota_codex, "MAX_WALK_ENTRIES", 5)
        assert len(quota_codex._walk_newest(root)) <= quota_codex.MAX_ROLLOUTS
        seen = []
        real = os.scandir

        def count(fd):
            seen.append(fd)
            return real(fd)

        monkeypatch.setattr(os, "scandir", count)
        quota_codex._walk_newest(root)
        assert len(seen) <= 5 + 1  # entries examined are capped, so directories entered are too
    finally:
        os.close(root)


def test_hostile_entries_are_skipped_before_the_fallback(tmp_path):
    make(tmp_path, [rec(iso(NOW), p=(300, 44, NOW + 5), s=None)], rel=_day(20), mtime=NOW - 900)
    d = tmp_path / "sessions" / "2026" / "11" / "27"
    d.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.jsonl"
    target.write_text(rec(iso(NOW), p=(300, 99, NOW + 5), s=None) + "\n")
    (d / "rollout-link.jsonl").symlink_to(target)  # symlink: never a candidate
    make(tmp_path, [rec(iso(NOW), p=(300, 98, NOW + 5), s=None)], rel="sessions/2026/11/27/notrollout.jsonl",
         mtime=NOW - 1)  # wrong name
    assert run(tmp_path).quota["codex"]["5h"] == 44.0


def test_wrong_owner_newest_file_is_skipped_for_the_next(tmp_path, monkeypatch):
    new = make(tmp_path, [rec(iso(NOW), p=(300, 99, NOW + 5), s=None)], rel=_day(27), mtime=NOW - 10)
    make(tmp_path, [rec(iso(NOW), p=(300, 55, NOW + 5), s=None)], rel=_day(26), mtime=NOW - 20)
    real = os.fstat

    def fake(fd):
        st = real(fd)
        return _fake(st, uid=os.geteuid() + 7) if st.st_ino == new.stat().st_ino else st

    monkeypatch.setattr(os, "fstat", fake)
    assert run(tmp_path).quota["codex"]["5h"] == 55.0
