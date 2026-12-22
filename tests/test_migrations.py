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

import sqlite3
from datetime import datetime, timedelta, timezone
from functools import partialmethod
from pathlib import Path

import pytest
from fixtures import DECK_ID, NOTE_TYPE_ID, install_fake_anki, use_temp_sqlite
from yoyo import read_migrations
from yoyo.exceptions import LockTimeout

from src.database import get_sqlite_backend
from src.database.migrations import (
    STALE_LOCK_AGE,
    apply_database_bootstrap_migrations,
    apply_database_migrations,
    run_migrations,
)
from src.models.smart_fields import ChatSmartFieldSettings, TTSSmartFieldSettings
from src.services.smart_field_service import SmartFieldService


def test_run_migrations_imports_legacy_config_after_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        "src.database.migrations.apply_database_bootstrap_migrations",
        lambda: calls.append("bootstrap"),
    )
    monkeypatch.setattr(
        "src.database.migrations.apply_database_migrations",
        lambda: calls.append("database"),
    )
    monkeypatch.setattr(
        "src.database.migrations.migrate_legacy_config_to_database",
        lambda: calls.append("legacy_config"),
    )
    monkeypatch.setattr(
        "src.database.migrations._recover_legacy_import_pending_unprofiled_schema",
        lambda: calls.append("schema_check"),
    )
    monkeypatch.setattr(
        "src.database.migrations.migrate_legacy_flags_to_store",
        lambda: calls.append("legacy_flags"),
    )

    run_migrations()

    assert calls == [
        "bootstrap",
        "schema_check",
        "legacy_config",
        "database",
        "legacy_flags",
    ]


