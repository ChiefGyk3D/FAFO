"""The README screenshots and their synthetic fixture must hold no real names or secrets.

Collects loosely (every image and the fixture under the repo), asserts strictly (a denylist scan),
and proves the scan bites with planted bad text.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
from pathlib import Path

import pytest

from fafo.store import read_snapshot, write_snapshot

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"
FIXTURE = ROOT / "examples" / "synthetic" / "snapshot.json"
SCRIPT = ROOT / "scripts" / "make_screenshots.py"

# Patterns that must never appear in a published image or the synthetic fixture.
DENY = {
    "home path": re.compile(r"/(home|Users)/[A-Za-z0-9._-]+|C:\\Users\\", re.IGNORECASE),
    "private address": re.compile(r"\b(192\.168\.|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.)"),
    "real host suffix": re.compile(r"\.(local|lan|internal|home|corp|ts\.net)\b", re.IGNORECASE),
    "token shape": re.compile(
        r"(ghp_|gho_|ghs_|github_pat_|sk-[A-Za-z0-9]{10}|xox[abprs]-|AKIA[0-9A-Z]{12}|"
        r"-----BEGIN [A-Z ]*PRIVATE KEY|Bearer\s+[A-Za-z0-9._-]{16}|eyJ[A-Za-z0-9_-]{20})"
    ),
    "long secret-like run": re.compile(r"\b[A-Fa-f0-9]{40,}\b|\b[A-Za-z0-9+/]{48,}={0,2}"),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}


def scan(data: bytes) -> list[str]:
    """Names of the denylist classes found in data (also the machine's own home-folder name)."""
    text = data.decode("utf-8", errors="replace")
    hits = [name for name, rx in DENY.items() if rx.search(text)]
    home = Path.home().name.lower()
    if len(home) >= 4 and home in text.lower() and not _generic_and_synthetic(home):
        hits.append("home directory name")
    return hits


# Generic account names (CI runners, containers) that are plain words, never a person's name.
GENERIC_ACCOUNTS = {"runner", "user", "ubuntu", "admin", "build", "ci", "agent"}


def _generic_and_synthetic(home: str) -> bool:
    """True when the home name is a generic word that the committed fixture itself uses as a token.

    The GitHub runner's account is `runner`, which the synthetic data legitimately holds (runner-1).
    A real name is neither in the generic set nor in the fixture, so it still bites.
    """
    tokens = set(re.split(r"[^a-z0-9]+", FIXTURE.read_text(encoding="utf-8").lower()))
    return home in GENERIC_ACCOUNTS and home in tokens


def targets() -> list[Path]:
    return sorted(p for p in IMAGES.glob("*") if p.suffix in {".svg", ".png"}) + [FIXTURE]


def test_something_is_collected():
    names = {p.name for p in targets()}
    assert {"table.svg", "tui.svg", "line.svg", "snapshot.json"} <= names


@pytest.mark.parametrize("path", targets(), ids=lambda p: p.name)
def test_no_denylisted_text(path):
    assert scan(path.read_bytes()) == [], f"{path.name} matches the denylist"


def test_scan_bites_on_planted_text(monkeypatch):
    # Independent of the machine's real home name (a CI account is the generic `runner`).
    home = "zebulonq"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/zebulonq")))
    planted = [
        b"/home/someone/project",
        b"host 192.168.1.20",
        b"box.example.lan",
        b"ghp_" + b"a" * 20,
        b"user@example.com",
        b"deadbeef" * 6,
    ]
    for blob in planted:
        assert scan(blob), blob
    if len(home) >= 4:
        assert scan(f"cwd {home}".encode()) == ["home directory name"]
    assert scan(b"project-a host-1 owner/repo-a") == []


def _load_script():
    spec = importlib.util.spec_from_file_location("make_screenshots", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fixture_matches_the_script_and_reads_back(tmp_path):
    mod = _load_script()
    out = tmp_path / "snap" / "snapshot.json"
    write_snapshot(out, mod.build_snapshot(mod.FIXED_NOW))
    assert out.read_bytes() == FIXTURE.read_bytes(), "run scripts/make_screenshots.py again"
    copy = tmp_path / "copy" / "snapshot.json"
    copy.parent.mkdir(mode=0o700)
    shutil.copy(FIXTURE, copy)
    copy.chmod(0o600)
    snap = read_snapshot(copy)
    assert snap is not None and len(snap.sessions) == 6


@pytest.mark.parametrize("path", targets(), ids=lambda p: p.name)
def test_generic_ci_home_name_does_not_fire(path, monkeypatch):
    """On a CI runner the account is `runner`, a word the synthetic data uses (runner-1)."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/runner")))
    assert scan(path.read_bytes()) == [], f"{path.name} matches the denylist"


def test_generic_exemption_stays_narrow(monkeypatch):
    """Only a generic account word that the fixture itself uses is exempt; real-looking names bite."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/runner")))
    assert scan(b"project-a runner-1") == []
    assert "home path" in scan(b"/home/runner/x")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/zebulonq")))
    assert scan(b"cwd zebulonq") == ["home directory name"]
    assert scan(b"runner-1 zebulonq-box") == ["home directory name"]
