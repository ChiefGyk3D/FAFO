"""Host-wide zombie attention line (#225): off by default, bounded, sanitized. Synthetic data."""

from __future__ import annotations

import json

import pytest
from test_config_sources import write
from test_sources_host import NO_GPU, StubProbe, make_ctx

from fafo import hostzombies
from fafo.attention import AttentionPolicy, compute_attention
from fafo.config import ConfigError, load_config
from fafo.model import SNAPSHOT_VERSION, Proc, Snapshot
from fafo.registry import SOURCE_FACTORIES
from fafo.sources.host import HostSource

NOW = 1_000_000.0


def row(pid, ppid=1, name="app", status="sleeping", created=NOW - 600):
    return {"pid": pid, "ppid": ppid, "name": name, "status": status, "create_time": created}


class TableProbe(StubProbe):
    def __init__(self, rows):
        super().__init__()
        self.rows = rows
        self.calls = 0

    def process_table(self):
        self.calls += 1
        return list(self.rows), len(self.rows)


def snap(host, procs=()):
    return Snapshot(version=SNAPSHOT_VERSION, taken=NOW, host=host, procs=list(procs))


def lines(s, **pol):
    return [i for i in compute_attention(s, NOW, AttentionPolicy(**pol)) if "z-state-host" in i.text]


# -- scan ------------------------------------------------------------------------------------


def test_scan_names_the_parent_of_each_zombie():
    out = hostzombies.scan([row(1, 0, "init"), row(50, 1, "gnome-shell"), row(60, 50, "x", "zombie")])
    assert out["procs"] == [{"pid": 60, "parent": "gnome-shell", "started": NOW - 600}]
    assert out["scanned"] == 3 and out["truncated"] is False


def test_scan_cleans_control_characters_in_names():
    out = hostzombies.scan([row(50, 1, "evil\x1b[31m\nname"), row(60, 50, "z", "zombie")])
    parent = out["procs"][0]["parent"]
    assert "\x1b" not in parent and "\n" not in parent and parent


def test_scan_unknown_parent_and_junk_rows():
    out = hostzombies.scan(["junk", {"pid": "x"}, row(60, 999, "z", "zombie"), row(61, None, "z", "zombie")])
    assert [p["parent"] for p in out["procs"]] == ["unknown", "unknown"]


def test_scan_cap_on_rows_read():
    rows = [row(i) for i in range(1, hostzombies.MAX_SCAN + 50)]
    rows.append(row(99999, 1, "late", "zombie"))  # past the cap: never looked at
    out = hostzombies.scan(rows)
    assert out["scanned"] == hostzombies.MAX_SCAN and out["truncated"] is True and out["procs"] == []


def test_scan_one_malformed_create_time_drops_only_that_row():
    out = hostzombies.scan([
        row(1, 0, "init"),
        row(60, 1, "z", "zombie", created=10**400),  # math.isfinite raises OverflowError on this
        row(61, 1, "z", "zombie"),
    ])
    assert [p["pid"] for p in out["procs"]] == [60, 61]
    assert out["procs"][0]["started"] == 0.0 and out["procs"][1]["started"] == NOW - 600


def test_scan_total_above_rows_marks_truncated():
    assert hostzombies.scan([row(1)], total=5)["truncated"] is True
    assert hostzombies.scan([row(1)], total=1)["truncated"] is False
    assert hostzombies.scan([row(1)], total="junk")["truncated"] is False


def test_probe_reads_exactly_the_documented_cap_and_reports_truncation():
    from fafo.sources.host import Probe

    pulled = []

    class Info:
        def __init__(self, i):
            self.info = row(i)

    def gen():
        for i in range(1, hostzombies.MAX_SCAN + 500):
            pulled.append(i)
            yield Info(i)

    class FakePs:
        def process_iter(self, attrs):
            return gen()

        def pids(self):
            return list(range(1, hostzombies.MAX_SCAN + 500))

    probe = Probe.__new__(Probe)
    probe._ps = FakePs()
    rows, total = probe.process_table()
    assert len(rows) == hostzombies.MAX_SCAN == len(pulled)
    assert total == hostzombies.MAX_SCAN + 499
    assert hostzombies.scan(rows, total)["truncated"] is True


