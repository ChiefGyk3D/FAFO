"""Redaction of process arguments and sanitizing of terminal text.

redact_argv is allowlist-first: only the executable name and arguments the
caller names in show_args survive. Everything else becomes a placeholder.
Retained values are additionally masked when they look like credentials.

Flag arity is explicit. A shown flag is printed alone unless it is also named in
the keyword-only value_flags set: only then is the following token (or the part
after "=") treated as its value and kept, after normalization and credential
masking. For a shown flag not in value_flags, the next token is handled like any
other argument (<arg> unless itself shown) and "--flag=value" becomes <arg>.
sanitize_text removes control characters and terminal escape sequences so
untrusted text cannot drive a terminal.
"""

from __future__ import annotations

import re
import unicodedata

ARGS_MODES = ("allowlist", "safe")
ARG = "<arg>"
SCRIPT = "<script>"
ENV = "<env>"
EXE = "<exe>"
MASK = "<redacted>"

MAX_TOKENS = 64
MAX_REDACTED_LEN = 1000

MAX_TOKEN_LEN = 256
SAFE_MAX_TOKENS = 12

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}=")
_SAFE_EXE = re.compile(r"^[A-Za-z0-9_.+-]{1,256}$")

# Secret-like names. Long names match as substrings; short ones only as whole words
# so that "side" or "inside" are not masked by "sid".
_SECRET_SUBSTR = (
    "token|secret|pass|pwd|auth|bearer|cred|key|private|cookie|session|phrase|jwt|signature"
)
_SECRET_WORDS = frozenset({"sid", "pw", "p", "pin", "otp", "sig", "pat"})
_SECRET_NAME = re.compile(_SECRET_SUBSTR)
_WORD_SPLIT = re.compile(r"[^a-z0-9]+")
_CREDENTIAL_VALUE = re.compile(
    rf"""(?ix)
    [a-z][a-z0-9+.-]{{0,255}}://[^/\s@]{{0,256}}@               # url with userinfo
    | \bbearer\s{{1,256}}\S                                    # bearer header value
    | \bbasic\s{{1,256}}[A-Za-z0-9+/=]{{6,300}}                    # basic header value
    | \b(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-|akia|aiza|eyj)[A-Za-z0-9_-]   # known prefixes
    | (?:(?:{_SECRET_SUBSTR})[\w-]{{0,256}}
       |(?<![A-Za-z0-9])(?:{"|".join(sorted(_SECRET_WORDS))}))
      \s{{0,256}}[=:]\s{{0,256}}\S                                 # key=value
    """
)
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{40,300}")
_PATH_SEGMENT = re.compile(r"^[\w.@+-]{0,39}$")


def _normalize(s: str) -> str:
    """The exact form that is decided on and emitted: stripped, NFKC, stripped again."""
    s = _strip(s)
    s = unicodedata.normalize("NFKC", s)
    return _strip(s)


def _secret_name(name: str) -> bool:
    n = name.lower()
    if _SECRET_NAME.search(n):
        return True
    return any(w in _SECRET_WORDS for w in _WORD_SPLIT.split(n))


def _looks_like_path(value: str) -> bool:
    """A plain path only: no credentials, assignments or spaces."""
    if not value.startswith(("/", "./", "../", "~")):
        return False
    if any(c in value for c in "=: \t"):
        return False
    return all(_PATH_SEGMENT.match(seg) for seg in value.split("/"))


def _is_credential(value: str) -> bool:
    if _CREDENTIAL_VALUE.search(value):
        return True
    if _looks_like_path(value):
        return False
    return _LONG_RUN.search(value) is not None


def _keep(value: str, name: str | None = None) -> str:
    """Return a retained (already normalized) value, masked when it could be a credential."""
    if len(value) > MAX_TOKEN_LEN:
        return MASK
    if name is not None and _secret_name(name):
        return MASK
    if _is_credential(value):
        return MASK
    return value


