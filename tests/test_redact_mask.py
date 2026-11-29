import time

import pytest

from fafo.redact import mask_credentials, masked_text

TOKEN = "ghp_" + "a1B2" * 8


def test_masks_known_credential_shapes():
    text = (
        f"tool {TOKEN} https://user:pw@host/x Bearer abcdef token=abc123 "
        "GH_TOKEN=zzz " + "A" * 50
    )
    out = mask_credentials(text)
    for secret in (TOKEN, "user:pw", "abcdef", "abc123", "zzz", "A" * 50):
        assert secret not in out
    assert out.startswith("tool ")


def test_keeps_harmless_text():
    text = "claude --resume /usr/bin/claude exec"
    assert mask_credentials(text) == text


def test_masks_value_after_secret_named_flag():
    for cmd in (
        "tool --token hunter2 run",
        "tool --password hunter2",
        "tool -p hunter2 x",
        "tool --api-key hunter2",
        "tool --Secret hunter2",
    ):
        out = mask_credentials(cmd)
        assert "hunter2" not in out, cmd
        assert out.startswith("tool ")
    assert mask_credentials("tool --token hunter2 run") == "tool --token <redacted> run"


def test_non_secret_flags_do_not_mask_next_word():
    for cmd in (
        "tool --side left",
        "tool --verbose on",
        "tool --model gemma",
        "tool --token --verbose on",
    ):
        out = mask_credentials(cmd)
        assert out == cmd, cmd


def test_bounded_on_hostile_input():
    t0 = time.monotonic()
    out = mask_credentials("a" * 200_000 + " " + "=" * 50_000 + " token: " + "x" * 100_000)
    assert time.monotonic() - t0 < 2.0
    assert len(out) < 5_000
    assert mask_credentials("") == ""


# -- a run cut by the input cap, and normalizing before masking ---------------------------
# Built from pieces: 100 characters, no known credential prefix, so only the long-run rule
# can mask it. A cut prefix shorter than 40 characters is not a long run.
CANARY = "A1b2C3d4" * 12 + "Zq9w"
CAP = 4000  # mask_credentials reads at most MAX_REDACTED_LEN * 4 characters


def _no_canary_piece(out: str) -> bool:
    """No canary character outside the redaction marker: a single survivor is a leak too."""
    return not set(out.replace("<redacted>", "")) & set(CANARY)


@pytest.mark.parametrize("offset", [CAP - 1, CAP, CAP + 1, CAP + 50])
@pytest.mark.parametrize("lead", [" ", chr(27)])
def test_run_straddling_the_input_cap_leaks_no_piece(offset, lead):
    out = mask_credentials(lead * offset + CANARY)
    assert _no_canary_piece(out)


def test_control_characters_before_a_run_do_not_expose_its_prefix():
    out = mask_credentials(chr(27) * 3965 + CANARY)
    assert "<redacted>" in out and _no_canary_piece(out)


def test_masked_text_normalizes_before_it_cuts():
    out = masked_text(chr(27) * 1990 + CANARY, 2000)
    assert "<redacted>" in out and _no_canary_piece(out)
    assert masked_text("plain words", 60) == "plain words"


def test_a_cap_that_ends_in_whitespace_cuts_no_word():
    assert mask_credentials("status" + " " * (CAP - 6) + "tail") == "status"
    assert mask_credentials("status" + " " * (CAP + 10)) == "status"


def test_a_cap_that_ends_in_controls_after_a_space_cuts_no_word():
    assert mask_credentials("status " + chr(1) * (CAP - 7) + " tail") == "status"
    assert mask_credentials("status\t" + chr(1) * (CAP - 7) + "\ttail") == "status"


def test_a_cap_right_after_a_completed_escape_sequence_before_a_space_cuts_no_word():
    esc = chr(27) + "[0m"
    head = "status " + " " * (CAP - 7 - len(esc)) + esc
    assert len(head) == CAP
    assert mask_credentials(head + " tail") == "status"


