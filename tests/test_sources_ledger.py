"""JSONL call ledger: today's entries, newest age, in-flight calls, hostile files, config.

Every fixture here is synthetic. Rows use made-up call ids and job labels.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.model import SNAPSHOT_VERSION, InflightCall, LedgerSummary, Snapshot
from fafo.source import Ctx
from fafo.sources import ledger
from fafo.sources.ledger import LedgerSource
from fafo.store import read_snapshot, write_snapshot

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC).timestamp()
CTX = Ctx(cfg=SourceCfg(), clock=lambda: NOW, log=logging.getLogger("test.ledger"))


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat()


TODAY_A = iso(NOW - 600)  # ten minutes ago, same local date as NOW
TODAY_B = iso(NOW - 3600)
OLD = iso(NOW - 2 * 86400)  # two days back: never the same local date


def row(kind: str, call: str, ts: str, job: str = "rescue") -> str:
    return json.dumps({"type": kind, "call_id": call, "ts": ts, "job": job})


def private_file(path: Path, text: str) -> Path:
    """A new file with owner-only mode (0600). No chmod: the mode is set at creation, and the
    umask can only remove bits. Real test files never carry group or other bits."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def write(path: Path, lines: list[str]) -> Path:
    return private_file(path, "\n".join(lines) + "\n")


def fake_stat(monkeypatch, *, mode=None, uid=None):
    """Hostile modes and owners through a patched fstat. The real file stays owner-only; the
    source module sees a copy of the real stat_result with st_mode and st_uid replaced."""
    real = os.fstat

    def fstat(fd):
        fields = list(real(fd))
        if mode is not None:
            fields[stat.ST_MODE] = mode
        if uid is not None:
            fields[stat.ST_UID] = uid
        return os.stat_result(fields)

    monkeypatch.setattr(ledger.os, "fstat", fstat)


def collect(path, **kw):
    return LedgerSource(str(path), **kw).collect(CTX)


def test_missing_file_is_nothing_recorded_not_an_error(tmp_path):
    res = collect(tmp_path / "absent.jsonl")
    assert res.status is None  # the default, which means ok
    assert res.ledger == LedgerSummary()


def test_counts_today_newest_age_and_in_flight(tmp_path):
    p = write(tmp_path / "l.jsonl", [
        row("call_start", "c1", TODAY_B, "alpha"),  # in flight: no end
        row("call_start", "c2", TODAY_A, "beta"),
        row("call_end", "c2", TODAY_A, "beta"),  # finished: not in flight
        row("call_start", "c3", OLD, "gamma"),  # old start with no end: not in flight
    ])
    s = collect(p).ledger
    assert s.entries_today == 3  # c1 start, c2 start, c2 end; the old row is not today
    assert s.newest_age == pytest.approx(600.0, abs=1.0)
    assert s.in_flight == 1
    assert [c.job for c in s.inflight] == ["alpha"]
    assert s.inflight[0].age == pytest.approx(3600.0, abs=1.0)
    assert s.invalid == 0


def test_row_within_skew_counts_as_newest_with_zero_age(tmp_path):
    # Valid rows up to SKEW_S ahead count; the newest must not drop them to None.
    p = write(tmp_path / "l.jsonl", [row("call_start", "c1", iso(NOW + 30))])
    s = collect(p).ledger
    assert s.entries_today == 1
    assert s.newest_age == 0.0
    assert s.invalid == 0


def test_invalid_call_id_does_not_count_or_set_newest(tmp_path):
    bad_ids = [json.dumps({"type": "call_start", "call_id": "", "ts": TODAY_A, "job": "j"}),
               json.dumps({"type": "call_end", "call_id": "x" * 500, "ts": TODAY_A}),
               json.dumps({"type": "call_start", "ts": TODAY_A, "job": "j"})]
    p = write(tmp_path / "l.jsonl", bad_ids)
    s = collect(p).ledger
    assert s.entries_today == 0
    assert s.newest_age is None
    assert s.invalid == 3


def test_bad_rows_are_invalid_and_never_counted(tmp_path):
    future = iso(NOW + 3600)
    p = write(tmp_path / "l.jsonl", [
        row("call_start", "c1", TODAY_A),
        row("call_start", "c2", future),  # beyond the skew allowance
        row("call_start", "c3", "not a timestamp"),
        "{not json",
        "[1, 2, 3]",
    ])
    s = collect(p).ledger
    assert s.entries_today == 1
    assert s.invalid == 4
    assert s.in_flight == 1


def test_only_selected_keys_reach_the_output(tmp_path):
    secret_prompt = "PROMPT-SENTINEL-" + "x" * 20
    rec = {"type": "call_start", "call_id": "c9", "ts": TODAY_A, "job": "j" * 200,
           "prompt": secret_prompt, "messages": [secret_prompt]}
    p = write(tmp_path / "l.jsonl", [json.dumps(rec)])
    res = collect(p)
    text = repr(res.ledger)
    assert secret_prompt not in text
    assert len(res.ledger.inflight[0].job) <= ledger.MAX_JOB


