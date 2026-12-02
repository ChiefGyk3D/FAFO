"""Codex rollout reader (#228): fields, matching, and hostile-file guards.

Every fixture is hand made with invented values; no real rollout content is used. Every guard test
below goes red when its guard is reverted (see the review notes in the commit).
"""

import json
import logging
import os
import stat
from pathlib import Path

import pytest

from fafo.config import SourceCfg
from fafo.source import Ctx
from fafo.sources import codex_sessions as cs
from fafo.sources.codex_sessions import CodexSessionsSource, RolloutReader

NOW = 1_800_000_000.0
SID = "0199aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SID2 = "0199aaaa-bbbb-cccc-dddd-ffffffffffff"
CWD = "/work/proj-one"
CANARY = "tok" + "-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def ctx(now=NOW):
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("fafo.test.cs"))


def iso(epoch):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def meta(sid=SID, cwd=CWD, repo="https://example.com/acme/widgets.git", ts=NOW - 600):
    return json.dumps(
        {
            "timestamp": iso(ts),
            "type": "session_meta",
            "payload": {
                "id": sid, "cwd": cwd, "timestamp": iso(ts), "source": "cli",
                "git": {"repository_url": repo, "branch": "main"},
            },
        }
    )


def turn(model="gpt-test-1", effort="high"):
    return json.dumps({"timestamp": iso(NOW - 500), "type": "turn_context",
                       "payload": {"model": model, "effort": effort, "cwd": CWD}})


def ev(kind, ts=NOW - 400, **payload):
    return json.dumps({"timestamp": iso(ts), "type": "event_msg", "payload": {"type": kind, **payload}})


def started(ts=NOW - 400):
    return ev("task_started", ts, started_at=int(ts), model_context_window=200000)


def done(ts=NOW - 100):
    return ev("task_complete", ts, completed_at=int(ts))


def usage(i=1000, c=200, o=300, r=50, total=None):
    return {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o,
            "reasoning_output_tokens": r, "total_tokens": i + o if total is None else total}


def tokens(total=None, last=None, window=200000, ts=NOW - 300):
    return ev("token_count", ts, info={
        "total_token_usage": total or usage(), "last_token_usage": last or usage(i=40000, o=2000),
        "model_context_window": window})


def tool(name="exec_command", args=None, ts=NOW - 200):
    return json.dumps({"timestamp": iso(ts), "type": "response_item",
                       "payload": {"type": "function_call", "name": name,
                                   "arguments": json.dumps(args or {"command": ["git", "status"]})}})


def prompt(text, ts=NOW - 450):
    return ev("user_message", ts, message=text)


def make(home, lines, name=f"rollout-2026-12-01T10-00-00-{SID}.jsonl", day="2026/12/01", mtime=NOW - 5):
    path = Path(home) / "sessions" / day / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def reader(home, **kw):
    kw.setdefault("task_labels", "activity")
    return RolloutReader(Path(home), **kw)


def match(rd, now=NOW, sid=SID, cwd=CWD, started=NOW - 605, taken=None):
    rd.refresh(now)
    return rd.match(sid, cwd, started, now, taken if taken is not None else set())


FULL = [meta(), turn(), prompt("fix the widget"), started(), tool(), tokens(), done()]


def test_fields_from_a_full_rollout(tmp_path):
    make(tmp_path, FULL)
    info = match(reader(tmp_path))
    assert info is not None
    assert info.session_id == SID and info.cwd == CWD and info.repo == "widgets"
    assert info.model == "gpt-test-1" and info.effort == "high"
    assert info.tokens == 1300  # input + output of the running total
    assert info.state == "idle"  # task_complete came last
    assert info.task_started == pytest.approx(NOW - 400)
    assert info.ctx_pct == pytest.approx(21.0)  # (40000 + 2000) / 200000
    assert info.task.startswith("exec_command: git")


def test_running_task_is_busy(tmp_path):
    make(tmp_path, [meta(), turn(), started(), tokens()])
    assert match(reader(tmp_path)).state == "busy"


