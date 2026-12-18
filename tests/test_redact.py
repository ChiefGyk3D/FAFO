import json
from pathlib import Path

import pytest

from fafo.redact import redact_argv, sanitize_text

FIXTURE = Path(__file__).parent / "fixtures" / "argv_secrets.json"
CASES = json.loads(FIXTURE.read_text())
ESC = "\x1b"
BEL = "\x07"


def _value_flags(case):
    """Fixture cases treat every shown dash-prefixed token as a flag taking a value."""
    return frozenset(a for a in case["show"] if a.startswith("-"))


def test_fixture_collected():
    assert len(CASES) >= 10


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_secret_never_in_output(case):
    out = redact_argv(case["argv"], set(case["show"]), value_flags=_value_flags(case))
    assert case["secrets"], "fixture case must name a secret"
    for secret in case["secrets"]:
        assert secret not in out, f"{secret!r} leaked in {out!r}"


def test_guard_bites_on_naive_join():
    """Negative case: a naive join leaks in every case, so the assertion is meaningful."""
    for case in CASES:
        naive = " ".join(case["argv"])
        assert any(s in naive for s in case["secrets"]), case["name"]


def test_exe_basename_and_shown_args_kept():
    out = redact_argv(["/usr/bin/codex", "exec", "--model", "gpt-5", "do the thing"],
                      {"exec", "--model"}, value_flags=frozenset({"--model"}))
    assert out == "codex exec --model gpt-5 <arg>"


def test_ssh_identity_path_kept():
    out = redact_argv(["ssh", "-i", "/path/key", "host"], {"-i"}, value_flags=frozenset({"-i"}))
    assert out == "ssh -i /path/key <arg>"


def test_shown_flag_equals_form_kept():
    assert redact_argv(["codex", "--model=gpt-5"], {"--model"}, value_flags=frozenset({"--model"})) == "codex --model=gpt-5"


def test_env_prefix_not_shown():
    assert redact_argv(["GH_TOKEN=abc", "cmd"], set()) == "<env> cmd"


def test_empty_argv():
    assert redact_argv([], {"x"}) == ""


def test_very_long_argv_bounded():
    argv = ["tool", *["--token=abc123"] * 100_000]
    out = redact_argv(argv, set())
    assert len(out) <= 1000
    assert "abc123" not in out


def test_one_huge_arg_bounded():
    out = redact_argv(["tool", "x" * 5_000_000], set())
    assert out == "tool <arg>"


def test_non_str_and_surrogate_items_safe():
    bad = b"\xff\xfe--token=zzz".decode("utf-8", "surrogateescape")
    mixed: list = ["tool", bad, b"raw", None, 5]
    out = redact_argv(mixed, {bad})
    assert "zzz" not in out
    out.encode("utf-8")  # must be encodable


def test_control_chars_in_shown_args_stripped():
    out = redact_argv(["tool", "--model", f"a{ESC}[31mb"], {"--model"},
                      value_flags=frozenset({"--model"}))
    assert ESC not in out


def test_sanitize_osc_bel():
    assert sanitize_text(f"{ESC}]0;pwn{BEL}ok") == "ok"


def test_sanitize_osc_st():
    assert sanitize_text(f"{ESC}]8;;http://x{ESC}\\link") == "link"


def test_sanitize_csi():
    assert sanitize_text(f"{ESC}[31;1mred{ESC}[0m") == "red"


def test_sanitize_unterminated_osc_dropped_to_end():
    assert sanitize_text(f"ok{ESC}]0;never ends") == "ok"


def test_sanitize_unterminated_csi_and_lone_esc():
    assert sanitize_text(f"a{ESC}[31;") == "a"
    assert sanitize_text(f"a{ESC}") == "a"


def test_sanitize_c0_c1_and_8bit_csi():
    assert sanitize_text("a\x00b\x07c\nd\x7fe\x85f\x9b31mg") == "a b c d e f g"


def test_sanitize_bidi_and_surrogates():
    s = "a" + chr(0x202E) + "b" + b"\xff".decode("utf-8", "surrogateescape")
    assert sanitize_text(s) == "a b"


