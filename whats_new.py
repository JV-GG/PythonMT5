"""Release notes ("What's new") from CHANGELOG.md, shown once in the bot after an update.

CHANGELOG.md is bundled into the .exe. The build also prints a version's notes into its GitHub Release,
where the website's Trading Bot page reads them:  python whats_new.py <version>  (fails if there are none).
"""
from __future__ import annotations

import os
import re
import sys


def _changelog_path() -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "CHANGELOG.md")


def _seen_path() -> str:
    base = os.path.join(os.path.expanduser("~"), ".beyondsignal")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "seen_version")


def notes_for(version: str, text: str | None = None) -> list[str]:
    """The bullets under '## <version>' in the changelog; [] when that version has none."""
    if text is None:
        try:
            with open(_changelog_path(), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return []
    out: list[str] = []
    inside = False
    for line in text.splitlines():
        head = re.match(r"^##\s+v?(\S+)", line)
        if head:
            inside = head.group(1) == version
            continue
        if inside and line.lstrip().startswith(("- ", "* ")):
            out.append(line.lstrip()[2:].strip())
    return out


def should_show(seen: str | None, current: str, has_settings: bool) -> bool:
    """Show once per new version. A first-ever run (no settings saved yet) is not an update, so no popup;
    a customer updating from a version before 1.2.0 has settings but no seen-version yet, so they see it."""
    if seen == current:
        return False
    return seen is not None or has_settings


def take_notes_to_show(current: str, has_settings: bool) -> list[str]:
    """The notes to show now (or []), and remember this version so it isn't shown again."""
    p = _seen_path()
    try:
        with open(p, encoding="utf-8") as f:
            seen: str | None = f.read().strip() or None
    except OSError:
        seen = None
    if seen == current:
        return []
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write(current)
    except OSError:
        pass
    return notes_for(current) if should_show(seen, current, has_settings) else []


if __name__ == "__main__":  # used by the build: print the release notes for a version, fail if missing
    ver = sys.argv[1].lstrip("v") if len(sys.argv) > 1 else ""
    notes = notes_for(ver)
    if not notes:
        sys.exit(f"CHANGELOG.md has no notes under '## {ver}'. Add a few bullets for this release.")
    print(f"## What's new in v{ver}\n")
    print("\n".join(f"- {n}" for n in notes))
