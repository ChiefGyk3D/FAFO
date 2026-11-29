"""Secret key words followed by a value: a dash-led value after a plain key, a dash-led value
after a key with a colon, and values after keys that end in a plural or digit. A CamelCase
exception or error type that only contains a secret word ("GhAuthError:") is not a key."""

from __future__ import annotations

import pytest

from fafo.redact import masked_text

# Made up: uppercase letters only, so it shares no character with the key words in these tests
# (token2, keys, secrets, password) or with the error type names.
CANARY = "QXZJWVFG"


def _leaks(out: str) -> bool:
    return bool(set(out.replace("<redacted>", "")) & set(CANARY))


@pytest.mark.parametrize(
    "text",
    [
        "password -" + CANARY,
        "password: -" + CANARY,
        "--token -" + CANARY,
        "keys: " + CANARY,
        "token2: " + CANARY,
        "secrets: " + CANARY,
    ],
)
def test_value_after_a_secret_key_is_masked(text):
    out = masked_text(text, 80)
    assert "<redacted>" in out and not _leaks(out), out


@pytest.mark.parametrize(
    "text",
    [
        "copilot down GhAuthError: token expired or rejected",
        "ValueError: token here",
        "GhAuthError: token",
    ],
)
def test_error_type_key_leaves_the_message_readable(text):
    assert masked_text(text, 200) == text


def test_negative_prose_after_a_plain_key_word_is_not_masked():
    assert masked_text("my token is abc123", 60) == "my token is abc123"


@pytest.mark.parametrize(
    "text",
    [
        "monkey -wrench",
        "hockey -stick now",
        "turkey -dinner",
        "author -notes",
        "GhAuthError -retry",
        "ValueError -again",
    ],
)
def test_a_word_that_only_contains_a_key_word_leaves_a_dash_led_word_readable(text):
    assert masked_text(text, 200) == text


@pytest.mark.parametrize(
    "text",
    ["api_key -" + CANARY, "accessToken -" + CANARY, "keys -" + CANARY, "key2 -" + CANARY],
)
def test_compound_and_plural_keys_still_mask_a_dash_led_value(text):
    out = masked_text(text, 80)
    assert "<redacted>" in out and not _leaks(out), out


@pytest.mark.parametrize(
    "text",
    [
        "clientsecret = " + CANARY,
        "ACCESSTOKEN : " + CANARY,
        "dbpassword -" + CANARY,
        "accesstoken2 = " + CANARY,
        "accesstoken2 -" + CANARY,
        "authtoken -" + CANARY,
        "apikey -" + CANARY,
        "privatekey -" + CANARY,
        "sessioncookie -" + CANARY,
        "ACCESSTOKEN -" + CANARY,
        "clientsecrets -" + CANARY,
        "monkey = " + CANARY,
        "monkey : " + CANARY,
    ],
)
def test_compound_key_names_keep_masking_their_values(text):
    out = masked_text(text, 80)
    assert "<redacted>" in out and not _leaks(out), out


@pytest.mark.parametrize(
    "text", ["compass -north", "turkey -sandwich", "keyboard -layout", "author -x", "pinned -x"]
)
def test_ordinary_words_do_not_start_a_dash_led_value(text):
    assert masked_text(text, 80) == text


@pytest.mark.parametrize("word", ["jsessionid", "xsessionid", "phpsessionid"])
@pytest.mark.parametrize("form", ["{w} = ", "{w} : ", "{w} -"])
def test_session_id_compounds_mask_their_values(word, form):
    out = masked_text(form.format(w=word) + CANARY, 80)
    assert "<redacted>" in out and not _leaks(out), out


@pytest.mark.parametrize(
    "text",
    [
        "turnkey -layout",
        "turnkeys -layout",
        "smokey -x",
        "pokey -x",
        "pallbearer -x",
        "cupbearer -x",
        "obsession -x",
        "possession -x",
        "paraphrase -x",
        "catchphrase -x",
        "betoken -x",
        "Turnkey -layout",
    ],
)
def test_common_words_that_end_in_a_key_word_leave_a_dash_led_word_readable(text):
    assert masked_text(text, 80) == text


@pytest.mark.parametrize("text", ["passkey -" + CANARY, "keyphrase -" + CANARY, "xkey -" + CANARY])
def test_credential_compounds_stay_masked_next_to_the_exemptions(text):
    out = masked_text(text, 80)
    assert "<redacted>" in out and not _leaks(out), out
