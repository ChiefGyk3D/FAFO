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


# -- tilde, HOME and cd extraction (#203) -------------------------------------------------------
HOME = "/home/user-a"


def bash_paths(tmp_path, command, home=HOME):
    put(tmp_path, [tool("Bash", command=command)])
    return recent_paths(SID, tmp_path / "projects", 10, NOW, home=home)


def test_tilde_and_home_tokens_expand_with_the_given_home(tmp_path):
    got = bash_paths(tmp_path, "ls ~/src/repo-a && git -C $HOME/src/repo-b log && cat ${HOME}/src/repo-c/x")
    assert got == [f"{HOME}/src/repo-a", f"{HOME}/src/repo-b", f"{HOME}/src/repo-c/x"]


def test_other_users_and_odd_variables_are_not_expanded(tmp_path):
    for cmd in ("ls ~user/x/y", "ls ~root/src", "ls $HOMEX/a/b", "ls $OTHER/a/b", "ls ${HOME}x/a",
                "ls x~/a/b", "ls '~/'"):
        assert bash_paths(tmp_path, cmd) == [], cmd


def test_home_dotdot_is_rejected(tmp_path):
    assert bash_paths(tmp_path, "cat $HOME/../../etc/passwd ~/a/../../x") == []


def test_bad_home_drops_tilde_tokens_only(tmp_path):
    for bad in ("/", "rel/home", "", "/h" + chr(1)):
        assert bash_paths(tmp_path, "ls ~/a/b $HOME/c/d /w/c", home=bad) == ["/w/c"], bad


def test_cd_absolute_or_tilde_resolves_later_relative_tokens(tmp_path):
    got = bash_paths(tmp_path, "cd ~/src/repo-a && ls pkg/mod.py && cat ./docs/x.md")
    assert got == [f"{HOME}/src/repo-a", f"{HOME}/src/repo-a/pkg/mod.py", f"{HOME}/src/repo-a/docs/x.md"]
    got = bash_paths(tmp_path, 'cd "/w/repo-b"; make -C sub/dir')
    assert got == ["/w/repo-b", "/w/repo-b/sub/dir"]


def test_relative_tokens_without_known_cd_are_not_guessed(tmp_path):
    assert bash_paths(tmp_path, "ls pkg/mod.py && cat ./a/b") == []
    assert bash_paths(tmp_path, "cd repo-a && ls pkg/mod.py") == []  # bare relative cd: unknown
    assert bash_paths(tmp_path, "cd $SOMEWHERE/x && ls pkg/mod.py") == []
    assert bash_paths(tmp_path, "cd /w/repo-a && cd .. && ls pkg/mod.py") == ["/w/repo-a"]
    assert bash_paths(tmp_path, "(cd /w/repo-a && true); ls pkg/mod.py") == ["/w/repo-a"]
    assert bash_paths(tmp_path, "cd - && ls pkg/mod.py") == []


def test_relative_dotdot_after_cd_is_rejected(tmp_path):
    assert bash_paths(tmp_path, "cd /w/repo-a && cat ../repo-b/x") == ["/w/repo-a"]


def test_a_relative_cd_after_a_known_cd_stays_under_it(tmp_path):
    got = bash_paths(tmp_path, "cd /w/repo-a && cd sub/dir && ls f/g.py")
    assert got == ["/w/repo-a", "/w/repo-a/sub/dir", "/w/repo-a/sub/dir/f/g.py"]


def test_cd_into_a_symlink_is_lexical_only(tmp_path):
    real = tmp_path / "real-repo"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    got = bash_paths(tmp_path, f"cd {link} && ls pkg/f.py")
    assert got == [str(link), f"{link}/pkg/f.py"]  # never resolved; git decides what the dir is


def test_long_commands_keep_existing_caps(tmp_path):
    cmd = "cd ~/src/repo-a && " + " ".join(f"f{i}/x.py" for i in range(2000))
    assert len(bash_paths(tmp_path, cmd)) <= 8
    assert bash_paths(tmp_path, "x" * 9000 + " ~/src/repo-a/late") == []  # past the 8192 character cap


def test_tilde_paths_attribute_end_to_end(tmp_path):
    a, = real_dirs(tmp_path, "repo-a")
    put(tmp_path, [tool("Bash", command=f"cd ~/src/repo-a && ls pkg/f{i}.py") for i in range(3)])
    paths = recent_paths(SID, tmp_path / "projects", 10, NOW, home=str(tmp_path))
    git = Git({str(a / "pkg"): str(a)})
    assert attribute_from_paths(paths, min_hits=3, min_share=70, git=git) == "repo-a"


# -- reason codes (#203) ---------------------------------------------------------------------
def test_reason_codes(tmp_path):
    a, b = real_dirs(tmp_path, "repo-a", "repo-b")
    git = Git({str(a / "pkg"): str(a), str(b / "pkg"): str(b)})
    why = attribution.attribute_from_paths_why
    pa = [str(a / "pkg" / f"f{i}.py") for i in range(4)]
    pb = [str(b / "pkg" / f"f{i}.py") for i in range(4)]
    assert why([], min_hits=3, min_share=70, git=git) == (None, "no-paths")
    assert why(["/nowhere/x"], min_hits=3, min_share=70, git=git) == (None, "no-repo")
    assert why(pa[:2], min_hits=3, min_share=70, git=git) == (None, "below-min-hits")
    assert why(pa + pb, min_hits=3, min_share=70, git=git) == (None, "split-share")
    assert why(pa, min_hits=3, min_share=70, git=git) == ("repo-a", "attributed")


