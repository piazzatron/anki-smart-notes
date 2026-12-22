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

import asyncio
import sqlite3
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

import pytest
from anki.decks import DeckId
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

import src.database.connection
import src.database.legacy_config_migration
import src.database.migrations
import src.sentry
import src.utils
import src.utils.notes_utils

if TYPE_CHECKING:
    from sentry_sdk._types import Event

NOTE_TYPE_NAME = "note_type_1"
BASIC_NOTE_TYPE_NAME = "Basic"
NOTE_TYPE_ID = 123
DECK_ID = cast(DeckId, 1)


class RecordingSentryTransport(Transport):
    """Collect real SDK events without sending them to Sentry."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[Event] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


class MockNote:
    def __init__(
        self,
        data: dict[str, Any],
        *,
        note_type: str = NOTE_TYPE_NAME,
        note_id: int = 1,
        cloze: bool = False,
    ) -> None:
        self._data = data
        self._note_type = note_type
        self._cloze = cloze
        self.id = note_id
        self.mid = NOTE_TYPE_ID

    def note_type(self) -> dict[str, object]:
        return {"name": self._note_type, "id": NOTE_TYPE_ID, "type": int(self._cloze)}

    def keys(self) -> list[str]:
        return list(self._data.keys())

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def items(self) -> object:
        return self._data.items()

    def fields(self) -> object:
        return self._data.keys()


class MockConfig:
    def __init__(
        self,
        *,
        allow_empty_fields: bool = False,
    ) -> None:
        self.allow_empty_fields = allow_empty_fields

    chat_provider = "auto"
    chat_model = "auto"
    chat_reasoning_level = "off"
    chat_web_search = False
    tts_provider = "openai"
    tts_voice = "alloy"
    tts_model = "tts-1"
    openai_api_key = ""
    auth_token = ""
    debug = True
    generate_at_review = True


class MockCard:
    def __init__(
        self,
        *,
        id: int = 1,
        did: int = 1,
        processed: bool = False,
        note: Optional[MockNote] = None,
        question: str = "",
        template_name: str = "Card 1",
        qfmt: str = "",
    ) -> None:
        self.id = id
        self.did = did
        self.processed = processed
        self._note = note or MockNote({"f1": "1"}, note_id=id)
        self.nid = self._note.id
        self._question = question
        self._template_name = template_name
        self._qfmt = qfmt

    def note(self) -> MockNote:
        return self._note

    def current_deck_id(self) -> int:
        return self.did

    def question(self) -> str:
        return self._question

    def template(self) -> dict[str, str]:
        return {"name": self._template_name, "qfmt": self._qfmt}


PLAN_DETAILS = {
    "trial": ("free", "Free Trial"),
    "free": ("free_mini_1", "Free"),
    "medium": ("medium1", "Standard"),
}
# What the server sends as the free plan's voices.
FREE_PLAN_VOICES = [
    {"provider": "google", "model": "standard", "voiceIdIncludes": "-Standard-"}
]


def sample_voice(
    provider: str, model: str, voice_id: str, language: str, gender: str
) -> dict[str, str]:
    """A voice catalog entry. Tests load the bundled catalogs empty."""
    return {
        "provider": provider,
        "voice_id": voice_id,
        "model": model,
        "name": voice_id,
        "gender": gender,
        "language": language,
        "price_tier": "standard",
    }


class MockAppState:
    """A signed-in account with room to generate, on the given public plan type."""

    def __init__(self, plan_type: str = "medium") -> None:
        plan_id, plan_name = PLAN_DETAILS[plan_type]
        self.state = {
            "status": "AUTHENTICATED",
            "email": "person@example.com",
            "plan": {
                "planId": plan_id,
                "planType": plan_type,
                "planName": plan_name,
                "notesUsed": 0,
                "notesLimit": 1000,
                "dailyNotesUsed": 0 if plan_type == "free" else None,
                "dailyNotesLimit": 20 if plan_type == "free" else None,
                "freePlanReason": "trialExpired" if plan_type == "free" else None,
                "allowedVoices": FREE_PLAN_VOICES if plan_type == "free" else None,
                "daysLeft": 30,
                "totalDays": 30,
                "textCreditsUsed": 0,
                "textCreditsCapacity": 1000,
                "voiceCreditsUsed": 0,
                "voiceCreditsCapacity": 1000,
                "imageCreditsUsed": 0,
                "imageCreditsCapacity": 1000,
                "totalCreditsUsed": 0,
                "totalCreditsCapacity": 3000,
                "subscriptionStatus": "active" if plan_type == "medium" else None,
            },
        }
        self.refresh_retries = 0

    def retry_failed_refresh(self) -> None:
        self.refresh_retries += 1


class MockProcessor:
    def __init__(self) -> None:
        self.processed_cards: list[int] = []

    async def process_note(
        self,
        note: Any,
        deck_id: int,
        surface: str,
        overwrite_fields: bool = False,
        skipped: Any = None,
    ) -> bool:
        self.processed_cards.append(deck_id)
        return True


class MockProgress:
    """mw.progress for batch processing. cancel_requested drives want_cancel(), and
    single_shot holds its callback while the progress dialog is open, as Anki does."""

    def __init__(self, cancel_requested: bool = False) -> None:
        self.cancel_requested = cancel_requested
        self.shown = False
        self.waiting: list[Callable[[], None]] = []

    def start(self, **kwargs: Any) -> None:
        self.shown = True

    def finish(self) -> None:
        self.close()

    def close(self) -> None:
        self.shown = False
        waiting, self.waiting = self.waiting, []
        for func in waiting:
            func()

    def single_shot(
        self, ms: int, func: Callable[[], None], requires_collection: bool = True
    ) -> None:
        if self.shown:
            self.waiting.append(func)
        else:
            func()

    def update(self, **kwargs: Any) -> None:
        pass

    def want_cancel(self) -> bool:
        return self.cancel_requested


def run_background_ops_as_tasks(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """Run a module's run_async_in_background_with_sentry ops as tasks on the
    test's event loop, routing results and errors to their callbacks."""

    async def run(
        op: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_failure: Optional[Callable[[Exception], None]],
    ) -> None:
        try:
            result = await op()
        except Exception as exc:
            if on_failure is None:
                raise
            on_failure(exc)
        else:
            on_success(result)

    monkeypatch.setattr(
        module,
        "run_async_in_background_with_sentry",
        lambda op, on_success, on_failure=None, **kwargs: asyncio.create_task(
            run(op, on_success, on_failure)
        ),
    )


