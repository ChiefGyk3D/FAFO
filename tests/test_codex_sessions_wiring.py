"""Codex processes tied to their rollout (#228): rows, projects, registry and config."""

import json
import logging
import os

import psutil
import pytest

from fafo.config import ConfigError, SourceCfg, load_config
from fafo.registry import build
from fafo.source import Ctx
from fafo.sources.codex import CodexSource
from fafo.sources.codex_sessions import CodexSessionsSource, RolloutReader
from tests.test_sources_codex import FakeProc
from tests.test_sources_codex_sessions import FULL, NOW, SID, SID2, done, make, meta, started, turn

REMOTE = "https://example.com/acme/widgets.git"


class CwdProc(FakeProc):
    def __init__(self, *a, cwd=None, cwd_error=None, **kw):
        super().__init__(*a, **kw)
        self._cwd = cwd
        self._cwd_error = cwd_error

    def cwd(self):
        if self._cwd_error is not None:
            raise self._cwd_error
        return self._cwd


class FakeGit:
    """A repo for every directory: top level is the directory itself."""

    def __init__(self, remote=REMOTE):
        self.remote = remote

    def run(self, args, cwd, timeout):
        if args[0] == "rev-parse":
            return cwd
        if args[:2] == ["config", "--local"]:
            return self.remote
        return None


def ctx(now=NOW):
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("t"))


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "work" / "proj-one"
    d.mkdir(parents=True)
    return str(d)


def rollout_lines(cwd, sid=SID):
    return [meta(sid=sid, cwd=cwd), *FULL[1:]]


def source(home, procs, **kw):
    rd = RolloutReader(home)
    rd.refresh(NOW)
    return CodexSource(lister=lambda: list(procs), sessions=rd, git=FakeGit(), **kw)


def test_process_attaches_to_its_project_by_folder(tmp_path, proj):
    make(tmp_path / "home", rollout_lines(proj))
    res = source(tmp_path / "home", [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)]).collect(ctx())
    assert res.procs == [] and len(res.sessions) == 1
    s = res.sessions[0]
    assert (s.agent, s.pid, s.session_id) == ("codex", 50, SID)
    assert s.project.value == "widgets" and s.project_rule == "cwd-git"
    assert (s.model, s.effort, s.tokens, s.state) == ("gpt-test-1", "high", 1300, "idle")
    assert s.context_pct == pytest.approx(21.0) and s.task_started == pytest.approx(NOW - 400)
    assert s.task.startswith("exec_command")


def test_no_matching_rollout_keeps_the_plain_process_row(tmp_path, proj):
    make(tmp_path / "home", rollout_lines("/somewhere/else"))
    res = source(tmp_path / "home", [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)]).collect(ctx())
    assert res.sessions == [] and [p.pid for p in res.procs] == [50]


def test_unreadable_process_folder_keeps_the_plain_row(tmp_path, proj):
    make(tmp_path / "home", rollout_lines(proj))
    err = psutil.AccessDenied(50)
    res = source(tmp_path / "home", [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd_error=err)]).collect(ctx())
    assert res.sessions == [] and len(res.procs) == 1


def test_process_without_a_cwd_method_is_still_a_plain_row(tmp_path, proj):
    make(tmp_path / "home", rollout_lines(proj))
    res = source(tmp_path / "home", [FakeProc(50, 1, ["codex"], started=NOW - 900)]).collect(ctx())
    assert res.sessions == [] and len(res.procs) == 1


def test_helper_host_process_does_not_claim_a_rollout(tmp_path, proj):
    make(tmp_path / "home", rollout_lines(proj))
    procs = [
        CwdProc(49, 1, ["codex-code-mode-host"], started=NOW - 900, cwd=proj),
        CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj),
    ]
    res = source(tmp_path / "home", procs).collect(ctx())
    assert [s.pid for s in res.sessions] == [50] and [p.pid for p in res.procs] == [49]


def test_two_processes_in_one_folder_each_keep_their_own_rollout(tmp_path, proj):
    home = tmp_path / "home"
    make(home, [meta(sid=SID, cwd=proj, ts=NOW - 895), *FULL[1:]], mtime=NOW - 5)  # the OLDER file written last
    make(home, [meta(sid=SID2, cwd=proj, ts=NOW - 795), *FULL[1:]],
         name=f"rollout-2026-12-01T10-05-00-{SID2}.jsonl", mtime=NOW - 20)
    procs = [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj),
             CwdProc(51, 1, ["codex"], started=NOW - 800, cwd=proj)]
    res = source(home, procs).collect(ctx())
    assert {s.pid: s.session_id for s in res.sessions} == {50: SID, 51: SID2}


