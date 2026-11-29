"""One canary per default-ignorable range of the Unicode DerivedCoreProperties list.

Ranges that the general category already covers (Cf, Mn) are listed too, so a change to the
category rules cannot drop them. Ranges outside Cc, Cf, Cs, Mn and Me (some are Cn or Lo) rely on
the explicit table in the masker."""

from __future__ import annotations

import pytest

from fafo.redact import mask_credentials, masked_text

SHORT = "Q7X2K9B4"  # short: only the flag rule can hide it

# (first, last) of each Default_Ignorable_Code_Point range. One canary is taken per range: its
# first, its last and, for the wide ones, a point inside.
RANGES = [
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
]
CANARIES = sorted({cp for lo, hi in RANGES for cp in (lo, (lo + hi) // 2, hi)})


def _leaks(out: str) -> bool:
    return bool(set(out.replace("<redacted>", "")) & set(SHORT))


def test_every_range_outside_the_category_rules_is_in_the_production_table():
    import unicodedata

    from fafo.redact import _DEFAULT_IGNORABLE

    assert len(RANGES) == 17 and len(CANARIES) >= 17
    outside = [
        cp for lo, hi in RANGES for cp in range(lo, min(hi, lo + 4000) + 1)
        if unicodedata.category(chr(cp)) not in ("Cc", "Cf", "Cs", "Mn", "Me")
    ]
    assert 0xFFF0 in outside and 0xE0000 in outside and 0x3164 in outside
    missing = [cp for cp in outside if not any(a <= cp <= b for a, b in _DEFAULT_IGNORABLE)]
    assert missing == [], [hex(c) for c in missing[:5]]


@pytest.mark.parametrize("cp", CANARIES, ids=lambda cp: f"U+{cp:04X}")
def test_a_range_canary_inside_a_flag_does_not_hide_it(cp):
    ch = chr(cp)
    assert not _leaks(masked_text("--tok" + ch + "en " + SHORT, 80))
    assert not _leaks(mask_credentials("--tok" + ch + "en " + SHORT))


@pytest.mark.parametrize("cp", [0xFFF0, 0xFFF4, 0xFFF8])
def test_the_fffx_range_reads_like_the_other_ignorables(cp):
    # the same reading as a code point that the category rules already cover
    assert masked_text("--tok" + chr(cp) + "en " + SHORT, 80) == masked_text(
        "--tok" + chr(0x2060) + "en " + SHORT, 80
    )