def redact_argv(
    argv: list[str],
    show_args: set[str],
    *,
    value_flags: frozenset[str] = frozenset(),
    mode: str = "allowlist",
) -> str:
    """Render argv for display. Keeps the executable basename and shown args only.

    mode "safe" additionally shows conservative, fixed-shape parts of the rest (see
    _safe_tail); the default "allowlist" shows nothing beyond show_args.
    """
    if mode not in ARGS_MODES:
        raise ValueError("mode must be 'allowlist' or 'safe'")
    out: list[str] = []
    items = list(argv[: MAX_TOKENS * 4])
    shown = {_normalize(a) for a in show_args if isinstance(a, str) and len(a) <= MAX_TOKEN_LEN}
    valued = {_normalize(a) for a in value_flags if isinstance(a, str) and len(a) <= MAX_TOKEN_LEN}
    i = 0
    n = len(items)

    def norm(idx: int) -> str | None:
        """Normalized token, or None if not a str or over the length cap (no regex runs)."""
        tok = items[idx]
        if not isinstance(tok, str) or len(tok) > MAX_TOKEN_LEN:
            return None
        return _normalize(tok)

    # Leading VAR=value words are environment assignments: never shown.
    while i < n:
        raw = items[i]
        if not isinstance(raw, str):
            break
        cand = norm(i)
        if cand is None:
            if _ENV_ASSIGN.match(raw):
                out.append(ENV)
                i += 1
                continue
            break
        if not _ENV_ASSIGN.match(cand):
            break
        out.append(ENV)
        i += 1
    if i < n:
        exe = norm(i)
        base = exe.rsplit("/", 1)[-1] if exe is not None else ""
        exe_ok = _SAFE_EXE.match(base) and not _is_credential(base)
        out.append(base if exe_ok else EXE)
        interp = base if exe_ok and (base in _INTERPRETERS or _PYTHON.match(base)) else None
        i += 1
    else:
        interp = None

    if mode == "safe":
        _safe_tail(items, i, shown, valued, interp, out)
        if len(out) > SAFE_MAX_TOKENS:
            out = [*out[:SAFE_MAX_TOKENS], "..."]
        return sanitize_text(" ".join(out), MAX_REDACTED_LEN)

    while i < n:
        tok = norm(i)
        i += 1
        if tok is None:
            out.append(ARG)
            continue
        if tok in shown:
            nxt_raw = items[i] if i < n else None
            if tok in valued and isinstance(nxt_raw, str):
                nxt = norm(i)
                if nxt is None or not nxt.startswith("-"):
                    out.append(_keep(tok))
                    out.append(_keep(nxt, tok) if nxt is not None else MASK)
                    i += 1
                    continue
            out.append(_keep(tok))
            continue
        if tok.startswith("-") and "=" in tok:
            name, _, value = tok.partition("=")
            if name in shown and name in valued:
                out.append(f"{_keep(name)}={_keep(value, name)}")
                continue
        out.append(ARG)

    if len(out) > MAX_TOKENS:
        out = [*out[:MAX_TOKENS], "..."]
    return sanitize_text(" ".join(out), MAX_REDACTED_LEN)


# ---- Safe mode (args_mode = "safe") ----

_INTERPRETERS = frozenset(
    {"python", "python3", "node", "nodejs", "bun", "bash", "sh", "zsh", "ruby", "perl", "uv",
     "npx", "pipx"}
)
_PYTHON = re.compile(r"^python3\.[0-9]{1,2}$")
_FLAG_NAME = re.compile(r"^-{1,2}[A-Za-z][A-Za-z0-9-]{0,30}$")
_WORD = re.compile(r"^[A-Za-z0-9_.+-]{1,40}$")
_SCRIPT_WORD = re.compile(r"^[A-Za-z0-9_.+-]{1,60}$")
_PATH_CHARS = re.compile(r"^[A-Za-z0-9_.+/~-]+$")
# Known credential prefixes anywhere in a word (the main pattern needs a word boundary).
_EMBEDDED_PREFIX = re.compile(
    r"(?i)(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-|akia|aiza|eyj)[A-Za-z0-9_-]{10,}"
)
_SWITCH_LETTERS = frozenset("vxlarfhqstzind")
_CODE_CLUSTER = re.compile(r"^(-[abdf-zA-Z]{0,4}[ce])")
_HEADER_WORDS = frozenset({"bearer", "basic", "authorization"})
_SINGLE_DASH_MAX = 5  # letters after a single dash; longer is likely an option with a glued value


def _secretish(word: str) -> bool:
    """Credential-shaped by the redactor's patterns, or long and digit-bearing (hash, base64)."""
    if _is_credential(word) or _EMBEDDED_PREFIX.search(word):
        return True
    return len(word) >= 16 and any(c.isdigit() for c in word)