def test_scan_cap_on_zombies_kept():
    rows = [row(i, 1, "z", "zombie") for i in range(10, 10 + hostzombies.MAX_KEPT + 20)]
    assert len(hostzombies.scan(rows)["procs"]) == hostzombies.MAX_KEPT


# -- source toggle ---------------------------------------------------------------------------


def src(probe, **kw):
    return HostSource(probe=probe, nvidia_smi=NO_GPU, **kw)


def test_off_by_default_no_scan_no_key():
    probe = TableProbe([row(60, 1, "z", "zombie")])
    res = src(probe).collect(make_ctx())
    assert "zombies" not in res.host and probe.calls == 0


def test_on_adds_zombies_and_stays_json_safe():
    res = src(TableProbe([row(1, 0, "init"), row(60, 1, "z", "zombie")]), zombies=True).collect(make_ctx())
    assert res.host["zombies"]["procs"][0]["parent"] == "init"
    json.dumps(res.host)


def test_scan_failure_drops_only_the_scan():
    class Boom(TableProbe):
        def process_table(self):
            raise OSError("denied")

    res = src(Boom([]), zombies=True).collect(make_ctx())
    assert "zombies" not in res.host and res.host["load1"] == 0.5 and res.status in (None, "ok")


def test_config_option_default_off_and_on(tmp_path):
    assert load_config(None).sources["host"].options == {}
    cfg = load_config(write(tmp_path, "[sources.host]\nzombies = true\n"))
    assert cfg.sources["host"].options == {"zombies": True}


@pytest.mark.parametrize("val", ['"yes"', "1", "[true]"])
def test_config_option_must_be_boolean(tmp_path, val):
    with pytest.raises(ConfigError, match="sources.host.zombies"):
        load_config(write(tmp_path, f"[sources.host]\nzombies = {val}\n"))


def test_registry_passes_the_toggle(tmp_path):
    for text, want in (("", False), ("[sources.host]\nzombies = true\n", True)):
        cfg = load_config(write(tmp_path, text))
        s = SOURCE_FACTORIES["host"](cfg.sources["host"], cfg, {})
        assert s._zombies is want


# -- attention line --------------------------------------------------------------------------


def host_with(*procs):
    return {"zombies": {"scanned": 9, "truncated": False, "procs": list(procs)}}


def z(pid, parent="gnome-shell", up=600):
    return {"pid": pid, "parent": parent, "started": NOW - up}


def test_one_line_names_parents_and_oldest():
    items = lines(snap(host_with(z(1), z(2), z(3, "pytest", 7800))))
    assert len(items) == 1
    assert items[0].text == (
        "zombie 3 procs outside AI sessions, parents gnome-shell 2, pytest 1, "
        "oldest 2h10m (reason z-state-host)"
    )
    assert items[0].severity == "warn" and items[0].kind == "zombie"


def test_no_data_no_line():
    assert lines(snap({})) == []
    assert lines(snap(host_with())) == []


def test_parents_named_are_capped_at_three():
    items = lines(snap(host_with(*(z(i, f"app{i}") for i in range(1, 7)))))
    assert len(items) == 1 and "+3 more" in items[0].text
    assert items[0].text.count("app") == 3


def test_zombie_already_listed_by_a_session_is_not_counted_again():
    listed = Proc(1, 5, 7, "claude", "bash", 0.0, 0, NOW - 60, zombie=True)
    items = lines(snap(host_with(z(1), z(2)), procs=[listed]))
    assert "zombie 1 proc outside" in items[0].text
    assert lines(snap(host_with(z(1)), procs=[listed])) == []


def test_hostile_snapshot_data_is_neutralized():
    items = lines(snap(host_with(z(1, "bad\x1b]0;x\x07\nname"), {"pid": "x"}, "junk", z(2, 5))))
    assert items and "\x1b" not in items[0].text and "\n" not in items[0].text
    assert lines(snap({"zombies": {"procs": "nope"}})) == []


def test_attention_disabled_hides_the_line():
    assert lines(snap(host_with(z(1))), enabled=False) == []