def test_prompt_mode_label_is_masked_and_activity_mode_never_shows_it(tmp_path):
    secret = f"fix it, the password is {CANARY}"
    make(tmp_path, [meta(), turn(), prompt(secret), started(), tool()])
    assert CANARY not in match(reader(tmp_path, task_labels="prompt")).task
    info = match(reader(tmp_path, task_labels="activity"))
    assert "fix it" not in info.task and CANARY not in info.task
    assert match(reader(tmp_path, task_labels="off")).task == ""


def test_match_by_cwd_when_no_session_id(tmp_path):
    make(tmp_path, FULL)
    rd = reader(tmp_path)
    assert match(rd, sid=None).session_id == SID
    assert match(rd, sid=None, cwd="/work/other") is None


def test_cwd_match_needs_a_recent_rollout_written_after_process_start(tmp_path):
    make(tmp_path, FULL, mtime=NOW - 100000)  # stale, though the process is older still
    assert match(reader(tmp_path, recent_s=3600), sid=None, started=NOW - 200000) is None
    make(tmp_path, FULL, mtime=NOW - 2000)  # recent enough, but written before the process began
    assert match(reader(tmp_path), sid=None, started=NOW - 100) is None


def test_a_long_running_process_does_not_take_a_rollout_created_much_later(tmp_path):
    # An old process with no hook id, and one fresh rollout in its folder that another session
    # created hours after the process began: that rollout is not the process's own.
    make(tmp_path, [meta(ts=NOW - 600), turn(), started()], mtime=NOW - 5)
    assert match(reader(tmp_path), sid=None, started=NOW - 6 * 3600) is None


def test_a_rollout_created_seconds_after_the_process_start_still_matches(tmp_path):
    make(tmp_path, [meta(ts=NOW - 600), turn(), started()], mtime=NOW - 5)
    assert match(reader(tmp_path), sid=None, started=NOW - 605).session_id == SID


def test_a_rollout_without_a_created_time_never_matches_by_folder(tmp_path):
    first = json.loads(meta())
    del first["timestamp"]  # the first line has no time of its own
    make(tmp_path, [json.dumps(first), turn(), started()], mtime=NOW - 5)
    assert match(reader(tmp_path), sid=None, started=NOW - 605) is None


def _pair_home(tmp_path, t1, t2, *, cwd=CWD):
    """Two rollouts in one folder, created at t1 and t2."""
    make(tmp_path, [meta(ts=t1, cwd=cwd), turn(), started()], mtime=NOW - 20)
    make(tmp_path, [meta(sid=SID2, ts=t2, cwd=cwd), turn(), started()],
         name=f"rollout-2026-12-01T10-05-00-{SID2}.jsonl", mtime=NOW - 5)
    rd = reader(tmp_path)
    rd.refresh(NOW)
    return rd


def test_two_processes_in_one_folder_each_get_their_own_rollout(tmp_path):
    # SID created at NOW-800, SID2 at NOW-300. The older process (pid order first) started at
    # NOW-810; the newer one at NOW-310. The newest-first greedy pick gave SID2 to the older one.
    rd = _pair_home(tmp_path, NOW - 800, NOW - 300)
    got = rd.assign([(1, None, CWD, NOW - 810), (2, None, CWD, NOW - 310)], NOW)
    assert got[1].session_id == SID and got[2].session_id == SID2


def test_assignment_does_not_depend_on_request_order(tmp_path):
    rd = _pair_home(tmp_path, NOW - 800, NOW - 300)
    got = rd.assign([(2, None, CWD, NOW - 310), (1, None, CWD, NOW - 810)], NOW)
    assert got[1].session_id == SID and got[2].session_id == SID2


def test_an_ambiguous_assignment_gives_plain_rows_not_wrong_ones(tmp_path):
    rd = _pair_home(tmp_path, NOW - 600, NOW - 600)  # both rollouts created at the same second
    got = rd.assign([(1, None, CWD, NOW - 601), (2, None, CWD, NOW - 601)], NOW)
    assert got == {}


