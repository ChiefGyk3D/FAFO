"""Local model lease state source: in-flight leases and counters, hostile files, config, display.

Every fixture is synthetic: made-up model names, pids and counters. The state file also carries a
`seen` key (prompt hashes in the real tool); the source must never surface it.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.model import SNAPSHOT_VERSION, LeaseSummary, ModelLeaseCount, Snapshot, SourceHealth
from fafo.render.table import format_json, format_table
from fafo.render.view import build_views
from fafo.source import Ctx
from fafo.sources import llm_leases
from fafo.sources.llm_leases import LlmLeasesSource
from fafo.store import read_snapshot, write_snapshot

NOW = 1_800_000_000.0
CTX = Ctx(cfg=SourceCfg(), clock=lambda: NOW, log=logging.getLogger("test.llm_leases"))
SENTINEL = "SEEN-SENTINEL-" + "f" * 30


def private_file(path: Path, text: str, mtime: float | None = None) -> Path:
    """A new owner-only file (0600 at creation; the umask can only remove bits)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.utime(path, (mtime or NOW, mtime or NOW))
    return path


def lease(model="alpha:1b", pid=4242, expires=NOW + 300, **extra) -> dict:
    return {"pid": pid, "model": model, "expires": expires, "ctx": 4096, "est_mb": 100, **extra}


def state(leases=None, counters=None, **extra) -> dict:
    default = {"admit": 5, "busy": 2, "retry": 1, "eviction": 0}
    doc = {"counters": counters if counters is not None else default,
           "leases": leases if leases is not None else [], "seen": [SENTINEL]}
    doc.update(extra)
    return doc


def write(tmp_path: Path, doc, name="state.json", mtime=None) -> Path:
    return private_file(tmp_path / name, doc if isinstance(doc, str) else json.dumps(doc), mtime)


def fake_stat(monkeypatch, *, mode=None, uid=None):
    """Hostile modes and owners through a patched fstat; the real file stays owner-only."""
    real = os.fstat

    def fstat(fd):
        fields = list(real(fd))
        if mode is not None:
            fields[stat.ST_MODE] = mode
        if uid is not None:
            fields[stat.ST_UID] = uid
        return os.stat_result(fields)

    monkeypatch.setattr(llm_leases.os, "fstat", fstat)


def collect(path, **kw):
    return LlmLeasesSource(str(path), **kw).collect(CTX)


def no_read(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("read attempted on a refused file")
    monkeypatch.setattr(llm_leases, "_read", boom)


# ---- reading ----

def test_missing_file_is_absent_not_an_error(tmp_path):
    res = collect(tmp_path / "nope.json")
    assert res.status == "absent" and res.leases is None


def test_counts_in_flight_per_model_and_counters(tmp_path):
    doc = state([lease("alpha:1b", 11), lease("alpha:1b", 12), lease("beta:2b", 13)])
    s = collect(write(tmp_path, doc)).leases
    assert s.in_flight == 3
    assert [(m.model, m.count) for m in s.models] == [("alpha:1b", 2), ("beta:2b", 1)]
    assert (s.admit, s.busy, s.retry, s.eviction) == (5, 2, 1, 0)
    assert s.invalid == 0 and s.stale is False and s.age == 0.0


def test_prompt_hash_key_never_reaches_output(tmp_path):
    big = [SENTINEL + str(i) for i in range(500)]
    doc = state([lease()], seen=big)
    s = collect(write(tmp_path, doc)).leases
    assert SENTINEL not in repr(s) and s.in_flight == 1
    src = Path(llm_leases.__file__).read_text(encoding="utf-8")
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith(("#", '"""')))
    assert '"seen"' not in code and "'seen'" not in code  # the key is never looked up


def test_only_the_selected_lease_keys_are_read(tmp_path):
    doc = state([lease(note="PROMPT-SENTINEL-xyz", cmd=["PROMPT-SENTINEL-xyz"])])
    s = collect(write(tmp_path, doc)).leases
    assert "PROMPT-SENTINEL" not in repr(s)


def test_expired_lease_is_not_in_flight_and_not_invalid(tmp_path):
    doc = state([lease(expires=NOW - 1), lease(expires=NOW), lease(expires=NOW + 1)])
    s = collect(write(tmp_path, doc)).leases
    assert s.in_flight == 1 and s.invalid == 0


