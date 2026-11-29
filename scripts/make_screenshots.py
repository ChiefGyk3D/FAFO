#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Render the README screenshots from synthetic data only.

Everything shown comes from build_snapshot() below: invented projects (project-a ...), invented
hosts (host-1 ...), invented model and runner names. Nothing is read from this machine, from
~/.claude or from a real FAFO state directory.

Usage (from a checkout, with fafo installed, for example `pip install -e .`):

    python scripts/make_screenshots.py [--out docs/images] [--fixture examples/synthetic/snapshot.json]
                                       [--png]

Writes, in dark colors only:
    table.svg   `fafo table` style text, drawn on a dark terminal background
    line.svg    `fafo line` output
    tui.svg     the Textual TUI Sessions page, via Textual's own SVG export
    fixture     the synthetic snapshot as JSON (strict, version 2), deterministic
    manifest.json   with --png: SHA-256 of each SVG and its PNG, checked by tests/test_screenshots_png.py

With --png each SVG is also converted to PNG when chromium is installed (headless); the SVG stays
the source. Without chromium, --png is skipped with a note.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fafo.model import (
    SNAPSHOT_VERSION,
    Inflight,
    LlmServer,
    LoadedModel,
    Proc,
    Runner,
    Session,
    Snapshot,
    SourceHealth,
    Stamped,
)
from fafo.render.line import render_line
from fafo.render.table import format_table
from fafo.render.view import build_views
from fafo.store import read_snapshot, write_snapshot

ROOT = Path(__file__).resolve().parent.parent
FIXED_NOW = 1_800_000_000.0  # fixed clock for the text views, so the output is reproducible
MB = 1024 * 1024
GB = 1024 * MB

# Dark theme colors for the SVG drawn from text (a plain dark terminal look).
BG, FG = "#1e1e2e", "#cdd6f4"


def build_snapshot(now: float) -> Snapshot:
    """A small invented fleet: three projects, two hosts' worth of figures, one runaway helper."""

    def sess(pid, name, project, state, task, age_s, cpu, rss_mb, activity="idle"):
        return Session(
            pid=pid, agent="claude", session_id=f"sid-{pid}", project=Stamped(project, now),
            project_rule="cwd-name", task=task, state=state, branch="main",
            worktree="/work/example", started=now - age_s, cpu=cpu, rss=rss_mb * MB,
            name=name, address=f"sid-{pid}", activity=activity,
        )

    def proc(pid, owner, cmd, cpu=0.3, rss_mb=4, agent="claude"):
        return Proc(pid, owner or 1, owner, agent, cmd, cpu, rss_mb * MB, now - 120)

    sessions = [
        sess(1101, "a-build", "project-a", "busy", "Bash: make", 4300, 14.0, 610, "active"),
        sess(1102, "a-docs", "project-a", "idle", "Edit: README.md", 2900, 1.0, 420),
        sess(1103, "a-review", "project-a", "waiting", "input needed", 1500, 0.5, 380),
        sess(1201, "b-api", "project-b", "busy", "Agent: implementer", 900, 96.0, 1300, "active"),
        sess(1202, "b-tests", "project-b", "idle", "Bash: pytest", 600, 2.0, 350),
        sess(1301, "c-notes", "project-c", "idle", "Write: NOTES.md", 7200, 0.2, 210),
    ]
    procs = [
        proc(2001, 1101, "make build"), proc(2002, 1101, "sleep 5"), proc(2003, 1101, "cat"),
        proc(2101, 1201, "python loop.py", cpu=96.0, rss_mb=51),
        proc(2102, 1201, "pytest -q", cpu=12.0, rss_mb=40),
        proc(2103, 1202, "sleep 5"), proc(2104, 1202, "sleep 5"),
        proc(3001, None, "codex exec", cpu=22.0, agent="codex"),
        proc(3002, None, "gemini", cpu=0.4, agent="gemini"),
    ]
    llm = LlmServer(
        models=[LoadedModel("model-a:12b", 8 * GB, 131072, now + 240)],
        queue=0, inflight=[Inflight("model-a:12b", 1201, now - 20)], gpu={}, name="host-1",
        last_ok=now, reachable=True,
    )
    runners = [
        Runner("runner-1", "busy", "owner/repo-a", "ci", "build", "3/7", 3, 7, 130.0, 3.2, 61.0, 40.0),
        Runner("runner-2", "idle", "", "", "", "", 0, 0, 0.0, 0.1, 22.0, 35.0),
    ]
    quota = {
        "claude": {
            "5h": {"used_pct": 41.0, "resets_in_s": 7800.0, "as_of": now, "stale": False},
            "weekly": {"used_pct": 63.0, "resets_in_s": 4 * 86400.0, "as_of": now, "stale": False},
        },
        "codex": {
            "5h": {"used_pct": 12.0, "resets_in_s": 9000.0, "as_of": now, "stale": False},
            "weekly": {"used_pct": 88.0, "resets_in_s": 2 * 86400.0, "as_of": now, "stale": False},
        },
    }
    health = [
        SourceHealth(n, "ok", now, "")
        for n in ("host", "claude", "codex", "gemini", "ollama", "runners", "claude_quota")
    ]
    host = {"load1": 4.1, "cpu_percent": 27.0, "mem_percent": 58.0}
    return Snapshot(
        version=SNAPSHOT_VERSION, taken=now, host=host, sessions=sessions, procs=procs,
        llms=[llm], runners=runners, quota=quota, health=health,
    )