def _flag_ok(name: str) -> bool:
    """A flag name that may be shown: fixed shape, not secret-named, not credential-shaped."""
    if not _FLAG_NAME.match(name):
        return False
    if not name.startswith("--"):
        if len(name) - 1 > _SINGLE_DASH_MAX:
            return False
        if len(name) > 2 and name[1] in "pP":  # -psecret: a glued password
            return False
        # -mfoo, -uroot: a letter outside the combinable switches may start an attached value.
        if any(c not in _SWITCH_LETTERS for c in name[2:]):
            return False
    return not _secret_name(name.lstrip("-")) and not _secretish(name)


def _safe_word(tok: str, pattern: re.Pattern[str], *, any_path: bool) -> str:
    """The safe display of a positional: a bare word, or the basename of a path, else ARG."""
    if "/" in tok:
        if not _PATH_CHARS.match(tok) or not (any_path or tok.startswith(("/", "./", "~"))):
            return ARG
        if _CREDENTIAL_VALUE.search(tok):
            return ARG
        word = tok.rsplit("/", 1)[-1]
    else:
        word = tok
    if not pattern.match(word) or _secretish(word):
        return ARG
    return word


def _code_flag(tok: str) -> str | None:
    """The displayable part of an interpreter code flag, or None when tok is not one.

    -E and --eval show as they are. A single-dash cluster is a code flag when a c or e
    comes within its first five letters; only the canonical "-c" or "-e" is returned,
    never the letters before it (they can be an attached option value) or after it
    ("-lcpass" gives "-c").
    """
    if tok in ("--eval", "-E"):
        return tok
    m = _CODE_CLUSTER.match(tok)
    if not m:
        return None
    return "-" + m.group(1)[-1]  # only the canonical -c or -e, never letters before it


def _safe_tail(
    items: list[str],
    i: int,
    shown: set[str],
    valued: set[str],
    interp: str | None,
    out: list[str],
) -> None:
    """Append the safe-mode rendering of items[i:] to out (stops once out exceeds the cap)."""
    n = len(items)
    prev_secret = False  # the previous token was a secret-named flag: this one is its value
    after_flag = False  # the previous token was a flag: a plain word now is its value
    script_pending = interp is not None  # first non-option argument of an interpreter
    python = interp is not None and interp.startswith("python")

    def norm(idx: int) -> str | None:
        tok = items[idx]
        if not isinstance(tok, str) or len(tok) > MAX_TOKEN_LEN:
            return None
        return _normalize(tok)

    while i < n and len(out) <= SAFE_MAX_TOKENS:
        tok = norm(i)
        i += 1
        if tok is None:
            out.append(ARG)
            prev_secret = after_flag = False
            continue
        prev, prev_secret = prev_secret, False
        was_flag, after_flag = after_flag, False
        if tok in shown:
            if tok in valued and i < n and isinstance(items[i], str):
                nxt = norm(i)
                if nxt is None or not nxt.startswith("-"):
                    out.append(_keep(tok))
                    out.append(_keep(nxt, tok) if nxt is not None else MASK)
                    i += 1
                    continue
            out.append(_keep(tok))
            after_flag = tok.startswith("-")
            continue
        if tok == "--":  # option terminator: no value follows, later words are ordinary
            out.append(tok)
            continue
        if tok.startswith("-"):
            name, eq, value = tok.partition("=")
            if eq and name in shown and name in valued:
                out.append(f"{_keep(name)}={_keep(value, name)}")
            elif interp is not None and (code := _code_flag(name)) is not None:
                out.append(code)
                out.append(SCRIPT)
                return
            elif python and tok == "-m":
                out.append(tok)
                script_pending = False
                if i < n:
                    mod = norm(i)
                    i += 1
                    out.append(ARG if mod is None else _safe_word(mod, _SCRIPT_WORD, any_path=False))
            elif eq:
                out.append(f"{name}={ARG}" if _flag_ok(name) else ARG)
            else:
                out.append(tok if _flag_ok(tok) else ARG)
                prev_secret = _secret_name(tok.lstrip("-"))
                after_flag = True
            continue
        if tok.lower().rstrip(":") in _HEADER_WORDS:
            out.append(ARG)
            prev_secret = True
            continue
        if prev:
            out.append(ARG)
            script_pending = False
            continue
        if was_flag:  # a value of a flag that is not in value_flags or show_args
            out.append(ARG)
        elif script_pending:
            script_pending = False
            out.append(_safe_word(tok, _SCRIPT_WORD, any_path=True))
        else:
            out.append(_safe_word(tok, _WORD, any_path=False))


