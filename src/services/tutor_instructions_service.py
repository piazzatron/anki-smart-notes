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

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .. import utils
from ..database.connection import open_database
from ..event_bus import republish_state

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass(frozen=True)
class NoteTypeInstructions:
    """Teaching instructions for one note type, in one deck or (deck_id None) all."""

    note_type_id: int
    deck_id: int | None
    instructions: str


@dataclass(frozen=True)
class TutorInstructions:
    """The tutor's teaching instructions for a profile. None for the global ones
    means Smart Notes' default."""

    global_instructions: str | None
    note_types: list[NoteTypeInstructions]


class TutorInstructionsService:
    """The open profile's teaching instructions for the tutor."""

    def __init__(self, get_profile_name: Callable[[], str] | None = None) -> None:
        self._get_profile_name = get_profile_name or utils.get_current_profile_name

    def get_tutor_instructions(self) -> TutorInstructions:
        with open_database() as conn:
            rows = conn.execute(
                """
                SELECT note_type_id, deck_id, instructions
                FROM tutor_instructions
                WHERE profile_name = ?
                ORDER BY id
                """,
                (self._get_profile_name(),),
            ).fetchall()

        return TutorInstructions(
            global_instructions=next(
                (row["instructions"] for row in rows if row["note_type_id"] is None),
                None,
            ),
            note_types=[
                NoteTypeInstructions(
                    note_type_id=row["note_type_id"],
                    deck_id=row["deck_id"],
                    instructions=row["instructions"],
                )
                for row in rows
                if row["note_type_id"] is not None
            ],
        )

    @republish_state
    def save_tutor_instructions(self, instructions: TutorInstructions) -> None:
        profile_name = self._get_profile_name()
        rows: list[tuple[str, int | None, int | None, str]] = [
            (profile_name, item.note_type_id, item.deck_id, item.instructions)
            for item in instructions.note_types
        ]
        if instructions.global_instructions is not None:
            rows.append((profile_name, None, None, instructions.global_instructions))
        with open_database() as conn:
            conn.execute(
                "DELETE FROM tutor_instructions WHERE profile_name = ?",
                (profile_name,),
            )
            conn.executemany(
                """
                INSERT INTO tutor_instructions
                    (profile_name, note_type_id, deck_id, instructions)
                VALUES (?, ?, ?, ?)
                """,
                rows,
            )


tutor_instructions_service = TutorInstructionsService()
