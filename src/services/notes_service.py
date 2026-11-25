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

"""
Read-only access to the user's notes and note types for request-scoped web commands.

The web app reads them to send to the Smart Notes server for analysis (card analysis,
ANK-679), so the add-on exposes the data and leaves interpreting it to the web app.
"""

import random
from dataclasses import dataclass
from typing import Optional

from anki.errors import SearchError
from anki.models import NotetypeDict
from anki.notes import Note
from aqt import mw


@dataclass(frozen=True)
class NoteSearchResult:
    total: int
    notes: list[Note]


@dataclass(frozen=True)
class NoteTypeDescription:
    note_type: NotetypeDict
    note_count: int


def search_notes(query: str, limit: int) -> NoteSearchResult:
    """A random sample of up to `limit` notes matching an Anki search, and how many
    match. Random rather than Anki's order, since a deck's first notes are often
    unrepresentative of the rest. Main thread only."""
    if not mw or not mw.col:
        raise ValueError("Anki collection is not available")

    col = mw.col
    try:
        note_ids = col.find_notes(query)
    except SearchError as error:
        raise ValueError(str(error)) from error

    sample = random.sample(list(note_ids), min(limit, len(note_ids)))
    return NoteSearchResult(
        total=len(note_ids), notes=[col.get_note(note_id) for note_id in sample]
    )


def describe_note_types(
    note_type_ids: Optional[list[int]],
) -> list[NoteTypeDescription]:
    """The requested note types (all of them when None) with how many notes use each.
    Unknown ids are left out. Main thread only."""
    if not mw or not mw.col:
        raise ValueError("Anki collection is not available")

    col = mw.col
    return [
        NoteTypeDescription(
            note_type=note_type, note_count=col.models.use_count(note_type)
        )
        for note_type in col.models.all()
        if note_type_ids is None or note_type["id"] in note_type_ids
    ]