def test_a_cap_in_the_middle_of_a_word_still_masks_it():
    assert "<redacted>" in mask_credentials("status " + "w" * (CAP - 7) + "wxyz")
    assert "<redacted>" in mask_credentials("status " + "w" * (CAP - 7) + chr(1) + "xyz")


def test_a_cap_right_after_a_completed_escape_sequence_inside_a_word_still_masks_it():
    esc = chr(27) + "[0m"
    head = "status " + "w" * (CAP - 7 - len(esc)) + esc
    assert len(head) == CAP
    assert "<redacted>" in mask_credentials(head + "tail")


def test_a_cap_inside_an_escape_sequence_inside_a_word_still_masks_it():
    head = "status " + "w" * (CAP - 7 - 2) + chr(27) + "["
    assert len(head) == CAP
    assert "<redacted>" in mask_credentials(head + "31mtail")


def test_a_cap_right_after_a_complete_word_cuts_no_word():
    esc = chr(27) + "[0m"
    pad = " " * (CAP - 2)
    assert mask_credentials(pad + "ab" + " tail") == "ab"
    assert mask_credentials(pad + "ab" + esc + " tail") == "ab"
    assert mask_credentials(pad + "ab" + "\t" + "tail") == "ab"
    pad = " " * (CAP - 2 - len(esc))
    assert mask_credentials(pad + "ab" + esc + " tail") == "ab"


def test_a_cap_right_before_an_escape_sequence_that_ends_a_word_cuts_no_word():
    esc = chr(27) + "[0m"
    assert mask_credentials(" " * (CAP - 2) + "ab" + esc + " tail") == "ab"


def test_a_cap_right_before_an_escape_sequence_inside_a_word_masks_it():
    esc = chr(27) + "[0m"
    assert "<redacted>" in mask_credentials(" " * (CAP - 2) + "ab" + esc + "cd tail")


def test_a_cap_that_ends_in_controls_of_a_later_word_cuts_no_visible_word():
    assert mask_credentials("status " + chr(1) * (CAP - 7) + "tail") == "status"
    esc = chr(27) + "[0m"
    assert mask_credentials("status " + chr(1) * (CAP - 7 - len(esc)) + esc + "tail") == "status"


@pytest.mark.parametrize("sep", [chr(1), chr(0x200B), chr(0xFFF0), chr(0xAD), chr(1) * 3])
def test_a_cap_after_a_complete_word_then_a_control_then_a_space_cuts_no_word(sep):
    assert mask_credentials(" " * (CAP - 2) + "ab" + sep + " tail") == "ab"


@pytest.mark.parametrize("sep", [chr(1), chr(0x200B), chr(0xFFF0), chr(1) * 3])
def test_a_cap_after_a_word_then_a_control_then_more_word_masks_it(sep):
    assert "<redacted>" in mask_credentials(" " * (CAP - 2) + "ab" + sep + "tail")


def test_a_cap_followed_by_more_controls_than_the_peek_sees_masks_the_word():
    assert "<redacted>" in mask_credentials(" " * (CAP - 2) + "ab" + chr(1) * 400 + " tail")


def test_a_cap_inside_an_osc_sequence_whose_rest_starts_with_a_space_masks_the_word():
    esc = chr(27)
    head = " " * (CAP - 4) + "ab" + esc + "]"
    assert len(head) == CAP
    assert "<redacted>" in mask_credentials(head + " x" + chr(7) + "cd")


def test_a_cap_inside_a_csi_sequence_whose_rest_starts_with_a_space_masks_the_word():
    esc = chr(27)
    head = " " * (CAP - 4) + "ab" + esc + "["
    assert len(head) == CAP
    assert "<redacted>" in mask_credentials(head + " mcd")


def test_a_cap_inside_an_escape_sequence_that_leaves_a_space_after_it_masks_nothing():
    esc = chr(27)
    head = " " * (CAP - 4) + "ab" + esc + "["
    assert mask_credentials(head + "31m tail") == "ab"
