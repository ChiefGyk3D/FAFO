"""OpenMetrics text from a snapshot: counts and states only, bounded labels, total numbers."""

import re

from fafo.attention import AttentionItem
from fafo.metrics import render_metrics
from fafo.model import SNAPSHOT_VERSION, Proc, Runner, Session, Snapshot, SourceHealth, Stamped
from fafo.render.view import Views

NOW = 10_000.0
# Built from pieces at runtime so no secret-looking literal sits in the file; the tests assert
# that none of these words reach the output.
_LEAKY_CMD = "cu" + "rl -H 'Author" + "ization: Bea" + "rer sk-" + "live-1234' /home/u/x"


def _session(state="busy", task="fix tests", **kw):
    return Session(
        pid=kw.pop("pid", 42), agent="claude", session_id="abc",
        project=Stamped("demo", NOW), project_rule="cwd-name", task=task, state=state,
        branch="main", worktree="/home/u/secret-wt", started=900.0, cpu=1.5, rss=1024,
        name=kw.pop("name", "my-session"), **kw,
    )


def _runner(state="busy"):
    return Runner(name="r1", state=state, repo="o/r", workflow="ci", job="b", step="s",
                  step_n=1, step_total=2, elapsed=1.0, load=1.0, mem=0.1, disk=0.1)


def _snap(**kw):
    base = {
        "version": SNAPSHOT_VERSION, "taken": NOW, "host": {"cpu_percent": 12.5},
        "sessions": [_session(), _session("idle", pid=43), _session("busy", pid=44)],
        "procs": [Proc(pid=50, ppid=42, session_pid=42, agent="claude",
                       cmd=_LEAKY_CMD,
                       cpu=1.0, rss=1, started=1.0)],
        "runners": [_runner()],
        "quota": {"claude": {"five_hour": {"used_pct": 40.0, "resets_in_s": 9000.0,
                                            "as_of": NOW, "stale": False}}},
        "health": [SourceHealth(name="claude", status="ok", last_ok=NOW - 3.0, error="")],
    }
    base.update(kw)
    return Snapshot(**base)


def _samples(text):
    return [ln for ln in text.splitlines() if ln and not ln.startswith("#")]


def test_shape_and_eof():
    text = render_metrics(_snap(), NOW)
    assert text.endswith("# EOF\n")
    assert text.count("# EOF") == 1
    assert 'fafo_sessions{state="busy"} 2' in text
    assert 'fafo_sessions{state="idle"} 1' in text
    assert "fafo_procs 1" in text
    assert "fafo_cpu_percent 12.5" in text
    assert 'fafo_quota_used_percent{provider="claude",window="five_hour"} 40' in text
    assert 'fafo_runners{state="busy"} 1' in text
    assert 'fafo_source_age_seconds{source="claude"} 3' in text
    assert 'fafo_quota_pace_ratio{provider="claude",window="five_hour"}' in text


def test_every_sample_line_is_valid_openmetrics():
    lab = r'[a-z_]+="[a-z0-9_-]{1,32}"'
    line = re.compile(rf"[a-z_]+(\{{{lab}(,{lab})*\}})? -?[0-9]+(\.[0-9]+)?(e[+-]?[0-9]+)?")
    samples = _samples(render_metrics(_snap(), NOW))
    assert len(samples) >= 8  # something was collected
    for s in samples:
        assert line.fullmatch(s), s


def test_no_prompt_text_paths_names_or_args():
    text = render_metrics(_snap(), NOW)
    for leak in ("fix tests", "/home", "secret-wt", "my-session", "sk-live", "curl", "Bearer"):
        assert leak not in text


def test_hostile_label_values_are_dropped():
    bad = ['x"y', "a\nb", "A", "", "a" * 33, "é", "a b", "x{y}", "\\"]
    sessions = [_session(state=s, pid=100 + i) for i, s in enumerate(bad)]
    runners = [_runner(s) for s in bad]
    quota = {s: {"five_hour": {"used_pct": 1.0, "resets_in_s": 9000.0}} for s in bad}
    quota["ok_prov"] = {s: {"used_pct": 1.0, "resets_in_s": 9000.0} for s in bad}
    health = [SourceHealth(name=s, status="ok", last_ok=NOW, error="") for s in bad]
    text = render_metrics(
        _snap(sessions=sessions, runners=runners, quota=quota, health=health), NOW
    )
    assert _samples(text)  # the fixed families are still there
    assert "fafo_sessions{" not in text and "fafo_runners{" not in text
    assert "fafo_source_age_seconds{" not in text and "fafo_quota_used_percent{" not in text
    assert "ok_prov" not in text


def test_label_regex_boundary_accepts_32_and_rejects_33():
    ok = "a" * 32
    text = render_metrics(
        _snap(sessions=[_session(state=ok), _session(state="a" * 33, pid=9)]), NOW
    )
    assert f'fafo_sessions{{state="{ok}"}} 1' in text
    assert "a" * 33 not in text


