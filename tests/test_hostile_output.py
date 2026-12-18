"""Every text field of a Snapshot holds hostile text; no renderer may emit a raw control."""

from __future__ import annotations

import dataclasses
import json
import re
import time

from fafo.model import (
    SNAPSHOT_VERSION,
    Inflight,
    InflightCall,
    JobRow,
    JobSummary,
    LeaseSummary,
    LedgerSummary,
    LlmServer,
    LoadedModel,
    ModelLeaseCount,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from fafo.render import export, table, tui
from fafo.render.events import diff, format_event, state_of
from fafo.render.line import render_line
from fafo.render.view import build_views

ESC = chr(0x1B)
BEL = chr(7)
HOSTILE = [
    f"a{ESC}[2Jb{ESC}]0;t{BEL}c",
    f"a{ESC}]8;;http://example.invalid/{ESC}\\link{ESC}]8;;{ESC}\\z",
    f"a{chr(0x9B)}31mb{chr(0x90)}qx{chr(0x9C)}c",
    f"a{chr(0x202E)}b{chr(0x2066)}c{chr(0x2028)}d{chr(0x200B)}e{chr(0)}f{chr(0x7F)}g",
    "a" + chr(13) + chr(10) + "b" + chr(9) + "c" + chr(0xD800) + f"d{ESC}[",
]
NOW = time.time()


def hostile(i: int) -> str:
    return HOSTILE[i % len(HOSTILE)] + f" t{i}"


class Filler:
    """Hands out a distinct hostile string for every str slot it fills."""

    def __init__(self) -> None:
        self.n = 0

    def s(self) -> str:
        self.n += 1
        return hostile(self.n)

    def value(self, v):
        if isinstance(v, str):
            return self.s()
        if dataclasses.is_dataclass(v) and not isinstance(v, type):
            return dataclasses.replace(
                v, **{f.name: self.value(getattr(v, f.name)) for f in dataclasses.fields(v) if f.init}
            )
        if isinstance(v, dict):
            return {self.s(): self.value(x) for x in v.values()}
        if isinstance(v, list):
            return [self.value(x) for x in v]
        return v


def build_snapshot() -> Snapshot:
    f = Filler()
    sessions = [
        Session(
            pid=i, agent="claude", session_id=f"sid-{i}",
            project=Stamped("proj", NOW), project_rule="cwd-name", task="t", state="busy",
            branch="b", worktree="/w", started=NOW - 100, cpu=1.0, rss=1024, name="n",
            address="a", issue="o/r#1", pr="o/r#2",
        )
        for i in (1, 2, 3)
    ]
    procs = [Proc(10 + i, 1, 1 + i % 3, "claude", "c", 1.0, 1024, NOW - 5) for i in range(4)]
    llm = LlmServer(
        models=[LoadedModel("m", 1, 2, NOW + 60)], queue=1, inflight=[Inflight("m", 1, NOW)],
        gpu={"name": "g", "nested": {"k": "v"}}, name="srv",
    )
    runner = Runner("r", "busy", "o/r", "wf", "job", "step", 1, 3, 5.0, 1.0, 1.0, 1.0, lid="l",
                    wifi="w", egress="e", image="i", mode="m")
    snap = Snapshot(
        version=SNAPSHOT_VERSION, taken=NOW, host={"load1": 1.0, "label": "x"}, sessions=sessions,
        procs=procs, llms=[llm], runners=[runner],
        quota={"claude": {"five_hour": {"used_pct": 50, "resets_in_s": 100}, "plan": "p"},
               "codex": {"used_pct": 40}},
        health=[SourceHealth("claude", "down", NOW - 3, "boom")],
        jobs=JobSummary(running=1, rows=[JobRow("running", 1.0, "k", "p", "title")]),
        ledger=LedgerSummary(1, 1.0, 1, [InflightCall("j", 2.0)]),
        leases=LeaseSummary(1, [ModelLeaseCount("m", 1)]),
    )
    changes = {
        fld.name: f.value(getattr(snap, fld.name))
        for fld in dataclasses.fields(snap)
        if fld.name not in ("version", "taken")
    }
    out = dataclasses.replace(snap, **changes)
    # structural enums stay valid so rows are rendered, not dropped
    for s in out.sessions:
        s.state, s.agent, s.activity, s.project_rule = "busy", "claude", "active", "cwd-name"
    for p in out.procs:
        p.agent = "claude"
    out.health[0].status = "down"
    out.runners[0].state = "busy"
    return out


def raw_controls(text: str) -> list[str]:
    return [repr(c) for c in text if not (c == "\n" or c == " " or c.isprintable())]


def assert_clean(label: str, text: str) -> None:
    assert text, label
    assert not raw_controls(text), (label, raw_controls(text)[:5])
    assert ESC not in text, label


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from strings(k)
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def hostile_views(**kw):
    snap = build_snapshot()
    kw.setdefault("sparks", {k: hostile(i) for i, k in enumerate(snap.quota)})
    return build_views(snap, NOW, **kw)


def test_fixture_really_carries_hostile_text_in_every_text_field():
    blob = json.dumps(dataclasses.asdict(build_snapshot()), default=str)
    assert blob.count("\\u001b") > 40  # the fixture filled the snapshot, not a few fields


def test_table_and_sessions_listing_are_clean():
    views = hostile_views()
    assert views.sessions  # rows were built
    for expand in (False, True):
        assert_clean("table", table.format_table(views, 120, expand=expand))
    assert_clean("sessions", table.format_sessions(views))
    assert_clean("table-show-all", table.format_table(hostile_views(show_all=True), 160, expand=True))


def test_json_dump_of_a_snapshot_has_no_raw_control_character():
    text = table.format_json(build_snapshot(), NOW)
    assert text
    assert not raw_controls(text) and ESC not in text


def test_views_json_export_is_clean_and_ascii(tmp_path):
    path = tmp_path / "views.json"
    export.write_views(path, hostile_views(), generated=NOW)
    raw = path.read_bytes()
    assert raw and raw.isascii()
    doc = json.loads(raw)
    assert doc["sessions"]
    seen = list(strings(doc))
    assert seen
    for text in seen:
        assert not raw_controls(text) and ESC not in text, repr(text)


def test_tui_pages_cells_and_fit_are_clean():
    views = hostile_views()
    pages = [
        tui.build_sessions_page(views, set(), "", set(), expand_all=True),
        tui.build_procs_page(views, ""),
        tui.build_llm_page(views, ""),
        tui.build_runners_page(views, ""),
        tui.build_quota_page(views, ""),
    ]
    cells_seen = 0
    for page in pages:
        assert page.items
        for item in page.items:
            if isinstance(item.a, str):  # heading, note and attention lines carry text
                assert not raw_controls(tui.fit(item.a, 60))
                continue
            if page.cells is None:
                continue
            _, cells, _ = page.cells(item)
            for text, _color in cells.values():
                cells_seen += 1
                assert not raw_controls(text) and ESC not in text, repr(text)
                assert not raw_controls(tui.fit(text, 30))
    assert cells_seen > 20
    for node in views.sessions:
        drill = tui.build_drill_page(views, node.session_id, 100)
        assert drill.items
        for line in drill.items:
            assert not raw_controls(tui.fit(str(line.a), 100))


def test_status_line_and_event_lines_are_clean():
    snap = build_snapshot()
    for color in (False, True):
        line = render_line(snap, NOW, width=200, color=color, stale_after=15.0, quiet=False)
        # color mode legitimately emits SGR; strip only what the painter itself adds
        plain = re.sub(f"{ESC}" + r"\[[0-9;]*m", "", line)
        assert plain
        assert not raw_controls(plain) and ESC not in plain, repr(line)
    before = build_snapshot()
    before.sessions, before.quota = [], {}
    before.health[0].status = "ok"
    events = diff(state_of(before), state_of(snap)).events
    assert {e.kind for e in events} >= {"appeared", "down"}
    for ev in events:
        assert_clean("event", format_event(ev, NOW))


def test_every_quota_spark_reaches_the_views_clean():
    views = hostile_views()
    assert views.quota
    sparks = [q.spark for q in views.quota]
    assert any(sparks)  # the hostile spark text was handed in and kept as text
    for spark in sparks:
        assert not raw_controls(spark) and ESC not in spark, repr(spark)


def test_command_output_boundary_marks_removed_text_instead_of_joining_it():
    from fafo.render import commands

    text = f"ab{ESC}[31mcd\nx{chr(0x202E)}y\n"
    out = commands._clean(text)
    assert out == "ab?cd\nx?y\n"