_ESC_STRING = re.compile(
    "(?:\x1b[\\]PX^_]|[\x90\x98\x9d\x9e\x9f]).*?(?:\x07|\x1b\\\\|\x9c|\\Z)", re.DOTALL
)
_CSI = re.compile("(?:\x1b\\[|\x9b)[0-?]*[ -/]*[@-~]?")
_ESC_OTHER = re.compile("\x1b[\\s\\S]?")


def _strip(s: str) -> str:
    s = _ESC_STRING.sub("", s)
    s = _CSI.sub("", s)
    s = _ESC_OTHER.sub("", s)
    kept = []
    for ch in s:
        cat = unicodedata.category(ch)
        # Cc: C0, DEL, C1. Cf: bidi and zero-width. Cs: lone surrogates. Zl/Zp: line seps.
        if cat in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            continue
        kept.append(ch)
    return "".join(kept)


SANITIZE_SCAN_FACTOR = 8
SANITIZE_SCAN_SLACK = 256


def sanitize_text(s: str, max_len: int = 200) -> str:
    """Strip control chars and terminal escape sequences, then truncate to `max_len`.

    Bounded input: only the first SANITIZE_SCAN_FACTOR * max_len + SANITIZE_SCAN_SLACK characters
    are scanned, so the work and the copy do not grow with an untrusted input. Text past that
    bound is ignored. An escape sequence that the bound cuts is removed whole: an unterminated
    sequence runs to the end of the scanned text, so no half of one stays in the output. The
    output can be shorter than `max_len`, and empty, when the scanned prefix is mostly control
    characters and escape sequences: visible text that starts past the bound is not read.
    Callers that need more output pass a larger `max_len`.
    """
    if max_len <= 0:
        return ""
    return _strip(s[: SANITIZE_SCAN_FACTOR * max_len + SANITIZE_SCAN_SLACK])[:max_len]


def mask_credentials(text: str) -> str:
    """Mask credential-looking words in already-rendered text.

    For sources that hand over a finished command line: the argv is gone, so this is
    defense in depth, not allowlist redaction. Input is capped at 4 * MAX_REDACTED_LEN
    characters. Text past the cap is ignored, and a word that the cap cuts is masked whole,
    never kept as a fragment.
    """
    if not isinstance(text, str):
        return ""
    bound = MAX_REDACTED_LEN * 4
    return _mask(text[:bound], cut=_cap_cuts_word(text, bound))


_DEFAULT_IGNORABLE = (
    (0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2060, 0x206F),
    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
    (0xE0000, 0xE0FFF),
)


_TAIL_PEEK = 256


def _cap_cuts_word(text: str, bound: int) -> bool:
    """True when cutting `text` at `bound` characters cuts a word: the kept part ends in a
    non-delimiter (after escape sequences are removed) and the word goes on past the cut. A cut
    after whitespace cuts nothing.

    The kept part and a short peek past the cut are read as one window, so an escape sequence
    that the cut bisects is removed whole. Controls and invisible characters after the cut belong
    to the word, as in the tokenizer; the decision comes from the next visible character. When
    the peek ends before one (only controls or an open escape sequence), the answer is yes (fail
    closed)."""
    if len(text) <= bound:
        return False
    kept = _escape_free(text[:bound])
    if not kept or _is_delimiter(kept[-1]):
        return False
    window = _escape_free(text[: bound + _TAIL_PEEK])
    if not window.startswith(kept):
        return True
    for ch in window[len(kept) :]:
        if _is_delimiter(ch):
            return False
        if not _is_control(ch):
            return True
    return True


def _is_delimiter(ch: str) -> bool:
    """Real whitespace: the only thing that separates original words."""
    return ch.isspace() or unicodedata.category(ch) in ("Zs", "Zl", "Zp")


def _is_invisible(ch: str) -> bool:
    """Format, surrogate, combining and default-ignorable characters (and controls, which are
    checked by the caller). Removed with no break in the glued reading, a break in the split."""
    cat = unicodedata.category(ch)
    if cat in ("Cc", "Cf", "Cs", "Mn", "Me"):
        return True
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _DEFAULT_IGNORABLE)


def _is_control(ch: str) -> bool:
    return not _is_delimiter(ch) and (unicodedata.category(ch) == "Cc" or _is_invisible(ch))


