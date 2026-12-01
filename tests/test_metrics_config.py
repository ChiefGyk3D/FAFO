"""[metrics] config: off by default, ranges checked, hostile values raise only ConfigError."""

from pathlib import Path

import pytest

from fafo.config import ConfigError, load_config


def _cfg(tmp_path: Path, body: str):
    p = tmp_path / "fafo.toml"
    p.write_text(body)
    return load_config(p)


def test_absent_table_is_off(tmp_path):
    assert _cfg(tmp_path, "").metrics is None


def test_empty_table_is_still_off(tmp_path):
    assert _cfg(tmp_path, "[metrics]\n").metrics is None


def test_enabled_false_is_off(tmp_path):
    assert _cfg(tmp_path, "[metrics]\nenabled = false\n").metrics is None


def test_socket_only(tmp_path):
    m = _cfg(tmp_path, "[metrics]\nenabled = true\n").metrics
    assert m is not None and m.socket and not m.tcp
    assert m.max_connections == 4


def test_tcp_needs_port_and_token_file(tmp_path):
    body = "[metrics]\nenabled = true\ntcp = true\n"
    with pytest.raises(ConfigError):
        _cfg(tmp_path, body)
    with pytest.raises(ConfigError):
        _cfg(tmp_path, body + "tcp_port = 9109\n")
    with pytest.raises(ConfigError):
        _cfg(tmp_path, body + 'token_file = "/run/x/tok"\n')
    m = _cfg(tmp_path, body + 'tcp_port = 9109\ntoken_file = "/run/x/tok"\n').metrics
    assert m.tcp and m.tcp_port == 9109 and m.token_file == Path("/run/x/tok")


def test_a_literal_token_in_the_config_is_refused(tmp_path):
    with pytest.raises(ConfigError):
        _cfg(tmp_path, '[metrics]\nenabled = true\ntoken = "abcdefghijklmnopqrstuvwxyz012345"\n')


BASE = {
    "enabled": "true",
    "tcp": "true",
    "tcp_port": "9109",
    "token_file": '"/run/x/tok"',
}

HOSTILE = [
    ("enabled", "1"),
    ("enabled", '"yes"'),
    ("tcp", "1"),
    ("socket", "0"),
    ("bind", '"0.0.0.0"'),
    ("host", '"::"'),
    ("host", '"localhost"'),
    ("tcp_port", "80"),
    ("tcp_port", "70000"),
    ("tcp_port", "true"),
    ("tcp_port", "9109.5"),
    ("tcp_port", "nan"),
    ("tcp_port", "9" * 40),
    ("tcp_port", '"9109"'),
    ("max_connections", "0"),
    ("max_connections", "1000"),
    ("max_connections", "inf"),
    ("max_connections", "9" * 40),
    ("timeout_s", "0"),
    ("timeout_s", "-1"),
    ("timeout_s", "nan"),
    ("timeout_s", "inf"),
    ("timeout_s", "9" * 40),
    ("timeout_s", "true"),
    ("token_file", '"relative/tok"'),
    ("token_file", '""'),
    ("token_file", "5"),
    ("token_file", '"/a\\u0000b"'),
    ("token_file", '"/a\\nb"'),
    ("unknown", "1"),
]


@pytest.mark.parametrize(("key", "value"), HOSTILE)
def test_hostile_values_raise_only_config_error(tmp_path, key, value):
    table = dict(BASE)
    table[key] = value
    text = "[metrics]\n" + "".join(f"{k} = {v}\n" for k, v in table.items())
    with pytest.raises(ConfigError):
        _cfg(tmp_path, text)


def test_metrics_must_be_a_table(tmp_path):
    with pytest.raises(ConfigError):
        _cfg(tmp_path, "metrics = 3\n")


def test_shipped_example_block_loads(tmp_path):
    """The commented [metrics] block in config.example.toml, uncommented, is a valid config."""
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    lines = example.read_text(encoding="utf-8").splitlines()
    start = lines.index("# [metrics]")
    block = []
    for ln in lines[start:]:
        if not ln.startswith("# "):
            break
        block.append(ln[2:])
    assert len(block) >= 5  # something was collected
    m = _cfg(tmp_path, "\n".join(block) + "\n").metrics
    assert m is not None and m.socket and not m.tcp and m.tcp_port == 9109