def text_svg(text: str, title: str) -> str:
    """Draw plain text as a dark-background SVG (monospace, one <text> row per line)."""
    lines = text.rstrip("\n").split("\n")
    cw, lh, pad = 8.4, 19, 16
    width = int(max(len(x) for x in lines) * cw + 2 * pad)
    height = int(len(lines) * lh + 2 * pad)
    rows = "".join(
        f'<text x="{pad}" y="{pad + (i + 1) * lh - 5}" xml:space="preserve">{html.escape(ln)}</text>'
        for i, ln in enumerate(lines)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">'
        f'<title>{html.escape(title)}</title><rect width="100%" height="100%" rx="8" fill="{BG}"/>'
        f'<g fill="{FG}" font-family="DejaVu Sans Mono, Menlo, Consolas, monospace" font-size="14">'
        f"{rows}</g></svg>\n"
    )


async def tui_svg(snap_path: Path, now: float) -> str:
    from fafo.render.tui import FafoApp

    app = FafoApp(snap_path, session_id="sid-1101", refresh_s=30.0)
    async with app.run_test(size=(120, 36)) as pilot:
        for _ in range(200):
            if app.reads >= 1:
                break
            await pilot.pause(0.05)
        await pilot.pause(0.3)
        return app.export_screenshot(title="FAFO")


def to_png(svg: Path) -> bool:
    chrome = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome:
        print("png: chromium not found, skipped", file=sys.stderr)
        return False
    import re

    m = re.search(r'viewBox="0 0 ([0-9.]+) ([0-9.]+)"', svg.read_text(encoding="utf-8"))
    w, h = (int(float(v)) + 1 for v in m.groups()) if m else (1000, 700)
    with tempfile.TemporaryDirectory(prefix="fafo-shot-") as prof:
        cmd = [
            chrome, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={prof}",
            f"--screenshot={svg.with_suffix('.png')}", f"--window-size={w},{h}",
            "--hide-scrollbars", f"file://{svg}",
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    return True


def write_manifest(out: Path) -> None:
    """Record the SHA-256 of each SVG and the PNG made from it, plus the PNG size.

    tests/test_screenshots_png.py compares these with the files, so a PNG cannot change (or outlive an
    edited SVG) without the scanned SVG source being the one it was rendered from.
    """
    import hashlib
    import json
    import struct

    entries = {}
    for svg in sorted(out.glob("*.svg")):
        png = svg.with_suffix(".png")
        if not png.is_file():
            continue
        data = png.read_bytes()
        width, height = struct.unpack(">II", data[16:24])
        entries[svg.stem] = {
            "svg_sha256": hashlib.sha256(svg.read_bytes()).hexdigest(),
            "png_sha256": hashlib.sha256(data).hexdigest(),
            "width": width,
            "height": height,
        }
    (out / "manifest.json").write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", "utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "images")
    ap.add_argument("--fixture", type=Path, default=ROOT / "examples" / "synthetic" / "snapshot.json")
    ap.add_argument("--png", action="store_true", help="also write PNG files (needs chromium)")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    args.fixture.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="fafo-synth-") as tmp:
        fixed = Path(tmp) / "fixed" / "snapshot.json"
        write_snapshot(fixed, build_snapshot(FIXED_NOW))
        args.fixture.write_bytes(fixed.read_bytes())
        snap = read_snapshot(fixed)
        views = build_views(snap, FIXED_NOW, current_session_id="sid-1101")
        table = format_table(views, 110)
        (args.out / "table.svg").write_text(text_svg(table, "fafo table, synthetic data"), "utf-8")
        line = render_line(snap, FIXED_NOW, width=80, color=False, stale_after=30.0, quiet=False)
        (args.out / "line.svg").write_text(
            text_svg("$ fafo line\n" + line, "fafo line, synthetic data"), "utf-8"
        )
        import time

        live = Path(tmp) / "live" / "snapshot.json"
        write_snapshot(live, build_snapshot(time.time()))
        (args.out / "tui.svg").write_text(asyncio.run(tui_svg(live, time.time())), "utf-8")

    if args.png:
        for name in ("table", "line", "tui"):
            to_png((args.out / f"{name}.svg").resolve())
        write_manifest(args.out)
    print(f"wrote {args.out} and {args.fixture}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