class FakeAddonManager:
    def __init__(self, addon_config: Optional[dict[str, Any]] = None) -> None:
        self.addon_config = addon_config or {}
        self.written_config: Optional[dict[str, Any]] = None

    def getConfig(self, addon_name: str) -> dict[str, Any]:
        return self.addon_config

    def writeConfig(self, addon_name: str, addon_config: dict[str, Any]) -> None:
        self.written_config = deepcopy(addon_config)


class FakeConfig:
    def __init__(self, addon_config: dict[str, Any]) -> None:
        self.addon_config = addon_config

    @property
    def did_migrate_smart_fields_to_sqlite(self) -> bool:
        return bool(self.addon_config.get("did_migrate_smart_fields_to_sqlite"))

    def __getattr__(self, key: str) -> object:
        return self.addon_config.get(key)


class FakeSentry:
    def __init__(self) -> None:
        self.captured: list[Exception] = []

    def capture_exception(self, error: Exception) -> None:
        self.captured.append(error)


class FakeModels:
    def __init__(self, note_types: Optional[dict[str, int]] = None) -> None:
        self.note_types = note_types or {BASIC_NOTE_TYPE_NAME: NOTE_TYPE_ID}

    def all(self) -> list[dict[str, Any]]:
        return [
            {"name": note_type, "id": note_type_id}
            for note_type, note_type_id in self.note_types.items()
        ]

    def by_name(self, note_type: str) -> Optional[dict[str, Any]]:
        if note_type not in self.note_types:
            return None
        return {"name": note_type, "id": self.note_types[note_type]}


class FakeAnkiDb:
    """The collection's cards and notes tables in an in-memory SQLite, for code
    that queries them directly. Without a primary key, rows come back in table
    order, not query order, as they can from Anki."""

    def __init__(
        self,
        *,
        cards: Optional[list[tuple[int, int, int]]] = None,
        notes: Optional[list[tuple[int, int, str]]] = None,
    ) -> None:
        # (card id, note id, deck id) and (note id, note type id, "\x1f"-joined fields)
        self.db = sqlite3.connect(":memory:")
        self.db.execute("create table cards (id int, nid int, did int)")
        self.db.execute("create table notes (id int, mid int, flds text)")
        self.db.executemany("insert into cards values (?, ?, ?)", cards or [])
        self.db.executemany("insert into notes values (?, ?, ?)", notes or [])

    def all(self, sql: str) -> list[tuple[Any, ...]]:
        return self.db.execute(sql).fetchall()

    def scalar(self, sql: str) -> Any:
        row = self.db.execute(sql).fetchone()
        return row[0] if row else None


