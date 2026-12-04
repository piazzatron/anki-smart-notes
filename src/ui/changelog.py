"""
Copyright (C) 2024 Michael Piazza

This file is part of Smart Notes.

Smart Notes is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

Smart Notes is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with Smart Notes.  If not, see <https://www.gnu.org/licenses/>.
"""

from typing import Any

from ..config import config
from ..logger import logger
from ..utils import get_version, load_file

# The tutor intro's own window, and the takeover the main window opens on
# after a minor update.
TUTOR_INTRO_SCREEN = "tutor-intro"
WHATS_NEW_SCREEN = "whats-new"


def _parse_changelog() -> list[tuple[str, list[str]]]:
    changelog = load_file("changelog.md")
    versions: list[tuple[str, list[str]]] = []

    try:
        for line in changelog.split("\n"):
            line = line.strip()

            if not line:
                continue
            if line.startswith("# "):
                # trim out starting # and whitespace and v
                version = line[3:]
                versions.append((version, []))
            else:
                versions[-1][1].append(line[2:])
        return versions

    # TODO: we shouldn't really need a try/catch here since this is programmer
    # error if the changelog is unparseable, but this code is still a bit brittle so better safe than sorry
    except Exception as e:
        logger.error(f"Error parsing changelog: {e}")
        return []


def is_new_major_or_minor_version(v1: str, v2: str):
    (major1, minor1, _) = v1.split(".")
    (major2, minor2, _) = v2.split(".")
    return major1 != major2 or minor1 != minor2


def build_whats_new() -> dict[str, Any]:
    """The versions since the one the user updated from, newest first: every
    patch release of each newer major or minor version."""
    changelog = _parse_changelog()
    # Without a version to compare against, just the latest minor version.
    since = config.changelog_since or (
        _previous_minor(changelog[0][0]) if changelog else None
    )
    versions = [
        {"version": version, "changes": changes}
        for version, changes in changelog
        if since is None or _minor(version) > _minor(since)
    ]
    return {"currentVersion": get_version(), "versions": versions}


def _previous_minor(version: str) -> str:
    major, minor = _minor(version)
    return f"{major}.{max(minor - 1, 0)}.0"


def _minor(version: str) -> tuple[int, int]:
    major, minor, _ = version.split(".")
    return int(major), int(minor)