def _tokens(s: str, glued: bool) -> list[tuple[str, int, int]]:
    """Tokens of one reading: (text, start, end) with the span in the original text `s`.

    Split: a control or invisible character ends a token. Glued: it is dropped and the token
    goes on, so a token can span it. Either way real whitespace ends a token."""
    out: list[tuple[str, int, int]] = []
    buf: list[str] = []
    start = end = 0

    def flush() -> None:
        if buf:
            out.append(("".join(buf), start, end))
            buf.clear()

    for i, ch in enumerate(s):
        if _is_delimiter(ch):
            flush()
        elif _is_control(ch):
            if not glued:
                flush()
        else:
            if not buf:
                start = i
            buf.append(ch)
            end = i + 1
    flush()
    return out


def _decide(texts: list[str], cut_word: int) -> list[bool]:
    """Which tokens of one reading are credentials, with the context rules: a secret key word
    marks the value after it, and a separator or dash after a secret key marks its value."""
    flags: list[bool] = []
    mask_next = False
    key_before = False  # the previous word names a secret ("password"); a separator may follow
    plain_before = False  # the previous word is a plain key ("dbpassword"); a dash-led value may follow
    flag_before = False  # the previous word is a secret flag ("--token"); a dash-led value may follow
    colon_before = False  # the previous word is a secret key with its separator ("password:")
    prev = ""
    for index, raw in enumerate(texts):
        word = _normalize(raw)
        is_flag = word.startswith("-")
        is_sep = word in ("=", ":")
        key = word.rstrip("=:")
        # After a secret key, a value that starts with a separator or a dash is a value, and so is
        # a value joined to its key by a separator with any spacing ("password =x" as one pair).
        after_key_value = (
            key_before and word[:1] in ("=", ":") and word not in ("=", ":")
        ) or (plain_before and word[:1] == "-")
        after_flag = flag_before and word.startswith("-") and not word.startswith("--")
        after_colon = colon_before and word.startswith("-")  # "password: -x": the dash is a value
        pair_kv = (
            bool(prev)
            and _secret_key(prev.rstrip("=:"))
            and (prev[-1:] in ("=", ":") or word[:1] in ("=", ":"))
            and _CREDENTIAL_VALUE.search(f"{prev} {word}") is not None
        )
        flags.append(
            index == cut_word
            or (mask_next and not is_flag)
            or after_key_value
            or after_flag
            or after_colon
            or pair_kv
            or len(word) > MAX_TOKEN_LEN
            or _is_credential(word)
        )
        # The word after a secret-named flag ("--token x", "-p x"), a header scheme, a secret
        # key with its separator ("token=", "password:") or a separator after a secret key
        # ("password = x", split by whitespace or controls) is a value.
        colon_key = key != word and key != "" and _secret_key(key)
        mask_next = (
            word.lower().rstrip(":") in ("bearer", "basic", "authorization")
            or (is_flag and "=" not in word and _secret_name(word.lstrip("-")))
            or colon_key
            or (is_sep and key_before)
        )
        key_before = not is_flag and not is_sep and key == word and _secret_name(word)
        plain_before = key_before and _plain_key(word)
        flag_before = is_flag and "=" not in word and _secret_name(word.lstrip("-"))
        colon_before = colon_key
        prev = word
    return flags


_ERROR_TYPE = re.compile(r"[A-Za-z]+(?:Error|Exception)")


def _secret_key(key: str) -> bool:
    """A secret key word ("password", "keys", "token2"), except a CamelCase exception or error
    type name that merely contains one ("GhAuthError", "ValueError"): its text is not a secret."""
    return _secret_name(key) and _ERROR_TYPE.fullmatch(key) is None


