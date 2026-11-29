"""Table, JSON and sessions output: goldens at two widths, width limits, no control codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fafo.model import (
    SNAPSHOT_VERSION,
    Inflight,
    LlmServer,
    LoadedModel,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from fafo.render.table import format_json, format_sessions, format_table
from fafo.render.view import build_views

NOW = 1_000_000.0
FIXTURES = Path(__file__).parent / "fixtures"
SID_A = "11111111-aaaa-4aaa-8aaa-000000000001"
SID_B = "22222222-bbbb-4bbb-8bbb-000000000002"
SID_C = "33333333-cccc-4ccc-8ccc-000000000003"


def sess(pid, sid, name, project, state="busy", task="work", agent="claude", as_of=NOW, branch="main"):
    return Session(
        pid=pid, agent=agent, session_id=sid, project=Stamped(project, as_of),
        project_rule="children-git", task=task, state=state, branch=branch,
        worktree="/work/example", started=NOW - 4320, cpu=3.0, rss=512 * 1024 * 1024,
        name=name, address=sid,
    )


def proc(pid, session_pid, agent="claude", cmd="git status"):
    return Proc(
        pid=pid, ppid=1, session_pid=session_pid, agent=agent, cmd=cmd,
        cpu=1.0, rss=10 * 1024 * 1024, started=NOW - 60,
    )


def golden_snapshot() -> Snapshot:
    return Snapshot(
        version=SNAPSHOT_VERSION,
        taken=NOW - 2,
        host={"load1": 4.1, "cpu_percent": 20.0, "mem_percent": 61.0, "gpus": [{"util": 78}]},
        sessions=[
            sess(100, SID_A, "src-1", "reach-alpha", task="PR 482 review fix", branch="wt-482"),
            sess(200, SID_B, "src-2", "beta-service", state="waiting", task="input needed"),
            sess(300, SID_C, "src-3", "gamma-tool", state="idle", task="", as_of=NOW - 40),
            sess(0, "run-9", "agent-run", "alpha", agent="copilot", task="fix lint"),
        ],
        procs=[
            proc(101, 100, cmd="pytest -q"),
            proc(102, 100, cmd="git log"),
            proc(201, 200, cmd="ruff check"),
            proc(500, None, agent="codex", cmd="codex exec"),
            proc(501, None, agent="gemini", cmd="gemini"),
        ],
        llms=[LlmServer(
            models=[LoadedModel("model-a:12b", 8 * 1024**3, 128000, NOW + 240)],
            queue=0,
            inflight=[Inflight("model-a:12b", 100, NOW - 5)],
            gpu={},
        )],
        runners=[
            Runner("r1", "busy", "owner/repo", "ci", "build", "compile", 3, 7, 130.0, 3.2, 61.0, -1.0),
            Runner("r2", "idle", "", "", "", "", 0, 0, 0.0, -1.0, -1.0, -1.0),
        ],
        quota={"claude": {"5h": 41, "wk": 63}},
        health=[
            SourceHealth("claude", "ok", NOW - 2, ""),
            SourceHealth("runners", "stale", NOW - 6, "timeout"),
        ],
    )


def views(snap=None, now=NOW, **kw):
    return build_views(golden_snapshot() if snap is None else snap, now, **kw)


@pytest.mark.parametrize("width", [80, 144])
def test_golden_table(width):
    out = format_table(views(current_session_id=SID_B), width)
    expected = (FIXTURES / f"table_{width}.txt").read_text(encoding="utf-8")
    assert out == expected


@pytest.mark.parametrize("width", [20, 40, 60, 80, 100, 144, 200])
def test_no_line_exceeds_width(width):
    for v in (views(current_session_id=SID_A), views(now=NOW + 30), views(now=NOW + 300)):
        out = format_table(v, width)
        assert out.strip()
        assert all(len(line) <= width for line in out.splitlines())


def test_no_control_or_ansi_codes():
    out = format_table(views(current_session_id=SID_A), 100)
    assert not any(ord(c) < 32 and c != "\n" for c in out)
    assert not any(0x7F <= ord(c) < 0xA0 for c in out)


def test_hostile_input_never_reaches_output():
    esc = chr(27)
    evil = f"{esc}]0;pwn{chr(7)}t{esc}[31mask" + "y" * 5000
    snap = golden_snapshot()
    snap.sessions[0].task = evil
    snap.procs[0].cmd = evil
    out = format_table(views(snap), 100)
    assert esc not in out and chr(7) not in out
    assert all(len(line) <= 100 for line in out.splitlines())


def test_narrow_width_drops_low_priority_columns_keeps_name_and_state():
    out = format_table(views(), 60)
    lines = out.splitlines()
    block = lines[lines.index("SESSIONS") + 1: lines.index("UNATTACHED")]
    row = next(line for line in block if "src-1" in line)
    assert "busy" in row and "src-1" in row
    assert "532M" not in row and "wt-482" not in row  # memory and branch columns are dropped


def test_current_session_marked_with_star_and_banner():
    out = format_table(views(current_session_id=SID_B), 100)
    lines = out.splitlines()
    assert lines[3].startswith("you are here: src-2")  # line 2 is the TOTAL line
    marked = [line for line in lines if line.lstrip().startswith("> ")]
    assert len(marked) == 1 and "src-2" in marked[0]


def test_unknown_session_banner_in_table():
    out = format_table(views(current_session_id="nope"), 100)
    assert "\nunknown session\n" in out


def test_children_indented_under_owner_and_groups_listed():
    assert "pytest -q" not in format_table(views(), 144)  # collapsed by default
    out = format_table(views(), 144, expand=True)
    lines = out.splitlines()
    i = next(n for n, line in enumerate(lines) if "src-1" in line and "busy" in line)
    assert "pytest -q" in lines[i + 1] and "git log" in lines[i + 2]
    assert "UNATTACHED" in out
    for name in ("codex (1)", "gemini (1)", "copilot cloud (1)"):
        assert name in out


def test_no_collector_text_and_age():
    assert "collector not running" in format_table(build_views(None, NOW), 80)
    old = format_table(views(now=NOW + 125), 100)
    assert "collector not running (last update 2m ago)" in old
    assert "~2m" in old


def test_stale_rows_show_age():
    out = format_table(views(now=NOW + 30), 120)
    assert "~32s" in out
    assert "view 32s" in out


def test_unknown_runner_metrics_are_question_marks():
    out = format_table(views(), 144)
    line = next(ln for ln in out.splitlines() if ln.lstrip().startswith("r2"))
    assert line.split()[-3:] == ["?", "?", "?"]


def test_more_indicator_on_300_sessions():
    snap = golden_snapshot()
    snap.sessions = [sess(i + 1, f"id{i:04d}", f"n{i:04d}", "p") for i in range(300)]
    snap.procs = []
    out = format_table(views(snap), 100)
    assert "+100 more sessions" in out
    assert out.count("\n") < 260


def test_sessions_output_exact_lines_with_marker():
    out = format_sessions(views(current_session_id=SID_B))
    lines = out.splitlines()
    assert lines == [
        f"* src-2  {SID_B}  beta-service",
        f"  src-1  {SID_A}  reach-alpha",
        f"  src-3  {SID_C}  gamma-tool",
    ]


def test_sessions_output_excludes_cloud_rows_and_empty_is_empty():
    assert "run-9" not in format_sessions(views())
    assert format_sessions(build_views(None, NOW)) == ""


def test_json_roundtrip_has_name_and_address():
    doc = json.loads(format_json(golden_snapshot(), NOW))
    assert doc["status"] == "ok"
    assert doc["sessions"][0]["address"] == SID_A
    assert doc["sessions"][0]["name"] == "src-1"
    assert list(doc) == sorted(doc)


def test_json_stable_and_none():
    assert format_json(golden_snapshot(), NOW) == format_json(golden_snapshot(), NOW)
    assert json.loads(format_json(None, NOW)) == {"status": "no-collector"}
    assert json.loads(format_json(golden_snapshot(), NOW + 30))["status"] == "stale"


def _strict(text):
    def refuse(name):
        raise AssertionError(f"non-standard JSON constant {name}")

    return json.loads(text, parse_constant=refuse)


def test_format_json_is_strict_json_with_nonfinite_values():
    snap = golden_snapshot()
    snap.host["load1"] = float("nan")
    snap.host["nested"] = {"a": [float("inf"), -float("inf"), 1.5]}
    snap.quota["claude"]["5h"] = float("nan")
    out = format_json(snap, NOW)
    doc = _strict(out)
    assert doc["host"]["load1"] is None
    assert doc["host"]["nested"] == {"a": [None, None, 1.5]}
    assert doc["quota"]["claude"]["5h"] is None
    assert "NaN" not in out and "Infinity" not in out


def test_format_json_nonfinite_age_and_deep_nesting_do_not_raise():
    snap = golden_snapshot()
    deep: object = 1.0
    for _ in range(500):
        deep = [deep]
    snap.host["deep"] = deep
    snap.taken = float("nan")
    _strict(format_json(snap, NOW))


def _two_server_snapshot() -> Snapshot:
    s = golden_snapshot()
    a = s.llms[0]
    a.name, a.last_ok = "gpu-box", NOW - 1
    b = LlmServer(
        models=[LoadedModel("model-b:4b", 3 * 1024**3, 8192, NOW + 60)],
        queue=4, inflight=[Inflight("model-b:4b", None, NOW - 5)], gpu={},
        name="laptop", last_ok=NOW - 120, reachable=False,
    )
    s.llms = [a, b]
    return s


def test_table_shows_every_server_labeled_with_models_queue_inflight():
    out = format_table(views(_two_server_snapshot()), 144)
    assert "gpu-box" in out and "laptop" in out
    assert "model-a:12b" in out and "model-b:4b" in out
    lines = out.splitlines()
    assert "down: laptop, last ok 2m" in lines  # the unreachable server also gets the shared hint
    i = next(n for n, line in enumerate(lines) if "laptop" in line and not line.startswith("down:"))
    block = "\n".join(lines[i : i + 5])
    assert "queue 4" in block and "in-flight 1" in block
    assert "~2m" in lines[i]  # the dead server is marked with its own age, not the snapshot's
    j = next(n for n, line in enumerate(lines) if "gpu-box" in line)
    assert "~" not in lines[j]  # the live one is not marked


def test_table_single_default_server_is_unchanged_golden():
    # the golden fixture has one server named "ollama": no label line is added
    assert "ollama" not in format_table(views(), 144).split("LOCAL LLM")[1].split("RUNNERS")[0]


def test_table_shows_last_known_project_with_tilde():
    snap = golden_snapshot()
    snap.sessions[0].project = Stamped("chatty-kathy", NOW)
    snap.sessions[0].project_source = "last"
    out = format_table(views(snap), 144)
    assert "chatty-kathy~" in out


# Scope labels and the TOTAL header line (FAFO#106).

def _snap_no_host() -> Snapshot:
    snap = golden_snapshot()
    snap.host = {}
    return snap


def test_host_figures_carry_machine_scope_label():
    lines = format_table(views(), 144).splitlines()
    assert lines[0].startswith("FAFO  view 2s  [machine]  load 4.1")
    assert "[machine]" not in format_table(views(_snap_no_host()), 144).splitlines()[0]


def test_quota_heading_carries_account_scope_label():
    out = format_table(views(), 144)
    assert "\nQUOTA [account]\n" in out
    assert "\nQUOTA\n" not in out


def test_total_line_counts_each_provider_in_golden_snapshot():
    lines = format_table(views(), 144).splitlines()
    total = [line for line in lines if line.startswith("TOTAL")]
    assert total == [
        "TOTAL  claude 6 procs 12% cpu  codex 0 active 0 idle  ollama 1 loaded 1 in-flight  gemini 1 procs"
    ]


def test_total_line_counts_codex_activity_and_skips_unknown():
    snap = golden_snapshot()
    snap.procs += [
        proc(600, None, agent="codex", cmd="codex exec"),
        proc(601, None, agent="codex", cmd="codex exec"),
        proc(602, None, agent="codex", cmd="codex exec"),
    ]
    snap.procs[-3].activity = "active"
    snap.procs[-2].activity = "idle"
    snap.procs[-1].activity = "bogus"  # not one of the three words: counted as neither
    snap.llms[0].queue = 4
    snap.llms[0].models += [LoadedModel("model-b:7b", 4 * 1024**3, 8000, NOW + 60)]
    snap.llms[0].inflight += [Inflight("model-b:7b", None, NOW - 1)]
    line = next(x for x in format_table(views(snap), 144).splitlines() if x.startswith("TOTAL"))
    assert "codex 1 active 1 idle" in line
    assert "ollama 2 loaded 2 in-flight" in line


def test_total_line_drops_trailing_segments_to_fit_width():
    line = next(x for x in format_table(views(), 80).splitlines() if x.startswith("TOTAL"))
    assert line == "TOTAL  claude 6 procs 12% cpu  codex 0 active 0 idle"
    assert len(line) <= 80


def test_total_line_absent_without_collector():
    assert "TOTAL" not in format_table(build_views(None, NOW), 144)


def test_total_counts_servers_hidden_from_the_display():
    # FAFO#106 review: TOTAL is summed over the snapshot, so a server past the display cap still counts.
    from fafo.model import MAX_LLM_SERVERS

    snap = golden_snapshot()
    snap.llms = [
        LlmServer(models=[LoadedModel(f"m-{i}", 1024**3, 4000, NOW + 60)], queue=1,
                  inflight=[Inflight(f"m-{i}", None, NOW - 1)], gpu={}, name=f"s{i}")
        for i in range(MAX_LLM_SERVERS + 1)
    ]
    line = next(x for x in format_table(views(snap), 200).splitlines() if x.startswith("TOTAL"))
    assert f"ollama {MAX_LLM_SERVERS + 1} loaded {MAX_LLM_SERVERS + 1} in-flight" in line


def test_runner_job_dirs_and_image_shown_only_when_present():
    snap = golden_snapshot()
    snap.runners[0].jobs, snap.runners[0].image = 3, "present"
    out = format_table(views(snap), 80)
    assert "3 job dir" in out and "image present" in out
    plain = format_table(views(golden_snapshot()), 80)
    assert "job dir" not in plain and "image" not in plain
    assert not [ln for ln in plain.splitlines() if ln.startswith(("  r1:", "  r2:"))]


def test_unreadable_image_is_never_shown_as_a_fact():
    # "unknown" is the sentinel for an unreadable image: it must not render as a fact
    snap = golden_snapshot()
    snap.runners[0].jobs, snap.runners[0].image = None, "unknown"
    snap.runners[1].jobs, snap.runners[1].image = 2, "unknown"
    out = format_table(views(snap), 80)
    assert "image unknown" not in out and "image" not in out
    lines = [ln for ln in out.splitlines() if ln.startswith(("  r1:", "  r2:"))]
    assert lines == ["  r2: 2 job dirs"]
def _total_line(snap: Snapshot) -> str:
    return next(x for x in format_table(views(snap), 200).splitlines() if x.startswith("TOTAL"))


def _live_shaped_snapshot() -> Snapshot:
    """Claude sessions whose helpers are labelled "other" (the collector labels only the four
    known agent names), one Codex worker under a session, one stray process, no claude-labelled proc."""
    snap = golden_snapshot()
    snap.sessions = [
        sess(100, SID_A, "src-1", "alpha"),
        sess(200, SID_B, "src-2", "beta"),
        sess(0, "run-9", "agent-run", "alpha", agent="copilot"),
    ]
    snap.procs = [proc(110 + i, 100, agent="other", cmd="node helper") for i in range(4)]
    snap.procs += [proc(210 + i, 200, agent="other", cmd="node helper") for i in range(2)]
    snap.procs += [
        proc(120, 100, agent="codex", cmd="codex exec"),
        proc(900, None, agent="other", cmd="unrelated"),  # not under any session: not Claude
    ]
    return snap


def test_total_counts_helpers_and_session_processes_of_claude_sessions():
    # FAFO#147: helpers hang under their session as "other"; TOTAL read 0 procs while the
    # sessions block showed them. 2 session processes + 6 helpers; cpu 2*3.0 + 6*1.0.
    line = _total_line(_live_shaped_snapshot())
    assert "claude 8 procs 12% cpu" in line


def test_total_claude_does_not_count_other_agents_or_sessions_of_other_agents():
    line = _total_line(_live_shaped_snapshot())
    assert "claude 8 procs" in line  # not 9 (codex worker) and not 10 (copilot run, stray proc)


def test_total_claude_counts_a_process_once():
    snap = _live_shaped_snapshot()
    snap.procs.append(proc(100, 100, agent="claude", cmd="claude"))  # the session's own pid
    assert "claude 8 procs" in _total_line(snap)
