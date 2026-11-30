"""Links from a session to its issue, PR and branch (#192): synthetic data and stub git only."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from claude_helpers import LIVE, FakeProc, StubGit, ctx, make_dir

from fafo import attribution, links, transcript
from fafo.attention import AttentionPolicy, compute_attention
from fafo.model import SNAPSHOT_VERSION, Session, Snapshot, Stamped
from fafo.render.table import format_table
from fafo.render.view import build_views
from fafo.sources.claude import ClaudeSource

SID = "aaaaaaaa-0000-4000-8000-000000000001"  # the session of registry entry 4000
NOW = 1_700_000_500.0
ESC = chr(27)


@pytest.fixture(autouse=True)
def _fresh():
    for mod in (transcript, attribution, links):
        mod.clear_cache()
    yield
    for mod in (transcript, attribution, links):
        mod.clear_cache()


def human(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


def put(tmp_path: Path, lines, sid=SID):
    d = tmp_path / "projects" / "-example-parent"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(f, (NOW - 5, NOW - 5))


# -- parsing ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text, want",
    [
        ("issue: example-org/example-repo#192", "example-org/example-repo#192"),
        ("intro\nIssue:  #7\nmore", "#7"),
        ("  issue: o/r#0192 trailing words", "o/r#192"),
        ("see issue: o/r#5", ""),  # only at the start of a line
        ("issue: o/r#", ""),
        ("issue: o/r#12345678", ""),  # more than 7 digits
        ("issue: o r/x#5", ""),
        ("issue: o/r#5x", ""),
        ("issue: " + ESC + "[31mo/r#5", ""),
        ("", ""),
    ],
)
def test_issue_from_text(text, want):
    assert links.issue_from_text(text) == want


def test_pr_from_text_and_no_mixup():
    assert links.pr_from_text("pr: o/r#222") == "o/r#222"
    assert links.pr_from_text("issue: o/r#222") == ""
    assert links.issue_from_text("pr: o/r#222") == ""


@pytest.mark.parametrize(
    "branch, want",
    [
        ("feat/192-links", "#192"),
        ("issue-192", "#192"),
        ("fix/gh-7_thing", "#7"),
        ("192", "#192"),
        ("main", ""),
        ("release-2024-01", ""),
        ("feat/links-192", ""),
        ("feat/12345678-x", ""),
        ("", ""),
    ],
)
def test_issue_from_branch(branch, want):
    assert links.issue_from_branch(branch) == want


# -- branch from git ------------------------------------------------------------------------
class BranchGit:
    def __init__(self, out):
        self.out, self.calls = out, []

    def run(self, args, cwd, timeout):
        self.calls.append((list(args), cwd, timeout))
        return self.out


def test_branch_of_uses_fixed_argv_and_caches(tmp_path):
    git = BranchGit("feat/192-links")
    assert links.branch_of(str(tmp_path), git, now=lambda: 1.0) == "feat/192-links"
    assert links.branch_of(str(tmp_path), git, now=lambda: 2.0) == "feat/192-links"
    assert len(git.calls) == 1
    args, cwd, timeout = git.calls[0]
    assert args == ["symbolic-ref", "--short", "-q", "HEAD"] and cwd == str(tmp_path)
    assert 0 < timeout <= 5


@pytest.mark.parametrize(
    "out", [None, "", "a b", "x" + ESC + "[0m", "a" * 101, "line\nline", "-rf"]
)
def test_branch_of_fails_closed(tmp_path, out):
    assert links.branch_of(str(tmp_path), BranchGit(out), now=lambda: 1.0) == ""


def test_branch_of_needs_a_real_absolute_directory(tmp_path):
    git = BranchGit("main")
    assert links.branch_of("relative", git, now=lambda: 1.0) == ""
    assert links.branch_of(str(tmp_path / "missing"), git, now=lambda: 1.0) == ""
    assert links.branch_of(None, git, now=lambda: 1.0) == ""
    assert git.calls == []


# -- brief lines in the transcript ----------------------------------------------------------
def test_brief_refs_read_from_human_text(tmp_path):
    put(tmp_path, [human("issue: o/r#192\npr: o/r#222\nDo the thing"), human("go on")])
    assert links.brief_refs(SID, tmp_path / "projects", NOW) == ("o/r#192", "o/r#222")


def test_brief_refs_ignore_tool_output_and_assistant(tmp_path):
    result = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "issue: o/r#9"}]}}
    said = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "issue: o/r#8"}]}}
    put(tmp_path, [json.dumps(result), json.dumps(said)])
    assert links.brief_refs(SID, tmp_path / "projects", NOW) == ("", "")


def test_brief_refs_newest_brief_wins_and_found_ones_are_kept(tmp_path):
    put(tmp_path, [human("issue: o/r#1"), human("issue: o/r#2")])
    assert links.brief_refs(SID, tmp_path / "projects", NOW)[0] == "o/r#2"
    # The brief scrolls out of the 64 KB tail: the last found ref stays.
    put(tmp_path, [human("x" * 900)] * 100)
    assert links.brief_refs(SID, tmp_path / "projects", NOW)[0] == "o/r#2"


def test_brief_refs_bad_input_and_no_transcript(tmp_path):
    bad: Any = None
    assert links.brief_refs(SID, tmp_path / "projects", NOW) == ("", "")
    assert links.brief_refs("../x", tmp_path / "projects", NOW) == ("", "")
    assert links.brief_refs(bad, tmp_path / "projects", NOW) == ("", "")


# -- wiring into the Claude source ----------------------------------------------------------
def source(d, git, **kw):
    from claude_helpers import FakePsutil, StubProcs

    procs = [FakeProc(p) for p in LIVE]
    return ClaudeSource(d, proc_reader=StubProcs(LIVE), psutil_mod=FakePsutil(procs), git=git, **kw)


class FullGit(StubGit):
    def __init__(self, branch):
        super().__init__({})
        self.branch = branch

    def run(self, args, cwd, timeout):
        if args[:2] == ["symbolic-ref", "--short"]:
            return self.branch
        return super().run(args, cwd, timeout)


def test_session_gets_branch_issue_and_pr(tmp_path, monkeypatch):
    monkeypatch.setattr(links, "_usable_dir", lambda p: True)  # the fixture cwds do not exist
    d = make_dir(tmp_path)
    put(tmp_path, [human("issue: o/r#192\npr: o/r#222")])
    got = {s.pid: s for s in source(d, FullGit("feat/192-links")).collect(ctx()).sessions}
    assert got[4000].branch == "feat/192-links"
    assert (got[4000].issue, got[4000].pr) == ("o/r#192", "o/r#222")
    # No transcript: the branch still names the issue.
    assert (got[4001].issue, got[4001].pr) == ("#192", "")


def test_no_branch_no_brief_means_no_link(tmp_path):
    d = make_dir(tmp_path)
    got = {s.pid: s for s in source(d, FullGit(None)).collect(ctx()).sessions}
    assert (got[4000].branch, got[4000].issue, got[4000].pr) == ("", "", "")


# -- attention and display ------------------------------------------------------------------
def sess(pid=1, issue="", pr="", activity="active", agent="claude", src="live", state="busy"):
    return Session(
        pid=pid, agent=agent, session_id=f"sid-{pid}", project=Stamped("proj-a", NOW),
        project_rule="adapter", task="Edit: x.py", state=state, branch="main",
        worktree="/work/example", started=NOW - 600, cpu=1.0, rss=1024, name="alpha",
        address=f"sid-{pid}", project_source=src, activity=activity, issue=issue, pr=pr,
    )


def snap(*sessions):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=list(sessions))


def run(s):
    return compute_attention(s, NOW, AttentionPolicy())


def test_active_work_with_no_issue_is_flagged():
    items = run(snap(sess()))
    assert [i.kind for i in items] == ["no-issue"]
    assert "alpha" in items[0].text and "no issue" in items[0].text


@pytest.mark.parametrize(
    "kw",
    [
        {"issue": "#192"}, {"pr": "o/r#2"}, {"activity": "idle"}, {"activity": "unknown"},
        {"agent": "codex"}, {"src": "folder"}, {"src": "last"}, {"src": "activity"}, {"state": "idle"}, {"state": "waiting"},
        {"pid": 0},
    ],
)
def test_no_issue_flag_only_where_it_is_honest(kw):
    assert run(snap(sess(**kw))) == []


def test_views_and_table_show_the_links():
    views = build_views(snap(sess(issue="o/r#192", pr="o/r#222")), NOW)
    assert (views.sessions[0].link_issue, views.sessions[0].link_pr) == ("o/r#192", "o/r#222")
    out = format_table(views, 160)
    assert "o/r#192" in out and "o/r#222" in out


# -- the snapshot file ----------------------------------------------------------------------
def test_snapshot_roundtrip_and_old_snapshot_defaults(tmp_path):
    from fafo.store import read_snapshot, write_snapshot

    path = tmp_path / "snap.json"
    write_snapshot(path, snap(sess(issue="o/r#192", pr="o/r#222")))
    got = read_snapshot(path)
    assert got is not None and (got.sessions[0].issue, got.sessions[0].pr) == ("o/r#192", "o/r#222")
    doc = json.loads(path.read_text())
    for key in ("issue", "pr"):
        doc["sessions"][0].pop(key, None)
    path.write_text(json.dumps(doc))
    old = read_snapshot(path)
    assert old is not None and (old.sessions[0].issue, old.sessions[0].pr) == ("", "")
    doc["sessions"][0]["issue"] = 5  # a wrong type refuses the file
    path.write_text(json.dumps(doc))
    assert read_snapshot(path) is None


def test_table_without_links_keeps_its_layout():
    views = build_views(snap(sess(issue="", pr="")), NOW)
    assert "LINKS" not in format_table(views, 160)


# -- the no_issue toggle --------------------------------------------------------------------
def test_no_issue_toggle_turns_off_only_that_rule(tmp_path):
    from dataclasses import replace

    from fafo.config import load_config

    off = tmp_path / "off.toml"
    off.write_text("[attention]\nno_issue = false\n", encoding="utf-8")
    assert load_config(off).attention.no_issue is False
    assert load_config(off).attention.enabled is True
    default = tmp_path / "default.toml"
    default.write_text("[attention]\nbusy_minutes = 5\n", encoding="utf-8")
    assert load_config(default).attention.no_issue is True
    stuck = sess(activity="idle", issue="#1")  # busy, flat CPU, old enough: the stuck rule
    s = snap(sess(), replace(stuck, pid=2, session_id="sid-2", started=NOW - 3600))
    pol = load_config(off).attention
    assert {i.kind for i in compute_attention(s, NOW, AttentionPolicy())} == {"stuck", "no-issue"}
    assert [i.kind for i in compute_attention(s, NOW, pol)] == ["stuck"]


@pytest.mark.parametrize("body", ["no_issue = 1", 'no_issue = "no"', "no_issue = 0"])
def test_no_issue_toggle_rejects_non_bool(tmp_path, body):
    from fafo.config import ConfigError, load_config

    p = tmp_path / "c.toml"
    p.write_text(f"[attention]\n{body}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)
