"""Tests for vendor-neutral api_balance source, BALANCE view, alerts, metrics, and snapshot."""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from pathlib import Path

import pytest

from fafo.attention import AttentionPolicy, compute_attention
from fafo.cli import EXIT_ERROR, EXIT_OK, main
from fafo.collector import Collector
from fafo.config import DEFAULT_ENABLED, SOURCE_NAMES, ConfigError, SourceCfg, load_config
from fafo.metrics import render_metrics
from fafo.model import SNAPSHOT_VERSION, BalanceAccount, BalanceSummary, Snapshot, SourceHealth
from fafo.pace import quota_keys
from fafo.registry import build
from fafo.render.export import encode_bounded, views_to_dict
from fafo.render.table import format_json, format_table
from fafo.render.tui import build_quota_page
from fafo.render.view import build_views
from fafo.source import Ctx
from fafo.sources.api_balance import (
    MAX_ACCOUNTS,
    MAX_BYTES,
    REASONS,
    ApiBalanceError,
    ApiBalanceSource,
)
from fafo.store import read_snapshot, write_snapshot

NOW = 1_800_000_600.0
CAPTURED = 1_800_000_000.0


def _ctx(now: float = NOW) -> Ctx:
    return Ctx(cfg=SourceCfg(), clock=lambda: now, log=logging.getLogger("test.api_balance"))