def test_run_migrations_evolves_imported_legacy_config_to_current_schema(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    addon_config = {
        "chat_provider": "openai",
        "chat_model": "gpt-5-nano",
        "chat_reasoning_level": "off",
        "chat_web_search": False,
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        "fields": {"Back": "{{Front}}"},
                        "extras": {
                            "Back": {
                                "automatic": True,
                                "type": "chat",
                                "use_custom_model": True,
                                "chat_provider": "openai",
                                "chat_model": "gpt-4o-mini",
                                "chat_reasoning_level": None,
                                "chat_web_search": False,
                                "tts_model": None,
                                "tts_provider": None,
                                "tts_voice": None,
                                "image_provider": None,
                                "image_model": None,
                            }
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    fake_mw = install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        show_message_box=lambda *args: None,
    )
    use_temp_sqlite(monkeypatch, tmp_path)

    run_migrations()

    smart_fields = SmartFieldService().get_smart_fields_for_note(NOTE_TYPE_ID, DECK_ID)

    assert len(smart_fields) == 1
    assert isinstance(smart_fields[0].settings, ChatSmartFieldSettings)
    assert smart_fields[0].settings.provider == "auto"
    assert smart_fields[0].settings.model == "auto"
    assert smart_fields[0].settings.uses_default_generation_settings is False
    assert SmartFieldService().get_chat_defaults().provider == "auto"
    assert SmartFieldService().get_chat_defaults().model == "auto"
    assert fake_mw.addonManager.written_config is not None
    assert "chat_provider" not in fake_mw.addonManager.written_config
    assert "chat_model" not in fake_mw.addonManager.written_config


def test_run_migrations_moves_auto_max_to_auto_at_max_reasoning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    addon_config = {
        "chat_provider": "auto",
        "chat_model": "auto-max",
        "chat_reasoning_level": "low",
        "chat_web_search": False,
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        "fields": {"Back": "{{Front}}"},
                        "extras": {
                            "Back": {
                                "automatic": True,
                                "type": "chat",
                                "use_custom_model": True,
                                "chat_provider": "auto",
                                "chat_model": "auto-max",
                                "chat_reasoning_level": "high",
                                "chat_web_search": False,
                                "tts_model": None,
                                "tts_provider": None,
                                "tts_voice": None,
                                "image_provider": None,
                                "image_model": None,
                            }
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        show_message_box=lambda *args: None,
    )
    use_temp_sqlite(monkeypatch, tmp_path)

    run_migrations()

    service = SmartFieldService()
    smart_fields = service.get_smart_fields_for_note(NOTE_TYPE_ID, DECK_ID)
    defaults = service.get_chat_defaults()

    assert len(smart_fields) == 1
    assert isinstance(smart_fields[0].settings, ChatSmartFieldSettings)
    assert smart_fields[0].settings.model == "auto"
    assert smart_fields[0].settings.reasoning_level == "max"
    assert (defaults.model, defaults.reasoning_level) == ("auto", "max")


def test_run_migrations_moves_remapped_model_names_to_real_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    addon_config = {
        "chat_provider": "anthropic",
        "chat_model": "claude-haiku-4-5",
        "image_provider": "google",
        "image_model": "nano-banana-2",
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        # An image field, so the image defaults stay off Auto.
                        "fields": {"Back": "{{Front}}", "Picture": "{{Front}}"},
                        "extras": {
                            "Back": {
                                "automatic": True,
                                "type": "chat",
                                "use_custom_model": True,
                                "chat_provider": "google",
                                "chat_model": "gemini-3-flash",
                                "chat_reasoning_level": None,
                                "chat_web_search": False,
                                "tts_model": None,
                                "tts_provider": None,
                                "tts_voice": None,
                                "image_provider": None,
                                "image_model": None,
                            },
                            "Picture": {
                                "automatic": True,
                                "type": "image",
                                "use_custom_model": False,
                            },
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        show_message_box=lambda *args: None,
    )
    use_temp_sqlite(monkeypatch, tmp_path)

    run_migrations()

    service = SmartFieldService()
    smart_fields = service.get_smart_fields_for_note(NOTE_TYPE_ID, DECK_ID)

    assert isinstance(smart_fields[0].settings, ChatSmartFieldSettings)
    assert smart_fields[0].settings.model == "gemini-3.8-flash"
    assert service.get_chat_defaults().model == "claude-haiku-5-5"
    assert service.get_image_defaults().model == "nano-banana-2.1"


def test_run_migrations_updates_inherited_fields_through_sql_default_row(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    addon_config = {
        "chat_provider": "openai",
        "chat_model": "gpt-5-nano",
        "chat_reasoning_level": "off",
        "chat_web_search": False,
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        "fields": {"Back": "{{Front}}"},
                        "extras": {
                            "Back": {
                                "automatic": True,
                                "type": "chat",
                                "use_custom_model": False,
                                "chat_provider": None,
                                "chat_model": None,
                                "chat_reasoning_level": None,
                                "chat_web_search": None,
                                "tts_model": None,
                                "tts_provider": None,
                                "tts_voice": None,
                                "image_provider": None,
                                "image_model": None,
                            }
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        show_message_box=lambda *args: None,
    )
    use_temp_sqlite(monkeypatch, tmp_path)

    run_migrations()

    smart_fields = SmartFieldService().get_smart_fields_for_note(NOTE_TYPE_ID, DECK_ID)

    assert len(smart_fields) == 1
    assert isinstance(smart_fields[0].settings, ChatSmartFieldSettings)
    assert smart_fields[0].settings.uses_default_generation_settings is True
    assert smart_fields[0].settings.provider == "auto"
    assert smart_fields[0].settings.model == "auto"


def test_run_migrations_recovers_old_bootstrap_only_schema_before_legacy_import(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.database.connection

    database_path = tmp_path / "smart_notes.sqlite3"
    addon_config = {
        "chat_provider": "openai",
        "chat_model": "gpt-5-nano",
        "chat_reasoning_level": "off",
        "chat_web_search": False,
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        "fields": {"Back": "{{Front}}"},
                        "extras": {
                            "Back": {
                                "automatic": True,
                                "type": "chat",
                                "use_custom_model": True,
                                "chat_provider": "openai",
                                "chat_model": "gpt-4o-mini",
                                "chat_reasoning_level": None,
                                "chat_web_search": False,
                                "tts_model": None,
                                "tts_provider": None,
                                "tts_voice": None,
                                "image_provider": None,
                                "image_model": None,
                            }
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    install_fake_anki(monkeypatch, addon_config, tmp_path)
    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(database_path),
    )
    tracked_events: list[str] = []
    monkeypatch.setattr(
        "src.database.migrations.track_event",
        lambda event: tracked_events.append(event),
    )
    apply_database_bootstrap_migrations(str(database_path))
    replace_smart_fields_with_old_unprofiled_bootstrap_schema(database_path)

    run_migrations()

    with sqlite3.connect(database_path) as conn:
        smart_field_row = conn.execute(
            """
            SELECT profile_name, note_type_id, deck_id, target_field_name
            FROM smart_fields
            """
        ).fetchone()
        applied_migrations = {
            row[0] for row in conn.execute("SELECT migration_id FROM _yoyo_migration")
        }
        columns = {row[1] for row in conn.execute("PRAGMA table_info(smart_fields)")}

    backup_paths = list(tmp_path.glob("smart_notes.sqlite3.partial-upgrade-backup-*"))
    assert len(backup_paths) == 1

    with sqlite3.connect(backup_paths[0]) as conn:
        backup_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(smart_fields)")
        }

    assert tracked_events == ["smart_fields_partial_migration_recovered"]
    assert "profile_name" not in backup_columns
    assert smart_field_row == ("__test__", NOTE_TYPE_ID, int(DECK_ID), "Back")
    assert "profile_name" in columns
    assert {
        "0001_initial_smart_fields_schema",
        "0003_scope_smart_fields_to_profile",
    }.issubset(applied_migrations)


def test_run_migrations_profiles_old_sql_rows_after_legacy_import_completed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import src.database.connection

    database_path = tmp_path / "smart_notes.sqlite3"
    addon_config = {"did_migrate_smart_fields_to_sqlite": True}
    install_fake_anki(monkeypatch, addon_config, tmp_path)
    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(database_path),
    )
    apply_first_two_database_migrations(database_path)
    replace_smart_fields_with_old_unprofiled_bootstrap_schema(database_path)
    insert_old_text_smart_field_for_run_migrations(database_path)

    run_migrations()

    with sqlite3.connect(database_path) as conn:
        smart_field_row = conn.execute(
            """
            SELECT profile_name, note_type_id, deck_id, target_field_name
            FROM smart_fields
            """
        ).fetchone()
        applied_migrations = {
            row[0] for row in conn.execute("SELECT migration_id FROM _yoyo_migration")
        }

    assert smart_field_row == ("__test__", NOTE_TYPE_ID, int(DECK_ID), "Back")
    assert "0003_scope_smart_fields_to_profile" in applied_migrations


def apply_first_two_database_migrations(database_path: Path) -> None:
    migrations_path = Path(__file__).parents[1] / "src" / "database" / "db_migrations"
    migrations = read_migrations(str(migrations_path))
    backend = get_sqlite_backend(str(database_path))
    with backend.lock():
        backend.apply_migrations(migrations[:2])


def insert_old_text_smart_field_for_run_migrations(database_path: Path) -> None:
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            """
            INSERT INTO smart_fields (
                id, note_type_id, deck_id, target_field_name, field_type,
                enabled, created_at, updated_at
            )
            VALUES ('legacy', ?, ?, 'Back', 'chat', 1, 'now', 'now')
            """,
            (NOTE_TYPE_ID, int(DECK_ID)),
        )
        conn.execute(
            """
            INSERT INTO text_smart_field_settings (
                smart_field_id, prompt_text, uses_default_generation_settings,
                provider, model, reasoning_level, web_search_enabled
            )
            VALUES ('legacy', '{{Front}}', 0, 'openai', 'gpt-5-mini', 'off', 0)
            """
        )


def replace_smart_fields_with_old_unprofiled_bootstrap_schema(
    database_path: Path,
) -> None:
    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE smart_fields")
        conn.execute(
            """
            CREATE TABLE smart_fields (
                id TEXT PRIMARY KEY,
                note_type_id INTEGER NOT NULL,
                deck_id INTEGER NOT NULL,
                target_field_name TEXT NOT NULL,
                field_type TEXT NOT NULL CHECK (field_type IN ('chat', 'tts', 'image')),
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(note_type_id, deck_id, target_field_name)
            );
            """
        )


def test_run_migrations_moves_retired_google_voices_to_current_ones(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    addon_config = {
        "tts_provider": "google",
        "tts_model": "standard",
        "tts_voice": "en-US-Casual-K",
        "prompts_map": {
            "note_types": {
                "Basic": {
                    str(DECK_ID): {
                        "fields": {"Audio": "{{Front}}"},
                        "extras": {
                            "Audio": {
                                "automatic": True,
                                "type": "tts",
                                "use_custom_model": True,
                                "tts_provider": "google",
                                "tts_model": "neural",
                                "tts_voice": "en-US-Neural2-A",
                                "tts_source_field": "Front",
                            }
                        },
                    }
                }
            }
        },
        "did_migrate_smart_fields_to_sqlite": False,
    }
    install_fake_anki(
        monkeypatch,
        addon_config,
        tmp_path,
        show_message_box=lambda *args: None,
    )
    use_temp_sqlite(monkeypatch, tmp_path)

    run_migrations()

    service = SmartFieldService()
    [field] = service.get_smart_fields_for_note(NOTE_TYPE_ID, DECK_ID)

    assert isinstance(field.settings, TTSSmartFieldSettings)
    assert (field.settings.model, field.settings.voice_id) == (
        "chirp",
        "en-US-Chirp3-HD-Achird",
    )
    defaults = service.get_tts_defaults()
    assert (defaults.model, defaults.voice_id) == ("standard", "en-US-Standard-A")


@pytest.mark.parametrize("lock_age", [timedelta(minutes=10), timedelta(seconds=0)])
def test_migrations_break_only_a_stale_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lock_age: timedelta
) -> None:
    from yoyo.backends.core.sqlite3 import SQLiteBackend

    # Fail fast instead of waiting yoyo's default 10s on a live lock.
    monkeypatch.setattr(
        SQLiteBackend, "lock", partialmethod(SQLiteBackend.lock, timeout=0.2)
    )
    database_path = tmp_path / "smart_notes.sqlite3"
    get_sqlite_backend(str(database_path))
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "INSERT INTO yoyo_lock (locked, ctime, pid) VALUES (1, ?, 99999)",
            (
                (datetime.now(timezone.utc) - lock_age)
                .replace(tzinfo=None)
                .isoformat(" "),
            ),
        )

    if lock_age > STALE_LOCK_AGE:
        apply_database_migrations(str(database_path))
    else:
        with pytest.raises(LockTimeout):
            apply_database_migrations(str(database_path))