def test_no_process_is_signalled(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("signal attempted")
    monkeypatch.setattr(os, "kill", boom)
    assert collect(write(tmp_path, state([lease()]))).leases.in_flight == 1
    src = Path(llm_leases.__file__).read_text(encoding="utf-8")
    assert "os.kill" not in src and "killpg" not in src


@pytest.mark.parametrize("bad", [
    {"pid": True, "model": "m", "expires": NOW + 9},
    {"pid": 0, "model": "m", "expires": NOW + 9},
    {"pid": -5, "model": "m", "expires": NOW + 9},
    {"pid": 2**40, "model": "m", "expires": NOW + 9},
    {"pid": "7", "model": "m", "expires": NOW + 9},
    {"pid": 1.5, "model": "m", "expires": NOW + 9},
    {"pid": 7, "model": "m", "expires": "soon"},
    {"pid": 7, "model": "m", "expires": True},
    {"pid": 7, "model": "m", "expires": 2**70},
    {"pid": 7, "model": "m"},
    {"pid": 7, "expires": NOW + 9},
    {"pid": 7, "model": 5, "expires": NOW + 9},
    {"pid": 7, "model": "", "expires": NOW + 9},
    {"pid": 7, "model": "m" * 300, "expires": NOW + 9},
    "not-a-dict", 5, None, ["x"],
])
def test_bad_lease_rows_are_repaired_one_by_one(tmp_path, bad):
    doc = state([bad, lease("good:1b", 99)])
    s = collect(write(tmp_path, doc)).leases
    assert s.in_flight == 1 and s.invalid == 1
    assert [m.model for m in s.models] == ["good:1b"]


def test_unrelated_keys_never_invalidate_a_lease(tmp_path):
    junk = {"deep": json.loads("[" * 60 + "]" * 60), "wide": 2**70, "big": [0] * 5000, "note": "x" * 5000}
    s = collect(write(tmp_path, state([lease(**junk), lease("beta:2b", 99, **junk)]))).leases
    assert s.in_flight == 2 and s.invalid == 0


def test_non_finite_expiry_is_an_invalid_row(tmp_path):
    text = ('{"counters": {}, "leases": [{"pid": 7, "model": "m", "expires": 1e999}, '
            '{"pid": 8, "model": "ok", "expires": 4102444800}]}')
    s = collect(write(tmp_path, text)).leases
    assert s.in_flight == 1 and s.invalid == 1


def test_model_names_are_scrubbed_and_capped(tmp_path):
    esc = chr(27) + "[31m"
    name = "ok" + esc + "\x07bell\x00 " + "z" * 80
    s = collect(write(tmp_path, state([lease(name)]))).leases
    shown = s.models[0].model
    assert chr(27) not in shown and "\x07" not in shown and "\x00" not in shown
    assert shown.startswith("ok") and len(shown) <= llm_leases.MAX_MODEL


def test_model_list_is_capped_and_the_rest_counted(tmp_path):
    leases = [lease(f"m{i:02d}", 100 + i) for i in range(20)]
    s = collect(write(tmp_path, state(leases))).leases
    assert s.in_flight == 20
    assert len(s.models) == llm_leases.MAX_MODELS
    assert s.models_hidden == 20 - llm_leases.MAX_MODELS


def test_lease_rows_past_the_cap_are_not_examined_and_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_leases, "MAX_LEASES", 3)
    s = collect(write(tmp_path, state([lease(pid=100 + i) for i in range(10)]))).leases
    assert s.in_flight == 3 and s.invalid == 7


@pytest.mark.parametrize("value", [-1, 2**63, 2**70, True, "9", 1.5, None, [1], {"a": 1}])
def test_bad_counter_values_read_as_zero_and_count_invalid(tmp_path, value):
    doc = state(counters={"admit": value, "busy": 4})
    s = collect(write(tmp_path, doc)).leases
    assert s.admit == 0 and s.busy == 4 and s.invalid >= 1


def test_missing_counters_are_zero_without_complaint(tmp_path):
    s = collect(write(tmp_path, {"leases": [], "counters": {}})).leases
    assert (s.admit, s.busy, s.retry, s.eviction, s.invalid) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("doc", [{"counters": [], "leases": []}, {"counters": {}, "leases": "x"},
                                 {"counters": 3, "leases": {"a": 1}}])
def test_wrong_section_types_are_zero_and_invalid_not_a_crash(tmp_path, doc):
    s = collect(write(tmp_path, doc)).leases
    assert s.in_flight == 0 and s.invalid >= 1