def _write_cache(directory: Path, payload: bytes | str, name: str = "balances.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / name
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    path.write_bytes(data)
    os.chmod(path, 0o600)
    return path


def _fake_stat(
    monkeypatch: pytest.MonkeyPatch,
    *,
    regular: bool,
    mode: int | None = None,
    uid: int | None = None,
) -> None:
    """Replace selected fields in fstat results for files or directories (matches test_sources_quota_claude)."""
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


def _sample_doc(**overrides: object) -> dict:
    acct: dict[str, object] = {
        "provider": "moonshot",
        "currency": "USD",
        "available": 18.42,
        "cash": 13.42,
        "voucher": 5.00,
        "captured_at": CAPTURED,
    }
    acct.update(overrides)
    return {"accounts": [acct]}


# -- Source parsing, schema, and security -------------------------------------------------------


def test_valid_single_and_multi_account(tmp_path: Path) -> None:
    doc = {
        "accounts": [
            {
                "provider": "moonshot",
                "currency": "USD",
                "available": 18.42,
                "cash": 13.42,
                "voucher": 5.0,
                "captured_at": CAPTURED,
            },
            {
                "provider": "deepseek",
                "currency": "CNY",
                "available": 42.5,
                "spent": 10.0,
                "budget": 100.0,
                "captured_at": CAPTURED,
            },
        ]
    }
    cache = _write_cache(tmp_path / "bal", json.dumps(doc))
    res = ApiBalanceSource(cache).collect(_ctx())
    assert res.status == "ok"
    assert res.balances is not None
    assert len(res.balances.accounts) == 2
    m = res.balances.accounts[0]
    assert m.provider == "moonshot"
    assert m.currency == "USD"
    assert m.available == 18.42
    assert m.cash == 13.42
    assert m.voucher == 5.0
    assert m.stale is False
    d = res.balances.accounts[1]
    assert d.provider == "deepseek"
    assert d.currency == "CNY"
    assert d.spent == 10.0
    assert d.budget == 100.0


def test_relative_single_component_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bal_dir = tmp_path / "rel"
    _write_cache(bal_dir, json.dumps(_sample_doc()), name="balances.json")
    monkeypatch.chdir(bal_dir)
    res = ApiBalanceSource(Path("balances.json")).collect(_ctx())
    assert res.status == "ok"
    assert res.balances is not None
    assert len(res.balances.accounts) == 1
    assert res.balances.accounts[0].provider == "moonshot"


def test_negative_cash_overdraft_allowed_and_negative_voucher_refused(tmp_path: Path) -> None:
    cache = _write_cache(
        tmp_path / "bal",
        json.dumps(_sample_doc(available=-1.25, cash=-1.25, voucher=0.0)),
    )
    res = ApiBalanceSource(cache).collect(_ctx())
    assert res.balances is not None
    assert res.balances.accounts[0].available == -1.25
    assert res.balances.accounts[0].cash == -1.25

    for field_name in ("voucher", "spent", "budget"):
        bad = _write_cache(
            tmp_path / f"bad-{field_name}",
            json.dumps(_sample_doc(**{field_name: -0.01})),
        )
        with pytest.raises(ApiBalanceError) as exc_info:
            ApiBalanceSource(bad).collect(_ctx())
        assert str(exc_info.value) == "schema"


def test_stale_detection_and_future_skew(tmp_path: Path) -> None:
    cache = _write_cache(tmp_path / "bal", json.dumps(_sample_doc(captured_at=NOW - 3600)))
    res = ApiBalanceSource(cache, stale_after_s=1800.0).collect(_ctx(NOW))
    assert res.status == "stale"
    assert res.balances is not None
    assert res.balances.accounts[0].stale is True

    # Small clock skew (<= 300s) is tolerated and clamped to now
    cache_skew = _write_cache(tmp_path / "skew", json.dumps(_sample_doc(captured_at=NOW + 120)))
    res_skew = ApiBalanceSource(cache_skew).collect(_ctx(NOW))
    assert res_skew.balances is not None
    assert res_skew.balances.accounts[0].captured_at == NOW
    assert res_skew.balances.accounts[0].stale is False

    # Excessive future timestamp refused
    cache_future = _write_cache(tmp_path / "fut", json.dumps(_sample_doc(captured_at=NOW + 600)))
    with pytest.raises(ApiBalanceError) as exc_info:
        ApiBalanceSource(cache_future).collect(_ctx(NOW))
    assert str(exc_info.value) == "schema"


def test_missing_file_and_empty_accounts_return_absent(tmp_path: Path) -> None:
    d = tmp_path / "bal"
    d.mkdir()
    os.chmod(d, 0o700)
    res = ApiBalanceSource(d / "missing.json").collect(_ctx())
    assert res.status == "absent"
    assert res.balances is None

    empty = _write_cache(tmp_path / "empty", json.dumps({"accounts": []}))
    res_empty = ApiBalanceSource(empty).collect(_ctx())
    assert res_empty.status == "absent"
    assert res_empty.balances is None


def test_security_file_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Symlink file refused
    d = tmp_path / "sym"
    real = _write_cache(d, json.dumps(_sample_doc()), name="real.json")
    link = d / "link.json"
    link.symlink_to(real)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(link).collect(_ctx())
    assert str(exc.value) == "refused"

    # 2. Symlink parent directory refused
    real_dir = tmp_path / "realdir"
    _write_cache(real_dir, json.dumps(_sample_doc()), name="balances.json")
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(link_dir / "balances.json").collect(_ctx())
    assert str(exc.value) == "refused"

    # 2b. Ancestor symlink directory refused
    anc_real = tmp_path / "anc_real" / "sub"
    _write_cache(anc_real, json.dumps(_sample_doc()), name="balances.json")
    anc_link = tmp_path / "anc_link"
    anc_link.symlink_to(tmp_path / "anc_real")
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(anc_link / "sub" / "balances.json").collect(_ctx())
    assert str(exc.value) == "refused"

    # 3. Mode 0644 refused (simulated via fstat to avoid creating overly permissive files on disk)
    bad_mode = _write_cache(tmp_path / "mode", json.dumps(_sample_doc()))
    with monkeypatch.context() as mp:
        _fake_stat(mp, regular=True, mode=stat.S_IFREG | 0o644)
        with pytest.raises(ApiBalanceError) as exc:
            ApiBalanceSource(bad_mode).collect(_ctx())
        assert str(exc.value) == "refused"

    # 4. Group-writable parent directory refused (simulated via fstat)
    gw_dir = tmp_path / "gw"
    gw_file = _write_cache(gw_dir, json.dumps(_sample_doc()))
    with monkeypatch.context() as mp:
        _fake_stat(mp, regular=False, mode=stat.S_IFDIR | 0o770)
        with pytest.raises(ApiBalanceError) as exc:
            ApiBalanceSource(gw_file).collect(_ctx())
        assert str(exc.value) == "refused"

    # 5. FIFO refused without hanging
    fifo_dir = tmp_path / "fifo"
    fifo_dir.mkdir()
    os.chmod(fifo_dir, 0o700)
    fifo_path = fifo_dir / "balances.json"
    os.mkfifo(fifo_path, 0o600)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(fifo_path).collect(_ctx())
    assert str(exc.value) == "refused"


def test_oversized_and_corrupt_json_refused(tmp_path: Path) -> None:
    # Oversized > 64 KiB
    big = _write_cache(tmp_path / "big", b" " * (MAX_BYTES + 1))
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(big).collect(_ctx())
    assert str(exc.value) == "too_large"

    # NaN / Infinity
    for bad_token in ("NaN", "Infinity", "-Infinity", "1e400"):
        raw = (
            '{"accounts":[{"provider":"moonshot","currency":"USD",'
            f'"available":{bad_token},"captured_at":{int(CAPTURED)}}}]}}'
        )
        p = _write_cache(tmp_path / f"tok-{bad_token}", raw)
        with pytest.raises(ApiBalanceError) as exc:
            ApiBalanceSource(p).collect(_ctx())
        assert str(exc.value) == "corrupt"

    # Duplicate keys
    dup = (
        '{"accounts":[{"provider":"moonshot","provider":"evil","currency":"USD",'
        f'"available":10.0,"captured_at":{int(CAPTURED)}}}]}}'
    )
    p_dup = _write_cache(tmp_path / "dup", dup)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_dup).collect(_ctx())
    assert str(exc.value) == "corrupt"

    # Excessive nesting depth
    deep = _write_cache(tmp_path / "deep", "[" * 12 + "]" * 12)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(deep).collect(_ctx())
    assert str(exc.value) == "corrupt"

    # Oversized integer (> 20 digits)
    huge_int = (
        '{"accounts":[{"provider":"moonshot","currency":"USD",'
        f'"available":123456789012345678901,"captured_at":{int(CAPTURED)}}}]}}'
    )
    p_int = _write_cache(tmp_path / "huge", huge_int)
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_int).collect(_ctx())
    assert str(exc.value) == "corrupt"


