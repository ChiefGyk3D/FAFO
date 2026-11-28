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
