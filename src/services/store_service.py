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
from typing import Any

from .. import utils
from ..database.connection import open_database
from ..event_bus import republish_state


def get_store() -> dict[str, Any]:
    """Everything the web app has stored for the open profile.

    The store belongs to the web app: the add-on keeps each key's JSON value
    and hands it back in state, and never reads a key or checks a value.
    Anything the add-on acts on is a typed setting instead."""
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
