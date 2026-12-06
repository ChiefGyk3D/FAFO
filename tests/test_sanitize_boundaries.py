"""Boundary preservation and combining-mark policy of the canonical text scrub (#194)."""

from __future__ import annotations

import json
import time
import unicodedata
from pathlib import Path

import pytest

from fafo.redact import sanitize_text

ESC = chr(0x1B)
_CORPUS_FILE = Path(__file__).parents[1] / "mods" / "claude-fafo" / "hooks" / "sanitize_corpus.test.ts"
# The TypeScript file is `export const corpus = <JSON>`, so the pane test and this one read one list.
CORPUS = json.JSONDecoder().raw_decode(_CORPUS_FILE.read_text().split("export const corpus = ", 1)[1])[0]


def test_corpus_was_collected():
    assert len(CORPUS) >= 15


@pytest.mark.parametrize("case", CORPUS, ids=lambda c: c["name"])
def test_parity_corpus(case):
    assert sanitize_text(case["input"], case["cap"]) == case["expected"]


def test_default_keeps_a_boundary_where_text_was_removed():
    assert sanitize_text(f"ALLOW{ESC}[31mED") == "ALLOW ED"


def test_explicit_empty_mark_still_deletes():
    # The opt-in for a caller that truly needs deletion.
    assert sanitize_text(f"ALLOW{ESC}[31mED", mark="") == "ALLOWED"


def test_negative_a_guard_that_joins_would_be_caught():
    assert sanitize_text(f"ALLOW{ESC}[31mED") != "ALLOWED"


def test_marks_never_exceed_two_per_base_for_any_run_length():
    for n in (1, 2, 3, 8, 500):
        out = sanitize_text("x" + chr(0x338) * n)
        assert out == "x" + chr(0x338) * min(n, 2)


def test_every_mark_run_in_output_has_a_base_and_at_most_two():
    s = "a" + chr(0x301) * 5 + " " + chr(0x300) * 3 + "b" + chr(0x20DD) * 4 + chr(0x903) * 4
    out = sanitize_text(s, 500)
    run, prev_base = 0, False
    for ch in out:
        if unicodedata.category(ch).startswith("M"):
            assert prev_base, repr(out)
            run += 1
            assert run <= 2, repr(out)
        else:
            run = 0
            prev_base = ch != " "


