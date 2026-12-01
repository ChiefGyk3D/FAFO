"""Optional Codex fields on Session (#228): additive in the snapshot, strict on read."""

import json
import os
from pathlib import Path

import pytest

from fafo.model import Session, Stamped
from fafo.store import read_snapshot, write_snapshot
from tests.test_store import make_snapshot

NEW = {"model", "effort", "tokens", "context_pct", "task_started"}
OLD_TOP = {"version", "taken", "host", "sessions", "procs", "llm", "llms", "runners", "quota", "health"}


@pytest.fixture(autouse=True)
def _private_umask():
    old = os.umask(0o077)
    yield
    os.umask(old)


def _write(tmp_path: Path, **fields) -> tuple[Path, dict]:
    snap = make_snapshot()
    for k, v in fields.items():
        setattr(snap.sessions[0], k, v)
    path = tmp_path / "snap.json"
    write_snapshot(path, snap)
    return path, json.loads(path.read_text())


def test_defaults_leave_the_file_key_set_unchanged(tmp_path):
    _path, doc = _write(tmp_path)
    assert not NEW & set(doc["sessions"][0])
    assert "codex_sessions" not in doc["host"]


def test_codex_fields_never_sit_in_the_session_row(tmp_path):
    """An un-upgraded reader insists on the exact session key set, so the rollout facts ride in
    one optional object under `host`, which its schema leaves free."""
    _path, doc = _write(tmp_path, model="gpt-x", effort="high", tokens=1300, context_pct=21.5,
                        task_started=900.0)
    assert not NEW & set(doc["sessions"][0])
    assert doc["version"] == 2
    assert set(doc) == OLD_TOP  # no new top-level key either
    extra = doc["host"]["codex_sessions"]
    assert list(extra.values()) == [{"model": "gpt-x", "effort": "high", "tokens": 1300,
                                     "context_pct": 21.5, "task_started": 900.0}]


def test_codex_fields_roundtrip(tmp_path):
    path, _doc = _write(tmp_path, model="gpt-x", effort="high", tokens=1300, context_pct=21.5,
                        task_started=900.0)
    snap = read_snapshot(path)
    got = snap.sessions[0]
    assert (got.model, got.effort, got.tokens, got.context_pct, got.task_started) == (
        "gpt-x", "high", 1300, 21.5, 900.0)
    assert "codex_sessions" not in snap.host  # the carrier key is not part of the host facts


def test_a_row_with_other_fields_set_only_keeps_those(tmp_path):
    path, doc = _write(tmp_path, model="gpt-x")
    assert list(doc["host"]["codex_sessions"].values()) == [{"model": "gpt-x"}]
    got = read_snapshot(path).sessions[0]
    assert (got.model, got.tokens) == ("gpt-x", None)


def test_older_snapshot_reads_with_defaults(tmp_path):
    path, _doc = _write(tmp_path)
    got = read_snapshot(path).sessions[0]
    assert (got.model, got.effort, got.tokens, got.context_pct, got.task_started) == ("", "", None, None, None)


@pytest.mark.parametrize(
    ("key", "bad"),
    [("model", 5), ("effort", ["x"]), ("context_pct", "1"), ("task_started", "now"), ("tokens", "7"),
     ("tokens", True), ("tokens", -1), ("bogus", 1)],
)
def test_a_bad_carrier_entry_is_ignored_and_the_snapshot_still_reads(tmp_path, key, bad):
    path, doc = _write(tmp_path, model="m", effort="e", tokens=1, context_pct=1.0, task_started=1.0)
    (entry,) = doc["host"]["codex_sessions"].values()
    entry[key] = bad
    path.write_text(json.dumps(doc))
    snap = read_snapshot(path)
    assert snap is not None and len(snap.sessions) == len(make_snapshot().sessions)
    got = snap.sessions[0]
    assert (got.model, got.effort, got.tokens) == ("", "", None)  # the damaged entry is dropped whole


@pytest.mark.parametrize("bad", [5, "x", [1], None, {"1:s": 5}, {"1:s": [1]}])
def test_a_bad_carrier_object_is_ignored_and_the_snapshot_still_reads(tmp_path, bad):
    path, doc = _write(tmp_path, model="m")
    doc["host"]["codex_sessions"] = bad
    path.write_text(json.dumps(doc))
    snap = read_snapshot(path)
    assert snap is not None and snap.sessions[0].model == ""
    assert "codex_sessions" not in snap.host


def test_an_entry_for_no_session_is_ignored(tmp_path):
    path, doc = _write(tmp_path)
    doc["host"]["codex_sessions"] = {"99999:nope": {"model": "x"}}
    path.write_text(json.dumps(doc))
    snap = read_snapshot(path)
    assert snap is not None and all(s.model == "" for s in snap.sessions)


def test_non_finite_number_is_not_stored(tmp_path):
    path, _doc = _write(tmp_path, context_pct=float("nan"))
    got = read_snapshot(path)
    assert got is not None  # the writer nulls NaN, the reader accepts null


def test_session_dataclass_has_the_fields():
    s = Session(pid=1, agent="codex", session_id="x", project=Stamped("p", 1.0), project_rule="r",
                task="t", state="s", branch="", worktree="", started=1.0, cpu=0.0, rss=0)
    assert (s.model, s.effort, s.tokens, s.context_pct, s.task_started) == ("", "", None, None, None)
