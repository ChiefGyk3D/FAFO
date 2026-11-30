"""Attribution from recent activity (#185): synthetic transcripts and stub git only."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from claude_helpers import LIVE, FakeProc, StubGit, ctx, make_dir

from fafo import attribution, transcript
from fafo.attribution import attribute_from_paths
from fafo.config import ConfigError, load_config
from fafo.registry import build_sources
from fafo.render.view import project_label
from fafo.sources.claude import ClaudeSource
from fafo.transcript import recent_paths

SID = "aaaaaaaa-0000-4000-8000-000000000001"  # the session of registry entry 4000
NOW = 1_700_000_500.0


@pytest.fixture(autouse=True)
def _fresh():
    transcript.clear_cache()
    attribution.clear_cache()
    yield
    transcript.clear_cache()
    attribution.clear_cache()


class Git(StubGit):
    """toplevels by directory; optional common dir per toplevel (for worktrees)."""

    def __init__(self, tops, common=None):
        super().__init__(tops)
        self.common = common or {}
        self.calls = 0

    def run(self, args, cwd, timeout):
        self.calls += 1
        if args[:2] == ["rev-parse", "--git-common-dir"]:
            return self.common.get(cwd)
        return super().run(args, cwd, timeout)


def tool(name, **inp):
    block = {"type": "tool_use", "id": "t", "name": name, "input": inp}
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}})


def put(tmp_path: Path, lines, sid=SID):
    d = tmp_path / "projects" / "-example-parent"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(f, (NOW - 5, NOW - 5))


def real_dirs(tmp_path, *names):
    out = []
    for n in names:
        p = tmp_path / "src" / n
        (p / "pkg").mkdir(parents=True)
        out.append(p)
    return out


# -- path extraction -------------------------------------------------------------------------
def test_recent_paths_from_file_tools_and_bash(tmp_path):
    put(tmp_path, [
        tool("Edit", file_path="/w/alpha/a.py"),
        tool("Bash", command="cd /w/beta && make -C /w/beta/sub test"),
        tool("Grep", pattern="needle", path="/w/gamma"),
        tool("Read", file_path="relative/x.py"),
    ])
    got = recent_paths(SID, tmp_path / "projects", 10, NOW)
    assert got == ["/w/gamma", "/w/beta", "/w/beta/sub", "/w/alpha/a.py"]  # newest call first


def test_window_counts_newest_tool_calls(tmp_path):
    put(tmp_path, [tool("Edit", file_path=f"/w/old{i}/f.py") for i in range(5)]
        + [tool("Edit", file_path=f"/w/new{i}/f.py") for i in range(2)])
    got = recent_paths(SID, tmp_path / "projects", 2, NOW)
    assert sorted(got) == ["/w/new0/f.py", "/w/new1/f.py"]


def test_recent_paths_bad_input_and_no_transcript(tmp_path):
    assert recent_paths(SID, tmp_path / "projects", 10, NOW) == []
    put(tmp_path, ["not json", tool("Edit", file_path="/w/\x01bad/f.py"), tool("Edit", file_path=7)])
    assert recent_paths(SID, tmp_path / "projects", 10, NOW) == []
    assert recent_paths("../x", tmp_path / "projects", 10, NOW) == []
    assert recent_paths(SID, tmp_path / "projects", 0, NOW) == []


def test_recent_paths_reads_only_the_tail(tmp_path):
    old = [tool("Edit", file_path="/w/ancient/f.py")] * 3
    filler = [tool("Edit", file_path="/w/fill/" + "x" * 200 + ".py")] * 400
    put(tmp_path, old + filler + [tool("Edit", file_path="/w/tail/f.py")])
    got = recent_paths(SID, tmp_path / "projects", 100000, NOW)
    assert "/w/tail/f.py" in got and "/w/ancient/f.py" not in got


# -- decision --------------------------------------------------------------------------------
def test_dominant_repo_is_attributed(tmp_path):
    a, b = real_dirs(tmp_path, "alpha", "beta")
    git = Git({str(a / "pkg"): str(a), str(b / "pkg"): str(b)})
    paths = [str(a / "pkg" / f"f{i}.py") for i in range(4)] + [str(b / "pkg" / "g.py")]
    assert attribute_from_paths(paths, min_hits=3, min_share=70, git=git) == "alpha"


def test_below_share_or_hits_is_not_guessed(tmp_path):
    a, b = real_dirs(tmp_path, "alpha", "beta")
    git = Git({str(a / "pkg"): str(a), str(b / "pkg"): str(b)})
    split = [str(a / "pkg" / f"f{i}.py") for i in range(3)] + [str(b / "pkg" / f"g{i}.py") for i in range(2)]
    assert attribute_from_paths(split, min_hits=3, min_share=70, git=git) is None  # 60 percent
    few = [str(a / "pkg" / f"f{i}.py") for i in range(2)]
    assert attribute_from_paths(few, min_hits=3, min_share=70, git=git) is None
    assert attribute_from_paths([], min_hits=3, min_share=70, git=git) is None


def test_share_ignores_paths_outside_any_repo(tmp_path):
    (a,) = real_dirs(tmp_path, "alpha")
    git = Git({str(a / "pkg"): str(a)})
    paths = [str(a / "pkg" / f"f{i}.py") for i in range(3)] + [str(tmp_path / "scratch" / "x.txt")]
    assert attribute_from_paths(paths, min_hits=3, min_share=70, git=git) == "alpha"


def test_worktree_maps_back_to_repo_name(tmp_path):
    (a,) = real_dirs(tmp_path, "alpha")
    wt = tmp_path / "dev" / "wt" / "task9"
    (wt / "pkg").mkdir(parents=True)
    git = Git({str(wt / "pkg"): str(wt)}, common={str(wt): str(a / ".git")})
    paths = [str(wt / "pkg" / f"f{i}.py") for i in range(3)]
    assert attribute_from_paths(paths, min_hits=3, min_share=70, git=git) == "alpha"


def test_missing_leaf_walks_up_to_existing_dir(tmp_path):
    (a,) = real_dirs(tmp_path, "alpha")
    git = Git({str(a / "pkg"): str(a)})
    paths = [str(a / "pkg" / "gone" / f"f{i}.py") for i in range(3)]
    assert attribute_from_paths(paths, min_hits=3, min_share=70, git=git) == "alpha"


def test_toplevel_reuse_limits_git_calls(tmp_path):
    (a,) = real_dirs(tmp_path, "alpha")
    git = Git({str(a): str(a)})
    paths = [str(a / "pkg" / f"f{i}.py") for i in range(20)]
    attribute_from_paths(paths, min_hits=3, min_share=70, git=git)
    assert git.calls <= 6


# -- wiring ----------------------------------------------------------------------------------
def source(d, tmp_path, git, **kw):
    procs = [FakeProc(p) for p in LIVE]
    from claude_helpers import FakePsutil, StubProcs
    return ClaudeSource(d, proc_reader=StubProcs(LIVE), psutil_mod=FakePsutil(procs), git=git, **kw)


def test_session_gets_activity_project_and_source(tmp_path):
    a, = real_dirs(tmp_path, "alpha")
    d = make_dir(tmp_path)
    put(tmp_path, [tool("Edit", file_path=str(a / "pkg" / f"f{i}.py")) for i in range(4)])
    git = Git({str(a / "pkg"): str(a)})
    got = {s.pid: s for s in source(d, tmp_path, git).collect(ctx()).sessions}
    assert got[4000].project.value == "alpha"
    assert got[4000].project_source == "activity"
    assert got[4001].project_source == "folder"  # no transcript: nothing guessed


def test_off_when_window_zero_or_not_dominant(tmp_path):
    a, b = real_dirs(tmp_path, "alpha", "beta")
    d = make_dir(tmp_path)
    git = Git({str(a / "pkg"): str(a), str(b / "pkg"): str(b)})
    put(tmp_path, [tool("Edit", file_path=str(a / "pkg" / "f.py")), tool("Edit", file_path=str(b / "pkg" / "g.py"))] * 3)
    assert {s.pid: s for s in source(d, tmp_path, git).collect(ctx()).sessions}[4000].project_source == "folder"
    put(tmp_path, [tool("Edit", file_path=str(a / "pkg" / f"f{i}.py")) for i in range(4)])
    off = source(d, tmp_path, git, attribution_window=0)
    assert {s.pid: s for s in off.collect(ctx()).sessions}[4000].project_source == "folder"


def test_label_marks_activity_source():
    assert project_label("alpha", "activity") == "alpha (from activity)"
    assert len(project_label("x" * 200, "activity")) <= 64
    assert project_label("alpha", "live") == "alpha"


def test_paths_never_logged(tmp_path, caplog):
    import logging
    a, = real_dirs(tmp_path, "alpha-unique-name")
    d = make_dir(tmp_path)
    put(tmp_path, [tool("Edit", file_path=str(a / "pkg" / f"f{i}.py")) for i in range(4)])
    caplog.set_level(logging.DEBUG)
    source(d, tmp_path, Git({str(a / "pkg"): str(a)})).collect(ctx())
    assert "pkg" not in caplog.text


# -- config ----------------------------------------------------------------------------------
def cfg(tmp_path, body):
    p = tmp_path / "fafo.toml"
    p.write_text("[sources.claude]\n" + body, encoding="utf-8")
    return load_config(p)


def test_config_options_reach_the_source(tmp_path):
    c = cfg(tmp_path, "attribution_window = 12\nattribution_min_hits = 5\nattribution_min_share = 80\n")
    src = {s.name: s for s in build_sources(c, {})}["claude"]
    assert (src.attr_window, src.attr_min_hits, src.attr_min_share) == (12, 5, 80)
    src = {s.name: s for s in build_sources(cfg(tmp_path, ""), {})}["claude"]
    assert (src.attr_window, src.attr_min_hits, src.attr_min_share) == (40, 3, 70)


@pytest.mark.parametrize("body", [
    "attribution_window = -1", 'attribution_window = "x"', "attribution_window = true",
    "attribution_window = 5000", "attribution_min_hits = 0", "attribution_min_share = 40",
    "attribution_min_share = 101", "attribution_min_share = 70.5",
])
def test_bad_options_are_config_errors(tmp_path, body):
    with pytest.raises(ConfigError) as ei:
        cfg(tmp_path, body + "\n")
    assert "sources.claude.attribution_" in str(ei.value)