def test_an_ambiguous_pair_does_not_leave_a_false_match_for_the_remainder(tmp_path):
    # Processes at T-100 and T-90, rollouts created at T-94 and T. Process 2 and rollout 1 are the
    # closest pair (gap 4) but process 1 ties with it (gap 6), so neither process nor rollout 1
    # may be used: rollout 2 must not go to process 1 (a 100 second gap) as the "remainder".
    t = NOW - 300
    rd = _pair_home(tmp_path, t - 94, t)
    got = rd.assign([(1, None, CWD, t - 100), (2, None, CWD, t - 90)], NOW)
    assert got == {}
    got = rd.assign([(2, None, CWD, t - 90), (1, None, CWD, t - 100)], NOW)
    assert got == {}


def test_one_process_two_close_rollouts_is_ambiguous_but_a_clear_one_matches(tmp_path):
    rd = _pair_home(tmp_path, NOW - 601, NOW - 600)
    assert rd.assign([(1, None, CWD, NOW - 600)], NOW) == {}
    rd = _pair_home(tmp_path, NOW - 800, NOW - 300)
    assert rd.assign([(1, None, CWD, NOW - 301)], NOW)[1].session_id == SID2


def test_a_hook_id_request_keeps_its_rollout_from_a_folder_request(tmp_path):
    rd = _pair_home(tmp_path, NOW - 800, NOW - 790)
    got = rd.assign([(1, None, CWD, NOW - 795), (2, SID, "/elsewhere", NOW - 800)], NOW)
    assert got[2].session_id == SID  # by id
    assert got[1].session_id == SID2  # SID is taken, so the folder request takes the other


def test_a_taken_rollout_is_skipped(tmp_path):
    rd = _pair_home(tmp_path, NOW - 800, NOW - 770)
    first = rd.match(None, CWD, NOW - 770, NOW, set())
    assert first.session_id == SID2
    other = rd.match(None, CWD, NOW - 770, NOW, {first.key})
    assert other.session_id == SID


def _dup(tmp_path, *, ts, mtime, name):
    make(tmp_path, [meta(ts=ts), turn(), started()], name=name, day="2026/12/01", mtime=mtime)


GENUINE = f"rollout-2026-12-01T10-00-00-{SID}.jsonl"
OTHER = f"rollout-2026-12-01T10-30-00-{SID}.jsonl"


def test_a_hook_id_match_needs_a_rollout_created_near_the_process_start(tmp_path):
    for ts in (NOW - 605 - 3600, NOW + 3600):  # far before the start, and in the future
        for p in tmp_path.glob("**/*.jsonl"):
            p.unlink()
        _dup(tmp_path, ts=ts, mtime=NOW - 5, name=GENUINE)
        assert match(reader(tmp_path)) is None


def test_a_hook_id_match_needs_a_created_time(tmp_path):
    first = json.loads(meta())
    del first["timestamp"]
    make(tmp_path, [json.dumps(first), turn(), started()], mtime=NOW - 5)
    assert match(reader(tmp_path)) is None


def test_a_hook_id_match_needs_a_recent_rollout(tmp_path):
    _dup(tmp_path, ts=NOW - 600, mtime=NOW - 100_000, name=GENUINE)
    assert match(reader(tmp_path)) is None
    for p in tmp_path.glob("**/*.jsonl"):
        p.unlink()
    _dup(tmp_path, ts=NOW - 600, mtime=NOW + 5_000, name=GENUINE)  # written in the future
    assert match(reader(tmp_path)) is None


def test_a_stale_duplicate_of_the_hook_id_does_not_win_by_mtime(tmp_path):
    _dup(tmp_path, ts=NOW - 600, mtime=NOW - 20, name=GENUINE)
    _dup(tmp_path, ts=NOW - 90_000, mtime=NOW - 5, name=OTHER)  # newer mtime, created long ago
    assert match(reader(tmp_path)).key.endswith(GENUINE)


def test_two_plausible_rollouts_with_one_hook_id_give_a_plain_row(tmp_path):
    _dup(tmp_path, ts=NOW - 600, mtime=NOW - 20, name=GENUINE)
    _dup(tmp_path, ts=NOW - 590, mtime=NOW - 5, name=OTHER)
    rd = reader(tmp_path)
    assert match(rd) is None
    assert rd.assign([(1, SID, CWD, NOW - 605)], NOW) == {}


