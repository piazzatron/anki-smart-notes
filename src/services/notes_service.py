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

import re
from dataclasses import dataclass
from typing import Optional, cast

from anki.collection import SearchNode
from anki.errors import SearchError
from anki.models import NotetypeDict, NotetypeId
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


def escape_field_name(name: str) -> str:
    """A field name for a `"Field:..."` search, where *, _, \\ and " are special."""
    return re.sub(r'([\\*_"])', r"\\\1", name)


def field_fill_counts(note_type_id: int, field_name: str) -> dict[str, int]:
    """How many of the note type's notes, in any deck, have the field filled and
    empty, as the `smartFields.create` result. Main thread only."""
    if not mw or not mw.col:
        return {}
    col = mw.col
    note_type = col.models.get(NotetypeId(note_type_id))
    if not note_type:
        return {}
    # `Field:` matches an empty field.
    empty = len(
        col.find_notes(
            f'{col.build_search_string(SearchNode(note=note_type["name"]))} '
            f'"{escape_field_name(field_name)}:"'
        )
    )
    return {
        "filledNotes": col.models.use_count(note_type) - empty,
        "emptyNotes": empty,
    }


def search_notes(query: str, limit: int, offset: int = 0) -> NoteSearchResult:
    """Up to `limit` notes matching an Anki search, starting at `offset`, in the
    Browser's sort order so a caller can page through them, and how many match.
    Main thread only."""
    if not mw or not mw.col:
        raise ValueError("Anki collection is not available")

    col = mw.col
    try:
        note_ids = col.find_notes(query, order=True)
    except SearchError as error:
        raise ValueError(str(error)) from error

    return NoteSearchResult(
        total=len(note_ids),
        notes=[col.get_note(note_id) for note_id in note_ids[offset : offset + limit]],
    )


def deck_card_counts(note_type_id: int) -> dict[int, int]:
    """How many cards of a note type each deck holds, by the card's own deck: the
    deck a Smart Field for one deck matches. Decks without any are left out. Main
    thread only."""
    if not mw or not mw.col or not mw.col.db:
        raise ValueError("Anki collection is not available")

    rows = mw.col.db.all(
        "select c.did, count() from cards c join notes n on n.id = c.nid"
        " where n.mid = ? group by c.did",
        note_type_id,
    )
    return {cast(int, deck_id): cast(int, count) for deck_id, count in rows}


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