def test_schema_validation_and_control_char_sanitization(tmp_path: Path) -> None:
    # Control chars stripped from provider
    doc = _sample_doc(provider="moon\x1b[31mshot\x07")
    p = _write_cache(tmp_path / "ctrl", json.dumps(doc))
    res = ApiBalanceSource(p).collect(_ctx())
    assert res.balances is not None
    assert res.balances.accounts[0].provider == "moonshot"

    # Control-only provider refused
    p_empty = _write_cache(tmp_path / "ctrl-only", json.dumps(_sample_doc(provider="\x1b[31m")))
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_empty).collect(_ctx())
    assert str(exc.value) == "schema"

    # Credential-shaped, over-length (>32 chars), or non-identifier provider refused
    for bad_prov in (
        "sk-" + "a" * 32,
        "ghp_" + "0" * 36,
        "a" * 33,
        "bad provider",
        "bad/provider",
        "bad.provider",
    ):
        p_bad = _write_cache(
            tmp_path / f"prov-{abs(hash(bad_prov))}", json.dumps(_sample_doc(provider=bad_prov))
        )
        with pytest.raises(ApiBalanceError) as exc:
            ApiBalanceSource(p_bad).collect(_ctx())
        assert str(exc.value) == "schema"

    # Invalid currencies refused
    for bad_cur in ("usd", "US$", "", "TOOLONGCUR", "US\nD"):
        p_cur = _write_cache(
            tmp_path / f"cur-{abs(hash(bad_cur))}", json.dumps(_sample_doc(currency=bad_cur))
        )
        with pytest.raises(ApiBalanceError) as exc:
            ApiBalanceSource(p_cur).collect(_ctx())
        assert str(exc.value) == "schema"

    # Unknown top-level key and unknown account key refused
    p_top = _write_cache(tmp_path / "top", json.dumps({**_sample_doc(), "extra": 1}))
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_top).collect(_ctx())
    assert str(exc.value) == "schema"

    p_acct = _write_cache(tmp_path / "acct", json.dumps(_sample_doc(secret="sk-123")))
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_acct).collect(_ctx())
    assert str(exc.value) == "schema"
    assert "sk-123" not in str(exc.value)
    assert str(exc.value) in REASONS

    # > MAX_ACCOUNTS refused
    many = {
        "accounts": [
            {"provider": f"p{i}", "currency": "USD", "available": 10.0, "captured_at": CAPTURED}
            for i in range(MAX_ACCOUNTS + 1)
        ]
    }
    p_many = _write_cache(tmp_path / "many", json.dumps(many))
    with pytest.raises(ApiBalanceError) as exc:
        ApiBalanceSource(p_many).collect(_ctx())
    assert str(exc.value) == "schema"


# -- Config, registry, and doctor ---------------------------------------------------------------


