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

from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures import use_temp_sqlite

import src.utils
from src.database.migrations import apply_database_migrations
from src.profile_report import count_smart_fields
from src.services import store_service
from src.services.smart_field_service import SmartFieldScope

# The real ones, which conftest replaces for every test.
get_current_profile_key = src.utils.get_current_profile_key
get_current_profile_name = src.utils.get_current_profile_name


class FakeProfiles:
    """Anki's profiles: a name each, and settings that a rename leaves alone."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._settings: dict[str, dict[str, object]] = {}
        self._pm = SimpleNamespace(name=None, profile=None)
        monkeypatch.setattr(src.utils, "mw", SimpleNamespace(pm=self._pm))

    def open(self, name: str) -> None:
        self._pm.name = name
        self._pm.profile = self._settings.setdefault(name, {})
        src.utils.keep_current_profile_key()

    def rename(self, old: str, new: str) -> None:
        self._settings[new] = self._settings.pop(old)


@pytest.fixture
def profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeProfiles:
    use_temp_sqlite(monkeypatch, tmp_path)
    apply_database_migrations()
    monkeypatch.setattr(src.utils, "get_current_profile_key", get_current_profile_key)
    monkeypatch.setattr(src.utils, "get_current_profile_name", get_current_profile_name)
    return FakeProfiles(monkeypatch)


def test_a_renamed_profile_keeps_what_it_stored(profiles: FakeProfiles) -> None:
    profiles.open("User 1")
    store_service.set_values({"tipSeen": True})

    profiles.rename("User 1", "Study")
    profiles.open("Study")

    assert store_service.get_store() == {"tipSeen": True}


def test_profiles_that_trade_names_keep_their_own(profiles: FakeProfiles) -> None:
    profiles.open("A")
    store_service.set_values({"owner": "first"})
    profiles.open("B")
    store_service.set_values({"owner": "second"})

    profiles.rename("A", "spare")
    profiles.rename("B", "A")
    profiles.rename("spare", "B")

    profiles.open("B")
    assert store_service.get_store() == {"owner": "first"}
    profiles.open("A")
    assert store_service.get_store() == {"owner": "second"}


def test_the_report_says_where_each_smart_field_is() -> None:
    def scope(profile_key: str, note_type_id: int, deck_id: int) -> SmartFieldScope:
        return SmartFieldScope(profile_key, note_type_id, deck_id)  # type: ignore[arg-type]

    counts = count_smart_fields(
        [
            scope("open", 1, 10),
            scope("open", 1, 10),
            scope("open", 99, 10),
            scope("open", 1, 99),
            scope("other", 1, 10),
            scope("gone", 1, 10),
        ],
        profile_key="open",
        profile_names=["open", "other"],
        note_type_ids={1},
        deck_ids={10},
    )

    assert counts == {
        "smart_fields": 2,
        "smart_fields_note_type_missing": 1,
        "smart_fields_deck_missing": 1,
        "smart_fields_other_profiles": 1,
        "smart_fields_gone_profiles": 1,
    }
