"""The canonical text sanitizer: hostile fixtures built from code points, plus a seeded fuzz."""

from __future__ import annotations

import random
import time
import unicodedata

import pytest

from fafo.redact import sanitize_text

ESC = chr(0x1B)
BEL = chr(7)
NUL = chr(0)
DEL = chr(0x7F)
CSI8 = chr(0x9B)
ST8 = chr(0x9C)
DCS8 = chr(0x90)
OSC8 = chr(0x9D)
BIDI = [chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))]
ZERO_WIDTH = [chr(c) for c in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x00AD)]
SEPARATORS = [chr(0x2028), chr(0x2029)]
FILLERS = [chr(c) for c in (0x034F, 0x115F, 0x3164, 0xFE0F, 0xFFA0, 0xE0041, 0xE0001)]
PRIVATE_UNASSIGNED = [chr(0xE000), chr(0xF8FF), chr(0x0378), chr(0xFFFE)]


def printable_only(text: str) -> bool:
    return all(ch == " " or ch.isprintable() for ch in text)


SEQUENCES = {
    "csi": f"{ESC}[31;1m",
    "csi8": f"{CSI8}31m",
    "osc_bel": f"{ESC}]0;title{BEL}",
    "osc_st": f"{ESC}]0;title{ESC}\\",
    "osc_st8": f"{ESC}]0;title{ST8}",
    "osc8_intro": f"{OSC8}0;title{ST8}",
    "hyperlink": f"{ESC}]8;;http://example.invalid/{ESC}\\",
    "dcs": f"{ESC}Pq data{ESC}\\",
    "dcs8": f"{DCS8}q data{ST8}",
    "apc": f"{ESC}_app{ESC}\\",
    "pm": f"{ESC}^priv{ESC}\\",
    "sos": f"{ESC}Xstr{ESC}\\",
}


@pytest.mark.parametrize("name", sorted(SEQUENCES))
def test_sequence_leaves_no_raw_control_and_no_payload(name):
    out = sanitize_text(f"a{SEQUENCES[name]}b")
    assert out in ("ab", "a b")
    assert "title" not in out and "data" not in out and "priv" not in out


@pytest.mark.parametrize(
    "tail", [f"{ESC}]0;never ends", f"{ESC}[31;", f"{ESC}Pq", f"{ESC}", f"{CSI8}3", f"{DCS8}xx"]
)
def test_unterminated_sequences_are_removed_whole(tail):
    assert sanitize_text("keep" + tail) == "keep"


@pytest.mark.parametrize(
    "group", [BIDI, ZERO_WIDTH, SEPARATORS, FILLERS, PRIVATE_UNASSIGNED], ids=lambda g: hex(ord(g[0]))
)
def test_invisible_and_nonprintable_characters_are_removed(group):
    for ch in group:
        assert sanitize_text(f"a{ch}b") == "a b", hex(ord(ch))


def test_nul_del_c1_and_lone_surrogates_are_removed():
    s = "a" + NUL + "b" + DEL + "c" + chr(0x85) + "d" + chr(0xD800) + "e" + chr(0xDFFF) + "f"
    assert sanitize_text(s) == "a b c d e f"


def test_unicode_spaces_become_plain_spaces():
    assert sanitize_text("a" + chr(0xA0) + "b" + chr(0x2003) + "c" + chr(0x3000) + "d") == "a b c d"


def test_legitimate_non_ascii_letters_survive():
    s = "caf" + chr(0xE9) + " " + chr(0x65E5) + chr(0x672C) + " " + chr(0x3B1) + chr(0x3B2) + " e" + chr(0x301)
    assert sanitize_text(s) == unicodedata.normalize("NFC", s)  # accents compose, nothing is lost


def test_placeholder_mode_marks_removals_and_keeps_words_apart():
    assert sanitize_text(f"ab{SEQUENCES['csi']}cd", mark="?") == "ab?cd"
    assert sanitize_text("ab" + NUL + BEL + "cd", mark="?") == "ab?cd"
    assert sanitize_text(f"ab{BIDI[0]}cd", mark="?") == "ab?cd"
    assert sanitize_text("plain text", mark="?") == "plain text"
    assert printable_only(sanitize_text(f"{ESC}[2J{OSC8}x{ST8}{NUL}", mark="?"))


def test_overlong_input_is_bounded_before_any_scan(monkeypatch):
    import fafo.redact as r

    seen = []
    real = r._strip
    monkeypatch.setattr(r, "_strip", lambda s, *a, **k: (seen.append(len(s)), real(s, *a, **k))[1])
    sanitize_text("a" * 3_000_000, 10)
    assert seen and max(seen) <= r.SANITIZE_SCAN_FACTOR * 10 + r.SANITIZE_SCAN_SLACK


@pytest.mark.parametrize(
    "unit", [f"{ESC}]", f"{ESC}[", f"{ESC}P", f"{ESC}]0;x{ESC}", f"{ESC}[" + "1;" * 8, NUL, BIDI[0]]
)
def test_pathological_repetition_is_linear_time(unit):
    text = unit * 200_000
    start = time.perf_counter()
    out = sanitize_text(text, 50)
    assert time.perf_counter() - start < 2.0
    assert printable_only(out)


def _pool() -> list[str]:
    pool = [chr(c) for c in range(0x30)] + [chr(c) for c in range(0x7F, 0xA1)]
    pool += list("abcXYZ09 []();:?\\~") + [ESC, BEL, CSI8, ST8, DCS8, OSC8, ESC + "]", ESC + "["]
    pool += BIDI + ZERO_WIDTH + SEPARATORS + FILLERS + PRIVATE_UNASSIGNED
    pool += [chr(0xD800), chr(0xDBFF), chr(0xDC00), chr(0xE9), chr(0x65E5), chr(0x1F600), chr(0xA0)]
    return pool


def test_fuzz_random_strings_and_bytes_with_a_fixed_seed():
    rng = random.Random(194)
    pool = _pool()
    checked = 0
    for _ in range(3000):
        kind = rng.randrange(3)
        if kind == 0:
            s = "".join(rng.choice(pool) for _ in range(rng.randrange(0, 300)))
        elif kind == 1:
            raw = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 300)))
            s = raw.decode("utf-8", "surrogateescape")
        else:
            s = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 300))).decode("latin-1")
        max_len = rng.choice([1, 5, 40, 200])
        for mark in ("", "?"):
            out = sanitize_text(s, max_len, mark=mark)
            assert len(out) <= max_len
            assert printable_only(out), repr(s)
        full = sanitize_text(s, 4000)
        assert sanitize_text(full, 4000) == full  # idempotent
        checked += 1
    assert checked == 3000
