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
from typing import Any, Optional

import pytest
from fixtures import install_fake_anki, use_temp_sqlite

import src.database.legacy_flags_migration as legacy_flags
import src.utils
from src.database.connection import open_database
from src.database.migrations import apply_database_migrations
from src.event_bus import StateInvalidated, event_bus
from src.services import store_service


@pytest.fixture(autouse=True)
def sqlite_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    use_temp_sqlite(monkeypatch, tmp_path)
    apply_database_migrations()


def open_profile(monkeypatch: pytest.MonkeyPatch, profile_name: str) -> None:
    monkeypatch.setattr(src.utils, "get_current_profile_name", lambda: profile_name)


def test_values_come_back_as_they_were_stored() -> None:
    values = {
        "flag": True,
        "off": False,
        "count": 0,
        "empty": "",
        "list": [{"id": "a", "labels": ["x", "y"]}, {"id": "b", "labels": []}],
    }

    store_service.set_values(values)

    assert store_service.get_store() == values


def test_a_write_changes_only_its_own_keys_and_none_removes_one() -> None:
    store_service.set_values({"kept": 1, "changed": "old", "removed": True})

    store_service.set_values({"changed": "new", "removed": None})

    assert store_service.get_store() == {"kept": 1, "changed": "new"}


def test_each_profile_has_its_own_store(monkeypatch: pytest.MonkeyPatch) -> None:
    open_profile(monkeypatch, "Ana")
    store_service.set_values({"tipSeen": True})

    open_profile(monkeypatch, "Ben")
    assert store_service.get_store() == {}
    store_service.set_values({"tipSeen": False})

    open_profile(monkeypatch, "Ana")
    assert store_service.get_store() == {"tipSeen": True}


def test_a_typed_key_reads_its_fallback_until_set() -> None:
    key = store_service.StoreKey[Optional[str]]("seenAnnouncement", None)
    assert store_service.get_value(key) is None

    store_service.set_value(key, "addon-2-31-0")

    assert store_service.get_value(key) == "addon-2-31-0"
    assert store_service.get_store() == {"seenAnnouncement": "addon-2-31-0"}


def test_a_write_republishes_state(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[Any] = []
    monkeypatch.setattr(event_bus, "publish", published.append)

    store_service.set_values({"flag": True})

    assert [type(event) for event in published] == [StateInvalidated]


TWO_PROFILES = {"Ana": ({"Basic": 1}, {1}), "Ben": ({"Basic": 2}, {1})}


def import_legacy_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, addon_config: dict[str, Any]
) -> Any:
    fake_mw = install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        profiles=TWO_PROFILES,
        current_profile="Ana",
    )
    monkeypatch.setattr(legacy_flags, "mw", fake_mw)
    legacy_flags.migrate_legacy_flags_to_store()
    return fake_mw


def test_config_file_flags_move_into_every_profiles_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_mw = import_legacy_flags(
        monkeypatch,
        tmp_path,
        {
            "debug": True,
            "did_see_free_plan_welcome": True,
            "did_dismiss_review_prompt": True,
            "did_dismiss_discord_prompt": False,
            "did_see_one_deck_note": True,
            "prefers_writing_prompts": False,
        },
    )

    # Flags never reached stay missing; the prompt mode is a choice either way.
    moved = {
        "didDismissReviewPrompt": True,
        "didSeeOneDeckNote": True,
        "prefersWritingPrompts": False,
    }
    for profile_name in TWO_PROFILES:
        open_profile(monkeypatch, profile_name)
        assert store_service.get_store() == moved
    # The moved keys leave the config file; what the add-on reads stays.
    assert fake_mw.addonManager.written_config == {
        "debug": True,
        "did_see_free_plan_welcome": True,
    }


def test_a_prompt_mode_never_saved_becomes_write_where_prompts_were_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with open_database() as conn:
        conn.execute(
            "INSERT INTO smart_fields (id, profile_name, note_type_id, deck_id, "
            "target_field_name, field_type, enabled, created_at, updated_at) "
            "VALUES ('sf-1', 'Ana', 1, 1, 'Back', 'chat', 1, '', '')"
        )

    import_legacy_flags(monkeypatch, tmp_path, {"prefers_writing_prompts": None})

    open_profile(monkeypatch, "Ana")
    assert store_service.get_store() == {"prefersWritingPrompts": True}
    open_profile(monkeypatch, "Ben")
    assert store_service.get_store() == {"prefersWritingPrompts": False}


def test_a_config_file_without_the_flags_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_service.set_values({"didSeeOneDeckNote": True})

    fake_mw = import_legacy_flags(monkeypatch, tmp_path, {"debug": True})

    assert fake_mw.addonManager.written_config is None
    open_profile(monkeypatch, "__test__")
    assert store_service.get_store() == {"didSeeOneDeckNote": True}