def test_config_and_registry_opt_in_and_validation(tmp_path: Path) -> None:
    assert "api_balance" in SOURCE_NAMES
    assert "api_balance" not in DEFAULT_ENABLED

    # Missing balance_cache when enabled -> ConfigError at build()
    cfg_path = tmp_path / "missing_path.toml"
    cfg_path.write_text("[sources.api_balance]\nenabled = true\n", encoding="utf-8")
    cfg = load_config(cfg_path)
    with pytest.raises(ConfigError, match="balance_cache"):
        build(cfg, {})

    # crit_below > warn_below -> ConfigError
    bad_thresh = tmp_path / "bad_thresh.toml"
    bad_thresh.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_below = 2.0\ncrit_below = 3.0\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="crit_below"):
        load_config(bad_thresh)

    # Zero disables threshold cleanly
    zero_ok = tmp_path / "zero_ok.toml"
    zero_ok.write_text(
        '[sources.api_balance]\nenabled = true\nbalance_cache = "/tmp/x.json"\n'
        "warn_below = 0\ncrit_below = 1.0\n",
        encoding="utf-8",
    )
    cfg_zero = load_config(zero_ok)
    assert cfg_zero.sources["api_balance"].options["warn_below"] == 0.0
    assert cfg_zero.sources["api_balance"].options["crit_below"] == 1.0


def test_doctor_exercises_api_balance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _write_cache(
        tmp_path / "bal",
        json.dumps(_sample_doc(captured_at=int(time.time()))),
    )
    cfg_file = tmp_path / "fafo.toml"
    cfg_file.write_text(
        "[sources.host]\nenabled = false\n"
        "[sources.claude]\nenabled = false\n"
        "[sources.codex]\nenabled = false\n"
        "[sources.gemini]\nenabled = false\n"
        "[sources.codex_quota]\nenabled = false\n"
        f'[sources.api_balance]\nenabled = true\nbalance_cache = "{cache}"\n',
        encoding="utf-8",
    )
    rc = main(["doctor", "--config", str(cfg_file)])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "api_balance ok balances=1 accounts" in out

    # Mode 0644 -> doctor reports down with fixed reason word only (simulated via fstat)
    with monkeypatch.context() as mp:
        _fake_stat(mp, regular=True, mode=stat.S_IFREG | 0o644)
        rc_bad = main(["doctor", "--config", str(cfg_file)])
        out_bad = capsys.readouterr().out
        assert rc_bad == EXIT_ERROR
        assert "api_balance down ApiBalanceError: refused" in out_bad


# -- Snapshot roundtrip, views, table, TUI, export, attention, metrics --------------------------


def test_snapshot_roundtrip_and_quota_isolation(tmp_path: Path) -> None:
    snap_path = tmp_path / "snap" / "snapshot.json"
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=18.42,
                cash=13.42,
                voucher=5.0,
                captured_at=CAPTURED,
                stale=False,
            ),
            BalanceAccount(
                provider="deepseek",
                currency="CNY",
                available=-0.5,
                cash=-0.5,
                spent=12.0,
                budget=50.0,
                captured_at=CAPTURED - 3600,
                stale=True,
            ),
        ],
        warn_below=5.0,
        crit_below=1.0,
    )
    snap = Snapshot(
        version=SNAPSHOT_VERSION,
        taken=NOW,
        host={},
        quota={
            "claude": {
                "five_hour": {"used_pct": 25.0, "resets_in_s": 3600, "as_of": NOW, "stale": False}
            }
        },
        balances=summary,
    )
    write_snapshot(snap_path, snap)
    loaded = read_snapshot(snap_path)
    assert loaded is not None
    assert loaded.version == SNAPSHOT_VERSION
    assert loaded.balances == summary
    assert quota_keys(loaded.quota) == ["claude"]

    # Snapshot without balances omits the key for backward compatibility
    snap_no_bal = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={})
    snap_path_2 = tmp_path / "snap" / "snapshot2.json"
    write_snapshot(snap_path_2, snap_no_bal)
    raw = json.loads(snap_path_2.read_text(encoding="utf-8"))
    assert "balances" not in raw
    assert read_snapshot(snap_path_2) is not None
    assert "balances" not in json.loads(format_json(snap_no_bal, NOW))