def test_a_duplicate_stays_ambiguous_when_one_copy_is_already_taken(tmp_path):
    _dup(tmp_path, ts=NOW - 600, mtime=NOW - 20, name=GENUINE)
    _dup(tmp_path, ts=NOW - 590, mtime=NOW - 5, name=OTHER)
    rd = reader(tmp_path)
    rd.refresh(NOW)
    taken = {i.key for i in rd._infos.values() if i.key.endswith(OTHER)}
    assert rd.match(SID, CWD, NOW - 605, NOW, taken) is None


def test_a_single_genuine_hook_match_still_works(tmp_path):
    _dup(tmp_path, ts=NOW - 600, mtime=NOW - 5, name=GENUINE)
    assert match(reader(tmp_path)).session_id == SID


def test_match_by_session_id_ignores_cwd(tmp_path):
    make(tmp_path, FULL)
    assert match(reader(tmp_path), cwd="/somewhere/else").session_id == SID


def test_incremental_read_follows_a_growing_file(tmp_path):
    path = make(tmp_path, [meta(), turn(), started()])
    rd = reader(tmp_path)
    assert match(rd).state == "busy"
    with open(path, "a") as f:
        f.write(tokens(total=usage(i=5000, o=500)) + "\n" + done() + "\n")
    os.utime(path, (NOW - 1, NOW - 1))
    info = match(rd)
    assert info.state == "idle" and info.tokens == 5500


def test_unchanged_file_is_not_read_again(tmp_path, monkeypatch):
    path = make(tmp_path, FULL)
    with open(path, "a") as f:
        f.write('{"type":"event_msg","payl')  # a half written line stays unread, so offset < size
    os.utime(path, (NOW - 5, NOW - 5))
    rd = reader(tmp_path)
    match(rd)
    calls = []
    real = os.pread
    monkeypatch.setattr(cs.os, "pread", lambda *a: calls.append(a) or real(*a))
    rd.refresh(NOW)
    assert calls == []


