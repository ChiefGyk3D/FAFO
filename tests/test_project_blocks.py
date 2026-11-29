"""A project's three blocks: MAIN (its sessions), OTHER AI and CI, and what may attach to it.

Rows attach only when the source says which project they belong to; everything else stays
unattached. Names are synthetic.
"""

from __future__ import annotations

from fafo.model import (
    SNAPSHOT_VERSION,
    Inflight,
    LlmServer,
    LoadedModel,
    Proc,
    Runner,
    Session,
    Snapshot,
    Stamped,
)
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.view import MAX_ATTACHED, build_views, shown_children

NOW = 1_000_000.0
MB = 1024 * 1024


def sess(pid, name, project, state="idle", agent="claude", source="live"):
    return Session(
        pid=pid, agent=agent, session_id=f"sid-{pid}", project=Stamped(project, NOW),
        project_rule="adapter", task="Bash: ls", state=state, branch="main",
        worktree="/work/example", started=NOW - 300, cpu=1.0, rss=100 * MB,
        name=name, address=f"sid-{pid}", project_source=source,
    )


def cloud(name, project, state="busy"):
    s = sess(0, name, project, state, agent="copilot")
    s.session_id = f"cloud-{name}"
    return s


def proc(pid, owner, agent, cmd, cpu=1.0):
    return Proc(pid, owner or 1, owner, agent, cmd, cpu, 5 * MB, NOW - 30)


def runner(name, repo, state="busy"):
    return Runner(name, state, repo, "ci" if repo else "", "build" if repo else "", "", 2, 5,
                  1.0, 0.5, 10.0, 10.0)


def llm(calls):
    return LlmServer(models=[LoadedModel("m:1b", MB, 8000, NOW + 60)], queue=0,
                     inflight=[Inflight("m:1b", pid, NOW - 5) for pid in calls], gpu={})


def snap(**kw):
    base = {
        "version": SNAPSHOT_VERSION, "taken": NOW, "host": {},
        "sessions": [sess(100, "a-1", "alpha", "busy"), sess(200, "b-1", "beta")],
    }
    base.update(kw)
    return Snapshot(**base)


def group(v, name):
    return next(g for g in v.projects if g.name == name)


def test_ollama_call_attaches_by_session_pid_only():
    v = build_views(snap(llms=[llm([100, None, 9999])]), NOW)
    a = group(v, "alpha")
    assert [(r.kind, r.state) for r in a.other_ai] == [("ollama", "busy")]
    assert a.other_ai_summary == "ollama 1 busy"
    assert group(v, "beta").other_ai == [] and group(v, "beta").other_ai_summary == ""


def test_owned_codex_proc_moves_to_other_ai_and_orphan_stays_unattached():
    procs = [
        proc(101, 100, "codex", "codex exec"), proc(102, 100, "other", "python x.py"),
        proc(103, None, "codex", "codex exec"),
    ]
    v = build_views(snap(procs=procs), NOW)
    a = group(v, "alpha")
    assert [r.kind for r in a.other_ai] == ["codex"] and a.other_ai_summary == "codex 1 proc"
    node = next(n for n in v.sessions if n.pid == 100)
    assert [c.pid for c in shown_children(node, True) if not c.other_ai] == [102]
    assert [c.pid for c in shown_children(node, True)] == [102]  # the codex row is not a child row
    assert [p.pid for g in v.unattached for p in g.procs] == [103]


def test_copilot_task_attaches_to_a_repo_project_not_a_folder_name():
    s = snap(sessions=[sess(100, "a-1", "alpha"), sess(200, "b-1", "beta", source="folder"),
                       cloud("t1", "alpha"), cloud("t2", "beta"), cloud("t3", "gamma")])
    v = build_views(s, NOW)
    assert [r.kind for r in group(v, "alpha").other_ai] == ["copilot"]
    assert group(v, "alpha").other_ai_summary == "copilot 1 task"
    assert group(v, "beta").other_ai == []  # a folder name is a guess: no match
    left = [n.name for g in v.unattached if g.name == "copilot cloud" for n in g.sessions]
    assert sorted(left) == ["t2", "t3"]


def test_runner_job_attaches_by_repo_name_idle_and_unknown_stay_out():
    rs = [runner("r1", "owner/alpha"), runner("r2", ""), runner("r3", "owner/zeta")]
    v = build_views(snap(runners=rs), NOW)
    a = group(v, "alpha")
    assert [r.kind for r in a.ci] == ["runner"] and a.ci_summary == "1 job running"
    assert "r1" in a.ci[0].text
    assert [r.project_key for r in v.runners] == [a.key, "", ""]
    assert all(g.ci == [] for g in v.projects if g.name != "alpha")


def test_attached_rows_are_capped_and_counted():
    rs = [runner(f"r{i}", "owner/alpha") for i in range(MAX_ATTACHED + 4)]
    a = group(build_views(snap(runners=rs), NOW), "alpha")
    assert len(a.ci) == MAX_ATTACHED and a.ci_hidden == 4
    assert a.ci_summary == f"{MAX_ATTACHED + 4} jobs running"


