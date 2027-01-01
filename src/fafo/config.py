"""Configuration loader. TOML only; secrets are never read from the file."""

from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import activity
from .attention import AttentionPolicy
from .pace import PacePolicy
from .redact import ARGS_MODES, _secret_name
from .repospec import valid_repo
from .usage import UsageConfigError, UsagePolicy, parse_usage

if TYPE_CHECKING:
    from .metrics import MetricsCfg

SOURCE_NAMES = (
    "host",
    "disk",
    "claude",
    "claude_quota",
    "codex",
    "gemini",
    "antigravity",
    "antigravity_quota",
    "copilot",
    "ollama",
    "runners",
    "codex_quota",
    "codex_jobs",
    "codex_sessions",
    "ledger",
    "llm_leases",
    "api_balance",
)
# Sources that need no options are on by default; the rest need a table in the file.
# codex_quota is on by default (owner decision 2026-11-28): it reads only rate-limit numbers, and
# an absent Codex home is reported as absent. Opt out with [sources.codex_quota] enabled = false.
DEFAULT_ENABLED = ("host", "claude", "codex", "gemini", "codex_quota")
DEFAULT_INTERVAL_S = 2.0
# codex_quota re-walks the sessions folder and reopens the newest rollout on every collection, so
# its default cadence is the 30 s of the example file, not the general 2 s (on by default since 2026-11-28).
SOURCE_INTERVAL_S = {
    "disk": 600.0,
    "codex_quota": 30.0,
    "codex_sessions": 10.0,
    "antigravity_quota": 60.0,
    "api_balance": 60.0,
}
DEFAULT_TIMEOUT_S = 5.0
MAX_SECONDS = 86400
OLLAMA_MIN_TIMEOUT_S = 1.0  # smallest sources.ollama.timeout_s: two requests need a real budget
DEFAULT_SHOW_ARGS = ("exec", "resume", "--resume", "--model")
# Shown flags whose next token is a value to show; a shown flag not listed here is boolean.
DEFAULT_SHOW_VALUE_ARGS = ("--model", "--resume")
MAX_SHOW_VALUE_ARGS = 32
_VALUE_FLAG = re.compile(r"-{1,2}[A-Za-z][A-Za-z0-9-]{0,30}")
TOP_KEYS = {
    "snapshot_path", "show_args", "show_value_args", "args_mode", "sources", "aliases",
    "collapse_helpers", "boring_procs", "attention", "pace", "usage", "metrics",
}
DEFAULT_BORING_PROCS = (
    "sleep", "tail", "bash", "sh", "zsh", "dash", "cat", "head", "wc", "grep", "timeout",
    "env", "true",
)
MAX_BORING = 64
_PROC_NAME = re.compile(r"[A-Za-z0-9._-]{1,32}")
SOURCE_KEYS = {"enabled", "interval_s", "timeout_s"}
TASK_LABEL_MODES = ("off", "activity", "prompt")
# Attribution from recent activity (sources.claude): option -> (lowest, highest, unit).
# A window of 0 turns the feature off.
ATTRIBUTION_LIMITS = {
    "attribution_window": (0, 1000, "of tool calls"),
    "attribution_min_hits": (1, 1000, "of paths"),
    "attribution_min_share": (50, 100, "of percent"),
}
# Codex session reader (sources.codex_sessions): option -> (lowest, highest, unit).
SESSIONS_LIMITS = {
    "max_files_per_tick": (1, 64, "of rollout files"),
    "max_bytes_per_tick": (1024 * 1024, 64 * 1024 * 1024, "of bytes"),
    "recent_s": (60, 86400, "of seconds"),
}
SECRET_WORDS = ("token", "password", "secret", "key")