def test_truncated_last_line_is_ignored_then_completed(tmp_path):
    path = make(tmp_path, [meta(), turn(), started()])
    rd = reader(tmp_path)
    line = done()
    with open(path, "a") as f:
        f.write(line[: len(line) // 2])  # a half written line: no newline yet
    os.utime(path, (NOW - 3, NOW - 3))
    assert match(rd).state == "busy"
    with open(path, "a") as f:
        f.write(line[len(line) // 2:] + "\n")
    os.utime(path, (NOW - 2, NOW - 2))
    assert match(rd).state == "idle"


def test_token_total_going_down_never_lowers_the_figure(tmp_path):
    make(tmp_path, [meta(), turn(), tokens(total=usage(i=9000, o=1000)), tokens(total=usage(i=10, o=5))])
    assert match(reader(tmp_path)).tokens == 10000


def test_oversize_line_is_skipped_not_parsed(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "MAX_LINE", 2000)
    big = json.dumps({"type": "event_msg", "timestamp": iso(NOW), "payload": {
        "type": "token_count", "pad": "x" * 5000, "info": {"total_token_usage": usage(i=777, o=0)}}})
    make(tmp_path, [meta(), turn(), big, started()])
    info = match(reader(tmp_path))
    assert info is not None and info.tokens is None and info.state == "busy"


def test_oversize_file_is_refused(tmp_path, monkeypatch):
    make(tmp_path, FULL)
    monkeypatch.setattr(cs, "MAX_FILE_BYTES", 100)
    assert match(reader(tmp_path)) is None


def test_duplicate_keys_refuse_the_line(tmp_path):
    dup = '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":' \
          '{"input_tokens":1,"output_tokens":1,"total_tokens":2,"total_tokens":999999}}}}'
    make(tmp_path, [meta(), turn(), dup])
    assert match(reader(tmp_path)).tokens is None


def test_nan_and_infinity_refuse_the_whole_line(tmp_path):
    ok = (
        '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":'
        '{"input_tokens":1000,"output_tokens":300}},"extra":%s}}'
    )
    make(tmp_path, [meta(), turn(), ok % "1"])
    assert match(reader(tmp_path)).tokens == 1300
    for bad in ("NaN", "Infinity", "-Infinity"):
        make(tmp_path, [meta(), turn(), ok % bad])
        assert match(reader(tmp_path)).tokens is None  # valid numbers on a refused line are not used


def test_deep_nesting_is_refused(tmp_path):
    deep = (
        '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":'
        '{"input_tokens":777,"output_tokens":0}},"x":' + "[" * 200 + "]" * 200 + "}}"
    )
    make(tmp_path, [meta(), turn(), deep, started()])
    info = match(reader(tmp_path))
    assert info.tokens is None and info.state == "busy"  # the deep line was skipped; the rest read


@pytest.mark.parametrize(
    "total",
    [
        {"input_tokens": True, "output_tokens": 5},
        {"input_tokens": 10, "output_tokens": 10**30},
        {"input_tokens": "5", "output_tokens": 1},
        {"input_tokens": -1, "output_tokens": 1},
        {"input_tokens": 1.5, "output_tokens": 1},
        {"input_tokens": 5},
    ],
)
def test_numbers_are_checked_bools_and_huge_ints_read_as_missing(tmp_path, total):
    make(tmp_path, [meta(), turn(), tokens(total=total)])
    assert match(reader(tmp_path)).tokens is None


def test_byte_budget_limits_a_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "MAX_LINE", 400)
    body = [ev("agent_message", NOW - 450, message="y" * 60) for _ in range(12)]
    for n, sid in enumerate((SID, SID2)):
        make(tmp_path, [meta(sid=sid), turn(), *body, started()],
             name=f"rollout-2026-12-01T10-0{n}-00-{sid}.jsonl", mtime=NOW - 10 + n)
    rd = reader(tmp_path, max_bytes=500)
    rd.refresh(NOW)
    assert len(rd._infos) == 1  # one pass could not reach the second file
    for _ in range(30):
        rd.refresh(NOW)
    assert len(rd._infos) == 2 and all(i.state == "busy" for i in rd._infos.values())


@pytest.mark.parametrize("max_bytes", [1, 500, 700, 1500])
def test_a_pass_never_reads_more_than_the_byte_budget(tmp_path, monkeypatch, max_bytes):
    monkeypatch.setattr(cs, "MAX_LINE", 400)
    monkeypatch.setattr(cs, "TAIL_BYTES", 300)
    monkeypatch.setattr(cs, "HEAD_SCAN", 200)
    filler = [ev("agent_message", NOW - 450, message="x" * 60) for _ in range(40)]
    for n, sid in enumerate((SID, SID2)):
        make(tmp_path, [meta(sid=sid), turn(), started(), *filler, tokens(), done()],
             name=f"rollout-2026-12-01T10-0{n}-00-{sid}.jsonl", mtime=NOW - 10 + n)
    got = []
    real = os.pread

    def spy(fd, n, off):
        data = real(fd, n, off)
        got.append(len(data))
        return data

    monkeypatch.setattr(os, "pread", spy)
    rd = reader(tmp_path, max_bytes=max_bytes)
    for _ in range(40):
        got.clear()
        rd.refresh(NOW)
        assert sum(got) <= rd._max_bytes  # the pass cap (never below one maximal line)
    assert max_bytes < 1000 or len(rd._infos) == 2  # a roomy budget still gets everything read


def test_long_file_is_read_from_its_head_and_tail_only(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "TAIL_BYTES", 3000)
    monkeypatch.setattr(cs, "HEAD_SCAN", 1500)
    filler = [ev("agent_message", NOW - 450, message="x" * 90) for _ in range(300)]
    path = make(tmp_path, [meta(), turn(model="early-model"), started(), *filler, tokens(), done()])
    reads = []
    real = os.pread

    def spy(fd, n, off):
        data = real(fd, n, off)
        reads.append(len(data))
        return data

    monkeypatch.setattr(cs.os, "pread", spy)
    info = match(reader(tmp_path))
    assert info.tokens == 1300 and info.state == "idle"
    assert info.model == "early-model"  # named in the first lines, far before the tail window
    assert sum(reads) < 14000 < path.stat().st_size  # the head blocks and the tail, not the file


def test_a_model_named_between_head_and_tail_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "TAIL_BYTES", 3000)
    monkeypatch.setattr(cs, "HEAD_SCAN", 1500)
    filler = [ev("agent_message", NOW - 450, message="x" * 90) for _ in range(150)]
    make(tmp_path, [meta(), *filler, turn(model="middle-model"), *filler, tokens(), done()])
    assert match(reader(tmp_path)).model == ""  # bounded: the middle of a long file is never read


def test_rewritten_or_replaced_file_starts_over(tmp_path):
    path = make(tmp_path, [meta(), turn(model="old-model"), tokens(total=usage(i=9000, o=1000)), started()])
    rd = reader(tmp_path)
    assert match(rd).tokens == 10000
    path.unlink()
    make(tmp_path, [meta(), turn(model="new-model")])  # a new, shorter file under the same name
    info = match(rd)
    assert info.model == "new-model" and info.tokens is None and info.state == "unknown"


def test_symlinked_rollout_is_never_followed(tmp_path):
    real = tmp_path / "elsewhere.jsonl"
    real.write_text("\n".join(FULL) + "\n")
    link = tmp_path / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{SID}.jsonl"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    assert match(reader(tmp_path)) is None


def test_symlinked_day_directory_is_never_followed(tmp_path):
    real = tmp_path / "realday"
    real.mkdir()
    (real / f"rollout-2026-12-01T10-00-00-{SID}.jsonl").write_text("\n".join(FULL) + "\n")
    month = tmp_path / "sessions" / "2026" / "12"
    month.mkdir(parents=True)
    (month / "01").symlink_to(real)
    assert match(reader(tmp_path)) is None


def _walk_returns(monkeypatch, name):
    """The walk reports this file although it is not a plain file by the time it is opened: a swap
    between the directory scan and the open. The open itself must refuse it."""
    monkeypatch.setattr(cs, "_walk_newest", lambda root, limit: [(("2026", "12", "01"), name)])


def test_symlink_swapped_in_after_the_scan_is_refused_at_open(tmp_path, monkeypatch):
    real = tmp_path / "elsewhere.jsonl"
    real.write_text("\n".join(FULL) + "\n")
    day = tmp_path / "sessions" / "2026" / "12" / "01"
    day.mkdir(parents=True)
    name = f"rollout-2026-12-01T10-00-00-{SID}.jsonl"
    (day / name).symlink_to(real)
    _walk_returns(monkeypatch, name)
    assert match(reader(tmp_path)) is None


def test_directory_swapped_in_after_the_scan_is_never_read(tmp_path, monkeypatch):
    day = tmp_path / "sessions" / "2026" / "12" / "01"
    name = f"rollout-2026-12-01T10-00-00-{SID}.jsonl"
    (day / name).mkdir(parents=True)
    _walk_returns(monkeypatch, name)
    preads = []
    real = os.pread
    monkeypatch.setattr(cs.os, "pread", lambda *a: preads.append(a) or real(*a))
    assert match(reader(tmp_path)) is None and preads == []  # refused on the descriptor, not read


def test_fifo_swapped_in_after_the_scan_does_not_hang_the_open(tmp_path, monkeypatch):
    import threading

    day = tmp_path / "sessions" / "2026" / "12" / "01"
    day.mkdir(parents=True)
    name = f"rollout-2026-12-01T10-00-00-{SID}.jsonl"
    os.mkfifo(day / name)
    _walk_returns(monkeypatch, name)
    out = []
    t = threading.Thread(target=lambda: out.append(match(reader(tmp_path))), daemon=True)
    t.start()
    t.join(3)
    if t.is_alive():  # unblock the stuck open so the test process can end
        fd = os.open(day / name, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        t.join(3)
        pytest.fail("the open of a FIFO blocked")
    assert out == [None]


def test_fifo_named_like_a_rollout_does_not_hang(tmp_path):
    p = tmp_path / "sessions" / "2026" / "12" / "01"
    p.mkdir(parents=True)
    os.mkfifo(p / f"rollout-2026-12-01T10-00-00-{SID}.jsonl")
    assert match(reader(tmp_path)) is None


def test_file_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    make(tmp_path, FULL)
    monkeypatch.setattr(cs, "_euid", lambda: os.geteuid() + 1)
    assert match(reader(tmp_path)) is None


def test_missing_home_is_absent_not_an_error(tmp_path):
    src = CodexSessionsSource(reader(tmp_path / "nope"))
    assert src.collect(ctx()).status == "absent"


def test_source_reports_ok_and_feeds_usage_totals(tmp_path):
    make(tmp_path, FULL)
    src = CodexSessionsSource(reader(tmp_path))
    assert src.collect(ctx()).status is None
    totals = src.usage_totals(NOW)
    assert totals == [(SID, (800, 300, 200, 0))]  # uncached input, output, cached read, cache new


def test_usage_totals_leave_out_a_stale_rollout(tmp_path):
    make(tmp_path, FULL, mtime=NOW - 60 * 86400)
    rd = reader(tmp_path, recent_s=3600)
    rd.refresh(NOW)
    assert rd.usage_totals(NOW) == []
    make(tmp_path, FULL, mtime=NOW - 100)
    rd.refresh(NOW)
    assert [s for s, _t in rd.usage_totals(NOW)] == [SID]


def test_usage_totals_leave_out_a_rollout_from_the_future(tmp_path):
    make(tmp_path, FULL, mtime=NOW + 10**7)
    rd = reader(tmp_path)
    rd.refresh(NOW)
    assert rd.usage_totals(NOW) == []


def _two_totals(tmp_path, first, second):
    path = make(tmp_path, [meta(), turn(), started(), tokens(total=first)])
    rd = reader(tmp_path)
    rd.refresh(NOW)
    with open(path, "a") as f:
        f.write(tokens(total=second) + "\n")
    os.utime(path, (NOW - 1, NOW - 1))
    rd.refresh(NOW)
    return rd.usage_totals(NOW)[0][1]


def test_a_total_where_input_falls_but_the_sum_rises_is_not_believed(tmp_path):
    first = usage(i=1000, c=0, o=100)
    got = _two_totals(tmp_path, first, usage(i=900, c=0, o=400))  # sum 1300 > 1100, input fell
    assert got == (1000, 100, 0, 0)


def test_a_total_where_output_falls_but_the_sum_rises_is_not_believed(tmp_path):
    first = usage(i=1000, c=0, o=500)
    got = _two_totals(tmp_path, first, usage(i=2000, c=0, o=100))
    assert got == (1000, 500, 0, 0)


def test_a_total_where_both_rise_is_believed(tmp_path):
    got = _two_totals(tmp_path, usage(i=1000, c=0, o=100), usage(i=1500, c=0, o=150))
    assert got == (1500, 150, 0, 0)


@pytest.mark.parametrize(
    "cwd",
    ["relative/dir", "/work/a\nb", "/work/\x1b[31mred", "/work/\x00nul", "/" + "a" * 5000, 7, None, "", "/work/a" + chr(0x2028) + "b", "/work/a" + chr(0x200B) + "b"],
)
def test_hostile_cwd_never_matches_or_reaches_output(tmp_path, cwd):
    make(tmp_path, [meta(cwd=cwd), turn(), started()])
    rd = reader(tmp_path)
    rd.refresh(NOW)
    got = rd.match(SID, "/work/proj-one", NOW - 605, NOW, set())
    assert got is None or got.cwd == ""  # an unusable cwd is dropped, the row can still match by id
    assert rd.match(None, str(cwd) if isinstance(cwd, str) else "/x", NOW - 605, NOW, set()) is None


def test_hostile_strings_in_model_effort_and_label_are_cleaned(tmp_path):
    esc = "\x1b]0;pwn\x07"
    make(tmp_path, [meta(), turn(model=esc + "m", effort="hi\ngh"), started(),
                    tool(name=esc + "evil", args={"command": [esc + "x"]})])
    info = match(reader(tmp_path))
    for text in (info.model, info.effort, info.task):
        assert "\x1b" not in text and "\x07" not in text and "\n" not in text
    assert info.task == ""  # a tool name that is not a plain word gives no label at all


def test_nothing_is_logged(tmp_path, caplog):
    make(tmp_path, FULL)
    caplog.set_level(logging.DEBUG)
    match(reader(tmp_path))
    CodexSessionsSource(reader(tmp_path)).collect(ctx())
    text = caplog.text
    assert str(tmp_path) not in text and "fix the widget" not in text and SID not in text


def test_per_tick_file_cap(tmp_path):
    for n in range(5):
        sid = f"0199aaaa-bbbb-cccc-dddd-00000000000{n}"
        make(tmp_path, [meta(sid=sid), turn()], name=f"rollout-2026-12-01T10-0{n}-00-{sid}.jsonl",
             mtime=NOW - 10 + n)
    rd = reader(tmp_path, max_files=2)
    rd.refresh(NOW)
    assert len(rd._files) <= 2


def test_cache_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "MAX_CACHED", 3)
    for n in range(6):
        sid = f"0199aaaa-bbbb-cccc-dddd-00000000000{n}"
        make(tmp_path, [meta(sid=sid), turn()], name=f"rollout-2026-12-01T10-0{n}-00-{sid}.jsonl",
             mtime=NOW - 10 + n)
    rd = reader(tmp_path, max_files=6)
    rd.refresh(NOW)
    assert len(rd._files) <= 3


def test_mode_of_files_is_not_changed_and_nothing_is_written(tmp_path):
    path = make(tmp_path, FULL)
    before = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    match(reader(tmp_path))
    assert (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) == before


def test_first_line_must_be_session_meta(tmp_path):
    fake = json.dumps({"type": "turn_context", "payload": {"id": SID, "cwd": CWD}})  # a valid id, wrong type
    make(tmp_path, [fake, turn(), started()])
    assert match(reader(tmp_path)) is None


def test_session_id_must_be_a_uuid(tmp_path):
    make(tmp_path, [meta(sid="not-a-uuid"), turn(), started()])
    assert match(reader(tmp_path), sid=None) is None


def test_label_text_is_kept_only_for_the_chosen_mode(tmp_path):
    make(tmp_path, [meta(), turn(), prompt("do the thing"), started(), tool()])
    act = reader(tmp_path, task_labels="activity")
    act.refresh(NOW)
    assert all(f.prompt == "" and f.act for f in act._files.values())
    pro = reader(tmp_path, task_labels="prompt")
    pro.refresh(NOW)
    assert all(f.act == "" and f.prompt for f in pro._files.values())


def test_an_endless_line_is_skipped_not_reread(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "MAX_LINE", 500)
    path = make(tmp_path, [meta(), turn()])
    with open(path, "a") as f:
        f.write("x" * 3000)  # no newline: an unfinished line already past the cap
    os.utime(path, (NOW - 4, NOW - 4))
    rd = reader(tmp_path, max_bytes=100000)
    rd.refresh(NOW)
    reads = []
    real = os.pread

    def spy(fd, n, off):
        data = real(fd, n, off)
        reads.append(len(data))
        return data

    monkeypatch.setattr(cs.os, "pread", spy)
    with open(path, "a") as f:
        f.write("y" * 100)
    os.utime(path, (NOW - 3, NOW - 3))
    rd.refresh(NOW)
    assert sum(reads) <= 200  # only the new bytes, not the 3000 already skipped


def test_file_rewritten_in_place_starts_over(tmp_path):
    path = make(
        tmp_path,
        [meta(), turn(model="old-model"), tokens(total=usage(i=9000, o=1000)), started(),
         ev("agent_message", NOW - 450, message="z" * 400)],
    )
    rd = reader(tmp_path)
    assert match(rd).tokens == 10000
    path.write_text("\n".join([meta(), turn(model="new-model")]) + "\n")  # same inode, shorter
    os.utime(path, (NOW - 1, NOW - 1))
    info = match(rd)
    assert info.model == "new-model" and info.tokens is None
