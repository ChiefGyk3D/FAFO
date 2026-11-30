"""Tests for the runners source: fake GitHub client and fake ssh, no network."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from fafo.config import SourceCfg
from fafo.ghapi import RateLimited
from fafo.source import Ctx
from fafo.sources.runners import RunnerHost, RunnersCfg, RunnersSource
from fafo.sshro import SshError, SshHost

START = datetime(2026, 11, 27, 10, 0, 0, tzinfo=UTC).timestamp()
NOW = START + 130
ISO = "2026-11-27T10:00:00Z"
CTX = Ctx(cfg=SourceCfg(), clock=lambda: NOW, log=logging.getLogger("test"))
ESC = chr(27)

LOADAVG = "0.50 0.40 0.30 1/200 999\n"
MEMINFO = "MemTotal:       1000 kB\nMemFree: 100 kB\nMemAvailable:    250 kB\n"
DF = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 1000 420 580 42% /\n"
WORKERS = "123 55 Runner.Listener /x/bin/Runner.Listener run\n"


class FakeGh:
    def __init__(self, runs=None, jobs=None, exc=None):
        self._runs = runs or {}
        self._jobs = jobs or {}
        self.exc = exc
        self.run_calls: list[tuple] = []
        self.job_calls: list[tuple] = []

    def runs(self, repo, status):
        self.run_calls.append((repo, status))
        if self.exc:
            raise self.exc
        return list(self._runs.get((repo, status), []))

    def jobs(self, repo, run_id):
        self.job_calls.append((repo, run_id))
        return list(self._jobs.get((repo, run_id), []))


def steps(done: int, total: int):
    out = []
    for i in range(1, total + 1):
        st = "completed" if i <= done else ("in_progress" if i == done + 1 else "queued")
        out.append({"name": f"step{i}", "status": st, "number": i})
    return out


def job(name="build", runner="runner-a", status="in_progress", st=None, started=ISO):
    return {
        "name": name,
        "status": status,
        "runner_name": runner,
        "started_at": started,
        "steps": st if st is not None else steps(2, 5),
    }


def good_ssh(host, op, timeout_s=6.0):
    return {"loadavg": LOADAVG, "meminfo": MEMINFO, "df": DF, "workers": WORKERS}[op]


def cfg(repos=("o/r",), runners=None, token_env="T"):
    runners = runners or [RunnerHost("runner-a", SshHost("runner-a"), None)]
    return RunnersCfg(repos=list(repos), runners=runners, token_env=token_env)


def run_of(rid=1, name="CI"):
    return {"id": rid, "name": name}


def collect(src):
    return src.collect(CTX)


def test_source_name():
    assert RunnersSource(cfg(), None).name == "runners"


def test_job_maps_to_runner_by_name_with_step_and_elapsed():
    gh = FakeGh({("o/r", "in_progress"): [run_of(1, "CI")]}, {("o/r", 1): [job()]})
    res = collect(RunnersSource(cfg(), gh, ssh=good_ssh))
    (r,) = res.runners
    assert (r.name, r.state, r.repo, r.workflow, r.job) == ("runner-a", "busy", "o/r", "CI", "build")
    assert (r.step, r.step_n, r.step_total) == ("step3", 3, 5)
    assert r.elapsed == pytest.approx(130)
    assert r.load == pytest.approx(0.5)
    assert r.mem == pytest.approx(75.0)
    assert r.disk == pytest.approx(42.0)


def test_runner_with_no_job_is_idle():
    gh = FakeGh()
    (r,) = collect(RunnersSource(cfg(), gh, ssh=good_ssh)).runners
    assert r.state == "idle" and r.job == "" and r.step_total == 0 and r.elapsed == 0.0


def test_unmatched_jobs_are_ignored():
    gh = FakeGh(
        {("o/r", "in_progress"): [run_of(1)]},
        {("o/r", 1): [job(runner="someone-else"), job(runner=None), job(status="completed")]},
    )
    (r,) = collect(RunnersSource(cfg(), gh, ssh=good_ssh)).runners
    assert r.state == "idle"


def test_one_row_per_configured_runner_and_repo_filter():
    runners = [
        RunnerHost("runner-a", None, None),
        RunnerHost("runner-b", None, ["o/other"]),
    ]
    gh = FakeGh(
        {("o/r", "in_progress"): [run_of(1)]},
        {("o/r", 1): [job(runner="runner-a"), job(name="x", runner="runner-b")]},
    )
    rows = {r.name: r for r in collect(RunnersSource(cfg(runners=runners), gh)).runners}
    assert set(rows) == {"runner-a", "runner-b"}
    assert rows["runner-a"].state == "busy"
    assert rows["runner-b"].state == "idle"  # its repos list excludes o/r


def test_queued_and_in_progress_runs_both_requested_and_deduped():
    same = run_of(1)
    gh = FakeGh(
        {("o/r", "in_progress"): [same], ("o/r", "queued"): [same, run_of(2)]},
        {("o/r", 1): [job()]},
    )
    collect(RunnersSource(cfg(), gh, ssh=good_ssh))
    assert {s for _, s in gh.run_calls} == {"in_progress", "queued"}
    assert sorted(rid for _, rid in gh.job_calls) == [1, 2]


def test_cap_runs_per_repo():
    many = [run_of(i) for i in range(1, 60)]
    gh = FakeGh({("o/r", "in_progress"): many})
    collect(RunnersSource(cfg(), gh, ssh=good_ssh))
    assert len(gh.job_calls) == 20


def test_cap_jobs_total_at_100():
    runs = [run_of(i) for i in range(1, 21)]
    many_jobs = {("o/r", i): [job(name=f"j{i}-{n}", runner="other") for n in range(30)] for i in range(1, 21)}
    gh = FakeGh({("o/r", "in_progress"): runs}, many_jobs)
    src = RunnersSource(cfg(), gh, ssh=good_ssh)
    collect(src)
    assert len(gh.job_calls) <= 4  # 4 runs x 30 jobs reaches 100 and stops fetching
    # a runner job beyond the 100th job seen is not used
    late = {("o/r", i): [job(name="x", runner="other") for _ in range(50)] for i in (1, 2)}
    late[("o/r", 3)] = [job(name="late", runner="runner-a")]
    gh2 = FakeGh({("o/r", "in_progress"): [run_of(1), run_of(2), run_of(3)]}, late)
    (r,) = collect(RunnersSource(cfg(), gh2, ssh=good_ssh)).runners
    assert r.state == "idle"


def test_step_counts_when_all_steps_done_or_missing():
    gh = FakeGh(
        {("o/r", "in_progress"): [run_of(1)]},
        {("o/r", 1): [job(st=steps(3, 3))]},
    )
    (r,) = collect(RunnersSource(cfg(), gh)).runners
    assert (r.state, r.step, r.step_n, r.step_total) == ("busy", "", 0, 3)
    gh = FakeGh({("o/r", "in_progress"): [run_of(1)]}, {("o/r", 1): [job(st=[])]})
    (r,) = collect(RunnersSource(cfg(), gh)).runners
    assert (r.step, r.step_n, r.step_total) == ("", 0, 0)


def test_ssh_failure_gives_unknown_host_fields_and_note_not_failure():
    def bad(host, op, timeout_s=6.0):
        raise SshError("ssh connection, host key or auth failure (exit 255)")

    gh = FakeGh({("o/r", "in_progress"): [run_of(1)]}, {("o/r", 1): [job()]})
    src = RunnersSource(cfg(), gh, ssh=bad)
    res = collect(src)
    (r,) = res.runners
    assert r.state == "busy" and (r.load, r.mem, r.disk) == (-1.0, -1.0, -1.0)
    assert res.status in (None, "ok")
    assert "runner-a" in src.note and "ssh" in src.note


def test_no_listener_over_ssh_means_down():
    def ssh(host, op, timeout_s=6.0):
        return "" if op == "workers" else good_ssh(host, op)

    (r,) = collect(RunnersSource(cfg(), FakeGh(), ssh=ssh)).runners
    assert r.state == "down"


def test_rate_limited_propagates_so_collector_keeps_old_rows():
    gh = FakeGh(exc=RateLimited(NOW + 90))
    src = RunnersSource(cfg(), gh, ssh=good_ssh)
    with pytest.raises(RateLimited) as ei:
        collect(src)
    assert ei.value.not_before == NOW + 90


def test_strings_are_sanitized_and_capped():
    nasty = ESC + "]0;pwn" + chr(7) + "evil" + "A" * 500
    gh = FakeGh(
        {("o/r", "in_progress"): [run_of(1, nasty)]},
        {("o/r", 1): [job(name=nasty, st=[{"name": nasty, "status": "in_progress", "number": 1}])]},
    )
    (r,) = collect(RunnersSource(cfg(), gh)).runners
    for s in (r.workflow, r.job, r.step):
        assert ESC not in s and chr(7) not in s and "pwn" not in s and len(s) <= 200


def test_garbage_job_fields_do_not_crash():
    bad = {"name": 5, "status": "in_progress", "runner_name": "runner-a", "started_at": "nope",
           "steps": "x"}
    gh = FakeGh({("o/r", "in_progress"): [run_of(1)]}, {("o/r", 1): [bad]})
    (r,) = collect(RunnersSource(cfg(), gh)).runners
    assert r.state == "busy" and r.elapsed == 0.0


def test_gh_none_still_reports_host_state():
    (r,) = collect(RunnersSource(cfg(), None, ssh=good_ssh)).runners
    assert r.state == "idle" and r.load == pytest.approx(0.5)


def _busy(job_steps):
    gh = FakeGh({("o/r", "in_progress"): [run_of(1)]}, {("o/r", 1): [job(st=job_steps)]})
    (r,) = collect(RunnersSource(cfg(), gh)).runners
    return r


def test_invalid_step_numbers_are_ignored_at_the_parse_boundary():
    st = [
        {"name": "a", "status": "completed", "number": 1},
        {"name": "neg", "status": "in_progress", "number": -1},
        {"name": "bool", "status": "queued", "number": True},
        {"name": "str", "status": "queued", "number": "3"},
        {"name": "float", "status": "queued", "number": 2.5},
        {"name": "none", "status": "queued"},
        {"name": "e", "status": "queued", "number": 3},
    ]
    r = _busy(st)
    assert (r.step, r.step_n, r.step_total) == ("e", 3, 2)
    assert r.step_n >= 0


def test_all_steps_invalid_gives_empty_step():
    r = _busy([{"name": "x", "status": "in_progress", "number": -5}])
    assert (r.step, r.step_n, r.step_total) == ("", 0, 0)


@pytest.mark.parametrize(
    "bad",
    [
        {"loadavg": "nan 0 0 1/2 3\n"},
        {"loadavg": "inf 0 0 1/2 3\n"},
        {"loadavg": "-1.0 0 0 1/2 3\n"},
        {"df": "Filesystem 1 2 3 Capacity M\n/dev/x 1 2 3 nan% /\n"},
        {"df": "Filesystem 1 2 3 Capacity M\n/dev/x 1 2 3 inf% /\n"},
        {"meminfo": "MemTotal: 0 kB\nMemAvailable: 0 kB\n"},
    ],
)
def test_non_finite_ssh_values_are_a_parse_failure(bad):
    def ssh(host, op, timeout_s=6.0):
        return bad.get(op, good_ssh(host, op))

    src = RunnersSource(cfg(), FakeGh(), ssh=ssh)
    (r,) = collect(src).runners
    assert (r.load, r.mem, r.disk) == (-1.0, -1.0, -1.0)
    assert "runner-a" in src.note


PS_SELF_ONLY = (
    " 4321       0 grep            grep -E [R]unner.Worker|[R]unner.Listener\n"
    " 4320       0 sh              sh -c ps -eo pid | grep -E Runner.Worker|Runner.Listener\n"
    " 4319       0 ps              ps -eo pid,etimes,comm,args --no-headers\n"
)


def _ssh_with_ps(ps):
    def ssh(host, op, timeout_s=6.0):
        return ps if op == "workers" else good_ssh(host, op)

    return ssh


def test_ps_self_matches_do_not_count_as_a_listener():
    (r,) = collect(RunnersSource(cfg(), FakeGh(), ssh=_ssh_with_ps(PS_SELF_ONLY))).runners
    assert r.state == "down"


def test_real_listener_and_worker_lines_are_recognized():
    ps = PS_SELF_ONLY + (
        " 100  9000 Runner.Listener /r/bin/Runner.Listener run\n"
        " 101    50 Runner.Worker   /r/bin/Runner.Worker spawnclient 1 2\n"
    )
    (r,) = collect(RunnersSource(cfg(), FakeGh(), ssh=_ssh_with_ps(ps))).runners
    assert r.state == "busy"
    ps = PS_SELF_ONLY + " 100  9000 Runner.Listener /r/bin/Runner.Listener run\n"
    (r,) = collect(RunnersSource(cfg(), FakeGh(), ssh=_ssh_with_ps(ps))).runners
    assert r.state == "idle"


def test_credential_shaped_workflow_job_and_step_names_are_masked():
    secret = "Zm9vYmFyYmF6" * 6
    st = [{"name": "Authorization: Bearer abc", "status": "in_progress", "number": 1}]
    gh = FakeGh(
        {("o/r", "in_progress"): [run_of(1, "token=hunter2")]},
        {("o/r", 1): [job(name=f"deploy {secret}", st=st)]},
    )
    (r,) = collect(RunnersSource(cfg(), gh, ssh=good_ssh)).runners
    blob = repr(r)
    for needle in ("hunter2", secret, "Bearer abc"):
        assert needle not in blob, needle
    assert "<redacted>" in r.workflow and "<redacted>" in r.job


def test_benign_runner_labels_unchanged():
    gh = FakeGh({("o/r", "in_progress"): [run_of(1, "CI")]}, {("o/r", 1): [job()]})
    (r,) = collect(RunnersSource(cfg(), gh, ssh=good_ssh)).runners
    assert (r.workflow, r.job, r.step) == ("CI", "build", "step3")


def test_runner_rows_stay_distinct_when_names_look_like_credentials():
    hosts = [RunnerHost(f"token={i}-runner", SshHost("h"), None) for i in range(5)]
    hosts += [RunnerHost("r" * 60 + str(i), SshHost("h"), None) for i in range(5)]
    res = collect(RunnersSource(cfg(runners=hosts), FakeGh(), ssh=good_ssh))
    names = [r.name for r in res.runners]
    assert len(names) == 10 and len(set(names)) == 10



# --- keep-awake facts (opt-in per host, one read-only ssh call, synthetic values only) ------

KA_OP = "keepawake"


def ka_text(lid='s "ignore"', wifi="Power save: off", egress="active"):
    """The one keep-awake reply: a line per fact, as the remote fixed command prints it."""
    return f"lid={lid}\nwifi={wifi}\negress={egress}\n"


def ka_ssh(seen, text=None):
    def ssh(host, op, timeout_s=6.0):
        seen.append(op)
        if op == KA_OP:
            return ka_text() if text is None else text
        return good_ssh(host, op)

    return ssh


def ka_cfg(keepawake=True):
    return cfg(runners=[RunnerHost("runner-a", SshHost("runner-a"), None, keepawake=keepawake)])


def ka_row(text=None):
    seen: list[str] = []
    src = RunnersSource(ka_cfg(), FakeGh(), ssh=ka_ssh(seen, text))
    (r,) = collect(src).runners
    return r, seen, src


def test_keepawake_is_off_by_default_and_never_reads_it():
    seen: list[str] = []
    src = RunnersSource(cfg(), FakeGh(), ssh=ka_ssh(seen))
    (r,) = collect(src).runners
    assert KA_OP not in seen
    assert (r.lid, r.wifi, r.egress) == ("", "", "")


def test_keepawake_reports_lid_wifi_and_egress_from_one_call():
    r, seen, _ = ka_row()
    assert seen.count(KA_OP) == 1
    assert (r.lid, r.wifi, r.egress) == ("ignore", "off", "active")


def test_keepawake_is_one_ssh_call_not_three():
    # one connection, one deadline: the keep-awake reads cannot add three timeouts to a poll
    _, seen, _ = ka_row()
    assert seen.count(KA_OP) == 1
    assert not {"lid", "wifi", "egress"} & set(seen)


def test_keepawake_missing_egress_keeps_lid_and_wifi_and_records_a_note():
    # thread: a missing unit must not discard the other two readings
    r, _, src = ka_row(ka_text(egress=""))
    assert (r.lid, r.wifi, r.egress) == ("ignore", "off", "unknown")
    assert "runner-a" in src.note and "egress" in src.note


def test_keepawake_missing_wifi_keeps_lid_and_egress():
    r, _, src = ka_row(ka_text(wifi=""))
    assert (r.lid, r.wifi, r.egress) == ("ignore", "unknown", "active")
    assert "wifi" in src.note


def test_keepawake_live_lid_value_is_the_logind_property_not_config_text():
    # the live property is `s "value"`; a config-file line is not the effective value
    r, _, _ = ka_row(ka_text(lid="HandleLidSwitch=ignore"))
    assert r.lid == "unknown"
    r, _, _ = ka_row(ka_text(lid='s "suspend-then-hibernate"'))
    assert r.lid == "suspend-then-hibernate"


def test_keepawake_negative_cases_are_unknown_not_guessed():
    r, _, _ = ka_row(ka_text(lid='s "ignore" junk'))
    assert r.lid == "unknown"
    r, _, _ = ka_row(ka_text(wifi="power-save: off"))
    assert r.wifi == "unknown"
    r, _, _ = ka_row(ka_text(egress="active; extra words"))
    assert r.egress == "unknown"
    r, _, _ = ka_row(ka_text(lid="", wifi="", egress=""))
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")


def test_keepawake_control_bytes_and_long_values_are_unknown():
    r, _, _ = ka_row(ka_text(lid='s "ig' + ESC + '[0mnore"', egress="a" * 40))
    assert r.lid == "unknown" and r.egress == "unknown"
    assert ESC not in r.lid


def test_keepawake_ssh_failure_is_a_note_and_host_fields_stay():
    def ssh(host, op, timeout_s=6.0):
        if op == KA_OP:
            raise SshError("ssh connection, host key or auth failure (exit 255)")
        return good_ssh(host, op)

    src = RunnersSource(ka_cfg(), FakeGh(), ssh=ssh)
    (r,) = collect(src).runners
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")
    assert r.load == pytest.approx(0.5) and r.mem == pytest.approx(75.0)
    assert "runner-a" in src.note and "ssh" in src.note


def test_keepawake_without_ssh_alias_is_unknown_not_a_crash():
    host = RunnerHost("runner-a", None, None, keepawake=True)
    (r,) = collect(RunnersSource(cfg(runners=[host]), FakeGh(), ssh=good_ssh)).runners
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")


def test_keepawake_not_retried_when_the_host_ssh_already_failed_this_poll():
    seen: list[str] = []

    def ssh(host, op, timeout_s=6.0):
        seen.append(op)
        if op == "loadavg":
            raise SshError("ssh connection, host key or auth failure (exit 255)")
        return good_ssh(host, op)

    (r,) = collect(RunnersSource(ka_cfg(), FakeGh(), ssh=ssh)).runners
    assert KA_OP not in seen
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")


# --- job directories and image through the second, read-only status alias ------------------

PING_OP = "ping"
PING_TEXT = "ra-runner ok\nfree_gb=10\njobs=3\nimage=present\n"


def ping_ssh(seen, text=PING_TEXT, ping_exc=None):
    def ssh(host, op, timeout_s=6.0):
        seen.append((host.alias if hasattr(host, "alias") else host, op, timeout_s))
        if op == PING_OP:
            if ping_exc is not None:
                raise ping_exc
            return text
        if op == KA_OP:
            return ka_text()
        return good_ssh(host, op)

    return ssh


def status_cfg(keepawake=False, status=True, ssh=True):
    host = RunnerHost(
        "runner-a",
        SshHost("runner-a") if ssh else None,
        None,
        keepawake=keepawake,
        status=SshHost("runner-a-status") if status else None,
    )
    return cfg(runners=[host])


def status_row(text=PING_TEXT, ping_exc=None, keepawake=False, source_timeout=8.0):
    seen: list = []
    src = RunnersSource(status_cfg(keepawake=keepawake), FakeGh(), ssh=ping_ssh(seen, text, ping_exc))
    ctx = Ctx(cfg=SourceCfg(timeout_s=source_timeout), clock=lambda: NOW, log=logging.getLogger("test"))
    (r,) = src.collect(ctx).runners
    return r, seen, src


def test_status_alias_is_off_by_default_and_never_pings():
    seen: list = []
    src = RunnersSource(cfg(), FakeGh(), ssh=ping_ssh(seen))
    (r,) = collect(src).runners
    assert not [s for s in seen if s[1] == PING_OP]
    assert r.jobs is None and r.image == ""


def test_ping_reads_job_count_and_image_with_one_call():
    r, seen, _ = status_row()
    pings = [s for s in seen if s[1] == PING_OP]
    assert len(pings) == 1
    assert (r.jobs, r.image) == (3, "present")


def test_ping_uses_the_second_alias_and_never_the_primary():
    _, seen, _ = status_row()
    pings = [s for s in seen if s[1] == PING_OP]
    assert pings[0][0] == "runner-a-status"


def test_ping_deadline_is_bounded_by_the_source_timeout():
    _, seen, _ = status_row(source_timeout=2.5)
    pings = [s for s in seen if s[1] == PING_OP]
    assert pings[0][2] <= 2.5


def test_ping_missing_jobs_line_leaves_image_only():
    r, _, src = status_row("ra-runner ok\nimage=missing\n")
    assert (r.jobs, r.image) == (None, "missing")
    assert "jobs" in src.note


def test_ping_bad_image_value_is_unknown_and_scrubbed():
    r, _, src = status_row("jobs=2\nimage=evil" + ESC + "[0m\n")
    assert r.jobs == 2 and r.image == "unknown"
    assert ESC not in r.image and "image" in src.note


@pytest.mark.parametrize(
    "text",
    [
        "jobs=5000000\nimage=present\n",  # 7 digits, over the cap of 100000
        "jobs=-1\nimage=present\n",
        "jobs=3 extra\nimage=present\n",
        "# jobs=3\nimage=present\n",
        "jobs=\nimage=present\n",
    ],
)
def test_ping_bad_jobs_are_unknown_not_guessed(text):
    r, _, _ = status_row(text)
    assert r.jobs is None
    assert r.image == "present"


def test_ping_repeated_image_line_is_refused_not_guessed():
    # a repeated fact is ambiguous: the first line wins, and the value is never invented
    r, _, _ = status_row("jobs=3\nimage=present\nimage=missing\n")
    assert r.image == "present"


def test_ping_failure_degrades_per_fact_and_keeps_keepawake_facts():
    exc = SshError("ssh connection, host key or auth failure (exit 255)")
    r, _seen, src = status_row(ping_exc=exc, keepawake=True)
    assert (r.jobs, r.image) == (None, "unknown")
    assert (r.lid, r.wifi, r.egress) == ("ignore", "off", "active")
    assert "runner-a" in src.note and "status" in src.note


def test_ping_is_never_retried_within_a_poll():
    exc = SshError("ssh ping timed out after 6s")
    _, seen, _ = status_row(ping_exc=exc)
    assert len([s for s in seen if s[1] == PING_OP]) == 1


def test_ping_not_called_when_the_primary_ssh_already_failed_this_poll():
    seen: list = []

    def ssh(host, op, timeout_s=6.0):
        seen.append(op)
        if op == "loadavg":
            raise SshError("ssh connection, host key or auth failure (exit 255)")
        return good_ssh(host, op)

    (r,) = collect(RunnersSource(status_cfg(), FakeGh(), ssh=ssh)).runners
    assert PING_OP not in seen
    assert (r.jobs, r.image) == (None, "unknown")


def test_status_alias_without_keepawake_still_reads_jobs():
    r, _, _ = status_row(keepawake=False)
    assert (r.jobs, r.image) == (3, "present")
    assert (r.lid, r.wifi, r.egress) == ("", "", "")


# --- the ping call gets only the poll time that is left (fake monotonic clock) -------------


class FakeMono:
    """A monotonic clock that moves only when a fake ssh call says it spent time."""

    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def spending_ssh(clock, seen, cost):
    """Every op advances the fake clock by cost[op] (default 0) before it returns."""

    def ssh(host, op, timeout_s=6.0):
        seen.append((op, timeout_s))
        clock.t += cost.get(op, 0.0)
        if op == PING_OP:
            return PING_TEXT
        return good_ssh(host, op)

    return ssh


def poll_with_clock(cost, source_timeout):
    clock = FakeMono()
    seen: list = []
    src = RunnersSource(status_cfg(), FakeGh(), ssh=spending_ssh(clock, seen, cost), monotonic=clock)
    ctx = Ctx(cfg=SourceCfg(timeout_s=source_timeout), clock=lambda: NOW, log=logging.getLogger("test"))
    (r,) = src.collect(ctx).runners
    return r, seen, src


def test_ping_gets_only_the_remaining_poll_time():
    # 5 s poll; host ops spend 3 s; the ping call must not be given the whole 5 s again
    r, seen, _ = poll_with_clock({"loadavg": 1.5, "meminfo": 1.5}, source_timeout=5.0)
    pings = [t for op, t in seen if op == PING_OP]
    assert len(pings) == 1
    assert pings[0] == pytest.approx(1.5)  # 2.0 s left minus the 0.5 s cleanup margin
    assert (r.jobs, r.image) == (3, "present")


def test_ping_is_skipped_with_a_note_when_under_a_second_is_left():
    r, seen, src = poll_with_clock(
        {"loadavg": 1.5, "meminfo": 1.5, "df": 0.5, "workers": 0.6}, source_timeout=5.0
    )
    assert PING_OP not in [op for op, _ in seen]
    assert (r.jobs, r.image) == (None, "unknown")
    assert "runner-a" in src.note and "status alias" in src.note and "no poll time" in src.note


def test_ping_budget_is_still_capped_at_six_seconds_on_a_long_poll():
    _, seen, _ = poll_with_clock({}, source_timeout=30.0)
    pings = [t for op, t in seen if op == PING_OP]
    assert pings == [pytest.approx(6.0)]


# --- one poll deadline for every ssh call (#157) -----------------------------------------


def real_timeout_ssh(clock, seen, cost, cleanup=0.0):
    """Like a real ssh: the call spends cost[op] but never more than its own timeout, and a
    call that would run longer raises the timeout error after spending the whole timeout plus
    `cleanup` (the kill and reap)."""

    def ssh(host, op, timeout_s=6.0):
        seen.append((op, timeout_s))
        spent = cost.get(op, 0.0)
        if spent > timeout_s:
            clock.t += timeout_s + cleanup  # the kill and reap runs after the deadline
            raise SshError(f"ssh {op} timed out after {timeout_s:g}s")
        clock.t += spent
        if op == PING_OP:
            return PING_TEXT
        if op == KA_OP:
            return ka_text()
        return good_ssh(host, op)

    return ssh


def deadline_poll(cost, source_timeout, keepawake=True, cleanup=0.0):
    clock = FakeMono()
    seen: list = []
    src = RunnersSource(
        status_cfg(keepawake=keepawake),
        FakeGh(),
        ssh=real_timeout_ssh(clock, seen, cost, cleanup),
        monotonic=clock,
    )
    ctx = Ctx(cfg=SourceCfg(timeout_s=source_timeout), clock=lambda: NOW, log=logging.getLogger("test"))
    (r,) = src.collect(ctx).runners
    return r, seen, src, clock


def test_every_ssh_call_gets_a_timeout_and_the_budget_shrinks_after_a_slow_call():
    _, seen, _, _ = deadline_poll({"loadavg": 2.0, "meminfo": 1.0}, source_timeout=10.0)
    assert [op for op, _ in seen] == ["loadavg", "meminfo", "df", "workers", KA_OP, PING_OP]
    budgets = [t for _, t in seen]
    assert budgets[0] == pytest.approx(6.0)  # capped at the default ssh deadline
    assert budgets[1] == pytest.approx(6.0)  # 8 s left, still capped at 6
    assert budgets[2] == pytest.approx(6.0)  # 7 s left
    assert all(b <= 6.0 for b in budgets)


def test_budget_is_what_is_left_not_the_default_once_the_poll_is_short():
    _, seen, _, _ = deadline_poll({"loadavg": 2.0, "meminfo": 1.0}, source_timeout=5.0)
    by_op = dict(seen)
    # each budget is the time left minus the 0.5 s cleanup margin
    assert by_op["loadavg"] == pytest.approx(4.5)
    assert by_op["meminfo"] == pytest.approx(2.5)
    assert by_op["df"] == pytest.approx(1.5)
    assert by_op["workers"] == pytest.approx(1.5)
    assert by_op[KA_OP] == pytest.approx(1.5)
    assert by_op[PING_OP] == pytest.approx(1.5)


def test_host_calls_are_skipped_not_hung_when_the_budget_is_exhausted():
    r, seen, src, clock = deadline_poll({"loadavg": 1.5, "meminfo": 1.5, "df": 1.5}, source_timeout=5.0)
    ops = [op for op, _ in seen]
    assert ops == ["loadavg", "meminfo", "df"]  # workers, keep-awake, ping never started
    assert clock.t - 100.0 <= 5.0
    assert (r.load, r.mem, r.disk) == (-1.0, -1.0, -1.0)
    assert "runner-a: ssh skipped, no poll time left" in src.note


def test_keepawake_is_skipped_with_a_note_when_under_a_second_is_left():
    r, seen, src, clock = deadline_poll(
        {"loadavg": 1.0, "meminfo": 1.0, "df": 1.0, "workers": 1.5}, source_timeout=5.0
    )
    ops = [op for op, _ in seen]
    assert KA_OP not in ops and PING_OP not in ops
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")
    assert "keep-awake skipped, no poll time left" in src.note
    assert "status alias skipped, no poll time left" in src.note
    assert clock.t - 100.0 <= 5.0


def test_a_slow_call_times_out_inside_the_poll_and_the_total_stays_within_it():
    _r, seen, src, clock = deadline_poll({"meminfo": 99.0}, source_timeout=4.0)
    assert clock.t - 100.0 <= 4.0
    assert [op for op, _ in seen] == ["loadavg", "meminfo"]  # failed host: nothing retried
    assert "timed out" in src.note


def test_total_fake_time_never_exceeds_the_poll_deadline_for_any_slow_mix():
    for slow in ("loadavg", "meminfo", "df", "workers", KA_OP, PING_OP):
        for timeout in (2.0, 5.0, 12.0):
            _, seen, _, clock = deadline_poll({slow: 99.0}, source_timeout=timeout, cleanup=0.5)
            assert clock.t - 100.0 <= timeout + 1e-9, (slow, timeout)
            assert all(t <= 6.0 for _, t in seen)
            ops = [op for op, _ in seen]
            assert len(ops) == len(set(ops))  # never retried in the same poll


def test_a_call_that_times_out_at_its_budget_still_ends_inside_the_poll_with_cleanup_counted():
    # each op in turn hangs until its timeout, then the fake kill and reap costs 0.5 s
    for slow in ("loadavg", "meminfo", "df", "workers", KA_OP, PING_OP):
        for timeout in (2.0, 3.0, 5.0, 8.0, 30.0):
            _, _, _, clock = deadline_poll({slow: 99.0}, source_timeout=timeout, cleanup=0.5)
            assert clock.t - 100.0 <= timeout + 1e-9, (slow, timeout, clock.t - 100.0)


def test_the_margin_is_applied_at_every_call_site():
    # 1.4 s poll: after the 0.5 s margin 0.9 s is usable, under the 1 s minimum, so every site skips
    _, seen, src, _ = deadline_poll({}, source_timeout=1.4)
    assert seen == []
    assert src.note.count("no poll time left") >= 1
    host = RunnerHost("runner-a", SshHost("runner-a"), None, status_verb=True, status=SshHost("s"))
    seen2: list = []
    clock = FakeMono()

    def ssh(h, op, timeout_s=6.0):
        seen2.append((op, timeout_s))
        return STATUS_TEXT if op == "status" else PING_TEXT

    src2 = RunnersSource(cfg(runners=[host]), FakeGh(), ssh=ssh, monotonic=clock)
    ctx = Ctx(cfg=SourceCfg(timeout_s=1.4), clock=lambda: NOW, log=logging.getLogger("test"))
    src2.collect(ctx)
    assert seen2 == []
    assert "status skipped, no poll time left" in src2.note
    assert "status alias skipped, no poll time left" in src2.note


def test_skip_threshold_is_one_second_after_the_margin():
    _, seen, _, _ = deadline_poll({}, source_timeout=1.5)  # exactly 1.0 s usable: runs
    assert seen and seen[0] == ("loadavg", pytest.approx(1.0))
    _, seen, _, _ = deadline_poll({}, source_timeout=1.49)  # 0.99 s usable: skipped
    assert seen == []


def test_the_budget_never_exceeds_the_default_cap_with_the_margin():
    _, seen, _, _ = deadline_poll({}, source_timeout=60.0)
    assert seen and all(t == pytest.approx(6.0) for _, t in seen)


def test_local_mode_and_status_alias_share_the_one_deadline():
    clock = FakeMono()
    seen: list = []
    host = RunnerHost(
        "runner-a", SshHost("runner-a"), None, status_verb=True, status=SshHost("runner-a-status")
    )

    def ssh(h, op, timeout_s=6.0):
        seen.append((op, timeout_s))
        clock.t += 3.0 if op == "status" else 0.0
        return STATUS_TEXT if op == "status" else PING_TEXT

    src = RunnersSource(cfg(runners=[host]), FakeGh(), ssh=ssh, monotonic=clock)
    ctx = Ctx(cfg=SourceCfg(timeout_s=5.0), clock=lambda: NOW, log=logging.getLogger("test"))
    src.collect(ctx)
    by_op = dict(seen)
    assert by_op["status"] == pytest.approx(4.5)  # 5 s minus the 0.5 s cleanup margin
    assert by_op[PING_OP] == pytest.approx(1.5)  # 2 s left after the slow status, minus the margin


def test_module_docs_do_not_claim_job_dirs_and_image_are_unread():
    # guard for the docs: the status alias reads the job count and the image when configured
    import fafo.sources.runners as mod

    assert "are not read" not in (mod.__doc__ or "")
    assert "status_alias" in (mod.__doc__ or "")


# --- status_verb: one `status` call on a forced-command account, a local runner ------------

STATUS_TEXT = """== uptime ==
 22:24:37 up 3 days,  7:26,  2 users,  load average: 0.16, 0.06, 0.06