def test_views_table_tui_export_attention_and_metrics() -> None:
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=18.42,
                cash=13.42,
                voucher=5.0,
                captured_at=CAPTURED,
                stale=False,
            ),
            BalanceAccount(
                provider="openai",
                currency="USD",
                available=3.5,
                captured_at=CAPTURED,
                stale=False,
            ),
            BalanceAccount(
                provider="deepseek",
                currency="CNY",
                available=0.75,
                captured_at=NOW - 3600,
                stale=True,
            ),
        ],
        warn_below=5.0,
        crit_below=1.0,
    )
    snap = Snapshot(
        version=SNAPSHOT_VERSION,
        taken=NOW,
        host={},
        quota={
            "claude": {
                "five_hour": {"used_pct": 25.0, "resets_in_s": 3600, "as_of": NOW, "stale": False}
            }
        },
        balances=summary,
    )
    views = build_views(snap, NOW)
    by_prov = {b.provider: b for b in views.balances}
    assert by_prov["moonshot"].level == "ok"
    assert by_prov["moonshot"].text == "$18.42 (cash $13.42, voucher $5.00)"
    assert by_prov["openai"].level == "warn"
    assert by_prov["openai"].text == "$3.50"
    assert by_prov["deepseek"].level == "crit"
    assert by_prov["deepseek"].text == "CNY 0.75 stale 1h"

    # Table: BALANCE [account] right after QUOTA [account]
    tbl = format_table(views, width=120)
    assert "QUOTA [account]" in tbl
    assert "BALANCE [account]" in tbl
    assert tbl.index("QUOTA [account]") < tbl.index("BALANCE [account]")
    assert "moonshot  $18.42 (cash $13.42, voucher $5.00)" in tbl
    assert "!  openai  $3.50" in tbl
    assert "!! deepseek  CNY 0.75 stale 1h" in tbl

    # TUI Quota page includes BALANCE section and supports filtering
    page = build_quota_page(views, "")
    kinds = [it.kind for it in page.items]
    assert "quota" in kinds
    assert "balance" in kinds
    filtered = build_quota_page(views, "cny")
    assert [it.a.provider for it in filtered.items if it.kind == "balance"] == ["deepseek"]

    # Export views.json includes balances (and omits when empty)
    exported = views_to_dict(views, snapshot=snap, generated=NOW)
    assert "balances" in exported
    assert len(exported["balances"]) == 3
    encoded = encode_bounded(exported)
    assert b"moonshot" in encoded

    empty_views = build_views(Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}), NOW)
    assert "balances" not in views_to_dict(empty_views, generated=NOW)

    # Attention: crit + warn with (stale reading) note
    attn = compute_attention(snap, NOW, AttentionPolicy())
    bal_attn = [a for a in attn if a.kind == "balance"]
    assert len(bal_attn) == 2
    assert bal_attn[0].severity == "crit"
    assert "deepseek" in bal_attn[0].text
    assert "(stale reading)" in bal_attn[0].text
    assert bal_attn[1].severity == "warn"
    assert "openai" in bal_attn[1].text
    assert "(stale reading)" not in bal_attn[1].text

    # Metrics: fafo_api_balance_available emits fresh readings only; stale is flagged explicitly
    metrics_text = render_metrics(snap, NOW, views=views)
    assert "# TYPE fafo_api_balance_available gauge" in metrics_text
    assert 'fafo_api_balance_available{provider="moonshot",currency="USD"} 18.42' in metrics_text
    assert 'fafo_api_balance_available{provider="deepseek",currency="CNY"}' not in metrics_text
    assert 'fafo_api_balance_stale{provider="moonshot",currency="USD"} 0' in metrics_text
    assert 'fafo_api_balance_stale{provider="deepseek",currency="CNY"} 1' in metrics_text

    # Metrics without balances omits the family
    metrics_empty = render_metrics(Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}), NOW)
    assert "fafo_api_balance_available" not in metrics_empty
    assert "fafo_api_balance_stale" not in metrics_empty

    # Metrics when api_balance health is down suppresses fresh available values and flags stale=1
    snap_down = Snapshot(
        version=SNAPSHOT_VERSION,
        taken=NOW,
        host={},
        health=[SourceHealth(name="api_balance", status="down", last_ok=CAPTURED, error="corrupt")],
        balances=summary,
    )
    metrics_down = render_metrics(snap_down, NOW)
    assert 'fafo_api_balance_available{provider="moonshot",currency="USD"}' not in metrics_down
    assert 'fafo_api_balance_stale{provider="moonshot",currency="USD"} 1' in metrics_down


