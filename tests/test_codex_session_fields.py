"""Optional Codex fields on Session (#228): additive in the snapshot, strict on read."""

import json
import os
from pathlib import Path

import pytest

from fafo.model import Session, Stamped
from fafo.store import read_snapshot, write_snapshot
from tests.test_store import make_snapshot

NEW = {"model", "effort", "tokens", "context_pct", "task_started"}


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


def test_codex_fields_roundtrip(tmp_path):
    path, doc = _write(tmp_path, model="gpt-x", effort="high", tokens=1300, context_pct=21.5,
                       task_started=900.0)
    assert NEW <= set(doc["sessions"][0])
    got = read_snapshot(path).sessions[0]
    assert (got.model, got.effort, got.tokens, got.context_pct, got.task_started) == (
        "gpt-x", "high", 1300, 21.5, 900.0)


def test_older_snapshot_reads_with_defaults(tmp_path):
    path, _doc = _write(tmp_path)
    got = read_snapshot(path).sessions[0]
    assert (got.model, got.effort, got.tokens, got.context_pct, got.task_started) == ("", "", None, None, None)


@pytest.mark.parametrize(
    ("key", "bad"),
    [("model", 5), ("effort", ["x"]), ("context_pct", "1"), ("task_started", "now")],
)
def test_bad_field_types_refuse_the_file(tmp_path, key, bad):
    path, doc = _write(tmp_path, model="m", effort="e", tokens=1, context_pct=1.0, task_started=1.0)
    doc["sessions"][0][key] = bad
    path.write_text(json.dumps(doc))
    assert read_snapshot(path) is None


@pytest.mark.parametrize("bad", ["7", True, -1, 10**30])
def test_bad_token_count_is_repaired_to_unknown_not_believed(tmp_path, bad):
    path, doc = _write(tmp_path, tokens=5)
    doc["sessions"][0]["tokens"] = bad
    path.write_text(json.dumps(doc))
    assert read_snapshot(path).sessions[0].tokens is None


def test_non_finite_number_is_not_stored(tmp_path):
    path, _doc = _write(tmp_path, context_pct=float("nan"))
    got = read_snapshot(path)
    assert got is not None  # the writer nulls NaN, the reader accepts null


def test_session_dataclass_has_the_fields():
    s = Session(pid=1, agent="codex", session_id="x", project=Stamped("p", 1.0), project_rule="r",
                task="t", state="s", branch="", worktree="", started=1.0, cpu=0.0, rss=0)
    assert (s.model, s.effort, s.tokens, s.context_pct, s.task_started) == ("", "", None, None, None)