def test_current_project_first_then_open_with_labeled_blocks_in_order():
    s = snap(llms=[llm([200])], runners=[runner("r1", "owner/beta")],
             procs=[proc(201, 200, "codex", "codex exec")])
    v = build_views(s, NOW, current_session_id="sid-200")
    assert [g.name for g in v.projects] == ["beta", "alpha"]
    lines = format_table(v, 120).splitlines()
    block = lines[lines.index("SESSIONS") + 1:]
    labels = [ln.strip() for ln in block if ln.strip() in ("MAIN claude", "OTHER AI", "CI")]
    assert labels == ["MAIN claude", "OTHER AI", "CI"]
    assert any(ln.strip().startswith("ollama") for ln in block)
    assert any(ln.strip().startswith("codex") for ln in block)
    head = next(ln for ln in block if ln.strip().startswith("beta"))
    assert "other AI: ollama 1 busy, codex 1 proc" in head and "CI: 1 job running" in head
    alpha = next(ln for ln in block if ln.strip().startswith("alpha"))  # collapsed: counts only
    assert "other AI" not in alpha and "CI:" not in alpha


def test_empty_blocks_print_no_label_and_other_projects_are_collapsed():
    v = build_views(snap(llms=[llm([100])]), NOW, current_session_id="sid-100")
    text = format_table(v, 120)
    assert "OTHER AI" in text and "\n    CI\n" not in text
    assert text.count("MAIN claude") == 1  # only the open project has labels


def test_no_attached_rows_reads_as_before():
    text = format_table(build_views(snap(), NOW), 120)
    assert "OTHER AI" not in text and "MAIN" not in text and "other AI" not in text


def test_export_carries_the_blocks_additively():
    v = build_views(snap(llms=[llm([100])], runners=[runner("r1", "owner/alpha")]), NOW)
    doc = views_to_dict(v)
    a = next(g for g in doc["projects"] if g["name"] == "alpha")
    assert a["other_ai"][0]["kind"] == "ollama" and a["ci"][0]["kind"] == "runner"
    assert a["main"] == "claude" and a["other_ai_summary"] and a["ci_summary"]
    b = next(g for g in doc["projects"] if g["name"] == "beta")
    assert b["other_ai"] == [] and b["ci"] == []


def test_tui_sessions_page_lists_the_blocks_of_an_open_project():
    from fafo.render.tui import build_sessions_page

    v = build_views(snap(llms=[llm([100])], runners=[runner("r1", "owner/alpha")]), NOW)
    items = build_sessions_page(v, set(), "").items
    heads = [str(i.a) for i in items if i.kind == "head"]
    assert any("other AI: ollama 1 busy" in h and "CI: 1 job running" in h for h in heads)
    lines = [str(i.a).strip() for i in items if i.kind == "line"]
    assert lines[0] == "OTHER AI" and "CI" in lines
    assert any(ln.startswith("ollama") for ln in lines) and any(ln.startswith("runner") for ln in lines)
    shut = build_sessions_page(v, {i.key[1] for i in items if i.kind == "head"}, "").items
    assert not [i for i in shut if i.kind == "line"]


def test_many_owned_codex_procs_do_not_count_as_hidden_session_children():
    procs = [proc(1000 + i, 100, "codex", f"codex exec {i}") for i in range(257)]
    v = build_views(snap(procs=procs), NOW)
    node = next(n for n in v.sessions if n.pid == 100)
    assert node.children_hidden == 0 and node.helpers_hidden == 0
    assert shown_children(node, True) == []
    assert group(v, "alpha").other_ai_hidden == 257 - MAX_ATTACHED


def _runner_views():
    rs = [runner("r1", "owner/alpha"), runner("r2", "owner/zeta")]
    return build_views(snap(runners=rs), NOW)


def test_runner_in_a_ci_block_gets_a_pointer_in_every_renderer_not_the_job_fields():
    from fafo.render.tui import build_runners_page

    v = _runner_views()
    assert [r.project for r in v.runners] == ["alpha", ""]
    table = format_table(v, width=200)
    r1 = next(ln for ln in table.splitlines() if ln.lstrip().startswith("r1 "))
    assert "job under alpha CI" in r1 and "owner/alpha" not in r1 and "build" not in r1
    r2 = next(ln for ln in table.splitlines() if ln.lstrip().startswith("r2 "))
    assert "owner/zeta" in r2 and "build" in r2 and "under" not in r2
    page = build_runners_page(v, "")
    cells = {it.a.name: page.cells(it)[1] for it in page.items if it.kind == "runner"}
    assert cells["r1"]["JOB"][0] == "job under alpha CI"
    assert cells["r1"]["REPO"][0] == "" and cells["r1"]["WORKFLOW"][0] == "" and cells["r1"]["STEP"][0] == ""
    assert cells["r2"]["REPO"][0] == "owner/zeta" and cells["r2"]["JOB"][0] == "build"


def test_views_json_keeps_runner_job_fields_and_adds_the_project_name():
    doc = views_to_dict(_runner_views())
    r1 = next(r for r in doc["runners"] if r["name"] == "r1")
    assert r1["repo"] == "owner/alpha" and r1["project"] == "alpha" and r1["project_key"]