@pytest.mark.parametrize("text", ["", "not json", "[]", "5", "null", '{"counters": NaN}',
                                  '{"leases": [{"expires": Infinity}]}', "[" * 100000,
                                  '{"a":' * 100000])
def test_unusable_documents_are_absent(tmp_path, text):
    res = collect(write(tmp_path, text))
    assert res.status == "absent" and res.leases is None


def test_non_utf8_document_is_absent(tmp_path):
    p = tmp_path / "bin.json"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(b"\xff\xfe{}")
    res = collect(p)
    assert res.status == "absent" and res.leases is None


def test_oversize_file_is_refused_without_reading_it_all(tmp_path, monkeypatch):
    p = write(tmp_path, '{"counters": {}, "leases": []}' + " " * 400)  # valid within the cap, longer than it
    monkeypatch.setattr(llm_leases, "MAX_BYTES", 40)
    reads = []
    real = os.read
    monkeypatch.setattr(llm_leases.os, "read", lambda fd, n: reads.append(n) or real(fd, n))
    res = collect(p)
    assert res.status == "absent" and res.leases is None
    assert sum(reads) <= 40 + 1


def test_age_and_stale_follow_the_file_mtime(tmp_path):
    p = write(tmp_path, state([lease()]), mtime=NOW - 120)
    fresh = collect(p, stale_after_s=600).leases
    assert fresh.age == 120.0 and fresh.stale is False
    old = collect(p, stale_after_s=60)
    assert old.leases.age == 120.0 and old.leases.stale is True and old.status is None
    future = write(tmp_path, state(), name="f.json", mtime=NOW + 500)
    assert collect(future).leases.age == 0.0


# ---- file safety ----

def test_symlink_is_refused(tmp_path):
    target = write(tmp_path, state([lease()]), name="real.json")
    link = tmp_path / "link.json"
    os.symlink(target, link)
    res = collect(link)
    assert res.status == "absent" and res.leases is None


@pytest.mark.parametrize("bit", [stat.S_IRGRP, stat.S_IWGRP, stat.S_IXGRP, stat.S_IROTH,
                                 stat.S_IWOTH, stat.S_IXOTH])
def test_any_group_or_other_bit_is_refused(tmp_path, monkeypatch, bit):
    p = write(tmp_path, state([lease()]))
    fake_stat(monkeypatch, mode=stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR | bit)
    no_read(monkeypatch)
    res = collect(p)
    assert res.status == "absent" and res.leases is None


def test_owner_only_control_is_read(tmp_path, monkeypatch):
    p = write(tmp_path, state([lease()]))
    fake_stat(monkeypatch, mode=stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR)
    assert collect(p).leases.in_flight == 1


def test_foreign_owner_is_refused_before_any_read(tmp_path, monkeypatch):
    p = write(tmp_path, state([lease()]))
    fake_stat(monkeypatch, uid=os.geteuid() + 1)
    no_read(monkeypatch)
    assert collect(p).leases is None


@pytest.mark.parametrize("kind", [stat.S_IFIFO, stat.S_IFCHR, stat.S_IFDIR, stat.S_IFSOCK])
def test_non_regular_type_is_refused_before_any_read(tmp_path, monkeypatch, kind):
    p = write(tmp_path, state([lease()]))
    fake_stat(monkeypatch, mode=kind | stat.S_IRUSR | stat.S_IWUSR)
    no_read(monkeypatch)
    assert collect(p).leases is None


def test_real_directory_is_refused(tmp_path):
    d = tmp_path / "d.json"
    d.mkdir(mode=0o700)
    assert collect(d).leases is None


def test_fifo_does_not_block(tmp_path):
    f = tmp_path / "fifo.json"
    os.mkfifo(f, 0o600)
    assert collect(f).leases is None


def test_log_never_carries_values_or_paths(tmp_path, caplog):
    p = write(tmp_path, SENTINEL + " not json")
    with caplog.at_level(logging.DEBUG):
        collect(p)
    assert SENTINEL not in caplog.text and str(tmp_path) not in caplog.text


# ---- snapshot ----

def summary(**kw) -> LeaseSummary:
    base = {
        "in_flight": 3, "models": [ModelLeaseCount("alpha:1b", 2), ModelLeaseCount("beta:2b", 1)],
        "models_hidden": 0, "admit": 5, "busy": 2, "retry": 1, "eviction": 0, "invalid": 0,
        "age": 4.0, "stale": False,
    }
    base.update(kw)
    return LeaseSummary(**base)


