"""Token usage in the metrics export: per-provider daily totals and the inexact flag, counts only."""

import time

from fafo.metrics import MAX_SERIES_PER_FAMILY, MAX_USAGE_ROWS, render_metrics
from fafo.model import SNAPSHOT_VERSION, Snapshot
from fafo.usage import UsageData

NOW = 1_700_000_000.0
TODAY = time.strftime("%Y-%m-%d", time.gmtime(NOW))
YESTERDAY = time.strftime("%Y-%m-%d", time.gmtime(NOW - 86400))


def _snap():
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, sessions=[], procs=[],
                    runners=[], quota={}, health=[])


def _lines(text, name):
    return [ln for ln in text.splitlines() if ln.startswith(name + "{")]


def test_daily_totals_per_provider_and_kind_sum_across_sessions():
    usage = UsageData((
        (TODAY, "claude", "s1", (10, 20, 30, 40)),
        (TODAY, "claude", "s2", (1, 2, 3, 4)),
        (TODAY, "codex", "s3", (5, 6, 7, 8)),
        (YESTERDAY, "claude", "s1", (999, 999, 999, 999)),  # not today: not exported
    ))
    text = render_metrics(_snap(), NOW, usage=usage)
    assert 'fafo_usage_tokens{provider="claude",kind="input"} 11' in text
    assert 'fafo_usage_tokens{provider="claude",kind="output"} 22' in text
    assert 'fafo_usage_tokens{provider="claude",kind="cache_read"} 33' in text
    assert 'fafo_usage_tokens{provider="claude",kind="cache_creation"} 44' in text
    assert 'fafo_usage_tokens{provider="codex",kind="input"} 5' in text
    assert "999" not in text
    assert text.endswith("# EOF\n") and text.count("# EOF") == 1


def test_inexact_flag_is_one_only_for_a_provider_with_a_capped_session_today():
    usage = UsageData(
        ((TODAY, "claude", "s1", (1, 0, 0, 0)), (TODAY, "codex", "s2", (1, 0, 0, 0)),
         (YESTERDAY, "codex", "s9", (1, 0, 0, 0))),
        capped=frozenset({("claude", "s1"), ("codex", "s9")}),
    )
    text = render_metrics(_snap(), NOW, usage=usage)
    assert 'fafo_usage_inexact{provider="claude"} 1' in text
    assert 'fafo_usage_inexact{provider="codex"} 0' in text


def test_no_usage_means_no_usage_samples():
    for usage in (None, UsageData()):
        text = render_metrics(_snap(), NOW, usage=usage)
        assert _lines(text, "fafo_usage_tokens") == []
        assert _lines(text, "fafo_usage_inexact") == []
        assert text.endswith("# EOF\n")


def test_bad_labels_and_numbers_drop_their_series_and_never_raise():
    hostile = UsageData((
        (TODAY, "Bad Provider", "s", (1, 1, 1, 1)),   # outside the label alphabet
        (TODAY, "x" * 40, "s", (1, 1, 1, 1)),         # too long
        (TODAY, "claude", "s", (True, float("nan"), "7", 10**30)),
    ))
    text = render_metrics(_snap(), NOW, usage=hostile)
    assert "Bad" not in text and "xxxx" not in text
    assert 'provider="claude",kind="input"' not in text   # bool is not a number
    assert 'provider="claude",kind="output"' not in text  # NaN is not a number
    assert 'provider="claude",kind="cache_read"' not in text  # a string is not a number


def test_a_non_usage_object_exports_nothing_and_never_raises():
    class Evil:
        rows = 5
        capped = object()

    for bad in (Evil(), object(), "rows", 7):
        text = render_metrics(_snap(), NOW, usage=bad)
        assert _lines(text, "fafo_usage_tokens") == []
        assert text.endswith("# EOF\n")


def test_series_count_is_capped():
    rows = tuple((TODAY, f"p{i}", "s", (1, 1, 1, 1)) for i in range(200))
    text = render_metrics(_snap(), NOW, usage=UsageData(rows))
    assert 0 < len(_lines(text, "fafo_usage_tokens")) <= MAX_SERIES_PER_FAMILY
    assert len(_lines(text, "fafo_usage_inexact")) <= MAX_SERIES_PER_FAMILY


def test_rows_past_the_cap_are_not_examined_and_are_counted_as_truncated():
    rows = tuple((TODAY, "claude", f"s{i}", (1, 0, 0, 0)) for i in range(MAX_USAGE_ROWS + 50))
    text = render_metrics(_snap(), NOW, usage=UsageData(rows))
    assert f'fafo_usage_tokens{{provider="claude",kind="input"}} {MAX_USAGE_ROWS}' in text
    assert "fafo_metrics_truncated 50" in text


def test_totals_are_capped_not_wrapped():
    big = 10**12
    rows = tuple((TODAY, "claude", f"s{i}", (big, 0, 0, 0)) for i in range(2000))
    text = render_metrics(_snap(), NOW, usage=UsageData(rows))
    (line,) = [ln for ln in _lines(text, "fafo_usage_tokens") if 'kind="input"' in ln]
    assert int(line.rsplit(" ", 1)[1]) == 10**15


def test_output_carries_no_session_ids():
    usage = UsageData(((TODAY, "claude", "secret-session-id", (1, 1, 1, 1)),),
                      capped=frozenset({("claude", "secret-session-id")}))
    assert "secret-session-id" not in render_metrics(_snap(), NOW, usage=usage)


def test_a_session_total_above_the_per_message_bound_is_exported():
    # rows are per-session day totals; the reader accepts them up to MAX_SUM (10**15)
    usage = UsageData(((TODAY, "claude", "s1", (5 * 10**12, 0, 0, 10**15)),))
    text = render_metrics(_snap(), NOW, usage=usage)
    assert 'fafo_usage_tokens{provider="claude",kind="input"} 5000000000000' in text
    assert f'fafo_usage_tokens{{provider="claude",kind="cache_creation"}} {10**15}' in text


def test_a_field_above_the_total_bound_is_dropped_like_the_reader_does():
    usage = UsageData(((TODAY, "claude", "s1", (10**15 + 1, 7, 0, 0)),))
    text = render_metrics(_snap(), NOW, usage=usage)
    assert 'kind="input"' not in text
    assert 'fafo_usage_tokens{provider="claude",kind="output"} 7' in text