# Source-specific option keys, per source. Anything else is an unknown key.
OPTION_KEYS: dict[str, frozenset[str]] = {
    "claude": frozenset({
        "sessions_dir", "task_labels", "attribution_window", "attribution_min_hits",
        "attribution_min_share",
    }),
    "host": frozenset({"zombies"}),
    "disk": frozenset({"entries", "max_entries_per_tree", "max_seconds_per_tree", "max_children", "free_space_warn_pct"}),
    "claude_quota": frozenset({"usage_cache"}),
    "codex": frozenset({"active_cpu_pct", "strict_file_modes"}),
    "codex_quota": frozenset({"codex_home", "stale_after_s", "live", "live_executable", "live_interval_s", "live_timeout_s"}),
    "ollama": frozenset({"url", "admission_log", "servers", "count_connections"}),
    "runners": frozenset({"repos", "token_env", "token_file", "hosts", "ssh_config"}),
    "copilot": frozenset({"repos", "session_paths", "token_env", "token_file"}),
    "codex_jobs": frozenset({"jobs_dir", "window_minutes", "show_titles", "strict_file_modes"}),
    "codex_sessions": frozenset({
        "codex_home", "task_labels", "max_files_per_tick", "max_bytes_per_tick", "recent_s",
    }),
    "antigravity": frozenset({"brain_dir", "max_dirs", "max_bytes", "recent_s", "active_s"}),
    "antigravity_quota": frozenset({"usage_cache", "binary", "stale_after_s"}),
    "ledger": frozenset({"ledger_path", "strict_file_modes"}),
    "llm_leases": frozenset({"state_path", "stale_after_s"}),
    "api_balance": frozenset({
        "balance_cache",
        "stale_after_s",
        "warn_below",
        "crit_below",
        "warn_runway_hours",
        "crit_runway_hours",
    }),
}
HOST_KEYS = frozenset({"name", "ssh", "key_path", "repos", "keepawake", "status_alias", "status_verb"})
MAX_PATH_LEN = 4096
MAX_URL_LEN = 2048
MAX_LIST = 100
MAX_HOSTS = 32
MAX_OLLAMA_SERVERS = 8
SERVER_KEYS = frozenset({"name", "url", "admission_log", "count_connections"})
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
_LABEL = re.compile(r"[A-Za-z0-9._@-]{1,100}")  # host name and ssh alias (same as sshro)
_DISK_NAME = re.compile(r"[a-z0-9_-]{1,32}")
_SERVER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
_PEM_MARK = "-----" + "BEGIN"


class ConfigError(Exception):
    """Raised for any invalid or unsafe configuration."""


@dataclass(frozen=True)
class SourceCfg:
    enabled: bool = True
    interval_s: float = DEFAULT_INTERVAL_S
    timeout_s: float = DEFAULT_TIMEOUT_S
    # Validated, source-specific options (see OPTION_KEYS). Never holds a secret value.
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    sources: dict[str, SourceCfg]
    aliases: dict[str, str]
    snapshot_path: Path
    show_args: set[str]
    collapse_helpers: bool = True
    boring_procs: tuple[str, ...] = DEFAULT_BORING_PROCS
    args_mode: str = "allowlist"
    show_value_args: frozenset[str] = frozenset(DEFAULT_SHOW_VALUE_ARGS)
    attention: AttentionPolicy = field(default_factory=AttentionPolicy)
    pace: PacePolicy = field(default_factory=PacePolicy)
    metrics: MetricsCfg | None = None  # [metrics]; None = off (see metrics.py)
    usage: UsagePolicy = field(default_factory=UsagePolicy)
    _alias_re: re.Pattern[str] | None = field(default=None, repr=False, compare=False)
    _alias_map: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    def alias(self, text: str) -> str:
        """Replace configured hostnames/IPs with their aliases (longest match first)."""
        if self._alias_re is None:
            return text
        return self._alias_re.sub(
            lambda m: self._alias_map.get(m.group(0).casefold(), "<host>"), text
        )


def _default_snapshot_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime else Path.home() / ".local" / "state"
    return base / "fafo" / "snapshot.json"


def _env_name_ok(value: object) -> bool:
    return isinstance(value, str) and _ENV_NAME.fullmatch(value) is not None


