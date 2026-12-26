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

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from .. import utils
from ..database.connection import open_database
from ..event_bus import republish_state

T = TypeVar("T")


@dataclass(frozen=True)
class StoreKey(Generic[T]):
    """A store key the add-on reads or writes, with the value a missing one
    stands for. Like the web app's keys (`web/src/services/stored.ts`), it's
    never renamed or given a new shape; a key both sides use is declared in
    both, with the same name and fallback."""

    name: str
    fallback: T


# The newest What's New announcement this profile has been shown.
SEEN_ANNOUNCEMENT: StoreKey[str | None] = StoreKey("seenAnnouncement", None)


def get_value(key: StoreKey[T]) -> T:
    """One key's value for the open profile, or its fallback."""
    with open_database() as conn:
        row = conn.execute(
            "SELECT value FROM store WHERE profile_name = ? AND key = ?",
            (utils.get_current_profile_name(), key.name),
        ).fetchone()
    return key.fallback if row is None else json.loads(row["value"])


def set_value(key: StoreKey[T], value: T) -> None:
    set_values({key.name: value})


def get_store() -> dict[str, Any]:
    """Everything stored for the open profile, by the web app or the add-on."""
    with open_database() as conn:
        rows = conn.execute(
            "SELECT key, value FROM store WHERE profile_name = ?",
            (utils.get_current_profile_name(),),
        ).fetchall()
    return {row["key"]: json.loads(row["value"]) for row in rows}


@republish_state
def set_values(values: dict[str, Any]) -> None:
    """Stores each key's value for the open profile, all or none. A value of
    None removes its key."""
    profile_name = utils.get_current_profile_name()
    with open_database() as conn:
        for key, value in values.items():
            if value is None:
                conn.execute(
                    "DELETE FROM store WHERE profile_name = ? AND key = ?",
                    (profile_name, key),
                )
            else:
                conn.execute(
                    "INSERT INTO store (profile_name, key, value) VALUES (?, ?, ?) "
                    "ON CONFLICT (profile_name, key) DO UPDATE SET value = excluded.value",
                    (profile_name, key, json.dumps(value)),
                )