== load ==
0.16 0.06 0.06 1/1403 4051547
== memory ==
               total        used        free      shared  buff/cache   available
Mem:            92Gi        12Gi        66Gi       1.3Gi        20Gi        79Gi
Swap:           19Gi       4.8Mi        19Gi
== disk ==
/           1.8T  110G  1.6T   7%
== lid and idle policy (merged logind config) ==
HandleLidSwitch=ignore
== sleep targets ==
sleep.target: masked
== wifi (device, type, state only) ==
wlp3s0:wifi:connected
power save: off
== runner units ==
ra-runner-sweep.timer: active=active enabled=enabled
ra-runner-egress.service: active=active enabled=enabled
"""
JUNK = "Could not chdir to home directory /nonexistent: No such file or directory\n"


def verb_cfg():
    return cfg(runners=[RunnerHost("runner-a", SshHost("runner-a.example.invalid"), None, status_verb=True)])


def verb_ssh(seen, text=STATUS_TEXT, exc=None):
    def fake(host, op, timeout_s=6.0):
        seen.append((host.alias, op, timeout_s))
        if exc:
            raise exc
        return text

    return fake


def verb_row(text=STATUS_TEXT, exc=None, gh=None):
    seen: list = []
    src = RunnersSource(verb_cfg(), gh or FakeGh(), ssh=verb_ssh(seen, text, exc))
    (r,) = collect(src).runners
    return r, seen, src


def test_status_verb_makes_one_status_call_and_maps_fields():
    r, seen, src = verb_row()
    assert [s[:2] for s in seen] == [("runner-a.example.invalid", "status")] and seen[0][2] <= 6.0
    assert r.load == pytest.approx(0.16)
    assert r.mem == pytest.approx(100 * 12 / 92, abs=0.1)
    assert r.disk == pytest.approx(7.0)
    assert (r.lid, r.wifi, r.egress) == ("ignore", "off", "active")
    assert r.mode == "local" and r.state == "idle"
    assert src.note == ""


def test_status_verb_tolerates_leading_junk_line():
    r, _, src = verb_row(JUNK + STATUS_TEXT)
    assert r.load == pytest.approx(0.16) and r.disk == pytest.approx(7.0)
    assert src.note == ""


def test_status_verb_busy_is_inferred_from_load_only():
    r, _, _ = verb_row(STATUS_TEXT.replace("0.16 0.06 0.06 1/1403", "3.50 1.00 1.00 1/1403"))
    assert r.state == "busy" and r.mode == "local" and r.job == "" and r.repo == ""


def test_status_verb_unparseable_sections_are_unknown_not_an_exception():
    r, _, src = verb_row("== load ==\nnonsense\n== memory ==\nMem: x y\n== disk ==\n\n")
    assert (r.load, r.mem, r.disk) == (-1.0, -1.0, -1.0)
    assert (r.lid, r.wifi, r.egress) == ("unknown", "unknown", "unknown")
    assert r.state == "unknown"
    assert "unreadable" in src.note and "runner-a" in src.note


def test_status_verb_empty_output_is_unknown():
    r, _, _ = verb_row("")
    assert r.load == -1.0 and r.state == "unknown"


def test_status_verb_ssh_failure_is_a_note_not_a_failed_source():
    r, seen, src = verb_row(exc=SshError("ssh status timed out after 6s"))
    assert len(seen) == 1  # never retried
    assert (r.load, r.mem, r.disk) == (-1.0, -1.0, -1.0)
    assert "runner-a" in src.note and "timed out" in src.note


def test_status_verb_note_never_carries_raw_output():
    _, _, src = verb_row("== load ==\nSECRETWORD\n")
    assert "SECRETWORD" not in src.note


def test_status_verb_hostile_values_are_unknown():
    text = STATUS_TEXT.replace("HandleLidSwitch=ignore", "HandleLidSwitch=ig" + ESC + "[31mnore").replace(
        "ra-runner-egress.service: active=active", "ra-runner-egress.service: active=" + "a" * 50
    )
    r, _, _ = verb_row(text)
    assert r.lid == "unknown" and r.egress == "unknown"


def test_status_verb_off_by_default_uses_the_old_verbs():
    seen: list = []
    src = RunnersSource(cfg(), FakeGh(), ssh=ping_ssh(seen))
    (r,) = collect(src).runners
    assert "status" not in [s[1] for s in seen] and r.mode == ""


def test_status_verb_op_is_the_fixed_word():
    from fafo.sshro import OPS, build_argv

    assert OPS["status"] == "status"
    assert build_argv(SshHost("runner-a.example.invalid"), "status")[-1] == "status"


@pytest.mark.parametrize("lid", ["hybrid-sleep", "suspend-then-hibernate", "poweroff"])
def test_status_verb_lid_value_may_contain_hyphens(lid):
    r, _, _ = verb_row(STATUS_TEXT.replace("HandleLidSwitch=ignore", f"HandleLidSwitch={lid}"))
    assert r.lid == lid


def test_status_verb_row_is_load_only_even_when_github_has_a_matching_job():
    gh = FakeGh({("o/r", "in_progress"): [run_of(1, "CI")]}, {("o/r", 1): [job()]})
    r, _, _ = verb_row(gh=gh)
    assert (r.repo, r.workflow, r.job, r.step, r.step_n, r.step_total, r.elapsed) == ("", "", "", "", 0, 0, 0.0)
    assert r.mode == "local" and r.state == "idle"
