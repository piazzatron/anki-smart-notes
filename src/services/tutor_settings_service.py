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

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, TypedDict

from .. import utils
from ..database.connection import open_database
from ..event_bus import republish_state

if TYPE_CHECKING:
    from collections.abc import Callable

AUTO_RESPONSE_LANGUAGE = "auto"

Intelligence = Literal["standard", "high", "max"]


@dataclass(frozen=True)
class TutorSettings:
    """How the chat tutor behaves, for one Anki profile."""

    response_language: str
    # Auto's Intelligence level.
    intelligence: Intelligence


class TutorSettingsChanges(TypedDict, total=False):
    """The settings one save changes; the rest keep their stored values."""

    response_language: str
    intelligence: Intelligence


DEFAULT_TUTOR_SETTINGS = TutorSettings(
    response_language=AUTO_RESPONSE_LANGUAGE,
    intelligence="standard",
)


class TutorSettingsService:
    """Tutor settings for the open profile, defaulting until one is set."""

    def __init__(self, get_profile_name: Callable[[], str] | None = None) -> None:
        self._get_profile_name = get_profile_name or utils.get_current_profile_name

    def get_tutor_settings(self) -> TutorSettings:
        with open_database() as conn:
            row = conn.execute(
                """
                SELECT response_language, intelligence
                FROM tutor_settings
                WHERE profile_name = ?
                """,
                (self._get_profile_name(),),
            ).fetchone()

        # A missing row is not missing data: it means nothing has been changed
        # from the defaults yet.
        if row is None:
            return DEFAULT_TUTOR_SETTINGS
        return TutorSettings(
            response_language=row["response_language"],
            intelligence=row["intelligence"],
        )

    @republish_state
    def update_tutor_settings(self, changes: TutorSettingsChanges) -> None:
        """Merges `changes` into the stored settings, so a window saving one
        setting can't revert another that a different window changed."""
        settings = replace(self.get_tutor_settings(), **changes)
        with open_database() as conn:
            conn.execute(
                """
                INSERT INTO tutor_settings (
                    profile_name,
                    response_language,
                    intelligence
                )
                VALUES (?, ?, ?)
                ON CONFLICT(profile_name) DO UPDATE SET
                    response_language = excluded.response_language,
                    intelligence = excluded.intelligence
                """,
                (
                    self._get_profile_name(),
                    settings.response_language,
                    settings.intelligence,
                ),
            )

    def get_excluded_fields(self) -> dict[int, list[str]]:
        """Fields left out of the tutor's card context, by note type id."""
        with open_database() as conn:
            rows = conn.execute(
                """
                SELECT note_type_id, field_name
                FROM tutor_excluded_fields
                WHERE profile_name = ?
                ORDER BY rowid
                """,
                (self._get_profile_name(),),
            ).fetchall()
        excluded: dict[int, list[str]] = {}
        for row in rows:
            excluded.setdefault(row["note_type_id"], []).append(row["field_name"])
        return excluded

    @republish_state
    def rename_excluded_field(
        self, note_type_id: int, old_name: str, new_name: str
    ) -> None:
        """Keeps a renamed field left out of the tutor's card context."""
        with open_database() as conn:
            conn.execute(
                """
                UPDATE tutor_excluded_fields SET field_name = ?
                WHERE profile_name = ? AND note_type_id = ? AND field_name = ?
                """,
                (new_name, self._get_profile_name(), note_type_id, old_name),
            )

    @republish_state
    def save_excluded_fields(self, note_type_id: int, field_names: list[str]) -> None:
        """Replaces the fields left out for one note type."""
        profile_name = self._get_profile_name()
        with open_database() as conn:
            conn.execute(
                """
                DELETE FROM tutor_excluded_fields
                WHERE profile_name = ? AND note_type_id = ?
                """,
                (profile_name, note_type_id),
            )
            conn.executemany(
                """
                INSERT INTO tutor_excluded_fields
                    (profile_name, note_type_id, field_name)
                VALUES (?, ?, ?)
                """,
                [(profile_name, note_type_id, name) for name in field_names],
            )


tutor_settings_service = TutorSettingsService()