def test_numbers_never_raise_or_emit_invalid_text():
    hostile = [float("nan"), float("inf"), -float("inf"), 10**400, -(10**400), True, "7", None,
               [1], {"a": 1}]
    for v in hostile:
        snap = _snap(
            host={"cpu_percent": v},
            quota={"claude": {"five_hour": {"used_pct": v, "resets_in_s": v}, "wk": v,
                              "wk_resets_in_s": v}},
            health=[SourceHealth(name="claude", status="ok", last_ok=v, error="")],
        )
        text = render_metrics(snap, v if isinstance(v, (int, float)) else NOW)
        assert text.endswith("# EOF\n")
        body = text.lower().replace("# eof", "")
        for word in ("nan", "inf", "true", "none", "e+400"):
            assert word not in body
        # a value that is not a plain finite number leaves no sample at all
        assert not [x for x in _samples(text) if x.startswith(
            ("fafo_cpu_percent ", "fafo_quota_used_percent{", "fafo_quota_pace_ratio{"))]


def test_huge_taken_and_now_do_not_raise():
    for t in (float("nan"), 10**400, True, None):
        assert render_metrics(_snap(taken=t), t).endswith("# EOF\n")


def test_percent_is_clamped_and_negative_age_is_zero():
    snap = _snap(quota={"claude": {"five_hour": {"used_pct": 250.0, "resets_in_s": 9000.0}}},
                 health=[SourceHealth(name="claude", status="ok", last_ok=NOW + 500, error="")])
    text = render_metrics(snap, NOW)
    assert 'window="five_hour"} 100' in text
    assert 'fafo_source_age_seconds{source="claude"} 0' in text


def test_negative_percent_is_clamped_to_zero():
    snap = _snap(quota={"claude": {"five_hour": {"used_pct": -5.0, "resets_in_s": 9000.0}}},
                 host={"cpu_percent": -3.0})
    text = render_metrics(snap, NOW)
    assert 'window="five_hour"} 0' in text and "fafo_cpu_percent 0" in text


def test_pace_ratio_low_and_high_are_additive_series():
    text = render_metrics(_snap(), NOW)
    lo = [ln for ln in text.splitlines() if ln.startswith("fafo_quota_pace_ratio_low{")]
    hi = [ln for ln in text.splitlines() if ln.startswith("fafo_quota_pace_ratio_high{")]
    assert lo and hi and len(lo) == len(hi)
    assert float(lo[0].rsplit(" ", 1)[1]) <= float(hi[0].rsplit(" ", 1)[1])


def test_pace_ratio_absent_for_stale_or_unknown_window():
    q = {"claude": {"five_hour": {"used_pct": 40.0, "resets_in_s": 9000.0, "stale": True},
                    "odd_window": {"used_pct": 40.0, "resets_in_s": 9000.0}}}
    assert "fafo_quota_pace_ratio{" not in render_metrics(_snap(quota=q), NOW)


def test_attention_counts_by_fixed_severity():
    views = Views(status="ok", age_s=0.0, attention=[
        AttentionItem("crit", "stuck", "x/y/z secret"), AttentionItem("warn", "orphan", "t"),
        AttentionItem("warn", "orphan", "t2"), AttentionItem("evil\n", "k", "t")])
    text = render_metrics(_snap(), NOW, views=views)
    assert 'fafo_attention_items{severity="crit"} 1' in text
    assert 'fafo_attention_items{severity="warn"} 2' in text
    assert "evil" not in text and "secret" not in text


def test_series_count_is_bounded():
    sessions = [_session(state=f"s{i}", pid=1000 + i) for i in range(500)]
    health = [SourceHealth(name=f"src{i}", status="ok", last_ok=NOW, error="") for i in range(500)]
    quota = {f"p{i}": {f"w{j}": {"used_pct": 1.0} for j in range(20)} for i in range(100)}
    text = render_metrics(_snap(sessions=sessions, health=health, quota=quota), NOW)
    assert len(text.encode()) < 64 * 1024
    assert len(_samples(text)) < 800


def test_rows_examined_are_capped_and_the_truncation_is_counted():
    from fafo.metrics import MAX_HEALTH_ROWS, MAX_RUNNER_ROWS, MAX_SESSION_ROWS

    sessions = [_session(pid=i) for i in range(MAX_SESSION_ROWS + 50)]
    runners = [_runner() for _ in range(MAX_RUNNER_ROWS + 7)]
    health = [SourceHealth(name=f"s{i}", status="ok", last_ok=NOW, error="")
              for i in range(MAX_HEALTH_ROWS + 3)]
    text = render_metrics(_snap(sessions=sessions, runners=runners, health=health), NOW)
    assert f'fafo_sessions{{state="busy"}} {MAX_SESSION_ROWS}' in text
    assert f'fafo_runners{{state="busy"}} {MAX_RUNNER_ROWS}' in text
    assert "fafo_metrics_truncated 60" in text  # 50 + 7 + 3


def test_truncated_gauge_is_zero_when_nothing_is_cut():
    assert "fafo_metrics_truncated 0\n" in render_metrics(_snap(), NOW)


def test_proc_rows_past_the_cap_are_counted_as_truncated():
    from fafo.metrics import MAX_PROC_ROWS

    proc = _snap().procs[0]
    text = render_metrics(_snap(procs=[proc] * (MAX_PROC_ROWS + 1)), NOW)
    assert "fafo_metrics_truncated 1\n" in text
    assert f"fafo_procs {MAX_PROC_ROWS + 1}\n" in text  # the total stays the full count


def test_zero_and_clamped_negative_cpu_export_a_zero_sample():
    for cpu in (0.0, 0, -3.0):
        text = render_metrics(_snap(host={"cpu_percent": cpu}), NOW)
        assert "fafo_cpu_percent 0\n" in text, cpu
    assert "\nfafo_cpu_percent " not in render_metrics(_snap(host={}), NOW)