def test_snapshot_round_trip_key_omitted_and_old_files_load(tmp_path):
    p = tmp_path / "s" / "snap.json"
    write_snapshot(p, Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}))
    assert "leases" not in json.loads(p.read_text())
    assert read_snapshot(p).leases is None
    write_snapshot(p, Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, leases=summary()))
    assert read_snapshot(p).leases == summary()
    assert json.loads(p.read_text())["version"] == SNAPSHOT_VERSION == 2


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(extra=1),
    lambda d: d.pop("busy"),
    lambda d: d.update(in_flight=-1),
    lambda d: d.update(busy="2"),
    lambda d: d.update(age="x"),
    lambda d: d.update(stale=1),
    lambda d: d.update(models="x"),
    lambda d: d.update(models=[{"model": "m", "count": "1"}]),
    lambda d: d.update(models=[{"model": "m"}]),
    lambda d: d.update(models=[{"model": "m", "count": 1}] * 65),
])
def test_bad_leases_section_is_refused(tmp_path, mutate):
    p = tmp_path / "s" / "snap.json"
    write_snapshot(p, Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, leases=summary()))
    doc = json.loads(p.read_text())
    mutate(doc["leases"])
    p.write_text(json.dumps(doc))
    assert read_snapshot(p) is None


# ---- config and registry ----

def test_off_by_default_and_options_parsed(tmp_path):
    assert load_config(None).sources["llm_leases"].enabled is False
    f = private_file(tmp_path / "c.toml",
                     '[sources.llm_leases]\nenabled = true\nstate_path = "~/x/state.json"\nstale_after_s = 90\n')
    assert load_config(f).sources["llm_leases"].options == {"state_path": "~/x/state.json", "stale_after_s": 90}


@pytest.mark.parametrize("line", ["state_path = 3", 'state_path = ""', 'state_path = ["MARKER-x"]',
                                  'stale_after_s = "MARKER-x"', "stale_after_s = 0", "stale_after_s = true"])
def test_config_refuses_bad_options_without_echoing_them(tmp_path, line):
    f = private_file(tmp_path / "c.toml", f"[sources.llm_leases]\nenabled = true\n{line}\n")
    with pytest.raises(ConfigError) as exc:
        load_config(f)
    assert "MARKER" not in str(exc.value)


def test_unknown_option_is_refused(tmp_path):
    f = private_file(tmp_path / "c.toml", '[sources.llm_leases]\nenabled = true\nfolder = "/x"\n')
    with pytest.raises(ConfigError):
        load_config(f)


def test_registry_needs_state_path_and_builds(tmp_path):
    from fafo.registry import build

    f = private_file(tmp_path / "c.toml", "[sources.llm_leases]\nenabled = true\n")
    with pytest.raises(ConfigError):
        build(load_config(f), {})
    f = private_file(tmp_path / "c2.toml", '[sources.llm_leases]\nstate_path = "/x"\nstale_after_s = 42\n')
    res = build(load_config(f), {})
    src = next(s for s in res.sources if s.name == "llm_leases")
    assert isinstance(src, LlmLeasesSource) and src.state_path == "/x" and src.stale_after_s == 42


def test_collector_carries_the_summary(tmp_path):
    from fafo.collector import Collector
    from fafo.config import Config
    from fafo.source import SourceResult

    class Fake:
        name = "llm_leases"

        def collect(self, ctx):
            return SourceResult(leases=summary())

    cfg = Config(sources={"llm_leases": SourceCfg(enabled=True, interval_s=0.1, timeout_s=1.0)},
                 aliases={}, snapshot_path=tmp_path / "s.json", show_args=set())
    c = Collector(cfg, [Fake()], cfg.snapshot_path)
    for st in c._states:
        st.result = Fake().collect(CTX)
    assert c.snapshot().leases == summary()


# ---- display ----

def snap_with(leases, status="ok") -> Snapshot:
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, leases=leases,
                    health=[SourceHealth(name="llm_leases", status=status, last_ok=NOW, error="")])


def table(snap) -> str:
    return format_table(build_views(snap, NOW), 100)


def test_table_line_when_enabled_and_ok():
    out = table(snap_with(summary()))
    assert "local model leases: 3 in flight (alpha:1b: 2, beta:2b: 1), busy refusals 2" in out


def test_table_line_without_models_and_with_hidden_models():
    assert "local model leases: 0 in flight, busy refusals 0" in table(
        snap_with(summary(in_flight=0, models=[], busy=0)))
    out = table(snap_with(summary(models_hidden=4)))
    assert "(alpha:1b: 2, beta:2b: 1, +4 more)" in out


