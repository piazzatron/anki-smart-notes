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
Reports what opening a profile finds in the Smart Fields database.

A Smart Field that isn't shown looks the same to the user whatever the reason: it's
saved under another profile's name, its note type or deck isn't in the collection, it
was deleted, or the database was lost. These counts tell them apart. They never
include a name.
"""

from collections.abc import Container, Iterable

from aqt import mw

from .api_client import api
from .decks import smart_field_decks
from .logger import logger
from .services.smart_field_service import SmartFieldScope, smart_field_service
from .telemetry import track_event
from .utils import get_current_profile_key


def report_profile_opened() -> None:
    """Logs and sends `profile_opened`. Main thread only, and never while Anki syncs:
    reading the collection would freeze it until the sync ends."""
    if not mw or not mw.col:
        return

    counts = count_smart_fields(
        smart_field_service.get_every_profiles_scopes(),
        profile_key=get_current_profile_key(),
        profile_names=mw.pm.profiles(),
        note_type_ids={model.id for model in mw.col.models.all_names_and_ids()},
        deck_ids=smart_field_decks(),
    )
    logger.info(f"Opened a profile, Anki run {api.anki_run}: {counts}")
    track_event("profile_opened", counts)


def count_smart_fields(
    scopes: Iterable[SmartFieldScope],
    *,
    profile_key: str,
    profile_names: Container[str],
    note_type_ids: Container[int],
    deck_ids: Container[int],
) -> dict[str, int]:
    """How many Smart Fields the window shows for the open profile, and where the
    rest of the database's are."""
    counts = {
        "smart_fields": 0,
        "smart_fields_note_type_missing": 0,
        "smart_fields_deck_missing": 0,
        "smart_fields_other_profiles": 0,
        "smart_fields_gone_profiles": 0,
    }
    for scope in scopes:
        if scope.profile_key != profile_key:
            in_anki = scope.profile_key in profile_names
            where = "other_profiles" if in_anki else "gone_profiles"
            counts[f"smart_fields_{where}"] += 1
        elif scope.note_type_id not in note_type_ids:
            counts["smart_fields_note_type_missing"] += 1
        elif scope.deck_id not in deck_ids:
            counts["smart_fields_deck_missing"] += 1
        else:
            counts["smart_fields"] += 1
    return counts