def test_collector_reages_retained_balances_on_failure(tmp_path: Path) -> None:
    cache = _write_cache(tmp_path / "bal", json.dumps(_sample_doc(captured_at=CAPTURED)))
    now_box = [NOW]
    cfg_file = tmp_path / "fafo.toml"
    cfg_file.write_text(
        f'[sources.api_balance]\nenabled = true\nbalance_cache = "{cache}"\nstale_after_s = 1800\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    src = ApiBalanceSource(cache, stale_after_s=1800.0)
    col = Collector(cfg, [src], tmp_path / "snap.json", clock=lambda: now_box[0])
    st = col._states[0]
    col._poll(st)
    snap_ok = col.snapshot()
    assert snap_ok.balances is not None
    assert snap_ok.balances.accounts[0].stale is False

    # Corrupt cache -> next poll fails, retained balance becomes stale immediately
    cache.write_text("{not valid json", encoding="utf-8")
    col._poll(st)
    snap_fail = col.snapshot()
    assert snap_fail.balances is not None
    assert snap_fail.balances.accounts[0].stale is True


def test_partial_stale_multi_account_preserves_fresh_accounts(tmp_path: Path) -> None:
    doc = {
        "accounts": [
            {
                "provider": "moonshot",
                "currency": "USD",
                "available": 25.0,
                "captured_at": NOW - 60,
            },
            {
                "provider": "deepseek",
                "currency": "CNY",
                "available": 10.0,
                "captured_at": NOW - 7200,
            },
        ]
    }
    cache = _write_cache(tmp_path / "bal", json.dumps(doc))
    cfg_file = tmp_path / "fafo.toml"
    cfg_file.write_text(
        f'[sources.api_balance]\nenabled = true\nbalance_cache = "{cache}"\nstale_after_s = 1800\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    src = ApiBalanceSource(cache, stale_after_s=1800.0)
    col = Collector(cfg, [src], tmp_path / "snap.json", clock=lambda: NOW)
    st = col._states[0]
    col._poll(st)
    snap = col.snapshot()
    assert snap.balances is not None
    by_prov = {a.provider: a for a in snap.balances.accounts}
    assert by_prov["moonshot"].stale is False
    assert by_prov["deepseek"].stale is True

    views = build_views(snap, NOW)
    v_by_prov = {b.provider: b for b in views.balances}
    assert v_by_prov["moonshot"].stale is False
    assert v_by_prov["deepseek"].stale is True

    metrics_text = render_metrics(snap, NOW, views=views)
    assert 'fafo_api_balance_available{provider="moonshot",currency="USD"} 25' in metrics_text
    assert 'fafo_api_balance_stale{provider="moonshot",currency="USD"} 0' in metrics_text
    assert 'fafo_api_balance_available{provider="deepseek",currency="CNY"}' not in metrics_text
    assert 'fafo_api_balance_stale{provider="deepseek",currency="CNY"} 1' in metrics_text


def test_persisted_snapshot_reages_balances_at_render_time(tmp_path: Path) -> None:
    snap_path = tmp_path / "snap" / "snapshot.json"
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="openai",
                currency="USD",
                available=3.0,
                captured_at=CAPTURED,
                stale=False,
            )
        ],
        warn_below=5.0,
        crit_below=1.0,
        stale_after_s=1800.0,
    )
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, balances=summary)
    write_snapshot(snap_path, snap)
    loaded = read_snapshot(snap_path)
    assert loaded is not None
    assert loaded.balances is not None
    assert loaded.balances.accounts[0].stale is False

    # Later render after stale_after_s has elapsed re-ages the stored reading to stale
    later = CAPTURED + 3600.0
    views = build_views(loaded, later)
    assert views.balances[0].stale is True
    assert "stale 1h" in views.balances[0].text

    attn = compute_attention(loaded, later, AttentionPolicy())
    bal_attn = [a for a in attn if a.kind == "balance"]
    assert len(bal_attn) == 1
    assert "(stale reading)" in bal_attn[0].text

    metrics_text = render_metrics(loaded, later, views=views)
    assert 'fafo_api_balance_available{provider="openai",currency="USD"}' not in metrics_text
    assert 'fafo_api_balance_stale{provider="openai",currency="USD"} 1' in metrics_text


def test_stale_high_balance_emits_attention_warning() -> None:
    summary = BalanceSummary(
        accounts=[
            BalanceAccount(
                provider="moonshot",
                currency="USD",
                available=25.0,
                captured_at=NOW - 3600.0,
                stale=True,
            )
        ],
        warn_below=5.0,
        crit_below=1.0,
        stale_after_s=1800.0,
    )
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host={}, balances=summary)
    attn = compute_attention(snap, NOW, AttentionPolicy())
    bal_attn = [a for a in attn if a.kind == "balance"]
    assert len(bal_attn) == 1
    assert bal_attn[0].severity == "warn"
    assert "moonshot" in bal_attn[0].text
    assert "stale reading" in bal_attn[0].text
