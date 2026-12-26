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

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from anki.collection import Collection
from fixtures import use_temp_sqlite

import src.decks
from src.constants import GLOBAL_DECK_ID
from src.database.migrations import apply_database_migrations
from src.models import ChatSmartFieldSettings, SmartFieldCreate
from src.services.smart_field_service import SmartFieldService


@pytest.fixture
def collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Collection]:
    use_temp_sqlite(monkeypatch, tmp_path)
    apply_database_migrations()
    collection = Collection(str(tmp_path / "collection.anki2"))
    monkeypatch.setattr(src.decks, "mw", SimpleNamespace(col=collection))
    src.decks.clear_deck_cache()
    yield collection
    src.decks.clear_deck_cache()
    collection.close()


def _create_smart_field(deck_id: int) -> None:
    SmartFieldService(get_profile_name=lambda: "User 1").create_smart_field(
        SmartFieldCreate(
            note_type_id=1,
            deck_id=deck_id,  # type: ignore[arg-type]
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="Define {{Front}}",
                provider="openai",
                model="gpt-6.1-sol",
                web_search_enabled=False,
            ),
        )
    )


def test_a_smart_fields_deck_stays_when_it_gets_a_subdeck(
    collection: Collection,
) -> None:
    japanese = collection.decks.id("Languages::Japanese")
    assert japanese is not None
    _create_smart_field(japanese)

    collection.decks.id("Languages::Japanese::Verbs")
    src.decks.rebuild_deck_cache()

    assert src.decks.smart_field_decks()[japanese] == "Japanese"
    # Only the deck with a Smart Field is added, not its parent.
    assert set(src.decks.smart_field_decks().values()) == {
        "Japanese",
        "Verbs",
        src.decks.deck_id_to_name_map()[GLOBAL_DECK_ID],
    }


def test_a_deleted_deck_goes_even_with_a_smart_field(collection: Collection) -> None:
    japanese = collection.decks.id("Japanese")
    assert japanese is not None
    _create_smart_field(japanese)

    collection.decks.remove([japanese])
    src.decks.rebuild_deck_cache()

    assert japanese not in src.decks.smart_field_decks()