class FakeCollection:
    def __init__(
        self,
        note_types: Optional[dict[str, int]] = None,
        deck_ids: Optional[set[int]] = None,
    ) -> None:
        self.models = FakeModels(note_types)
        self.decks = FakeDecks(deck_ids)
        self.did_close = False

    def close(self) -> None:
        self.did_close = True


class FakeDecks:
    def __init__(self, deck_ids: Optional[set[int]] = None) -> None:
        self.deck_ids = deck_ids or {int(DECK_ID)}

    def all(self) -> list[dict[str, Any]]:
        return [
            {"id": deck_id, "name": f"Deck {deck_id}"}
            for deck_id in sorted(self.deck_ids)
        ]


class FakeProfileManager:
    def __init__(
        self,
        tmp_path: Path,
        current_profile: str,
        profiles: dict[str, tuple[dict[str, int], set[int]]],
    ) -> None:
        self.name = current_profile
        self.base = str(tmp_path / "profiles")
        self._profiles = profiles

    def profiles(self) -> list[str]:
        return list(self._profiles)


class FakeMw:
    def __init__(
        self,
        addon_config: Optional[dict[str, Any]] = None,
        *,
        tmp_path: Optional[Path] = None,
        note_types: Optional[dict[str, int]] = None,
        profiles: Optional[dict[str, tuple[dict[str, int], set[int]]]] = None,
        current_profile: str = "__test__",
    ) -> None:
        self.addonManager = FakeAddonManager(addon_config)
        profile_map = profiles or {
            current_profile: (
                note_types or {BASIC_NOTE_TYPE_NAME: NOTE_TYPE_ID},
                {int(DECK_ID)},
            )
        }
        current_note_types, current_decks = profile_map[current_profile]
        self.col = FakeCollection(current_note_types, current_decks)
        self.pm = FakeProfileManager(
            tmp_path or Path("."), current_profile, profile_map
        )


def use_temp_sqlite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(tmp_path / "smart_notes.sqlite3"),
    )


def install_fake_anki(
    monkeypatch: pytest.MonkeyPatch,
    addon_config: dict[str, Any],
    tmp_path: Path,
    *,
    profiles: Optional[dict[str, tuple[dict[str, int], set[int]]]] = None,
    current_profile: str = "__test__",
    show_message_box: Optional[Callable[..., None]] = None,
) -> FakeMw:
    fake_mw = FakeMw(
        addon_config,
        tmp_path=tmp_path,
        profiles=profiles,
        current_profile=current_profile,
    )
    import aqt

    monkeypatch.setattr(aqt, "mw", fake_mw)
    monkeypatch.setattr(src.database.legacy_config_migration, "mw", fake_mw)
    monkeypatch.setattr(src.utils, "mw", fake_mw)
    monkeypatch.setattr(src.utils.notes_utils, "mw", fake_mw)

    profile_map = profiles or {
        current_profile: ({BASIC_NOTE_TYPE_NAME: NOTE_TYPE_ID}, {int(DECK_ID)})
    }
    for profile_name in profile_map:
        if profile_name == current_profile:
            continue
        profile_path = tmp_path / "profiles" / profile_name
        profile_path.mkdir(parents=True)
        (profile_path / "collection.anki2").write_text("", encoding="utf-8")

    def open_collection(path: str) -> FakeCollection:
        note_types, deck_ids = profile_map[Path(path).parent.name]
        return FakeCollection(note_types, deck_ids)

    monkeypatch.setattr(
        src.database.legacy_config_migration,
        "Collection",
        open_collection,
    )
    monkeypatch.setattr(
        src.database.legacy_config_migration, "config", FakeConfig(addon_config)
    )
    monkeypatch.setattr(src.database.migrations, "config", FakeConfig(addon_config))
    monkeypatch.setattr(
        src.database.legacy_config_migration,
        "get_user_files_path",
        lambda filename: str(tmp_path / "user_files" / filename),
    )
    monkeypatch.setattr(
        src.database.legacy_config_migration,
        "show_message_box",
        show_message_box or (lambda *args: None),
    )
    return fake_mw


def install_migration_alert(
    monkeypatch: pytest.MonkeyPatch, messages: list[tuple[object, ...]]
) -> None:
    monkeypatch.setattr(
        src.database.legacy_config_migration,
        "show_message_box",
        lambda *args: messages.append(args),
    )


def install_fake_sentry(monkeypatch: pytest.MonkeyPatch) -> FakeSentry:
    fake_sentry = FakeSentry()
    monkeypatch.setattr(src.sentry, "sentry", fake_sentry)
    return fake_sentry
