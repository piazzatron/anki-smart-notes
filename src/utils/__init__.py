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

import json
import os
from collections.abc import Callable
from typing import Any

from aqt import mw

from ..env import environment


def to_lowercase_dict(d: dict[str, Any]) -> dict[str, Any]:
    """Converts a dictionary to lowercase keys"""
    return {k.lower(): v for k, v in d.items()}


def get_fields(note_type: str) -> list[str]:
    """Gets the fields of a note type. Returns them sorted in their order on the card"""
    if not mw or not mw.col:
        return []

    if not note_type:
        return []

    model = mw.col.models.by_name(note_type)
    if not model:
        return []

    return [field["name"] for field in sorted(model["flds"], key=lambda x: x["ord"])]


def get_current_profile_name() -> str:
    if not mw or not mw.pm or not mw.pm.name:
        raise RuntimeError(
            "Cannot access Smart Fields because Anki profile is unavailable"
        )

    return str(mw.pm.name)


# In Anki's per-profile settings (`mw.pm.profile`), which a rename leaves alone.
PROFILE_KEY_SETTING = "smartNotesProfileKey"


def get_current_profile_key() -> str:
    """The `profile_name` the open profile's rows are stored under: the name it had
    when Smart Notes first opened it. Anki has no hook for a rename, so a key that
    stays put is what keeps a renamed profile's rows its own."""
    name = get_current_profile_name()
    return str(mw.pm.profile.get(PROFILE_KEY_SETTING, name))  # type: ignore[union-attr]


def keep_current_profile_key() -> None:
    """Sets the open profile's key the first time Smart Notes opens it."""
    if mw and mw.pm.profile is not None:
        mw.pm.profile.setdefault(PROFILE_KEY_SETTING, get_current_profile_name())


USES_BEFORE_RATE_DIALOG = 20
# Generations before the window-wide review banner offers the free month.
GENERATIONS_BEFORE_REVIEW_OFFER = 1


def get_file_path(file: str) -> str:
    path = mw.pm.addonFolder()  # type: ignore
    module = __name__.split(".")[0]
    return os.path.join(path, module, file)


def load_file(file: str, test_override: str = "") -> str:
    if os.getenv("IS_TEST"):
        return test_override

    file_path = get_file_path(file)

    with open(file_path, encoding="utf-8") as f:
        content = f.read()

    return content


def run_on_main(work: Callable[[], Any]) -> None:
    if not mw:
        return
    mw.taskman.run_on_main(work)


def is_production() -> bool:
    return environment == "PROD"


def get_version() -> str:
    manifest = load_file("manifest.json")
    return json.loads(manifest)["human_version"]  # type: ignore