def test_source_counts_reasons_without_paths(tmp_path):
    a, = real_dirs(tmp_path, "repo-a")
    d = make_dir(tmp_path)
    put(tmp_path, [tool("Edit", file_path=str(a / "pkg" / f"f{i}.py")) for i in range(4)])
    src = source(d, tmp_path, Git({str(a / "pkg"): str(a)}))
    src.collect(ctx())
    first = dict(src.attr_reasons)
    assert first["attributed"] == 1 and first["no-paths"] >= 1  # the others have no transcript
    assert set(first) == {"attributed", "no-paths"}
    src.collect(ctx())
    assert dict(src.attr_reasons) == first  # reset each cycle, not accumulated


def test_doctor_note_shows_reason_codes_only():
    from types import SimpleNamespace

    from fafo.cli import _attr_note
    assert _attr_note(SimpleNamespace(attr_reasons={"no-paths": 2, "attributed": 1})) == (
        "attribution=attributed:1,no-paths:2")
    assert _attr_note(SimpleNamespace(attr_reasons={})) == ""
    assert _attr_note(SimpleNamespace()) == ""
    assert _attr_note(SimpleNamespace(attr_reasons={"/etc/x": 1})) == ""  # an unknown code is never shown


# -- quotes and bare arguments (#203 review) -----------------------------------------------------
def test_single_quotes_keep_tilde_and_home_literal(tmp_path):
    assert bash_paths(tmp_path, "echo '~/src/repo-a' '$HOME/src/repo-b' '${HOME}/src/repo-c'") == []


def test_double_quotes_expand_home_but_not_tilde(tmp_path):
    assert bash_paths(tmp_path, 'ls "$HOME/src/repo-a" "${HOME}/src/repo-b" "~/src/repo-c"') == [
        f"{HOME}/src/repo-a", f"{HOME}/src/repo-b"]


def test_unbalanced_or_unparseable_commands_yield_nothing(tmp_path):
    for cmd in ("ls /w/repo-a 'oops", 'ls /w/repo-a "oops', "cd /w/repo-a && ls 'x"):
        assert bash_paths(tmp_path, cmd) == [], cmd


def test_escapes_and_substitutions_are_not_guessed(tmp_path):
    for cmd in ("ls \\~/a/b", "ls $(pwd)/a/b", "ls `pwd`/a/b", "ls /w/$X/b", "ls /w/${X}/b"):
        assert bash_paths(tmp_path, cmd) == [], cmd


def test_bare_arguments_of_path_commands_resolve_after_cd(tmp_path):
    assert bash_paths(tmp_path, "cd /w/repo && cat README.md") == ["/w/repo", "/w/repo/README.md"]
    assert bash_paths(tmp_path, "cd /w/repo && ls src") == ["/w/repo", "/w/repo/src"]
    assert bash_paths(tmp_path, "cd ~/src/repo-a && head -n 5 notes.txt") == [
        f"{HOME}/src/repo-a", f"{HOME}/src/repo-a/notes.txt"]


def test_command_words_and_options_never_count(tmp_path):
    assert bash_paths(tmp_path, "cd /w/repo && git status") == ["/w/repo"]
    assert bash_paths(tmp_path, "cd /w/repo && python build.py --flag value") == ["/w/repo"]
    assert bash_paths(tmp_path, "cd /w/repo && cat -n README.md") == ["/w/repo", "/w/repo/README.md"]
    assert bash_paths(tmp_path, "cd /w/repo && make -j8 test") == ["/w/repo"]


def test_separators_reset_the_first_word(tmp_path):
    got = bash_paths(tmp_path, "cd /w/repo && ls || cat a.txt; head b.txt | wc c.txt\nrm d.txt")
    assert got == ["/w/repo", "/w/repo/a.txt", "/w/repo/b.txt", "/w/repo/c.txt", "/w/repo/d.txt"][:8]


def test_pattern_arguments_of_grep_and_sed_do_not_count(tmp_path):
    assert bash_paths(tmp_path, "cd /w/repo && grep needle file.py") == ["/w/repo", "/w/repo/file.py"]
    assert bash_paths(tmp_path, "cd /w/repo && sed s-a-b- x.py") == ["/w/repo", "/w/repo/x.py"]


def test_bare_arguments_need_a_known_cd(tmp_path):
    assert bash_paths(tmp_path, "cat README.md") == []
    assert bash_paths(tmp_path, "cd repo-a && cat README.md") == []


def test_redirect_targets_count_only_as_paths(tmp_path):
    assert bash_paths(tmp_path, "cd /w/repo && echo hi > out.txt") == ["/w/repo"]
    assert bash_paths(tmp_path, "cd /w/repo && echo hi > logs/out.txt 2>/dev/null") == [
        "/w/repo", "/w/repo/logs/out.txt", "/dev/null"]
    assert bash_paths(tmp_path, "cd /w/repo && echo hi >> /w/repo/x.log") == ["/w/repo", "/w/repo/x.log"]
