"""The narrowed plain-key predicate covers every key word that the earlier name test covered."""

from __future__ import annotations

import pytest

from fafo.redact import _plain_key

# Frozen copy of the earlier key words: the substring list and the whole-word list.
OLD_SUBSTR = (
    "token", "secret", "pass", "pwd", "auth", "bearer", "cred", "key", "private", "cookie",
    "session", "phrase", "jwt", "signature",
)
OLD_WORDS = ("sid", "pw", "p", "pin", "otp", "sig", "pat")
EXTRA = ("authentication", "sessionid", "password")  # the earlier test covered these by substring


def test_the_frozen_list_is_not_empty():
    assert len(OLD_SUBSTR) == 14 and len(OLD_WORDS) == 7


@pytest.mark.parametrize("word", OLD_SUBSTR + OLD_WORDS + EXTRA)
def test_every_old_key_word_is_a_plain_key(word):
    assert _plain_key(word)
    assert _plain_key(word.upper())
    assert _plain_key(word + "s")
    assert _plain_key(word + "2")


@pytest.mark.parametrize("word", OLD_SUBSTR + EXTRA)
def test_a_compound_ending_in_an_old_key_word_is_a_plain_key(word):
    for prefix in ("x", "j"):
        assert _plain_key(prefix + word)
        assert _plain_key(prefix + word + "s")
        assert _plain_key(prefix + word + "7")
    assert _plain_key("x" + word)
    assert _plain_key("X" + word.upper())
    assert _plain_key("x" + word + "s")
    assert _plain_key("x" + word + "2")


@pytest.mark.parametrize("word", ["monkey", "hockey", "turkey", "compass", "author", "GhAuthError"])
def test_ordinary_words_are_not_plain_keys(word):
    assert not _plain_key(word)