def test_an_ambiguous_pair_of_processes_stay_plain_rows(tmp_path, proj):
    home = tmp_path / "home"
    make(home, [meta(sid=SID, cwd=proj, ts=NOW - 600), *FULL[1:]], mtime=NOW - 5)
    make(home, [meta(sid=SID2, cwd=proj, ts=NOW - 600), *FULL[1:]],
         name=f"rollout-2026-12-01T10-05-00-{SID2}.jsonl", mtime=NOW - 20)
    procs = [CwdProc(50, 1, ["codex"], started=NOW - 601, cwd=proj),
             CwdProc(51, 1, ["codex"], started=NOW - 601, cwd=proj)]
    res = source(home, procs).collect(ctx())
    assert res.sessions == [] and sorted(p.pid for p in res.procs) == [50, 51]


def test_repo_name_from_rollout_when_the_folder_is_not_a_repo(tmp_path, proj):
    make(tmp_path / "home", rollout_lines(proj))
    rd = RolloutReader(tmp_path / "home")
    rd.refresh(NOW)

    class NoRepo:
        def run(self, args, cwd, timeout):
            return None

    src = CodexSource(lister=lambda: [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)],
                      sessions=rd, git=NoRepo())
    s = src.collect(ctx()).sessions[0]
    assert s.project.value == "widgets" and s.project_rule == "adapter"


def test_hook_record_ties_the_process_by_id_even_in_another_folder(tmp_path, proj):
    home = tmp_path / "home"
    make(home, rollout_lines("/somewhere/else"))
    here = tmp_path / "state" / "codex-here"
    here.mkdir(parents=True, mode=0o700)
    rec = here / "50.json"
    rec.write_text(json.dumps({"session_id": SID, "ppid": 50, "started_at": float(NOW - 890)}))
    os.chmod(rec, 0o600)
    rd = RolloutReader(home)
    rd.refresh(NOW)
    src = CodexSource(lister=lambda: [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)],
                      sessions=rd, git=FakeGit(), here_dir=here)
    res = src.collect(ctx())
    assert [s.session_id for s in res.sessions] == [SID] and res.sessions[0].model == "gpt-test-1"


def test_hostile_rollout_folder_never_becomes_a_project(tmp_path, proj):
    make(tmp_path / "home", [meta(cwd="/work/\x1b[31mred\nline"), turn(), started(), done()])
    res = source(tmp_path / "home", [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)]).collect(ctx())
    assert res.sessions == [] and len(res.procs) == 1


def test_without_a_reader_nothing_changes(proj):
    res = CodexSource(lister=lambda: [CwdProc(50, 1, ["codex"], started=NOW - 900, cwd=proj)]).collect(ctx())
    assert res.sessions == [] and len(res.procs) == 1


# -- registry and config ------------------------------------------------------------------


def cfg_from(tmp_path, text):
    p = tmp_path / "fafo.toml"
    p.write_text(text)
    os.chmod(p, 0o600)
    return load_config(p)


def test_source_is_off_until_configured(tmp_path):
    cfg = cfg_from(tmp_path, "")
    assert cfg.sources["codex_sessions"].enabled is False
    assert "codex_sessions" not in [s.name for s in build(cfg, {}).sources]


def test_registry_links_the_reader_into_the_codex_source(tmp_path):
    cfg = cfg_from(tmp_path, f'[sources.codex_sessions]\ncodex_home = "{tmp_path}"\ntask_labels = "prompt"\n')
    srcs = {s.name: s for s in build(cfg, {}).sources}
    assert isinstance(srcs["codex_sessions"], CodexSessionsSource)
    assert srcs["codex"]._sessions is srcs["codex_sessions"].reader
    assert srcs["codex_sessions"].reader.task_labels == "prompt"


def test_codex_home_falls_back_to_the_environment(tmp_path):
    cfg = cfg_from(tmp_path, "[sources.codex_sessions]\n")
    srcs = {s.name: s for s in build(cfg, {"CODEX_HOME": str(tmp_path)}).sources}
    assert str(srcs["codex_sessions"].reader.codex_home) == str(tmp_path)


def test_codex_stays_unlinked_when_the_session_source_is_off(tmp_path):
    srcs = {s.name: s for s in build(cfg_from(tmp_path, ""), {}).sources}
    assert srcs["codex"]._sessions is None


@pytest.mark.parametrize(
    "line",
    ['task_labels = "loud"', "max_files_per_tick = 0", "max_files_per_tick = 65", "max_files_per_tick = true",
     "max_bytes_per_tick = 10", "recent_s = 1", "recent_s = 999999", 'recent_s = "x"', "bogus = 1"],
)
def test_bad_options_are_refused(tmp_path, line):
    with pytest.raises(ConfigError):
        cfg_from(tmp_path, f"[sources.codex_sessions]\n{line}\n")


def test_good_options_are_kept(tmp_path):
    cfg = cfg_from(
        tmp_path,
        '[sources.codex_sessions]\nmax_files_per_tick = 4\nmax_bytes_per_tick = 1048576\n'
        'recent_s = 600\ntask_labels = "off"\n',
    )
    o = cfg.sources["codex_sessions"].options
    assert (o["max_files_per_tick"], o["max_bytes_per_tick"], o["recent_s"], o["task_labels"]) == (
        4, 1048576, 600, "off")