def test_sanitize_truncates():
    assert sanitize_text("x" * 500) == "x" * 200
    assert sanitize_text("abcdef", 3) == "abc"
    assert sanitize_text("abc", 0) == ""


def test_sanitize_huge_hostile_input():
    s = (ESC + "]") * 200_000 + (ESC + "[") * 200_000
    assert sanitize_text(s) == ""


def test_sanitize_text_scans_only_a_bounded_multiple_of_max_len(monkeypatch):
    import fafo.redact as r

    seen = []
    real = r._strip
    monkeypatch.setattr(r, "_strip", lambda s, *a: (seen.append(len(s)), real(s, *a))[1])
    out = sanitize_text("a" * 5_000_000, 20)
    assert out == "a" * 20
    assert seen and max(seen) <= r.SANITIZE_SCAN_FACTOR * 20 + r.SANITIZE_SCAN_SLACK


def test_sanitize_text_scan_constants_are_the_documented_contract():
    import fafo.redact as r

    assert (r.SANITIZE_SCAN_FACTOR, r.SANITIZE_SCAN_SLACK) == (8, 256)


def test_sanitize_text_fills_max_len_only_while_the_scanned_prefix_has_visible_text():
    import fafo.redact as r

    max_len = 200
    bound = r.SANITIZE_SCAN_FACTOR * max_len + r.SANITIZE_SCAN_SLACK
    # documented: the output may be shorter than max_len when the scanned prefix is mostly
    # controls. Visible text that starts inside the bound is kept up to the bound.
    assert sanitize_text("\0" * (bound - 10) + "A" * 200, max_len) == "A" * 10
    assert sanitize_text("\0" * bound + "A" * 200, max_len) == ""
    assert sanitize_text("\0" * (bound - 300) + "A" * 400, max_len) == "A" * 200


def _bound_cases(max_len):
    import fafo.redact as r

    esc = chr(27)
    seqs = (
        esc + "]0;title" + chr(7),
        esc + "]0;title" + esc + "\\",
        esc + "[31;1m",
        esc + "Pdata" + esc + "\\",
        esc + "X" + "note" + chr(7),
        esc + "c",
    )
    bound = r.SANITIZE_SCAN_FACTOR * max_len + r.SANITIZE_SCAN_SLACK
    for seq in seqs:
        # shift 0: the last character of the sequence is the last scanned one. A larger shift
        # moves the sequence right, so it is cut; shift len(seq): it starts at the bound.
        for shift in range(-3, len(seq) + 2):
            start = bound - len(seq) + shift  # index where the sequence starts
            text = "AB" + chr(0) * (start - 2) + seq + "Z" * 50
            visible_after = max(0, bound - (start + len(seq))) if shift <= 0 else 0
            yield seq, shift, text, "AB" + (" " + "Z" * min(visible_after, 50) if visible_after else "")


def test_sanitize_text_bound_cuts_an_escape_sequence_whole_at_the_real_bound():
    esc = chr(27)
    seen = 0
    for seq, shift, text, expected in _bound_cases(20):
        out = sanitize_text(text, 20)
        assert out == expected, (seq, shift, out)
        assert esc not in out
        seen += 1
    assert seen > 30


def test_sanitize_text_bound_case_with_the_opener_as_the_last_scanned_character():
    import fafo.redact as r

    max_len = 20
    bound = r.SANITIZE_SCAN_FACTOR * max_len + r.SANITIZE_SCAN_SLACK
    esc = chr(27)
    text = "AB" + chr(0) * (bound - 3) + esc + "]0;title" + chr(7) + "ZZZZ"
    assert text[bound - 1] == esc
    assert sanitize_text(text, max_len) == "AB"


def test_sanitize_text_large_hostile_input_is_cheap():
    import time

    esc = chr(27)
    t = time.perf_counter()
    assert sanitize_text(esc * 3_000_000, 50) == ""
    assert sanitize_text(esc + "]0;" + "t" * 3_000_000, 50) == ""
    assert time.perf_counter() - t < 2.0
