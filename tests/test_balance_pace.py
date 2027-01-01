"""Tests for api_balance burn-rate history (balance_history.json) and runway alerts."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from fafo.attention import AttentionPolicy, compute_attention
from fafo.balance_pace import (
    BALANCE_HISTORY_NAME,
    MAX_BYTES,
    MAX_SAMPLES_PER_KEY,
    BalanceHistoryRing,
    BalancePace,
    balance_paces,
    compute_balance_pace,
    format_burn_text,
    format_runway,
    read_balance_history,
)
from fafo.collector import Collector
from fafo.config import ConfigError, load_config
from fafo.metrics import render_metrics
from fafo.model import SNAPSHOT_VERSION, BalanceAccount, BalanceSummary, Snapshot, SourceHealth
from fafo.render.export import views_to_dict
from fafo.render.table import format_table
from fafo.render.tui import build_quota_page
from fafo.render.view import build_views, read_views
from fafo.sources.api_balance import ApiBalanceSource
from fafo.store import read_snapshot, write_snapshot

T0 = 1_800_000_000.0


def _fake_stat(
    monkeypatch: pytest.MonkeyPatch,
    *,
    regular: bool,
    mode: int | None = None,
    uid: int | None = None,
) -> None:
    real = os.fstat

    def fstat(fd: int) -> os.stat_result:
        st = real(fd)
        if stat.S_ISREG(st.st_mode) == regular:
            fields = list(st)
            if mode is not None:
                fields[stat.ST_MODE] = mode
            if uid is not None:
                fields[stat.ST_UID] = uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "fstat", fstat)


def _write_private(directory: Path, name: str, data: bytes | str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / name
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    os.chmod(path, 0o600)
    return path


# -- Pure burn-rate and runway math -------------------------------------------------------------


def test_steady_burn_math_and_formatting() -> None:
    # $2.40 spent over 2 hours => $1.20/h; $18.00 remaining => 15.0h runway
    samples = [(T0, 20.40), (T0 + 3600.0, 19.20), (T0 + 7200.0, 18.00)]
    pace = compute_balance_pace(samples)
    assert pace is not None
    assert pace.burn_per_hour == pytest.approx(1.20, rel=1e-4)
    assert pace.runway_hours == pytest.approx(15.0, rel=1e-4)
    assert format_burn_text(pace, "USD") == "burn $1.20/h, out in ~15h"

    # Non-USD currency formatting with hours + minutes
    pace_cny = BalancePace(burn_per_hour=1.20, runway_hours=2.5)
    assert format_burn_text(pace_cny, "CNY") == "burn CNY 1.20/h, out in ~2h30m"
    assert format_runway(0.0) == "out now"
    assert format_runway(-1.0) == "out now"
    assert format_runway(0.75) == "out in ~45m"
    assert format_runway(1.5) == "out in ~1h30m"
    assert format_runway(30.0) == "out in ~1d6h"
    assert format_runway(240.0) == "out in ~10d"


def test_idle_and_tiny_spend_suppressed() -> None:
    # Zero spend over 2 hours
    assert compute_balance_pace([(T0, 10.0), (T0 + 7200.0, 10.0)]) is None
    # Tiny spend (< 0.05) suppressed
    assert compute_balance_pace([(T0, 10.0), (T0 + 7200.0, 9.97)]) is None
    # Negative available clamps runway to 0.0
    pace = compute_balance_pace([(T0, 1.0), (T0 + 3600.0, -0.5)])
    assert pace is not None
    assert pace.burn_per_hour == pytest.approx(1.5)
    assert pace.runway_hours == 0.0


def test_short_window_suppressed() -> None:
    # 10 minutes (< 15m / 900s) suppressed even with large spend
    assert compute_balance_pace([(T0, 20.0), (T0 + 600.0, 15.0)]) is None
    # Exactly 15 minutes (900s) passes
    pace = compute_balance_pace([(T0, 20.0), (T0 + 900.0, 19.5)])
    assert pace is not None
    assert pace.burn_per_hour == pytest.approx(2.0)


def test_refill_top_up_segmentation() -> None:
    # Burn $5, then top up to $50, then burn $2 over 1 hour -> $2.00/h, 24h runway
    samples = [
        (T0, 20.0),
        (T0 + 1800.0, 15.0),
        (T0 + 3600.0, 50.0),  # top-up peak
        (T0 + 7200.0, 48.0),
    ]
    pace = compute_balance_pace(samples)
    assert pace is not None
    assert pace.burn_per_hour == pytest.approx(2.0)
    assert pace.runway_hours == pytest.approx(24.0)

    # Top-up on the latest sample -> only 1 post-top-up point -> suppressed (never negative burn)
    just_refilled = [(T0, 20.0), (T0 + 3600.0, 15.0), (T0 + 5400.0, 50.0)]
    assert compute_balance_pace(just_refilled) is None

    # Post-top-up window too short (< 15m) -> suppressed
    short_after_refill = [
        (T0, 20.0),
        (T0 + 3600.0, 15.0),
        (T0 + 5400.0, 50.0),
        (T0 + 5700.0, 49.0),
    ]
    assert compute_balance_pace(short_after_refill) is None


# -- Persistence, deduplication, bounds, and security -------------------------------------------


def test_history_ring_dedup_ordering_stale_and_isolation(tmp_path: Path) -> None:
    hist_path = tmp_path / "state" / BALANCE_HISTORY_NAME
    now_box = [T0 + 100.0]
    ring = BalanceHistoryRing(hist_path, clock=lambda: now_box[0])

    # Stale reading is not recorded
    stale_summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot", currency="USD", available=20.0, captured_at=T0, stale=True
            )
        ]
    )
    assert ring.record(stale_summary) is False
    assert not hist_path.exists()

    # Fresh multi-provider / multi-currency reading recorded with mode 0600
    s1 = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="Moonshot", currency="USD", available=20.0, captured_at=T0, stale=False
            ),
            BalanceAccount(
                provider="Moonshot", currency="CNY", available=100.0, captured_at=T0, stale=False
            ),
            BalanceAccount(
                provider="deepseek", currency="USD", available=10.0, captured_at=T0, stale=False
            ),
        ]
    )
    assert ring.record(s1) is True
    assert stat.S_IMODE(os.stat(hist_path).st_mode) == 0o600

    # Duplicate captured_at or out-of-order timestamp is ignored (no rewrite)
    assert ring.record(s1) is False
    older = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="Moonshot",
                currency="USD",
                available=19.0,
                captured_at=T0 - 60.0,
                stale=False,
            )
        ]
    )
    assert ring.record(older) is False

    # Newer fresh reading appends cleanly
    now_box[0] = T0 + 3700.0
    s2 = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=18.0,
                captured_at=T0 + 3600.0,
                stale=False,
            ),
            BalanceAccount(
                provider="moonshot",
                currency="CNY",
                available=90.0,
                captured_at=T0 + 3600.0,
                stale=False,
            ),
        ]
    )
    assert ring.record(s2) is True
    loaded = read_balance_history(hist_path)
    assert loaded[("moonshot", "USD")] == ((T0, 20.0), (T0 + 3600.0, 18.0))
    assert loaded[("moonshot", "CNY")] == ((T0, 100.0), (T0 + 3600.0, 90.0))
    assert loaded[("deepseek", "USD")] == ((T0, 10.0),)


def test_history_ring_caps_samples_per_key(tmp_path: Path) -> None:
    hist_path = tmp_path / "cap" / BALANCE_HISTORY_NAME
    now_box = [T0]
    ring = BalanceHistoryRing(hist_path, clock=lambda: now_box[0])
    for i in range(MAX_SAMPLES_PER_KEY + 15):
        ts = T0 + i * 60.0
        now_box[0] = ts + 5.0
        ring.record(
            BalanceSummary(
                accounts=[
                    BalanceAccount(
                        provider="moonshot",
                        currency="USD",
                        available=100.0 - i * 0.1,
                        captured_at=ts,
                        stale=False,
                    )
                ]
            )
        )
    loaded = read_balance_history(hist_path)
    assert len(loaded[("moonshot", "USD")]) == MAX_SAMPLES_PER_KEY
    assert hist_path.stat().st_size <= MAX_BYTES


def test_corrupt_symlink_mode_fifo_and_hostile_history_degrade_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Corrupt JSON
    corrupt = _write_private(tmp_path / "c1", BALANCE_HISTORY_NAME, "{bad json")
    assert read_balance_history(corrupt) == {}

    # 2. NaN / Infinity / duplicate keys / boolean version / excessive depth / oversized
    for label, raw in (
        ("nan", '{"v":1,"series":{"m:USD":[[1800000000,NaN]]}}'),
        ("inf", '{"v":1,"series":{"m:USD":[[1800000000,Infinity]]}}'),
        ("dup", '{"v":1,"series":{"m:USD":[[1800000000,1]],"m:USD":[[1800000000,2]]}}'),
        ("boolv", '{"v":true,"series":{"m:USD":[[1800000000,10.0]]}}'),
        ("deep", "[" * 12 + "]" * 12),
        ("big", " " * (MAX_BYTES + 10)),
    ):
        p = _write_private(tmp_path / label, BALANCE_HISTORY_NAME, raw)
        assert read_balance_history(p) == {}

    # 3. Symlink file refused
    valid_doc = json.dumps({"v": 1, "series": {"moonshot:USD": [[T0, 20.0], [T0 + 3600, 18.0]]}})
    real = _write_private(tmp_path / "sym", "real.json", valid_doc)
    link = tmp_path / "sym" / BALANCE_HISTORY_NAME
    link.symlink_to(real)
    assert read_balance_history(link) == {}

    # 4. Symlink parent dir refused
    real_dir = tmp_path / "realdir"
    _write_private(real_dir, BALANCE_HISTORY_NAME, valid_doc)
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(real_dir)
    assert read_balance_history(link_dir / BALANCE_HISTORY_NAME) == {}

    # 5. Mode 0644 refused (via fstat)
    good = _write_private(tmp_path / "mode", BALANCE_HISTORY_NAME, valid_doc)
    assert ("moonshot", "USD") in read_balance_history(good)
    with monkeypatch.context() as mp:
        _fake_stat(mp, regular=True, mode=stat.S_IFREG | 0o644)
        assert read_balance_history(good) == {}

    # 6. Group-writable parent dir refused (via fstat) on read and write
    with monkeypatch.context() as mp:
        _fake_stat(mp, regular=False, mode=stat.S_IFDIR | 0o770)
        assert read_balance_history(good) == {}
        ring = BalanceHistoryRing(good, clock=lambda: T0 + 7200.0)
        assert (
            ring.record(
                BalanceSummary(
                    accounts=[
                        BalanceAccount(
                            provider="moonshot",
                            currency="USD",
                            available=15.0,
                            captured_at=T0 + 7200.0,
                            stale=False,
                        )
                    ]
                )
            )
            is False
        )

    # 7. FIFO refused without hanging on read and never overwritten on write
    fifo_dir = tmp_path / "fifo"
    fifo_dir.mkdir()
    os.chmod(fifo_dir, 0o700)
    fifo = fifo_dir / BALANCE_HISTORY_NAME
    os.mkfifo(fifo, 0o600)
    assert read_balance_history(fifo) == {}
    sample_summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=15.0,
                captured_at=T0 + 3600.0,
                stale=False,
            )
        ]
    )
    assert BalanceHistoryRing(fifo, clock=lambda: T0 + 3660.0).record(sample_summary) is False
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)

    # 8. Symlink at destination is never overwritten on write
    assert BalanceHistoryRing(link, clock=lambda: T0 + 3660.0).record(sample_summary) is False
    assert link.is_symlink()


def test_balance_paces_rejects_future_and_post_captured_history_samples() -> None:
    now = T0 + 3600.0
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=20.0,
                captured_at=T0 + 3500.0,
                stale=False,
            )
        ]
    )
    # History contains a bogus future sample (after captured_at and after now) that would imply burn
    future_history = {
        ("moonshot", "USD"): (
            (T0 + 3000.0, 20.0),
            (T0 + 7200.0, 5.0),
        )
    }
    assert balance_paces(summary, future_history, now) == {}

    # History sample between captured_at and now is also rejected against captured_at
    post_cap_history = {
        ("moonshot", "USD"): (
            (T0, 20.0),
            (T0 + 3550.0, 10.0),
        )
    }
    assert balance_paces(summary, post_cap_history, now) == {}


# -- Config validation and snapshot backward compatibility --------------------------------------


def test_runway_config_validation_and_snapshot_roundtrip(tmp_path: Path) -> None:
    ok_toml = tmp_path / "ok.toml"
    ok_toml.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_runway_hours = 12.0\ncrit_runway_hours = 3.0\n",
        encoding="utf-8",
    )
    cfg = load_config(ok_toml)
    assert cfg.sources["api_balance"].options["warn_runway_hours"] == 12.0
    assert cfg.sources["api_balance"].options["crit_runway_hours"] == 3.0

    # crit_runway_hours > warn_runway_hours refused
    bad_order = tmp_path / "bad_order.toml"
    bad_order.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_runway_hours = 4.0\ncrit_runway_hours = 6.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="crit_runway_hours"):
        load_config(bad_order)

    # Negative refused
    bad_neg = tmp_path / "bad_neg.toml"
    bad_neg.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_runway_hours = -1.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="warn_runway_hours"):
        load_config(bad_neg)

    # Zero disables tier
    zero_ok = tmp_path / "zero.toml"
    zero_ok.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_runway_hours = 0\ncrit_runway_hours = 2.0\n",
        encoding="utf-8",
    )
    cfg_zero = load_config(zero_ok)
    assert cfg_zero.sources["api_balance"].options["warn_runway_hours"] == 0.0
    assert cfg_zero.sources["api_balance"].options["crit_runway_hours"] == 2.0

    # Snapshot roundtrip preserves runway thresholds and tolerates older snapshots without them
    snap_path = tmp_path / "snap" / "snapshot.json"
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot", currency="USD", available=12.0, captured_at=T0, stale=False
            )
        ],
        warn_below=5.0,
        crit_below=1.0,
        warn_runway_hours=10.0,
        crit_runway_hours=3.0,
    )
    write_snapshot(
        snap_path, Snapshot(version=SNAPSHOT_VERSION, taken=T0 + 10, host={}, balances=summary)
    )
    loaded = read_snapshot(snap_path)
    assert loaded is not None and loaded.balances == summary

    # Strip runway keys to simulate older snapshot -> defaults to 8.0 / 2.0
    raw = json.loads(snap_path.read_text(encoding="utf-8"))
    raw["balances"].pop("warn_runway_hours")
    raw["balances"].pop("crit_runway_hours")
    snap_path.write_text(json.dumps(raw), encoding="utf-8")
    os.chmod(snap_path, 0o600)
    older_loaded = read_snapshot(snap_path)
    assert older_loaded is not None and older_loaded.balances is not None
    assert older_loaded.balances.warn_runway_hours == 8.0
    assert older_loaded.balances.crit_runway_hours == 2.0


# -- Views, table, TUI, export, attention, and metrics ------------------------------------------


def test_views_table_tui_export_attention_and_metrics_with_burn_rate() -> None:
    now = T0 + 7200.0
    summary = BalanceSummary(
        accounts=[
            # Fresh, $18 left, burning $1.20/h -> 15h runway (ok, above warn_runway 8h)
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=18.0,
                cash=13.0,
                voucher=5.0,
                captured_at=now - 60.0,
                stale=False,
            ),
            # Fresh, $12 left, burning $8.00/h -> 1.5h runway (crit <= 2h, even though $12 > warn_below $5)
            BalanceAccount(
                provider="openai",
                currency="USD",
                available=12.0,
                captured_at=now - 60.0,
                stale=False,
            ),
            # Fresh, $10 left, burning $2.00/h -> 5h runway (warn <= 8h)
            BalanceAccount(
                provider="deepseek",
                currency="CNY",
                available=10.0,
                captured_at=now - 60.0,
                stale=False,
            ),
            # Stale account: burn rate must be omitted everywhere
            BalanceAccount(
                provider="staleprov",
                currency="USD",
                available=10.0,
                captured_at=T0,
                stale=True,
            ),
            # Static crit ($0.50 <= $1.00): static crit supersedes runway alert
            BalanceAccount(
                provider="emptyprov",
                currency="USD",
                available=0.50,
                captured_at=now - 60.0,
                stale=False,
            ),
        ],
        warn_below=5.0,
        crit_below=1.0,
        warn_runway_hours=8.0,
        crit_runway_hours=2.0,
    )
    history = {
        ("moonshot", "USD"): ((T0, 20.38), (now - 60.0, 18.0)),
        ("openai", "USD"): ((now - 3660.0, 20.0), (now - 60.0, 12.0)),
        ("deepseek", "CNY"): ((now - 3660.0, 12.0), (now - 60.0, 10.0)),
        ("staleprov", "USD"): ((T0 - 3600.0, 20.0), (T0, 10.0)),
        ("emptyprov", "USD"): ((now - 3660.0, 2.50), (now - 60.0, 0.50)),
    }
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=now, host={}, balances=summary)

    paces = balance_paces(summary, history, now)
    assert ("moonshot", "USD") in paces
    assert ("staleprov", "USD") not in paces

    views = build_views(snap, now, balance_history=history)
    by_prov = {b.provider: b for b in views.balances}
    assert by_prov["moonshot"].level == "ok"
    assert by_prov["moonshot"].burn_per_hour == pytest.approx(1.20, rel=1e-2)
    assert by_prov["moonshot"].runway_hours == pytest.approx(15.0, rel=1e-2)
    assert "burn $1.20/h, out in ~15h" in by_prov["moonshot"].text

    assert by_prov["openai"].level == "crit"
    assert "burn $8.00/h, out in ~1h30m" in by_prov["openai"].text
    assert by_prov["deepseek"].level == "warn"
    assert "burn CNY 2.00/h, out in ~5h" in by_prov["deepseek"].text

    assert by_prov["staleprov"].burn_per_hour is None
    assert by_prov["staleprov"].runway_hours is None
    assert "burn" not in by_prov["staleprov"].text

    # Table and TUI include formatted burn/runway text
    tbl = format_table(views, width=140)
    assert "burn $1.20/h, out in ~15h" in tbl
    assert "!! openai" in tbl
    assert "!  deepseek" in tbl

    page = build_quota_page(views, "")
    bal_rows = {it.a.provider: it.a.text for it in page.items if it.kind == "balance"}
    assert "burn $8.00/h, out in ~1h30m" in bal_rows["openai"]

    # Export views.json includes burn_per_hour / runway_hours when present, omits when None
    exported = views_to_dict(views, snapshot=snap, generated=now)
    exp_by_prov = {r["provider"]: r for r in exported["balances"]}
    assert exp_by_prov["moonshot"]["burn_per_hour"] == pytest.approx(1.20, rel=1e-2)
    assert exp_by_prov["moonshot"]["runway_hours"] == pytest.approx(15.0, rel=1e-2)
    assert "burn_per_hour" not in exp_by_prov["staleprov"]
    assert "runway_hours" not in exp_by_prov["staleprov"]

    # Attention: proactive crit for openai, warn for deepseek, none for moonshot (15h > 8h),
    # static crit only for emptyprov (no duplicate runway alert), stale warning only for staleprov
    attn = compute_attention(snap, now, AttentionPolicy(), balance_history=history)
    bal_attn = [a for a in attn if a.kind == "balance"]
    texts = {(a.severity, a.text) for a in bal_attn}
    assert ("crit", "balance openai burn $8.00/h, out in ~1h30m") in texts
    assert ("warn", "balance deepseek burn CNY 2.00/h, out in ~5h") in texts
    assert ("crit", "balance emptyprov low ($0.50)") in texts
    assert not any("emptyprov burn" in t for _, t in texts)
    assert not any("moonshot" in t for _, t in texts)
    assert not any("staleprov burn" in t for _, t in texts)

    # Metrics emit burn_per_hour and runway_hours for fresh accounts only
    m = render_metrics(snap, now, views=views, balance_history=history)
    assert "# TYPE fafo_api_balance_burn_per_hour gauge" in m
    assert "# TYPE fafo_api_balance_runway_hours gauge" in m
    assert 'fafo_api_balance_burn_per_hour{provider="openai",currency="USD"} 8' in m
    assert 'fafo_api_balance_runway_hours{provider="openai",currency="USD"} 1.5' in m
    assert 'fafo_api_balance_burn_per_hour{provider="staleprov",currency="USD"}' not in m

    # Source down suppresses burn/runway metrics
    snap_down = Snapshot(
        version=SNAPSHOT_VERSION,
        taken=now,
        host={},
        health=[SourceHealth(name="api_balance", status="down", last_ok=T0, error="corrupt")],
        balances=summary,
    )
    m_down = render_metrics(snap_down, now, balance_history=history)
    assert "fafo_api_balance_burn_per_hour" not in m_down
    assert "fafo_api_balance_runway_hours" not in m_down


# -- Collector integration ----------------------------------------------------------------------


def test_collector_records_balance_history_and_exports_views(tmp_path: Path) -> None:
    cache_dir = tmp_path / "bal"
    state_dir = tmp_path / "state"
    snap_path = state_dir / "snapshot.json"
    views_path = state_dir / "views.json"
    hist_path = state_dir / BALANCE_HISTORY_NAME

    now_box = [T0 + 60.0]
    cache = _write_private(
        cache_dir,
        "balances.json",
        json.dumps(
            {
                "accounts": [
                    {
                        "provider": "moonshot",
                        "currency": "USD",
                        "available": 20.0,
                        "captured_at": T0,
                    }
                ]
            }
        ),
    )
    cfg_file = tmp_path / "fafo.toml"
    cfg_file.write_text(
        f'[sources.api_balance]\nenabled = true\nbalance_cache = "{cache}"\n'
        "warn_runway_hours = 8.0\ncrit_runway_hours = 2.0\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    src = ApiBalanceSource(cache)
    col = Collector(cfg, [src], snap_path, clock=lambda: now_box[0], views_path=views_path)
    st = col._states[0]

    # First poll + history record
    col._poll(st)
    snap1 = col.snapshot()
    write_snapshot(snap_path, snap1)
    col._record_history(snap1)
    assert hist_path.exists()

    # Second poll 1 hour later after $4.00 burn -> $4.00/h, 4h runway (warn <= 8h)
    now_box[0] = T0 + 3660.0
    cache.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "provider": "moonshot",
                        "currency": "USD",
                        "available": 16.0,
                        "captured_at": T0 + 3600.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    col._poll(st)
    snap2 = col.snapshot()
    write_snapshot(snap_path, snap2)
    col._record_history(snap2)
    col._write_views(snap2)

    views_doc = json.loads(views_path.read_text(encoding="utf-8"))
    assert views_doc["balances"][0]["burn_per_hour"] == pytest.approx(4.0)
    assert views_doc["balances"][0]["runway_hours"] == pytest.approx(4.0)
    assert "burn $4.00/h, out in ~4h" in views_doc["balances"][0]["text"]
    assert any(a["kind"] == "balance" and "out in ~4h" in a["text"] for a in views_doc["attention"])

    # read_views also reads balance_history_path cleanly
    rv = read_views(snap_path, now_box[0], balance_history_path=hist_path)
    assert rv.balances[0].burn_per_hour == pytest.approx(4.0)
    assert rv.balances[0].runway_hours == pytest.approx(4.0)