def test_ten_million_characters_stay_fast():
    for unit in ("a" + chr(0x338) * 9, chr(0x338), ESC + "[", "a "):
        text = unit * (10_000_000 // len(unit))
        start = time.perf_counter()
        out = sanitize_text(text, 160)
        assert time.perf_counter() - start < 1.0
        assert len(out) <= 160


def test_split_status_words_stay_apart_in_the_views(tmp_path):
    from fafo.model import SNAPSHOT_VERSION, Session, Snapshot, Stamped
    from fafo.render.export import views_to_dict
    from fafo.render.view import build_views

    now = 1_000_000.0
    s = Session(
        pid=1, agent="claude", session_id="sid-1", project=Stamped("proj", now),
        project_rule="cwd-name", task=f"waiting for APPROVAL{ESC}[31mED", state="busy",
        branch="main", worktree="/work/example", started=now - 100, cpu=1.0, rss=1024,
        name=f"ALLOW{ESC}[31mED", address="sid-1",
    )
    snap = Snapshot(version=SNAPSHOT_VERSION, taken=now, host={}, sessions=[s], procs=[])
    doc = views_to_dict(build_views(snap, now), snapshot=snap, generated=now)
    text = json.dumps(doc, ensure_ascii=False)
    assert "ALLOW ED" in text and "APPROVAL ED" in text
    assert "ALLOWED" not in text and "APPROVALED" not in text


# ---- end to end: every display and ingest path keeps the boundary -----------------------------

SPLIT = f"ALLOW{ESC}[31mED"


def test_collector_ingest_keeps_the_boundary(tmp_path):
    from fafo.collector import _scrub
    from fafo.config import Config

    cfg = Config(sources={}, aliases={}, snapshot_path=tmp_path / "s.json", show_args=set())
    assert _scrub({"task": SPLIT, "list": [SPLIT]}, cfg) == {"task": "ALLOW ED", "list": ["ALLOW ED"]}


def test_tui_cells_events_and_line_hint_keep_the_boundary():
    from fafo.model import SNAPSHOT_VERSION, Snapshot, SourceHealth
    from fafo.render import events as ev
    from fafo.render import tui
    from fafo.render.line import render_line

    assert tui.fit(SPLIT, 20).strip() == "ALLOW ED"
    assert tui._one_line(SPLIT) == "ALLOW ED"
    assert ev._label(SPLIT) == "ALLOW ED"
    now = 1_000_000.0
    snap = Snapshot(
        version=SNAPSHOT_VERSION, taken=now, host={}, sessions=[], procs=[],
        health=[SourceHealth(SPLIT, "down", now - 1, "")],
    )
    line = render_line(snap, now, width=200, color=False, stale_after=60.0, quiet=False)
    assert "ALLOW ED" in line and "ALLOWED" not in line


def test_the_tokenizer_still_deletes_by_design():
    from fafo.redact import _normalize, _normalize_glued

    assert _normalize_glued(f"se{ESC}[31mcret") == "secret"
    assert _normalize(f"se{ESC}[31mcret") == "se cret"


# ---- round 2: no allowlist or credential decision on a deleted-join form ---------------------


def test_argv_flag_with_removed_data_never_equals_an_allowlisted_flag():
    from fafo.redact import redact_argv

    out = redact_argv(["tool", "--ver" + ESC + "[31m" + "bose"], {"--verbose"})
    assert out == "tool <arg>" or "--verbose" not in out, out
    assert "--verbose" not in out
    # the clean one is still shown
    assert redact_argv(["tool", "--verbose"], {"--verbose"}) == "tool --verbose"


def test_argv_value_with_removed_data_is_not_glued_into_a_clean_word():
    from fafo.redact import redact_argv

    for mode in ("allowlist", "safe"):
        out = redact_argv(
            ["tool", "--out", "safe" + ESC + "[31m" + "name"], {"--out"},
            value_flags=frozenset({"--out"}), mode=mode,
        )
        assert "safename" not in out, (mode, out)
        assert "--out" in out


def test_argv_removed_data_cannot_hide_a_credential_shape():
    from fafo.redact import redact_argv

    key = "sk-" + "a1B2c3D4e5F6g7H8"
    split = "sk-a1B2c3" + ESC + "[31m" + "D4e5F6g7H8"
    for mode in ("allowlist", "safe"):
        out = redact_argv(["tool", "--out", split], {"--out"}, value_flags=frozenset({"--out"}), mode=mode)
        assert key not in out and "a1B2c3D4e5F6g7H8" not in out, (mode, out)


def test_executable_with_removed_data_is_not_joined_into_a_safe_name():
    from fafo.redact import redact_argv

    out = redact_argv(["py" + ESC + "[0m" + "thon", "x"], set())
    assert not out.startswith("python")


def test_mask_credentials_still_masks_a_split_secret_word():
    from fafo.redact import mask_credentials

    out = mask_credentials("run pass" + ESC + "[31m" + "word=hunter2xyz")
    assert "hunter2xyz" not in out


def test_no_source_decision_runs_on_a_deleted_join():
    import inspect
    import re

    import fafo.redact as r

    root = Path(__file__).parents[1] / "src" / "fafo"
    hits = []
    for f in sorted(root.rglob("*.py")):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if re.search(r'_strip\([^)]*,\s*""\)', line):
                hits.append((f.name, n))
    assert hits  # the scan found the opt-in, so it is looking at the right text
    # deletion exists in one place only: the glued reading of the credential mask
    assert {h[0] for h in hits} == {"redact.py"}
    allowed = inspect.getsource(r._normalize_glued) + inspect.getsource(r._glued_keep_marks)
    assert len(hits) == allowed.count('_strip(s, "")')
    assert "_normalize_glued" not in inspect.getsource(r.redact_argv)
    assert "_normalize_glued" not in inspect.getsource(r._safe_tail)
    assert "_glued_keep_marks" not in inspect.getsource(r._safe_tail)


# ---- round 3: combining marks cannot hide a credential from the mask ------------------------

MARK = chr(0x301)


def _splits(text: str, mark: str = MARK):
    """The text with one mark at every position (including the ends)."""
    return [text[:i] + mark + text[i:] for i in range(len(text) + 1)]


def _argv_shows(secret: str, token: str, *, mode: str) -> bool:
    from fafo.redact import redact_argv

    out = redact_argv(
        ["cmd", "--name", token], {"--name"}, value_flags=frozenset({"--name"}), mode=mode
    )
    return secret in out


KEY_SHAPES = [
    ("sk-abcdefghij", "sk-abcdefghij"),
    ("ghp_abcdefghijklmnop", "ghp_abcdefghijklmnop"),
    ("github_pat_abcdefghij", "github_pat_abcdefghij"),
    ("xoxb-abcdefghij", "xoxb-abcdefghij"),
    ("AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
    ("long run", "A1b2" * 12),
]


@pytest.mark.parametrize("name,secret", KEY_SHAPES, ids=[k[0] for k in KEY_SHAPES])
@pytest.mark.parametrize("mode", ["allowlist", "safe"])
def test_a_mark_at_any_position_never_shows_a_key_in_argv(name, secret, mode):
    for token in _splits(secret):
        assert not _argv_shows(secret, token, mode=mode), (mode, ascii(token))
        # nor the value with the mark in its middle (the mark is part of what is shown)
        from fafo.redact import redact_argv

        out = redact_argv(
            ["cmd", "--name", token], {"--name"}, value_flags=frozenset({"--name"}), mode=mode
        )
        assert MARK not in out or "<" in out, (mode, ascii(out))


def test_both_repros_from_round_3():
    from fafo.redact import redact_argv

    out = redact_argv(
        ["cmd", "--name", "sk-" + MARK + "abcdefghij"], {"--name"}, value_flags=frozenset({"--name"})
    )
    assert "abcdefghij" not in out
    out = redact_argv(["cmd", "tok" + MARK + "en=visiblevalue"], set(), mode="safe")
    assert "visiblevalue" not in out


def test_a_mark_inside_a_secret_flag_name_masks_its_value():
    from fafo.redact import redact_argv

    for flag in _splits("--token"):
        out = redact_argv(["cmd", flag, "hunter2value"], set(), mode="safe")
        assert "hunter2value" not in out, ascii(flag)


def test_split_header_words_and_cookie_mask_the_next_value():
    from fafo.redact import redact_argv

    for word in ("Authorization:", "Cookie:", "--header", "Bearer"):
        for variant in (word[:3] + ESC + "[0m" + word[3:], word[:3] + MARK + word[3:],
                        word[:3] + chr(0x200B) + word[3:]):
            out = redact_argv(["cmd", variant, "sessionvalue99"], set(), mode="safe")
            assert "sessionvalue99" not in out, (ascii(variant), out)


def test_mask_credentials_and_argv_agree_on_marked_keys():
    from fafo.redact import mask_credentials, redact_argv

    for _, secret in KEY_SHAPES:
        for token in _splits(secret):
            masked = mask_credentials("run --name " + token)
            assert secret not in masked and "abcdefghij" not in masked.replace(MARK, ""), ascii(token)
            argv = redact_argv(
                ["cmd", "--name", token], {"--name"}, value_flags=frozenset({"--name"})
            )
            assert "abcdefghij" not in argv, ascii(token)


def test_a_url_with_userinfo_and_marks_is_masked_both_ways():
    from fafo.redact import mask_credentials, redact_argv

    url = "https://user:hunter2pass@example.invalid/x"
    for token in _splits(url):
        assert "hunter2pass" not in mask_credentials("go " + token), ascii(token)
        out = redact_argv(["cmd", "--name", token], {"--name"}, value_flags=frozenset({"--name"}))
        assert "hunter2pass" not in out, ascii(token)


def test_accented_and_non_latin_arguments_are_still_shown_when_not_secret():
    from fafo.redact import redact_argv

    out = redact_argv(
        ["cmd", "--name", "cafe" + MARK], {"--name"}, value_flags=frozenset({"--name"})
    )
    assert "caf" + chr(0xE9) in out


# ---- round 4: one classification for every token ----------------------------------------------

DECOR = [chr(0x301), chr(0x903), chr(0x488), chr(0x200B), ESC + "[0m"]  # Mn, Mc, Me, removed
SHORT_VALUE = "dXNlcjpwYXNz"  # short, and not secret-shaped by itself


def _safe(argv):
    from fafo.redact import redact_argv

    return redact_argv(argv, set(), mode="safe")


def test_the_short_value_is_not_secret_shaped_by_itself():
    assert SHORT_VALUE in _safe(["cmd", "plain", SHORT_VALUE])


@pytest.mark.parametrize("word", ["Basic", "Bearer", "Authorization:", "Cookie", "Cookie:", "--header", "--token"])
def test_decorated_header_and_secret_words_mask_the_next_short_value(word):
    for deco in DECOR:
        for token in _splits(word, deco):
            out = _safe(["curl", token, SHORT_VALUE])
            assert SHORT_VALUE not in out, (ascii(token), out)


def test_decorated_generic_flag_behaves_like_the_clean_flag():
    clean = _safe(["cmd", "--flag", "val"])
    for deco in DECOR:
        for token in _splits("--flag", deco):
            assert ("val" in _safe(["cmd", token, "val"])) == ("val" in clean), ascii(token)


def test_safe_mode_and_mask_credentials_agree_on_decorated_headers():
    from fafo.redact import mask_credentials

    for word in ("Basic", "Bearer"):
        for deco in DECOR:
            for token in _splits(word, deco):
                hidden_argv = SHORT_VALUE not in _safe(["curl", token, SHORT_VALUE])
                hidden_mask = SHORT_VALUE not in mask_credentials(f"curl {token} {SHORT_VALUE}")
                assert hidden_argv and hidden_mask, (ascii(token), hidden_argv, hidden_mask)


def test_extra_header_words_mask_the_next_value():
    for word in ("Proxy-Authorization:", "X-Api-Key:", "x-api-key"):
        assert SHORT_VALUE not in _safe(["curl", word, SHORT_VALUE]), word


def test_an_ordinary_word_with_a_mark_is_shown_like_the_clean_word():
    from fafo.redact import redact_argv

    def shown(word):
        return redact_argv(["cmd", "--name", word], {"--name"}, value_flags=frozenset({"--name"}))

    assert shown("compass") == "cmd --name compass"
    assert shown("comp" + chr(0xE1) + "ss") == "cmd --name comp" + chr(0xE1) + "ss"
    out = shown("compa" + MARK + "ss")
    assert "<" not in out and "comp" in out, out  # shown, not masked
    # a secret name that is not an ordinary word stays masked
    assert "<" in shown("pass" + MARK + "word1")


def test_the_over_mask_fix_stays_fail_closed_for_real_credential_contexts():
    from fafo.redact import redact_argv

    for token in ("pass" + MARK + "word=hunter2value", "tok" + MARK + "en=visiblevalue"):
        assert "value" not in _safe(["cmd", token]).replace("<", ""), ascii(token)
    assert "hunter2value" not in _safe(["cmd", "--pass" + MARK + "word", "hunter2value"])
    out = redact_argv(["cmd", "--name", "sk-" + MARK + "abcdefghij"], {"--name"}, value_flags=frozenset({"--name"}))
    assert "abcdefghij" not in out