def test_job_label_is_cleaned_and_capped(tmp_path):
    esc = chr(27) + "[31m"
    job = "ok" + esc + "\x07bell\x00 " + "z" * 80
    p = write(tmp_path / "l.jsonl", [row("call_start", "c1", TODAY_A, job)])
    shown = collect(p).ledger.inflight[0].job
    assert chr(27) not in shown and "\x07" not in shown and "\x00" not in shown
    assert shown.startswith("ok") and len(shown) <= ledger.MAX_JOB


def test_symlink_is_refused(tmp_path):
    target = write(tmp_path / "real.jsonl", [row("call_start", "c1", TODAY_A)])
    link = tmp_path / "link.jsonl"
    os.symlink(target, link)
    res = collect(link)
    assert res.status == "absent"
    assert res.ledger is None


@pytest.mark.parametrize(
    ("extra_bit", "accepted"),
    [(0, True), (stat.S_IWGRP, False), (stat.S_IWOTH, False)],
)
def test_group_or_other_write_bits_refused(tmp_path, monkeypatch, extra_bit, accepted, shared_group):
    p = write(tmp_path / "l.jsonl", [row("call_start", "c1", TODAY_A)])
    fake_stat(monkeypatch, mode=stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR | extra_bit)
    res = collect(p)
    if accepted:
        assert res.ledger.entries_today == 1  # the owner-only control is read
    else:
        assert res.status == "absent" and res.ledger is None


def test_foreign_owner_is_refused(tmp_path, monkeypatch):
    p = write(tmp_path / "l.jsonl", [row("call_start", "c1", TODAY_A)])
    fake_stat(monkeypatch, uid=os.geteuid() + 1)
    res = collect(p)
    assert res.status == "absent" and res.ledger is None


def no_read(monkeypatch):
    """Fail the test if the source reads anything: a refusal must come before the read."""
    def boom(fd):
        raise AssertionError("read attempted on a refused file")
    monkeypatch.setattr(ledger, "_tail", boom)


def test_directory_is_refused_before_any_read(tmp_path, monkeypatch):
    d = tmp_path / "dir.jsonl"
    d.mkdir(mode=0o700)
    no_read(monkeypatch)
    assert collect(d).ledger is None


@pytest.mark.parametrize("kind", [stat.S_IFIFO, stat.S_IFCHR, stat.S_IFDIR])
def test_non_regular_type_is_refused_before_any_read(tmp_path, monkeypatch, kind):
    # The file is owner-only and really regular; only the reported type is hostile.
    p = write(tmp_path / "l.jsonl", [row("call_start", "c1", TODAY_A)])
    fake_stat(monkeypatch, mode=kind | stat.S_IRUSR | stat.S_IWUSR)
    no_read(monkeypatch)
    assert collect(p).ledger is None


def test_reads_only_the_tail_and_bounds_line_length(tmp_path, monkeypatch):
    lines = [row("call_start", f"old{i}", TODAY_A) for i in range(50)]
    lines.append(row("call_start", "last", TODAY_A, "keep"))
    p = write(tmp_path / "l.jsonl", lines)
    monkeypatch.setattr(ledger, "MAX_TAIL_LINES", 5)
    s = collect(p).ledger
    assert s.entries_today == 5
    assert [c.job for c in s.inflight][-1] == "keep"
    monkeypatch.setattr(ledger, "MAX_LINE", 40)
    long = write(tmp_path / "long.jsonl", [row("call_start", "c1", TODAY_A, "y" * 200)])
    s2 = collect(long).ledger
    assert s2.entries_today == 0 and s2.invalid == 1


def test_snapshot_round_trip_and_key_omitted_when_empty(tmp_path):
    p = tmp_path / "s" / "snap.json"
    write_snapshot(p, Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}))
    assert "ledger" not in json.loads(p.read_text())
    assert read_snapshot(p).ledger is None
    summary = LedgerSummary(entries_today=2, newest_age=5.0, in_flight=1,
                            inflight=[InflightCall(job="rescue", age=30.0)], invalid=0)
    write_snapshot(p, Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, ledger=summary))
    assert read_snapshot(p).ledger == summary


def test_config_off_by_default_and_ledger_path_parsed(tmp_path):
    assert load_config(None).sources["ledger"].enabled is False
    f = private_file(tmp_path / "c.toml", '[sources.ledger]\nenabled = true\nledger_path = "~/calls.jsonl"\n')
    cfg = load_config(f)
    assert cfg.sources["ledger"].options == {"ledger_path": "~/calls.jsonl"}


@pytest.mark.parametrize("line", ["ledger_path = 3", 'ledger_path = ""', 'ledger_path = ["MARKER-x"]'])
def test_config_refuses_bad_path_without_echoing_it(tmp_path, line):
    f = private_file(tmp_path / "c.toml", f"[sources.ledger]\nenabled = true\n{line}\n")
    with pytest.raises(ConfigError) as exc:
        load_config(f)
    assert "MARKER" not in str(exc.value)


def test_registry_needs_ledger_path_and_builds(tmp_path):
    from fafo.registry import build

    f = private_file(tmp_path / "c.toml", "[sources.ledger]\nenabled = true\n")
    with pytest.raises(ConfigError):
        build(load_config(f), {})
    f = private_file(tmp_path / "c2.toml", '[sources.ledger]\nledger_path = "/x"\n')
    res = build(load_config(f), {})
    src = next(s for s in res.sources if s.name == "ledger")
    assert isinstance(src, LedgerSource) and src.ledger_path == "/x"
