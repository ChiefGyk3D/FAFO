"""Union of two readings, and the wider set of invisible code points.

Every token from either reading that is masked hides its original word, so no reading is ever
chosen by counting markers: decoys cannot steer the choice. Invisible means default-ignorable,
format, control, surrogate or combining (Mn, Me): removed with no break when glued, a break when
split."""

from __future__ import annotations

import pytest

from fafo.redact import mask_credentials, masked_text

# Built from pieces, made up: 60 characters of uppercase letters and digits. Split at offsets 22
# to 38 both halves are shorter than the 40-character run rule.
CANARY = "A1B2C3D4" * 7 + "E5F6"
SHORT = "Q7X2K9B4"  # short: only the flag and key rules can hide it
DECOY = "--token" + chr(0x200B) + "abc"  # masked in the split reading, not in the glued one

# Default-ignorable code points outside Cc, Cf and Cs, plus combining marks (Mn, Me).
TABLE = [
    0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x180B, 0x180F, 0xFE00, 0xFE0F,
    0x17B4, 0x17B5, 0x2060, 0x206F, 0xE0001, 0xE0FFF, 0x0301, 0x20DD,
]


def _leaks(out: str, canary: str = CANARY) -> bool:
    """A canary character outside the redaction marker is a leak."""
    return bool(set(out.replace("<redacted>", "")) & set(canary))


@pytest.mark.parametrize("cp", TABLE)
@pytest.mark.parametrize("offset", [22, 30, 38])
def test_table_code_point_inside_a_run_does_not_hide_it(cp, offset):
    text = CANARY[:offset] + chr(cp) + CANARY[offset:]
    assert not _leaks(masked_text(text, 60))
    assert not _leaks(mask_credentials(text))


@pytest.mark.parametrize("cp", TABLE)
def test_table_code_point_inside_a_flag_does_not_hide_the_flag(cp):
    ch = chr(cp)
    assert not _leaks(masked_text("--tok" + ch + "en " + SHORT, 60), SHORT)
    assert not _leaks(masked_text("--token" + ch + " " + SHORT, 60), SHORT)
    assert not _leaks(masked_text("--token " + ch + SHORT, 60), SHORT)


@pytest.mark.parametrize("cp", TABLE)
def test_table_code_point_in_a_key_value_pair_does_not_hide_the_value(cp):
    ch = chr(cp)
    assert not _leaks(masked_text("password" + ch + "=" + CANARY, 60))
    assert not _leaks(masked_text("password" + "=" + ch + CANARY, 60))


@pytest.mark.parametrize("cp", TABLE)
def test_table_code_point_in_benign_text_stays_readable(cp):
    assert masked_text("hello" + chr(cp) + "world", 60) == "hello world"


@pytest.mark.parametrize("order", ["before", "after"])
def test_many_decoys_cannot_steer_the_choice(order):
    """Forty masked decoys (masked only in the split reading) and one real credential with an
    invisible inside it (masked only in the glued reading), in either order."""
    real = CANARY[:30] + chr(0x200B) + CANARY[30:]
    decoys = [DECOY] * 40
    parts = [*decoys, real] if order == "before" else [real, *decoys]
    out = masked_text(" ".join(parts), 4000)
    assert not _leaks(out)
    assert out.count("<redacted>") >= 40