def _path_ok(value: object) -> bool:
    """A plain filesystem path string. It is never opened or read by the config."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_PATH_LEN
        and _PEM_MARK not in value
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


# The only secret-word keys that are allowed, by exact location. Each holds a NAME or a path,
# never a secret; _parse_options validates the value (_env_name_ok, _path_ok) for every one.
_ALLOWED_SECRET_KEYS = frozenset(
    {
        "sources.runners.token_env",
        "sources.copilot.token_env",
        "sources.runners.token_file",
        "sources.copilot.token_file",
        "sources.runners.hosts.key_path",
        "metrics.token_file",
    }
)


def _check_secrets(data: dict, where: str = "", word_split: bool = False) -> None:
    for k, v in data.items():
        low = str(k).lower()
        if word_split:
            # Alias keys are hostnames; match whole words so "turkey.invalid" passes.
            hit = any(w in SECRET_WORDS for w in re.split(r"[^a-z0-9]+", low))
        else:
            hit = any(w in low for w in SECRET_WORDS)
        if hit and f"{where}{k}" not in _ALLOWED_SECRET_KEYS:
            raise ConfigError(
                f"secret-looking key '{where}{k}' in config file: secrets come from "
                "environment variables, never the config file"
            )
        if isinstance(v, dict):
            _check_secrets(v, f"{where}{k}.", word_split or k == "aliases")
        elif isinstance(v, list):
            for item in v:  # arrays of tables, such as [[sources.runners.hosts]]
                if isinstance(item, dict):
                    _check_secrets(item, f"{where}{k}.", word_split)


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a positive number")
    # Compare without converting: a huge TOML integer overflows float().
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{name} must be a positive finite number")
    if value <= 0:
        raise ConfigError(f"{name} must be a positive number")
    if value > MAX_SECONDS:
        raise ConfigError(f"{name} must be at most {MAX_SECONDS} seconds")
    return value


def _bad(name: str, what: str) -> ConfigError:
    return ConfigError(f"{name} {what}")  # never includes the offending value


def _opt_text(value: object, name: str, max_len: int) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= max_len
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise _bad(name, f"must be a non-empty single-line string of at most {max_len} characters")
    return value


def _opt_path(value: object, name: str) -> str:
    if not isinstance(value, str) or not _path_ok(value):
        raise _bad(name, f"must be a plain path string of at most {MAX_PATH_LEN} characters")
    return value


def _opt_abs_path(value: object, name: str) -> str:
    """An absolute path string for a secret file. The config never opens or reads it."""
    if not isinstance(value, str) or not _path_ok(value) or not value.startswith("/"):
        raise _bad(name, f"must be an absolute path string of at most {MAX_PATH_LEN} characters")
    return value


def _opt_repos(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_LIST:
        raise _bad(name, f"must be a list of at most {MAX_LIST} owner/name strings")
    for item in value:
        if not isinstance(item, str) or not valid_repo(item):
            raise _bad(name, "must contain only owner/name strings")
    return list(value)


def _opt_env(value: object, name: str) -> str:
    if not isinstance(value, str) or not _env_name_ok(value):
        raise _bad(name, "must be an environment variable NAME such as GITHUB_TOKEN")
    return value


def _opt_label(value: object, name: str) -> str:
    if not isinstance(value, str) or _LABEL.fullmatch(value) is None or value.startswith("-"):
        raise _bad(name, "must be 1-100 characters from A-Z a-z 0-9 . _ @ - and not start with -")
    return value


def _parse_hosts(value: object) -> list[dict[str, Any]]:
    name = "sources.runners.hosts"
    if not isinstance(value, list) or len(value) > MAX_HOSTS:
        raise _bad(name, f"must be an array of at most {MAX_HOSTS} tables")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for h in value:
        if not isinstance(h, dict):
            raise _bad(name, "must be an array of tables")
        for k in h:
            if k not in HOST_KEYS:
                raise ConfigError(f"unknown key '{name}.{k}'")
        if "name" not in h:
            raise _bad(name, "entries need a name")
        item: dict[str, Any] = {"name": _opt_label(h["name"], f"{name}.name")}
        if item["name"].casefold() in seen:
            raise _bad(name, "has a duplicate host name")
        seen.add(item["name"].casefold())
        if "ssh" in h:
            item["ssh"] = _opt_label(h["ssh"], f"{name}.ssh")
        if "key_path" in h:
            item["key_path"] = _opt_path(h["key_path"], f"{name}.key_path")
        if "repos" in h:
            item["repos"] = _opt_repos(h["repos"], f"{name}.repos")
        if "keepawake" in h:
            if type(h["keepawake"]) is not bool:
                raise _bad(name, "keepawake must be true or false")
            item["keepawake"] = h["keepawake"]
        if "status_alias" in h:
            item["status_alias"] = _opt_label(h["status_alias"], f"{name}.status_alias")
        if "status_verb" in h:
            if type(h["status_verb"]) is not bool:
                raise _bad(name, "status_verb must be true or false")
            item["status_verb"] = h["status_verb"]
        out.append(item)
    return out


def _parse_ollama_servers(value: object) -> list[dict[str, Any]]:
    name = "sources.ollama.servers"
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_OLLAMA_SERVERS:
        raise _bad(name, f"must be 1 to {MAX_OLLAMA_SERVERS} [[{name}]] tables")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in value:
        if not isinstance(s, dict):
            raise _bad(name, "must be an array of tables")
        for k in s:
            if k not in SERVER_KEYS:
                raise ConfigError(f"unknown key '{name}.{k}'")
        if "name" not in s or "url" not in s:
            raise _bad(name, "entries need a name and a url")
        sname = s["name"]
        if not isinstance(sname, str) or _SERVER_NAME.fullmatch(sname) is None:
            raise _bad(f"{name}.name", "must be 1-32 characters from A-Z a-z 0-9 . _ -")
        if sname.casefold() in seen:
            raise _bad(name, "has a duplicate server name")
        seen.add(sname.casefold())
        item: dict[str, Any] = {"name": sname, "url": _opt_text(s["url"], f"{name}.url", MAX_URL_LEN)}
        if "admission_log" in s:
            item["admission_log"] = _opt_path(s["admission_log"], f"{name}.admission_log")
        if "count_connections" in s:
            if type(s["count_connections"]) is not bool:
                raise _bad(f"{name}.count_connections", "must be true or false")
            item["count_connections"] = s["count_connections"]
        out.append(item)
    return out


def _parse_options(source: str, body: dict) -> dict[str, Any]:
    p = f"sources.{source}"
    out: dict[str, Any] = {}
    for k, v in body.items():
        if k in SOURCE_KEYS:
            continue
        n = f"{p}.{k}"
        if source == "disk" and k == "entries":
            if not isinstance(v, list) or not 1 <= len(v) <= MAX_LIST:
                raise _bad(n, "must be a non-empty list of at most 100 entries")
            names = set()
            entries = []
            for item in v:
                if not isinstance(item, dict) or set(item) - {"name", "path", "kind", "warn_bytes"}:
                    raise _bad(n, "contains an invalid entry")
                name, path, kind = item.get("name"), item.get("path"), item.get("kind")
                if not isinstance(name, str) or not _DISK_NAME.fullmatch(name) or name in names:
                    raise _bad(n, "contains an invalid or duplicate name")
                if not _path_ok(path) or not (path.startswith(("/", "~/")) or path == "~"):
                    raise _bad(n, "contains an invalid path")
                if kind not in ("agent-home", "workspace-root", "other"):
                    raise _bad(n, "contains an invalid kind")
                if "warn_bytes" in item and (type(item["warn_bytes"]) is not int or not 0 <= item["warn_bytes"] <= 2**63 - 1):
                    raise _bad(n, "contains an invalid warn_bytes")
                names.add(name)
                entries.append(dict(item))
            out[k] = entries
        elif source == "disk" and k in ("max_entries_per_tree", "max_children"):
            limit = 5000000 if k == "max_entries_per_tree" else 1000
            if type(v) is not int or not 1 <= v <= limit:
                raise _bad(n, f"must be a whole number from 1 to {limit}")
            out[k] = v
        elif source == "disk" and k == "max_seconds_per_tree":
            out[k] = _positive_number(v, n)
        elif source == "disk" and k == "free_space_warn_pct":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
                raise _bad(n, "must be a number from 0 to 100")
            out[k] = v
        elif k == "window_minutes":
            if type(v) is not int or not 1 <= v <= 1440:
                raise _bad(n, "must be a whole number of minutes from 1 to 1440")
            out[k] = v
        elif k in ("show_titles", "strict_file_modes", "zombies", "count_connections", "live"):
            if type(v) is not bool:
                raise _bad(n, "must be true or false")
            out[k] = v
        elif k in (
            "sessions_dir", "admission_log", "usage_cache", "jobs_dir", "ledger_path",
            "codex_home", "state_path", "brain_dir", "balance_cache",
        ):
            out[k] = _opt_path(v, n)
        elif source == "api_balance" and k in (
            "warn_below",
            "crit_below",
            "warn_runway_hours",
            "crit_runway_hours",
        ):
            hi = 87600.0 if k.endswith("_runway_hours") else 1e12
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or (isinstance(v, float) and not math.isfinite(v))
                or not 0 <= v <= hi
            ):
                raise _bad(n, "must be a non-negative finite number")
            out[k] = float(v)
        elif k in ("stale_after_s", "live_interval_s", "live_timeout_s", "active_s"):
            out[k] = _positive_number(v, n)
            if k == "live_interval_s":
                out[k] = max(30, out[k])
        elif k == "max_dirs":
            if type(v) is not int or not 1 <= v <= 256:
                raise _bad(n, "must be a whole number of directories from 1 to 256")
            out[k] = v
        elif k == "max_bytes":
            if type(v) is not int or not 1024 <= v <= 1024 * 1024:
                raise _bad(n, "must be a whole number of bytes from 1024 to 1048576")
            out[k] = v
        elif k in SESSIONS_LIMITS:
            lo, hi, what = SESSIONS_LIMITS[k]
            if type(v) is not int or not lo <= v <= hi:
                raise _bad(n, f"must be a whole number {what} from {lo} to {hi}")
            out[k] = v
        elif k in ATTRIBUTION_LIMITS:
            lo, hi, what = ATTRIBUTION_LIMITS[k]
            if type(v) is not int or not lo <= v <= hi:
                raise _bad(n, f"must be a whole number {what} from {lo} to {hi}")
            out[k] = v
        elif k == "task_labels":
            if v not in TASK_LABEL_MODES:
                raise _bad(n, "must be one of: " + ", ".join(TASK_LABEL_MODES))
            out[k] = v
        elif k == "active_cpu_pct":
            if not activity.valid_pct(v):
                raise _bad(n, f"must be a number from {activity.MIN_ACTIVE_PCT} to {activity.MAX_ACTIVE_PCT}")
            out[k] = float(v)
        elif k in ("live_executable", "binary"):
            out[k] = _opt_text(v, n, 4096)
        elif k == "url":
            out[k] = _opt_text(v, n, MAX_URL_LEN)
        elif k == "repos":
            out[k] = _opt_repos(v, n)
        elif k == "token_env":
            out[k] = _opt_env(v, n)
        elif k == "token_file":
            out[k] = _opt_abs_path(v, n)
        elif k == "ssh_config":
            out[k] = v if v in ("auto", "system") else _opt_abs_path(v, n)
        elif k == "servers":
            out[k] = _parse_ollama_servers(v)
        elif k == "hosts":
            out[k] = _parse_hosts(v)
        elif k == "session_paths":
            if not isinstance(v, list) or len(v) > MAX_LIST:
                raise _bad(n, f"must be a list of at most {MAX_LIST} strings")
            out[k] = [_opt_text(x, n, 200) for x in v]
    if "servers" in out and ("url" in out or "admission_log" in out or "count_connections" in out):
        raise _bad(
            f"{p}.servers",
            "cannot be combined with url or admission_log; give each server its own",
        )
    if source == "api_balance":
        warn = out.get("warn_below", 5.0)
        crit = out.get("crit_below", 1.0)
        if warn > 0 and crit > 0 and crit > warn:
            raise _bad(f"{p}.crit_below", "must be at most warn_below")
        warn_r = out.get("warn_runway_hours", 8.0)
        crit_r = out.get("crit_runway_hours", 2.0)
        if warn_r > 0 and crit_r > 0 and crit_r > warn_r:
            raise _bad(f"{p}.crit_runway_hours", "must be at most warn_runway_hours")
    return out


def _parse_sources(raw: object) -> dict[str, SourceCfg]:
    if not isinstance(raw, dict):
        raise ConfigError("'sources' must be a table")
    out = {
        name: SourceCfg(
            enabled=name in DEFAULT_ENABLED,
            interval_s=SOURCE_INTERVAL_S.get(name, DEFAULT_INTERVAL_S),
        )
        for name in SOURCE_NAMES
    }
    for name, body in raw.items():
        if name not in SOURCE_NAMES:
            raise ConfigError(f"unknown source '{name}'")
        if not isinstance(body, dict):
            raise ConfigError(f"sources.{name} must be a table")
        allowed = SOURCE_KEYS | OPTION_KEYS.get(name, frozenset())
        for k in body:
            if k not in allowed:
                raise ConfigError(f"unknown key 'sources.{name}.{k}'")
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"sources.{name}.enabled must be true or false")
        options = _parse_options(name, body)
        disk_budget = (len(options.get("entries", [])) * options.get("max_seconds_per_tree", 180.0)
                       if name == "disk" else 0)
        default_timeout = disk_budget + 10.0 if name == "disk" else DEFAULT_TIMEOUT_S
        timeout_s = _positive_number(
            body.get("timeout_s", default_timeout), f"sources.{name}.timeout_s"
        )
        if name == "disk" and timeout_s < disk_budget:
            raise ConfigError(
                f"sources.disk.timeout_s must be at least {disk_budget:g} seconds "
                "(number of entries times max_seconds_per_tree)"
            )
        if name == "ollama" and timeout_s < OLLAMA_MIN_TIMEOUT_S:
            raise ConfigError(
                f"sources.ollama.timeout_s must be at least {OLLAMA_MIN_TIMEOUT_S:g} second"
            )
        out[name] = SourceCfg(
            enabled=enabled,
            interval_s=_positive_number(
                body.get("interval_s", SOURCE_INTERVAL_S.get(name, DEFAULT_INTERVAL_S)),
                f"sources.{name}.interval_s",
            ),
            timeout_s=timeout_s,
            options=options,
        )
    return out


def _compile_aliases(aliases: dict[str, str]) -> re.Pattern[str] | None:
    if not aliases:
        return None
    names = sorted(aliases, key=len, reverse=True)
    body = "|".join(re.escape(n) for n in names)
    # Do not match inside a longer hostname or IP (10.0.0.1 inside 10.0.0.12).
    # Hostnames are case-insensitive, so match any case variant.
    return re.compile(rf"(?<![\w.-])(?:{body})(?![\w-])(?!\.\w)", re.IGNORECASE | re.ASCII)


def _validate_alias_keys(aliases: dict[str, str]) -> dict[str, str]:
    """Return a lowercase-keyed map; reject blank keys and keys that differ only by case."""
    lowered: dict[str, str] = {}
    for k, v in aliases.items():
        if not k.strip():
            raise ConfigError("'aliases' has an empty or blank host key")
        if not k.isascii():
            raise ConfigError(
                f"'aliases' key {k!r} is not ASCII: hostnames must be ASCII (use punycode)"
            )
        if k.casefold() in lowered:
            raise ConfigError(f"'aliases' key '{k}' duplicates another key except for case")
        lowered[k.casefold()] = v
    return lowered


def _parse_show_value_args(value: object) -> frozenset[str]:
    name = "'show_value_args'"
    if not isinstance(value, list) or len(value) > MAX_SHOW_VALUE_ARGS:
        raise _bad(name, f"must be a list of at most {MAX_SHOW_VALUE_ARGS} flag names")
    for item in value:
        if not isinstance(item, str) or _VALUE_FLAG.fullmatch(item) is None:
            raise _bad(name, "must contain only flag names (one or two dashes, then a letter and up to 30 more)")
        if _secret_name(item.lstrip("-")):
            raise _bad(name, "must not contain flags with credential-like names: their values are never shown")
    return frozenset(value)


def _parse_helpers(data: dict) -> tuple[bool, tuple[str, ...]]:
    collapse = data.get("collapse_helpers", True)
    if not isinstance(collapse, bool):
        raise _bad("collapse_helpers", "must be true or false")
    raw = data.get("boring_procs", list(DEFAULT_BORING_PROCS))
    if not isinstance(raw, list) or len(raw) > MAX_BORING:
        raise _bad("boring_procs", f"must be a list of at most {MAX_BORING} program names")
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or _PROC_NAME.fullmatch(item) is None:
            raise _bad("boring_procs", "must contain only names of 1-32 characters from A-Z a-z 0-9 . _ -")
        if item not in names:
            names.append(item)
    return collapse, tuple(names)


# [attention] option -> (lowest, highest, unit); every value but enabled is a number in range.
ATTENTION_LIMITS = {
    "busy_minutes": (1, 1440, "minutes"),
    "cpu_pct": (1, 100, "percent"),
    "orphan_minutes": (1, 10080, "minutes"),
    "dead_minutes": (1, 99, "minutes (the task label caps tool-call age at 99)"),
    "dead_cpu_pct": (1, 100, "percent"),
    "waiting_minutes": (1, 10080, "minutes"),
    "stale_factor": (1.5, 100, "times the interval"),
    "quota_pct": (1, 100, "percent"),
    "max_lines": (1, 32, "lines"),
}


def _parse_attention(data: object) -> AttentionPolicy:
    if data is None:
        return AttentionPolicy()
    if not isinstance(data, dict):
        raise _bad("attention", "must be a table")
    for k in data:
        if k not in ("enabled", "no_issue") and k not in ATTENTION_LIMITS:
            raise _bad("attention", f"unknown key '{k}'")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _bad("attention.enabled", "must be true or false")
    no_issue = data.get("no_issue", True)
    if not isinstance(no_issue, bool):
        raise _bad("attention.no_issue", "must be true or false")
    values: dict[str, float | int] = {}
    for key, (low, high, unit) in ATTENTION_LIMITS.items():
        if key not in data:
            continue
        v = data[key]
        ok = type(v) is int if key == "max_lines" else type(v) in (int, float)
        if not ok or not low <= v <= high or (isinstance(v, float) and not math.isfinite(v)):
            raise _bad(f"attention.{key}", f"must be a number from {low} to {high} {unit}")
        values[key] = v if key == "max_lines" else float(v)
    return AttentionPolicy(enabled=enabled, no_issue=no_issue, **values)


# [pace] option -> (lowest, highest, unit); every value but enabled is a number in range.
PACE_LIMITS = {
    "history_interval_s": (10, 86400, "seconds"),
    "history_max_samples": (10, 20000, "samples"),
    "pace_warn": (1.0, 10, "times the budget"),
}


def _parse_pace(data: object) -> PacePolicy:
    if data is None:
        return PacePolicy()
    if not isinstance(data, dict):
        raise _bad("pace", "must be a table")
    for k in data:
        if k != "enabled" and k not in PACE_LIMITS:
            raise _bad("pace", f"unknown key '{k}'")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise _bad("pace.enabled", "must be true or false")
    values: dict[str, float | int] = {}
    for key, (low, high, unit) in PACE_LIMITS.items():
        if key not in data:
            continue
        v = data[key]
        ok = type(v) is int if key == "history_max_samples" else type(v) in (int, float)
        if not ok or not low <= v <= high or (isinstance(v, float) and not math.isfinite(v)):
            raise _bad(f"pace.{key}", f"must be a number from {low} to {high} {unit}")
        values[key] = v if key == "history_max_samples" else float(v)
    return PacePolicy(enabled=enabled, **values)


def resolve_config_path(path: Path | None) -> Path | None:
    """The config a reader (table, tui, json, ...) uses. A given path wins. Otherwise
    $FAFO_CONFIG, else $XDG_CONFIG_HOME/fafo/fafo.toml, else ~/.config/fafo/fafo.toml, when that
    file exists; None (built-in defaults, no error) when it does not (#220)."""
    if path is not None:
        return path
    env = os.environ.get("FAFO_CONFIG")
    if env:
        cand = Path(env).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path.home() / ".config"
        cand = base / "fafo" / "fafo.toml"
    return cand if cand.is_file() else None


def load_reader_config(path: Path | None) -> Config:
    """load_config for the readers: one place that applies the default config location."""
    return load_config(resolve_config_path(path))


def load_config(path: Path | None) -> Config:
    data: dict = {}
    if path is not None:
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
        except FileNotFoundError:
            raise ConfigError(f"config file not found: {path}") from None
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read config {path}: {exc}") from None

    _check_secrets(data)
    for k in data:
        if k not in TOP_KEYS:
            raise ConfigError(f"unknown config key '{k}'")

    sources = _parse_sources(data.get("sources", {}))

    aliases = data.get("aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(v, str) for v in aliases.values()):
        raise ConfigError("'aliases' must be a table of host = \"alias\" strings")

    alias_map = _validate_alias_keys(aliases)

    show = data.get("show_args", list(DEFAULT_SHOW_ARGS))
    if not isinstance(show, list) or not all(isinstance(a, str) for a in show):
        raise ConfigError("'show_args' must be a list of strings")

    show_value = _parse_show_value_args(
        data.get("show_value_args", list(DEFAULT_SHOW_VALUE_ARGS))
    )

    collapse_helpers, boring_procs = _parse_helpers(data)

    attention = _parse_attention(data.get("attention"))
    pace = _parse_pace(data.get("pace"))
    from .metrics import parse_metrics  # late: metrics.py imports this module

    metrics = parse_metrics(data.get("metrics"))
    try:
        usage = parse_usage(data.get("usage"))
    except UsageConfigError as exc:
        raise ConfigError(str(exc)) from None

    args_mode = data.get("args_mode", "allowlist")
    if not isinstance(args_mode, str) or args_mode not in ARGS_MODES:
        raise ConfigError("'args_mode' must be \"allowlist\" or \"safe\"")

    snap = data.get("snapshot_path")
    if snap is None:
        snapshot_path = _default_snapshot_path()
    elif isinstance(snap, str) and snap:
        snapshot_path = Path(os.path.expandvars(snap)).expanduser()
    else:
        raise ConfigError("'snapshot_path' must be a non-empty string")

    return Config(
        sources=sources,
        aliases=dict(aliases),
        snapshot_path=snapshot_path,
        show_args=set(show),
        collapse_helpers=collapse_helpers,
        boring_procs=boring_procs,
        args_mode=args_mode,
        show_value_args=show_value,
        attention=attention,
        pace=pace,
        metrics=metrics,
        usage=usage,
        _alias_re=_compile_aliases(aliases),
        _alias_map=alias_map,
    )