@pytest.mark.parametrize("snap", [
    Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}),
    snap_with(summary(), status="down"),
    snap_with(summary(), status="absent"),
    snap_with(summary(), status="stale"),
])
def test_table_line_hidden_unless_ok_and_present(snap):
    assert "local model leases" not in table(snap)


def test_table_marks_an_old_state_file():
    out = table(snap_with(summary(stale=True, age=7200.0)))
    assert "local model leases: 3 in flight" in out and "state file 2h old" in out


def test_line_is_not_in_the_fafo_line():
    from fafo.model import Session, Stamped
    from fafo.render.line import render_line
    snap = snap_with(summary())
    snap.sessions.append(Session(
        pid=5, agent="claude", session_id="s", project=Stamped("p", NOW), project_rule="cwd-name",
        task="t", state="busy", branch="b", worktree="w", started=1.0, cpu=0.0, rss=1))
    text = render_line(snap, NOW, width=200, color=False, stale_after=15.0, quiet=False)
    assert text and "in flight" not in text
    assert "lease" not in text.lower()


def test_json_output_carries_the_leases_key_only_when_present():
    bare = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={})
    assert "leases" not in json.loads(format_json(bare, NOW))
    assert json.loads(format_json(snap_with(summary()), NOW))["leases"]["in_flight"] == 3


def test_llm_page_with_only_leases_renders_without_touching_model_cells():
    from fafo.render.tui import build_llm_page
    page = build_llm_page(build_views(snap_with(summary()), NOW), "")
    item = next(i for i in page.items if "local model leases" in str(i.a))
    assert item.kind == "line"
    cells, _, _ = page.cells(item) if page.cells else (None, None, None)
    assert cells is not None  # a non-model item never raises in the cell callback


def test_llm_page_carries_the_line():
    from fafo.render.tui import build_llm_page
    v = build_views(snap_with(summary()), NOW)
    texts = [str(i.a) for i in build_llm_page(v, "").items]
    assert any("local model leases: 3 in flight" in t for t in texts)
    v2 = build_views(snap_with(summary(), status="down"), NOW)
    assert not any("local model leases" in str(i.a) for i in build_llm_page(v2, "").items)


def test_new_result_field_goes_after_status_to_keep_positional_callers():
    import dataclasses

    from fafo.source import SourceResult
    names = [f.name for f in dataclasses.fields(SourceResult)]
    assert names.index("status") < names.index("leases")
    assert names[names.index("ledger") + 1] == "status"


HUGE = "9" * 5000  # past the interpreter's integer-string limit


def raw_state(leases: str, counters: str, extra: str = "") -> str:
    return '{"counters": ' + counters + ', "leases": ' + leases + extra + "}"


def test_huge_integer_in_an_unrelated_lease_key_keeps_the_lease(tmp_path):
    text = raw_state('[{"pid": 7, "model": "m", "expires": 4102444800, "extra": ' + HUGE + "}]", "{}")
    s = collect(write(tmp_path, text)).leases
    assert s.in_flight == 1 and s.invalid == 0


def test_huge_integer_at_the_top_level_and_in_seen_keeps_everything(tmp_path):
    text = raw_state('[{"pid": 7, "model": "m", "expires": 4102444800}]', '{"busy": 3}',
                     ', "other": ' + HUGE + ', "seen": [' + HUGE + "]")
    s = collect(write(tmp_path, text)).leases
    assert s.in_flight == 1 and s.busy == 3 and s.invalid == 0


def test_huge_integer_in_a_counter_reads_zero_and_counts_invalid(tmp_path):
    text = raw_state("[]", '{"admit": ' + HUGE + ', "busy": 4, "-": -' + HUGE + "}")
    s = collect(write(tmp_path, text)).leases
    assert s.admit == 0 and s.busy == 4 and s.invalid == 1


@pytest.mark.parametrize("field", ["pid", "expires"])
def test_huge_integer_in_a_read_lease_key_is_one_invalid_row(tmp_path, field):
    row = {"pid": "7", "model": '"m"', "expires": "4102444800"}
    row[field] = HUGE
    body = ", ".join(f'"{k}": {v}' for k, v in row.items())
    good = '{"pid": 8, "model": "ok", "expires": 4102444800}'
    s = collect(write(tmp_path, raw_state("[{" + body + "}, " + good + "]", "{}"))).leases
    assert s.in_flight == 1 and s.invalid == 1