_SUBSTR_KEYS = tuple(_SECRET_SUBSTR.split("|"))
# One list, two uses: a word is a key when it is one of these (or a short whole-word key), and a
# compound is a key when it ends in one of these. The short whole-word keys never match as a
# suffix: nearly every word ends in "p".
_LONG_KEYS = _SUBSTR_KEYS + (
    "password", "passwd", "passcode", "passphrase", "passkey", "authorization", "authentication",
    "credential", "sessionid",
)
_KEY_WORDS = frozenset(_LONG_KEYS + tuple(sorted(_SECRET_WORDS)))
# Ordinary English words that end in a key word. Every other word that ends in one is a compound
# ("apikey", "dbpass", "oauth") and counts as a key. Policy: over-masking is the safe side, so a
# word is exempt only when it is listed here, and a credential-looking compound is never added.
# The list is finite and needs maintenance: add a word when an ordinary one is masked.
# Exempt words are matched whole (with a plural); a digit suffix on one ("bypass2") is a
# deliberate best-effort limit, since it cannot be told from a field name without a schema.
_ORDINARY = frozenset(
    ["monkey", "donkey", "hockey", "turkey", "jockey", "whiskey", "lackey", "mickey", "hickey",
     "turnkey", "smokey", "hokey", "pokey", "rickey",
     "compass", "bypass", "trespass", "surpass", "overpass", "underpass", "encompass", "impass",
     "pallbearer", "cupbearer", "torchbearer", "flagbearer", "standardbearer",
     "obsession", "possession", "dispossession", "repossession", "intersession",
     "paraphrase", "rephrase", "catchphrase", "metaphrase", "periphrase",
     "betoken"]
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _is_key_part(base: str) -> bool:
    if base in _ORDINARY:
        return False
    if base in _KEY_WORDS:
        return True
    return any(base.endswith(k) and len(base) > len(k) for k in _LONG_KEYS)


def _plain_key(word: str) -> bool:
    """A word that is a secret key, not an ordinary word that contains one ("monkey").

    The word is split at non-alphanumerics and CamelCase boundaries. A part counts when, without
    a plural or digit suffix ("keys", "secrets", "token2"), it is a key word or ends in one
    ("accesstoken", "apikey"), and is not an ordinary word such as "monkey". A CamelCase
    exception or error type name ("GhAuthError") is never a key."""
    if _ERROR_TYPE.fullmatch(word):
        return False
    for part in _WORD_SPLIT.split(_CAMEL_BOUNDARY.sub("-", word).lower()):
        base = part.rstrip("0123456789")
        if _is_key_part(base):
            return True
        if base.endswith("es") and _is_key_part(base[:-2]):
            return True
        if base.endswith("s") and _is_key_part(base[:-1]):
            return True
    return False


def _render(word: str) -> str:
    """Visible form of an original word: each run of controls and invisibles becomes one space,
    the rest is kept (NFKC), so benign text reads with single spaces."""
    out: list[str] = []
    pending = False
    for ch in word:
        if _is_control(ch):
            pending = True
        else:
            if pending and out:
                out.append(" ")
            pending = False
            out.append(ch)
    return _normalize("".join(out))


def _mask(text: str, cut: bool) -> str:
    """Mask by the union of two readings, never by choosing one.

    Each token of the split and the glued reading is judged with the same rules. A token that is
    masked in either reading marks every original word (real-whitespace-delimited) it overlaps,
    and a marked word is replaced whole by the marker. No count decides anything."""
    s = _escape_free(text)
    n = len(s)
    covered = [0] * (n + 1)
    tail_start = n  # where the last original word (the one the cap cuts) starts
    while tail_start > 0 and not _is_delimiter(s[tail_start - 1]):
        tail_start -= 1
    for glued in (False, True):
        toks = _tokens(s, glued)
        # the cap cuts the last original word: only a token that overlaps it is masked for that
        cut_word = len(toks) - 1 if cut and toks and toks[-1][2] > tail_start else -1
        flags = _decide([t for t, _, _ in toks], cut_word)
        for (_, a, b), flag in zip(toks, flags):
            if flag:
                covered[a] += 1
                covered[b] -= 1
    # prefix sums: covered_pos[i] = number of masked-token characters before position i
    inside = [0] * (n + 1)
    run = 0
    for i in range(n):
        run += covered[i]
        inside[i + 1] = inside[i] + (1 if run > 0 else 0)
    out: list[str] = []
    i = 0
    while i < n:
        if _is_delimiter(s[i]):
            i += 1
            continue
        j = i
        while j < n and not _is_delimiter(s[j]):
            j += 1
        if inside[j] - inside[i] > 0:
            out.append(MASK)
        else:
            rendered = _render(s[i:j])
            if rendered:
                out.append(rendered)
        i = j
    return " ".join(out)


def _escape_free(text: str) -> str:
    """Remove terminal escape sequences, which a terminal hides."""
    s = _ESC_STRING.sub("", text)
    s = _CSI.sub("", s)
    return _ESC_OTHER.sub("", s)


def masked_text(text: str, cap: int, bound: int = 64 * 1024) -> str:
    """Mask credentials, then cut to `cap`, over the input up to `bound` characters.

    The bound is the size of a job file. Input past it is ignored, and a word that the bound cuts
    is masked whole (see mask_credentials). Callers that display text cut by `cap` should use this,
    not sanitize_text after mask_credentials on a pre-cut string: the cut would come first.
    """
    return sanitize_text(_mask(text[:bound], cut=_cap_cuts_word(text, bound)), cap)
