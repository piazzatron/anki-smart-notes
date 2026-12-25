# type: ignore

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
import json
import logging
import shutil
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from anki.errors import NotFoundError
from fixtures import (
    DECK_ID,
    NOTE_TYPE_ID,
    NOTE_TYPE_NAME,
    FakeAnkiDb,
    MockAppState,
    MockCard,
    MockConfig,
    MockNote,
    MockProgress,
    run_background_ops_as_tasks,
)

import src.note_proccessor
import src.ui.ui_utils
import src.utils.notes_utils
from src.api_client import OutOfCreditsError, ServerError, UserDisplayableError
from src.note_proccessor import BatchResult
from src.web_catalog import load_web_catalog


def p(str) -> str:
    # Avoid underscores so markdown-to-html conversion (always-on) is a no-op
    # on the simulated chat output.
    return f"p-{str}"


class MockOpenAIClient:
    async def async_get_chat_response(self, prompt: str):
        return p(prompt)


class MockChatClient:
    async def async_get_chat_response(
        self,
        prompt: str,
        model: str,
        provider: str,
        note_id: int,
        surface: object,
        field: Any = None,
        stored: Any = None,
        retry_count: int = 0,
        web_search: bool = False,
        reasoning_level: str = "off",
    ) -> str:
        return p(prompt)


@pytest.fixture(autouse=True)
def sqlite_database(tmp_path, monkeypatch, migrated_database):
    import src.database.connection
    from src.services.smart_field_service import smart_field_service

    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(tmp_path / "smart_notes.sqlite3"),
    )
    monkeypatch.setattr(smart_field_service, "_get_profile_name", lambda: "__test__")
    shutil.copy(migrated_database, tmp_path / "smart_notes.sqlite3")


def seed_smart_fields(prompts_map, options):
    from src.models.smart_fields import ChatSmartFieldSettings, SmartFieldCreate
    from src.services.smart_field_service import smart_field_service

    for field, prompt in prompts_map.items():
        smart_field_service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=field,
                enabled=not options.get(field, {}).get("manual", False),
                settings=ChatSmartFieldSettings(
                    prompt_text=prompt,
                    provider="auto",
                    model="auto",
                    web_search_enabled=False,
                ),
            ),
        )

    return smart_field_service.get_smart_fields_for_note(
        NOTE_TYPE_ID, 1, include_global=True
    )


def setup_data(monkeypatch, note, prompts_map, options, allow_empty_fields):
    import src.app_state
    import src.dag
    import src.field_resolver
    import src.prompt_helpers
    from src.field_resolver import FieldResolver
    from src.note_proccessor import NoteProcessor

    openai = MockOpenAIClient()
    chat = MockChatClient()

    seed_smart_fields(prompts_map, options)

    c = MockConfig(allow_empty_fields=allow_empty_fields)
    f = FieldResolver(
        openai_provider=openai,
        chat_provider=chat,
        tts_provider=chat,
        image_provider=chat,
    )  # type: ignore
    p = NoteProcessor(field_resolver=f, config=c)

    monkeypatch.setattr(
        src.dag,
        "get_fields",
        lambda _: note.fields(),  # type: ignore
    )

    # Replace config and app_state with mocks - cleaner than patching individual functions
    mock_app_state = MockAppState()
    monkeypatch.setattr(src.app_state, "config", c)
    monkeypatch.setattr(src.app_state, "app_state", mock_app_state)
    monkeypatch.setattr(src.prompt_helpers, "config", c)
    monkeypatch.setattr(src.field_resolver, "config", c, raising=False)

    return p


@pytest.mark.asyncio
async def test_unsaved_notes_send_one_note_id_per_note(monkeypatch):
    import src.field_resolver
    import src.prompt_helpers
    from src.field_resolver import FieldResolver

    sent_note_ids: list[str] = []

    class RecordingChatClient(MockChatClient):
        async def async_get_chat_response(self, prompt: str, **kwargs: Any) -> str:
            sent_note_ids.append(kwargs["note_id"])
            return p(prompt)

    chat = RecordingChatClient()
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=chat,
        tts_provider=chat,
        image_provider=chat,
    )  # type: ignore
    monkeypatch.setattr(src.prompt_helpers, "config", MockConfig())
    monkeypatch.setattr(src.field_resolver, "is_capacity_remaining", lambda: True)

    unsaved, other_unsaved = (MockNote({"Front": "dog"}, note_id=0) for _ in range(2))
    for note in (
        unsaved,
        unsaved,
        other_unsaved,
        MockNote({"Front": "dog"}, note_id=7),
    ):
        await resolver.get_chat_response(
            note=note,  # type: ignore
            deck_id=DECK_ID,
            prompt="Define {{Front}}",
            model="auto",
            provider="auto",
            field_lower="back",
            should_convert_to_html=False,
            strip_html=True,
            surface="editor_add",
        )

    first, again, other, saved = sent_note_ids
    assert first == again
    assert other not in (first, "0")
    assert saved == "7"


@pytest.mark.asyncio
async def test_chat_preview_can_skip_web_search_image_embedding(monkeypatch):
    import src.field_resolver
    import src.prompt_helpers
    from src.field_resolver import FieldResolver

    chat = MockChatClient()
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=chat,
        tts_provider=chat,
        image_provider=chat,
    )  # type: ignore
    embed_images = AsyncMock(return_value="embedded response")
    monkeypatch.setattr(src.prompt_helpers, "config", MockConfig())
    monkeypatch.setattr(src.field_resolver, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(src.field_resolver, "download_and_embed_images", embed_images)

    response = await resolver.get_chat_response(
        note=MockNote({"Front": "dog"}),
        deck_id=DECK_ID,
        prompt="Define {{Front}}",
        model="auto",
        provider="auto",
        field_lower="smart-notes-test",
        should_convert_to_html=False,
        strip_html=True,
        should_embed_images=False,
        web_search=True,
        surface="prompt_test",
    )

    assert response == "p-Define dog"
    embed_images.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_response_drops_trailing_newline_instead_of_adding_br(monkeypatch):
    import src.field_resolver
    import src.prompt_helpers
    from src.field_resolver import FieldResolver

    chat = MockChatClient()
    chat.async_get_chat_response = AsyncMock(return_value="El gato duerme.\n")
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=chat,
        tts_provider=chat,
        image_provider=chat,
    )  # type: ignore
    monkeypatch.setattr(src.prompt_helpers, "config", MockConfig())
    monkeypatch.setattr(src.field_resolver, "is_capacity_remaining", lambda: True)

    response = await resolver.get_chat_response(
        note=MockNote({"Front": "gato"}),
        deck_id=DECK_ID,
        prompt="Use {{Front}}",
        model="auto",
        provider="auto",
        field_lower="sentence",
        should_convert_to_html=True,
        strip_html=True,
        should_embed_images=False,
        web_search=False,
        surface="prompt_test",
    )

    assert response == "El gato duerme."


"""
test_processor_1 Parameters:
    name: str - Test case name for identification
    note: dict[str, str] - Note field data, e.g. {"f1": "value", "f2": ""}
    prompts_map: dict[str, str] - Field prompts, e.g. {"f2": "{{f1}}"}
    expected: dict[str, str] - Expected field values after processing
    options: dict[str, Any] - Test options:
        - "overwrite": bool - Whether to overwrite existing field values
        - "target_field": str - Specific field to process (if any)
        - "allow_empty": bool - Whether to allow processing with empty reference fields
        - "{field_name}": dict - Field-specific options:
            - "manual": bool - Whether field is marked as manual

Example: ("basic", {"f1": "1", "f2": ""}, {"f2": "{{f1}}"}, {"f2": "p_1"}, {})
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, note, prompts_map, expected, options",
    [
        # ------ Basic -------
        # A super basic, single field example
        ("basic", {"f1": "1", "f2": ""}, {"f2": "{{f1}}"}, {"f2": p("1")}, {}),
        # Two fields, in parallel
        (
            "parallel",
            {"f1": "1", "f2": "2", "f3": "", "f4": ""},
            {"f3": "{{f1}}", "f4": "{{f2}}"},
            {"f3": p("1"), "f4": p("2")},
            {},
        ),
        # ---- Overwrite ----
        # no overwrite
        ("no overwrite", {"f1": "1", "f2": "old"}, {"f2": "{{f1}}"}, {"f2": "old"}, {}),
        # yes overwrite
        (
            "yes overwrite",
            {"f1": "1", "f2": "old"},
            {"f2": "{{f1}}"},
            {"f2": p("1")},
            {"overwrite": True},
        ),
        # Chained overwrite does overwrite
        (
            "chained overwrite does overwrite",
            {"f1": "1", "f2": "old", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": p("1"), "f3": p(p("1"))},
            {"overwrite": True},
        ),
        # Chained no overwrite does not overwrite
        (
            "chained overwrite does not overwrite",
            {"f1": "1", "f2": "old", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": "old", "f3": p("old")},
            {"overwrite": False},
        ),
        # ---- Allow Empty -----
        # Not allowed, references 2 fields, 0 empty
        (
            "allow empty 1",
            {"f1": "1", "f2": "2", "f3": ""},
            {"f3": "{{f1}} {{f2}}"},
            {"f3": p("1 2")},
            {},
        ),
        # Not allowed, references 2 fields, 1 empty
        (
            "allow empty 2",
            {"f1": "1", "f2": "", "f3": ""},
            {"f3": "{{f1}} {{f2}}"},
            {"f3": ""},
            {},
        ),
        # Allowed, references 2 fields, 1 empty
        (
            "allow empty 3",
            {"f1": "1", "f2": "", "f3": ""},
            {"f3": "{{f1}} {{f2}}"},
            {"f3": p("1")},
            {
                "allow_empty": True,
            },
        ),
        # Allowed, references 2 field, both empty
        (
            "allow empty 4",
            {"f1": "", "f2": "", "f3": ""},
            {"f3": "{{f1}} {{f2}}"},
            {"f3": ""},
            {
                "allow_empty": True,
            },
        ),
        # Allowed, references 1 field, empty
        (
            "allow empty 5",
            {"f1": "", "f2": ""},
            {"f2": "{{f1}}"},
            {"f2": ""},
            {
                "allow_empty": True,
            },
        ),
        # Chained, 1 empty, not allow empty
        # f1 -> f2 -> f3
        # f4 -> f5 ---^
        (
            "chained, not allowing empty",
            {"f1": "1", "f2": "", "f3": "", "f4": "", "f5": ""},
            {"f2": "{{f1}}", "f3": "{{f2}} {{f5}}", "f5": "{{f4}}"},
            {"f2": p("1"), "f3": "", "f4": "", "f5": ""},
            {
                "allow_empty": False,
            },
        ),
        # Chained, allow empty
        # f1 -> f2 -> f3
        # f4 -> f5 ---^
        (
            "chained, allowing empty",
            {"f1": "1", "f2": "", "f3": "", "f4": "", "f5": ""},
            {"f2": "{{f1}}", "f3": "{{f2}} {{f5}}", "f5": "{{f4}}"},
            {"f2": p("1"), "f3": p(p("1")), "f4": "", "f5": ""},
            {
                "allow_empty": True,
            },
        ),
        # ----- Target Field ------
        # Target field specified, only that field is updated
        (
            "target only updates target",
            {"f1": "1", "f2": "2", "f3": "", "f4": ""},
            {"f3": "{{f1}}", "f4": "{{f2}}"},
            {"f3": p("1"), "f4": "", "f1": "1"},
            {
                "target_field": "f3",
            },
        ),
        # with target should NOT overwrite prior fields
        (
            "chained target overwrite doesn't overwrite prior fields",
            {"f1": "1", "f2": "old", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": "old", "f3": p("old")},
            {"target_field": "f3"},
        ),
        # Target field specified, always regenerates
        (
            "target always regenerates even if filled",
            {"f1": "1", "f2": "2", "f3": "OLD", "f4": ""},
            {"f3": "{{f1}}", "f4": "{{f2}}"},
            {"f3": p("1"), "f4": ""},
            {
                "target_field": "f3",
            },
        ),
        # ----- Manual fields ---------
        # Manual field not generated
        (
            "manual not generated",
            {"f1": "1", "f2": "2", "f3": "", "f4": ""},
            {"f3": "{{f1}}", "f4": "{{f2}}"},
            {"f3": "", "f4": p("2")},
            {
                "f3": {"manual": True},
            },
        ),
        # Manual field + target is generated
        (
            "manual + target is generated",
            {"f1": "1", "f2": "2", "f3": "", "f4": ""},
            {"f3": "{{f1}}", "f4": "{{f2}}"},
            {"f3": p("1"), "f4": ""},
            {
                "target_field": "f3",
                "f3": {"manual": True},
            },
        ),
        # ------- Chained Prompts ------
        # Simple case
        (
            "chained simple",
            {"f1": "1", "f2": "", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": p("1"), "f3": p(p("1"))},
            {},
        ),
        # Complex chain
        (
            "chained complex",
            {"f1": "1", "f2": "", "f3": "", "f4": "", "f5": ""},
            {
                "f2": "{{f1}}",
                "f3": "{{f2}}",
                "f4": "{{f2}}",
                "f5": "{{f3}} {{f2}} {{f4}}",
            },
            {
                "f2": p("1"),
                "f3": p(p("1")),
                "f4": p(p("1")),
                "f5": p(p(p("1")) + " " + p("1") + " " + p(p("1"))),
            },
            {},
        ),
        # Chain, shouldn't regenerate fields that already exist
        (
            "chain preserves already filled fields",
            {"f1": "1", "f2": "old", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": "old", "f3": p("old")},
            {},
        ),
        # ------ Target Fields ------
        # Generate the target field, it should only update that field + things before
        #             T
        # f1 -> f2 -> f3 -> f4
        #    -> f5 ---^
        #    -> f6
        (
            "chained target updates",
            {"f1": "1", "f2": "", "f3": "", "f4": "", "f5": "", "f6": ""},
            {
                "f2": "{{f1}}",
                "f3": "{{f2}} {{f5}}",
                "f4": "{{f3}}",
                "f5": "{{f1}}",
                "f6": "{{f1}}",
            },
            {
                "f2": p("1"),
                "f5": p("1"),
                "f3": p(p("1") + " " + p("1")),
                "f4": "",
                "f6": "",
            },
            {
                "target_field": "f3",
            },
        ),
        # ------ Chained manual ------
        # Behavior:
        # - A) If no target field is specified, the manual field is not generated
        #   and should stop the chain
        # - B) If a target field is specified, the manual field is generated if it's
        #   anywhere BEFORE the target field
        #
        # A) case where manual field stops the chain
        #       .     X     X
        # f1 -> f2 -> f3 -> f2
        #             M
        (
            "chained manual stops chain",
            {"f1": "1", "f2": "", "f3": "old", "f4": "old"},
            {"f2": "{{f1}}", "f3": "{{f2}}", "f4": "{{f3}}"},
            {"f2": p("1"), "f3": "old", "f4": "old"},
            {
                "f3": {"manual": True},
            },
        ),
        # B)case
        # Self is target, should generate self + any manual BEFORE self
        # f1 -> f2 -> f3 -> f4 -> f5 -> f6
        #       M     MT          M
        (
            "chained manual before target is generated",
            {"f1": "1", "f2": "", "f3": "old", "f4": "old", "f5": "old", "f6": "old"},
            {"f2": "{{f1}}", "f3": "{{f2}}", "f4": "{{f3}}"},
            {
                "f2": p("1"),
                "f3": p(p("1")),
                # Regenerating the filled target regenerates its dependents.
                "f4": p(p(p("1"))),
                "f5": "old",
                "f6": "old",
            },
            {
                "f2": {"manual": True},
                "f3": {"manual": True},
                "f5": {"manual": True},
                "target_field": "f3",
            },
        ),
        # C) Manual field with existing value should NOT abort downstream
        #       .     .     .
        # f1 -> f2 -> f3
        #       M
        (
            "chained manual with value doesn't stop chain",
            {"f1": "1", "f2": "existing", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": "existing", "f3": p("existing")},
            {
                "f2": {"manual": True},
            },
        ),
        # D) Manual field WITHOUT value should still abort downstream
        #       .     X     X
        # f1 -> f2 -> f3
        #       M
        (
            "chained manual without value stops chain",
            {"f1": "1", "f2": "", "f3": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": "", "f3": ""},
            {
                "f2": {"manual": True},
            },
        ),
        # ------ Regenerating a filled target cascades ------
        # f1 -> f2 -> f3 -> f4      f8 -> f3      f1 -> f5
        #       T  -> f6 -> f7
        #             M
        (
            "regenerating a filled target regenerates its dependents",
            {
                "f1": "1",
                "f2": "old",
                "f3": "old",
                "f4": "old",
                "f5": "old",
                "f6": "old",
                "f7": "old",
                "f8": "x",
            },
            {
                "f2": "{{f1}}",
                "f3": "{{f2}} {{f8}}",
                "f4": "{{f3}}",
                "f5": "{{f1}}",
                "f6": "{{f2}}",
                "f7": "{{f6}}",
                "f8": "{{f1}}",
            },
            {
                "f2": p("1"),
                "f3": p(p("1") + " x"),
                "f4": p(p(p("1") + " x")),
                "f5": "old",
                "f6": "old",
                "f7": "old",
                "f8": "x",
            },
            {"target_field": "f2", "f6": {"manual": True}},
        ),
        # Generating an empty target leaves its dependents alone.
        (
            "generating an empty target doesn't cascade",
            {"f1": "1", "f2": "", "f3": "old", "f4": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}", "f4": "{{f2}}"},
            {"f2": p("1"), "f3": "old", "f4": ""},
            {"target_field": "f2"},
        ),
        # A target that doesn't change leaves its dependents alone, even empty ones.
        (
            "unchanged target doesn't cascade",
            {"f1": "", "f2": "old", "f3": "old", "f4": ""},
            {"f2": "{{f1}}", "f3": "{{f2}}", "f4": "{{f2}}"},
            {"f2": "old", "f3": "old", "f4": ""},
            {"target_field": "f2"},
        ),
        # Filling empty fields never overwrites a dependent.
        (
            "filling an empty input doesn't cascade",
            {"f1": "1", "f2": "", "f3": "old"},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"f2": p("1"), "f3": "old"},
            {},
        ),
        # LEFT OFF:
        # Overwrite! I think this is the last real one?
        # TODO: next chains + overwrite
        # TODO: error handling?
    ],
)
async def test_processor_1(name, note, prompts_map, expected, options, monkeypatch):
    overwrite_fields = bool(options.get("overwrite"))
    target_field = options.get("target_field")
    allow_empty_fields = bool(options.get("allow_empty"))

    n = MockNote(note, note_type=NOTE_TYPE_NAME)
    p = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map=prompts_map,
        options=options,
        allow_empty_fields=allow_empty_fields,
    )

    await p.process_note(
        n,
        deck_id=1,
        surface="editor_edit",
        overwrite_fields=overwrite_fields,
        target_field=target_field,
    )

    for k, v in expected.items():
        assert n[k] == v, f"{name}: Field {k} is {n[k]}, expected {v}"


def test_out_of_credits_refreshes_account_then_opens_blocked_ui(monkeypatch):
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    refresh_account = MagicMock()
    monkeypatch.setattr(
        src.note_proccessor,
        "refresh_account_after_generation_rejected",
        refresh_account,
    )
    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )

    processor._handle_single_card_failure(OutOfCreditsError())

    refresh_account.assert_called_once_with()


def test_daily_card_limit_opens_upgrade_sheet_instead_of_message(monkeypatch):
    import src.generation_access
    import src.note_proccessor
    from src.api_client import DailyCardLimitError
    from src.note_proccessor import NoteProcessor

    opened = []
    messages = []
    monkeypatch.setattr(
        src.generation_access, "open_window", lambda *args: opened.append(args)
    )
    monkeypatch.setattr(src.note_proccessor, "show_message_box", messages.append)
    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )

    processor._handle_single_card_failure(
        DailyCardLimitError("You've generated 20 cards today.", status=429)
    )

    assert opened == [("upgrade", {"feature": "dailyLimit"})]
    assert messages == []


def test_single_card_network_error_shows_message_without_error_log(monkeypatch):
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    error_logs = []
    messages = []
    monkeypatch.setattr(src.note_proccessor.logger, "error", error_logs.append)
    monkeypatch.setattr(src.note_proccessor, "show_message_box", messages.append)
    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )

    processor._handle_single_card_failure(
        aiohttp.ClientOSError(10054, "connection forcibly closed by remote host")
    )

    assert error_logs == []
    assert len(messages) == 1


def test_process_cards_with_progress_noops_during_batch(monkeypatch):
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    class MockCollection:
        pass

    class MockMw:
        col = MockCollection()

    calls = []
    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )
    processor.batch_in_progress = True
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(
        "src.note_proccessor.run_async_in_background_with_sentry",
        lambda *args, **kwargs: calls.append(args),
    )

    processor.process_cards_with_progress([1], on_success=None)

    assert calls == []
    assert processor.batch_in_progress


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "fail_reason"),
    [
        (
            UserDisplayableError(
                "This request is too long for Google TTS. Please try a different provider.",
                status=400,
            ),
            None,
        ),
        (asyncio.TimeoutError(), "timeout"),
        (
            aiohttp.ClientOSError(10054, "connection forcibly closed by remote host"),
            "network",
        ),
    ],
)
async def test_process_notes_batch_marks_expected_errors_as_failed(
    monkeypatch, error, fail_reason
):
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    async def raise_error(*args, **kwargs):
        raise error

    notes = {
        1: MockNote({"f1": "1"}, note_id=1),
        2: MockNote({"f1": "2"}, note_id=2),
    }

    class MockCollection:
        def get_note(self, note_id):
            return notes[note_id]

    class MockMw:
        col = MockCollection()

    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )
    error_logs = []
    info_logs = []
    processor.batch_in_progress = True
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.note_proccessor.logger, "error", error_logs.append)
    monkeypatch.setattr(src.note_proccessor.logger, "info", info_logs.append)
    monkeypatch.setattr(
        src.note_proccessor.smart_field_service,
        "get_smart_fields_for_note",
        lambda *args, **kwargs: [object()],
    )
    monkeypatch.setattr(processor, "process_note", raise_error)

    fail_reasons: list[str] = []
    updated, failed, skipped, out_of_credits = await processor._process_notes_batch(
        [1, 2],
        overwrite_fields=False,
        did_map={1: 1, 2: 1},
        cancel=threading.Event(),
        skip_reasons=[],
        fail_reasons=fail_reasons,
    )

    assert updated == []
    assert failed == [notes[1], notes[2]]
    # Only errors that never got the server's answer count as client failures
    assert fail_reasons == ([fail_reason] * 2 if fail_reason else [])
    assert skipped == []
    assert not out_of_credits
    assert error_logs == []
    assert len(info_logs) == 2


@pytest.mark.asyncio
async def test_process_cards_with_progress_does_not_show_user_displayable_error(
    monkeypatch,
):
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    notes = {
        1: MockNote({"f1": "1"}, note_id=1),
        2: MockNote({"f1": "2"}, note_id=2),
    }
    shown_messages = []

    class MockCollection:
        db = FakeAnkiDb(cards=[(1, 1, 1), (2, 2, 1)])

        def update_notes(self, updated):
            pass

    class MockMw:
        col = MockCollection()
        progress = MockProgress()

    async def process_notes_batch(*args, **kwargs):
        return [], [notes[1], notes[2]], [], False

    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.utils.notes_utils, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    monkeypatch.setattr(src.note_proccessor, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "run_on_main", lambda work: work())
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)
    monkeypatch.setattr(src.note_proccessor, "show_message_box", shown_messages.append)
    monkeypatch.setattr(processor, "_process_notes_batch", process_notes_batch)

    processor.process_cards_with_progress([1, 2], on_success=None)
    await asyncio.sleep(0)

    assert shown_messages == []


class SavingCollection:
    """A collection that keeps each note's fields as last saved, so a save of a
    note loaded before another edit can be told apart from a save that keeps it."""

    def __init__(self, notes: dict[int, dict[str, str]], cards=None) -> None:
        self.saved = notes
        self.db = FakeAnkiDb(cards=cards)

    def get_note(self, note_id):
        if note_id not in self.saved:
            raise NotFoundError(
                message="No such note", help_page=None, context=None, backtrace=None
            )
        return MockNote(dict(self.saved[note_id]), note_id=note_id)

    def update_note(self, note):
        if note.id not in self.saved:
            raise NotFoundError(
                message="No such note", help_page=None, context=None, backtrace=None
            )
        self.saved[note.id] = dict(note._data)

    def update_notes(self, notes):
        for note in notes:
            self.update_note(note)

    def add_custom_undo_entry(self, name):
        return 1

    def merge_undo_entries(self, target):
        pass


@pytest.mark.asyncio
async def test_generation_keeps_edits_made_to_other_fields_meanwhile(monkeypatch):
    col = SavingCollection({1: {"f1": "1", "f2": "", "f3": "old"}})

    class MockMw:
        progress = MockProgress()

    MockMw.col = col  # type: ignore[attr-defined]
    n = col.get_note(1)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    main_thread_work = []
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.note_proccessor, "run_on_main", main_thread_work.append)

    # Review-time generation loads the note, then the user edits another field
    # before the generated one comes back and saves.
    await processor.process_note(n, deck_id=1, surface="review_time")
    col.saved[1]["f3"] = "edited"
    for work in main_thread_work:
        work()

    assert col.saved[1] == {"f1": "1", "f2": p("1"), "f3": "edited"}


@pytest.mark.asyncio
async def test_browser_batch_keeps_edits_made_to_other_fields_meanwhile(monkeypatch):
    col = SavingCollection({1: {"f1": "1", "f2": "", "f3": "old"}}, cards=[(1, 1, 1)])

    class MockMw:
        progress = MockProgress()

    MockMw.col = col  # type: ignore[attr-defined]
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=col.get_note(1),
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    main_thread_work = []
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.utils.notes_utils, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    monkeypatch.setattr(src.note_proccessor, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(
        src.note_proccessor, "ensure_paid_feature_available", lambda *_: True
    )
    monkeypatch.setattr(src.note_proccessor, "run_on_main", main_thread_work.append)
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)

    # The batch loads the note, then a sync changes another field before the
    # batch's saves run on the main thread.
    processor.process_cards_with_progress([1], on_success=None)
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    col.saved[1]["f3"] = "edited"
    for work in main_thread_work:
        work()

    assert col.saved[1] == {"f1": "1", "f2": p("1"), "f3": "edited"}


@pytest.mark.asyncio
@pytest.mark.parametrize("shown_note_id, redraws", [(1, 1), (2, 0)])
async def test_generation_redraws_the_reviewer_once_when_it_shows_the_note(
    shown_note_id, redraws, monkeypatch
):
    col = SavingCollection({1: {"f1": "1", "f2": "", "f3": ""}})
    redrawn = []

    class MockReviewer:
        card = SimpleNamespace(nid=shown_note_id)

        def _redraw_current_card(self):
            # Its redraw shows the note as it's saved by now.
            redrawn.append(dict(col.saved[1]))

    class MockMw:
        progress = MockProgress()
        state = "review"
        reviewer = MockReviewer()

    MockMw.col = col  # type: ignore[attr-defined]
    n = col.get_note(1)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}", "f3": "{{f2}}"},
        options={},
        allow_empty_fields=False,
    )
    main_thread_work = []
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.ui.ui_utils, "mw", MockMw())
    monkeypatch.setattr(src.note_proccessor, "run_on_main", main_thread_work.append)

    # Two fields, in two levels of the graph, redraw once: each redraw
    # autoplays the card's audio.
    await processor.process_note(n, deck_id=1, surface="editor")
    for work in main_thread_work:
        work()

    assert redrawn == [col.saved[1]] * redraws
    assert col.saved[1]["f3"] == p(p("1"))


@pytest.mark.asyncio
async def test_generation_skips_saving_a_note_deleted_meanwhile(monkeypatch, caplog):
    col = SavingCollection({1: {"f1": "1", "f2": ""}})

    class MockMw:
        progress = MockProgress()

    MockMw.col = col  # type: ignore[attr-defined]
    n = col.get_note(1)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    main_thread_work = []
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.note_proccessor, "run_on_main", main_thread_work.append)

    # The user deletes the note before its generated field saves.
    await processor.process_note(n, deck_id=1, surface="review_time")
    del col.saved[1]
    with caplog.at_level(logging.INFO):
        for work in main_thread_work:
            work()

    assert col.saved == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


"""
test_returns_if_updated Parameters:
    note: dict[str, str] - Note field data
    prompts_map: dict[str, str] - Field prompts
    expected: bool - Whether the note should be marked as updated

Example: ({"f1": "1", "f2": ""}, {"f2": "{{f1}}"}, True)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "note, prompts_map, expected",
    [
        (
            {"f1": "1", "f2": ""},
            {"f2": "{{f1}}"},
            True,
        ),
        (
            {"f1": "1", "f2": "1"},
            {"f2": "{{f1}}"},
            False,
        ),
    ],
)
async def test_returns_if_updated(note, prompts_map, expected, monkeypatch):
    n = MockNote(note, note_type=NOTE_TYPE_NAME)
    p = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map=prompts_map,
        options={},
        allow_empty_fields=False,
    )

    res = await p.process_note(
        n, deck_id=1, surface="editor_edit", overwrite_fields=False, target_field=None
    )
    assert res == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "note, target_field, expected",
    [
        # Generate on a field whose inputs are all empty
        ({"f1": "", "f2": ""}, "f2", ["inputs_empty"]),
        ({"f1": "", "f2": ""}, None, ["inputs_empty"]),
        ({"f1": "1", "f2": ""}, "f2", []),
        # Generate fills only empty fields
        ({"f1": "1", "f2": "dog"}, None, ["target_filled"]),
    ],
)
async def test_reports_why_a_field_generated_nothing(
    note, target_field, expected, monkeypatch
):
    n = MockNote(note, note_type=NOTE_TYPE_NAME)
    p = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    skipped: list[str] = []

    await p.process_note(
        n,
        deck_id=1,
        surface="editor_edit",
        target_field=target_field,
        skipped=skipped,  # type: ignore[arg-type]
    )

    assert skipped == expected


@pytest.mark.asyncio
async def test_one_failing_field_still_lets_the_others_in_its_batch_land(
    monkeypatch,
):
    from src.api_client import UserDisplayableError

    n = MockNote({"f1": "1", "f2": "", "f3": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}} two", "f3": "{{f1}} three"},
        options={},
        allow_empty_fields=False,
    )
    chat = processor.field_resolver.chat_provider
    answer = chat.async_get_chat_response

    async def refuse_three(prompt: str, **kwargs: object) -> str:
        if "three" in prompt:
            raise UserDisplayableError("blocked", status=400)
        return await answer(prompt, **kwargs)

    monkeypatch.setattr(chat, "async_get_chat_response", refuse_three)

    with pytest.raises(UserDisplayableError):
        await processor.process_note(
            n, deck_id=1, surface="tutor", overwrite_fields=False
        )

    # f2 ran beside f3 and is kept, not dropped with the batch.
    assert n["f2"] == p("1 two")
    assert n["f3"] == ""


@pytest.mark.asyncio
async def test_editor_stops_reading_generating_before_the_error_popup(monkeypatch):
    n = MockNote({"f1": "1", "f2": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )

    async def fail(prompt: str, **kwargs: object) -> str:
        raise ServerError(status=500, path="/api/chat")

    monkeypatch.setattr(
        processor.field_resolver.chat_provider, "async_get_chat_response", fail
    )
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)

    busy = True
    busy_at_popup = []

    def stop_reading_generating(_: Exception) -> None:
        nonlocal busy
        busy = False

    monkeypatch.setattr(
        src.note_proccessor,
        "show_message_box",
        lambda _: busy_at_popup.append(busy),
    )

    processor.process_card(
        MockCard(note=n), show_progress=False, on_failure=stop_reading_generating
    )
    await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})

    assert busy_at_popup == [False]


@pytest.mark.asyncio
async def test_cancelled_batch_does_not_stop_background_generation(monkeypatch):
    n = MockNote({"f1": "1", "f2": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    batches_run = []
    batch_results = []

    class MockCollection:
        def add_custom_undo_entry(self, name):
            return 1

        def merge_undo_entries(self, target):
            pass

        db = FakeAnkiDb(cards=[(1, 1, 1)])

        def get_note(self, note_id):
            return n

        def update_note(self, note):
            pass

        def update_notes(self, notes):
            pass

    class MockMw:
        col = MockCollection()
        progress = MockProgress(cancel_requested=True)

    async def process_notes_batch(*args, **kwargs):
        batches_run.append(args)
        return [], [], [], False

    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.utils.notes_utils, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(processor, "_process_notes_batch", process_notes_batch)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    monkeypatch.setattr(src.note_proccessor, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "run_on_main", lambda work: work())
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)

    # The user cancels a browser batch from its progress dialog.
    processor.process_cards_with_progress([1], on_success=batch_results.append)
    await asyncio.sleep(0)

    assert batch_results == [
        BatchResult(updated=[], failed=[], skipped=[], total=1, cancelled=True)
    ]
    assert batches_run == []

    # Review-time generation runs afterwards, and the cancel request is still
    # pending in Anki's progress state. Background work has no dialog of its
    # own, so neither the finished batch's cancel nor the pending request
    # applies to it.
    did_update = await processor.process_note(n, deck_id=1, surface="editor_edit")

    assert did_update
    assert n["f2"] == p("1")


@pytest.mark.asyncio
async def test_batch_result_waits_for_progress_dialog_to_close(monkeypatch):
    n = MockNote({"f1": "1", "f2": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    batch_results = []

    class LingeringProgress(MockProgress):
        # Anki closes a dialog shown under half a second ago a moment after
        # finish(), not at once.
        def finish(self) -> None:
            pass

    class MockMw:
        col = SimpleNamespace(
            db=FakeAnkiDb(cards=[(1, 1, 1)]), get_note=lambda note_id: n
        )
        progress = LingeringProgress()

    async def process_notes_batch(*args, **kwargs):
        return [n], [], [], False

    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(src.utils.notes_utils, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(processor, "_process_notes_batch", process_notes_batch)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    monkeypatch.setattr(src.note_proccessor, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "run_on_main", lambda work: work())
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)

    processor.process_cards_with_progress([1], on_success=batch_results.append)
    await asyncio.sleep(0)

    # The result box would open over the still-showing progress dialog and hold
    # it on screen until dismissed.
    assert batch_results == []

    MockMw.progress.close()

    assert batch_results == [
        BatchResult(updated=[n], failed=[], skipped=[], total=1, cancelled=False)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_field", [None, "f2"])
async def test_cycle_in_stored_fields_does_not_hang(target_field, monkeypatch):
    # Saves reject cycles, so simulate one that reached the database another way.
    from src.services.smart_field_service import smart_field_service

    monkeypatch.setattr(smart_field_service, "_validate_dependencies", lambda *_: None)
    n = MockNote({"f1": "1", "f2": "", "f3": "", "f4": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f2": "{{f3}}", "f3": "{{f2}}", "f4": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )

    await asyncio.wait_for(
        processor.process_note(
            n, deck_id=1, surface="editor_edit", target_field=target_field
        ),
        timeout=2,
    )

    assert n["f2"] == "" and n["f3"] == ""
    if target_field is None:
        assert n["f4"] == p("1")


@pytest.mark.asyncio
@pytest.mark.parametrize("editor_shares_card_note", [True, False])
async def test_editor_generation_saves_fields_despite_editor_reloads(
    editor_shares_card_note, monkeypatch
):
    import src.hooks

    class SavedNote(MockNote):
        """A note that load()s from the collection's last saved copy."""

        def load(self):
            self._data = dict(saved)

    saved = {"f0": "0", "f1": "existing", "f2": ""}
    n = SavedNote(dict(saved))
    processor = setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map={"f1": "{{f0}}", "f2": "{{f0}}"},
        options={},
        allow_empty_fields=False,
    )
    card = MockCard(id=1, did=1, note=n)
    card.nid = n.id
    main_thread_work = []
    shown_in_editor = []

    class MockCollection:
        def add_custom_undo_entry(self, name):
            return 1

        def merge_undo_entries(self, target):
            pass

        def get_note(self, note_id):
            return SavedNote(dict(saved))

        def update_note(self, note):
            saved.update(note._data)

    class MockMw:
        col = MockCollection()
        progress = MockProgress()

    class FakeEditor:
        # Anki's editors hold the card's note object, except once the browser's
        # previewer has swapped the card's cached note for a fresh copy.
        def __init__(self):
            self.card = card
            self.note = n if editor_shares_card_note else SavedNote(dict(saved))
            self.web = None
            self.parentWindow = None

        def call_after_note_saved(self, callback, keepFocus=False):
            callback()

        def loadNote(self):
            shown_in_editor.append(dict(self.note._data))

    monkeypatch.setattr(src.hooks, "mw", MockMw())
    monkeypatch.setattr(src.hooks, "ensure_generation_available", lambda _: True)
    monkeypatch.setattr(src.hooks, "track_click", lambda _: None)
    monkeypatch.setattr(src.note_proccessor, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    # Main-thread work queued during generation runs after the background op.
    monkeypatch.setattr(src.note_proccessor, "run_on_main", main_thread_work.append)
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)

    editor = FakeEditor()
    shortcuts = []
    src.hooks.on_editor_did_init_shortcuts(processor)(shortcuts, editor)
    # Ctrl+Shift+Return, and the old Ctrl+Shift+G for people used to it.
    assert [keys for keys, *_ in shortcuts] == ["Ctrl+Shift+Return", "Ctrl+Shift+G"]
    generate_empty_fields = shortcuts[0][1]
    generate_empty_fields()
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
    for work in main_thread_work:
        work()

    # f1 already had a value, so it passes through; f2 is generated and saved.
    assert saved == {"f0": "0", "f1": "existing", "f2": p("0")}
    assert shown_in_editor[-1] == saved


class RecordingProviders:
    """Fake chat, voice and image providers that record each request."""

    def __init__(self) -> None:
        self.chat: list[dict[str, Any]] = []
        self.tts: list[dict[str, Any]] = []
        self.image: list[dict[str, Any]] = []

    async def async_get_chat_response(self, prompt: str, **kwargs: Any) -> str:
        self.chat.append(kwargs)
        return p(prompt)

    async def async_get_tts_response(self, **kwargs: Any) -> bytes:
        self.tts.append(kwargs)
        return b"audio"

    async def async_get_image_response(self, **kwargs: Any) -> dict[str, Any]:
        self.image.append(kwargs)
        return {"data": b"image", "content_type": "image/png"}


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_type", ["medium", "free"])
async def test_free_plan_falls_back_to_auto_and_free_voices(
    monkeypatch, tmp_path, plan_type
):
    import src.app_state
    import src.dag
    import src.field_resolver
    import src.prompt_helpers
    from src.field_resolver import FieldResolver
    from src.models.smart_fields import (
        ChatSmartFieldSettings,
        ImageSmartFieldSettings,
        SmartFieldCreate,
        TTSSmartFieldSettings,
    )
    from src.note_proccessor import NoteProcessor
    from src.services.smart_field_service import smart_field_service

    for target, settings in {
        "Back": ChatSmartFieldSettings(
            prompt_text="Define {{Front}}",
            provider="openai",
            model="gpt-5-mini",
            reasoning_level="high",
            web_search_enabled=True,
        ),
        "Audio": TTSSmartFieldSettings(
            source_field_name="Front",
            provider="openai",
            model="tts-1",
            voice_id="alloy",
        ),
        "Reading": TTSSmartFieldSettings(
            source_field_name="Front",
            provider="google",
            model="neural",
            voice_id="ja-JP-Neural2-C",
        ),
        "Picture": ImageSmartFieldSettings(
            prompt_text="Draw {{Front}}",
            provider="replicate",
            model="flux-dev",
            image_style="realistic",
        ),
    }.items():
        smart_field_service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=DECK_ID,
                target_field_name=target,
                enabled=True,
                settings=settings,
            )
        )
    note = MockNote(
        {"Front": "dog", "Back": "", "Audio": "", "Reading": "", "Picture": ""}
    )
    providers = RecordingProviders()
    media = MagicMock()
    media.write_data.side_effect = lambda name, data: name
    config = MockConfig()
    monkeypatch.setattr(src.dag, "get_fields", lambda _: note.fields())
    monkeypatch.setattr(src.app_state, "config", config)
    monkeypatch.setattr(src.app_state, "app_state", MockAppState(plan_type))
    monkeypatch.setattr(src.prompt_helpers, "config", config)
    monkeypatch.setattr(src.field_resolver, "mw", MagicMock(col=MagicMock(media=media)))
    (tmp_path / "voices.json").write_text(
        json.dumps(
            [
                {
                    "provider": "openai",
                    "model": "tts-1",
                    "voiceId": "alloy",
                    "language": "All",
                    "gender": "Female",
                },
                {
                    "provider": "google",
                    "model": "neural",
                    "voiceId": "ja-JP-Neural2-C",
                    "language": "Japanese",
                    "gender": "Male",
                },
            ]
        )
    )
    free_voice = {"provider": "google", "model": "standard"}
    (tmp_path / "free-voices.json").write_text(
        json.dumps(
            {
                "fallback": {
                    "Male": {**free_voice, "voiceId": "en-US-Standard-A"},
                    "Female": {**free_voice, "voiceId": "en-US-Standard-C"},
                },
                "languages": {
                    "Japanese": {
                        "Male": {**free_voice, "voiceId": "ja-JP-Standard-C"},
                        "Female": {**free_voice, "voiceId": "ja-JP-Standard-A"},
                    }
                },
            }
        )
    )
    load_web_catalog(tmp_path)
    monkeypatch.setattr(
        src.field_resolver,
        "download_and_embed_images",
        AsyncMock(side_effect=lambda resp, *args, **kwargs: resp),
    )
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=providers,
        tts_provider=providers,
        image_provider=providers,
    )  # type: ignore

    await NoteProcessor(field_resolver=resolver, config=config).process_note(
        note, deck_id=DECK_ID, surface="editor_edit"
    )

    (chat,) = providers.chat
    sent = (
        chat["provider"],
        chat["model"],
        chat["reasoning_level"],
        chat["web_search"],
    )
    voices = {(tts["provider"], tts["model"], tts["voice"]) for tts in providers.tts}
    assert note["Back"] == p("Define dog")
    assert note["Reading"]
    if plan_type == "free":
        # The multilingual OpenAI voice reads with the US English fallback.
        assert sent == ("auto", "auto", "off", False)
        assert voices == {
            ("google", "standard", "ja-JP-Standard-C"),
            ("google", "standard", "en-US-Standard-C"),
        }
        assert providers.image == []
        assert note["Audio"] and not note["Picture"]
    else:
        assert sent == ("openai", "gpt-5-mini", "high", True)
        assert voices == {
            ("openai", "tts-1", "alloy"),
            ("google", "neural", "ja-JP-Neural2-C"),
        }
        assert len(providers.image) == 1
        assert note["Audio"] and note["Picture"]
    requests = providers.chat + providers.tts + providers.image
    assert {request["surface"] for request in requests} == {"editor_edit"}


@pytest.mark.parametrize(
    ("surface", "source"),
    [
        ("editor_add", "card_generation"),
        ("editor_edit", "card_generation"),
        ("browser_batch", "card_generation"),
        ("add_time", "card_generation"),
        ("review_time", "card_generation"),
        ("custom_field", "custom_field"),
        ("prompt_test", "prompt_test"),
    ],
)
def test_generation_extra_keeps_the_source_older_servers_read(surface, source):
    from src.models.providers import generation_extra

    # Without a field there's no key at all: servers reject a null one
    assert generation_extra(surface) == {
        "generation_source": source,
        "surface": surface,
    }
    assert generation_extra(surface, "Back") == {
        "generation_source": source,
        "surface": surface,
        "field": "Back",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("keeps_content", [False, True])
async def test_deck_and_result_id_go_only_to_a_server_that_keeps_content(
    monkeypatch, keeps_content
):
    import src.chat_provider
    import src.generation_events

    note = MockNote({"f1": "dog", "f2": ""}, note_type=NOTE_TYPE_NAME)
    processor = setup_data(
        monkeypatch=monkeypatch,
        note=note,
        prompts_map={"f2": "{{f1}}"},
        options={},
        allow_empty_fields=False,
    )
    # The real provider, down to the request body
    monkeypatch.setattr(
        processor.field_resolver, "chat_provider", src.chat_provider.ChatProvider()
    )
    bodies: list[dict[str, Any]] = []

    async def post(args: dict[str, Any], **_: Any) -> Any:
        bodies.append(args)
        return MagicMock(json=AsyncMock(return_value={"messages": ["a pet"]}))

    monkeypatch.setattr(src.chat_provider.api, "get_api_response", post)
    monkeypatch.setattr(src.generation_events.flags, "content_store", keeps_content)
    decks = MagicMock()
    decks.name.return_value = "German::Food"
    monkeypatch.setattr(
        src.generation_events, "mw", MagicMock(col=MagicMock(decks=decks))
    )

    await processor.process_note(note, deck_id=1, surface="editor_edit")

    (body,) = bodies
    held = src.generation_events._generation_ids.get(note)
    if keeps_content:
        assert body["extra"]["deck"] == "German::Food"
        assert held == {"f2": body["extra"]["generation_id"]}
    else:
        assert body["extra"].keys() == {"generation_source", "surface", "field"}
        assert held is None


def test_free_plan_batch_opens_upgrade_sheet_instead_of_generating(monkeypatch):
    import src.app_state
    import src.generation_access
    import src.note_proccessor
    from src.note_proccessor import NoteProcessor

    opened = []
    background_ops = []
    monkeypatch.setattr(src.app_state, "app_state", MockAppState("free"))
    monkeypatch.setattr(
        src.generation_access,
        "open_window",
        lambda *args: opened.append(args),
    )
    monkeypatch.setattr(src.note_proccessor, "mw", MagicMock())
    monkeypatch.setattr(
        src.note_proccessor,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: background_ops.append(args),
    )
    processor = NoteProcessor(  # type: ignore
        field_resolver=None,
        config=MockConfig(allow_empty_fields=False),
    )

    processor.process_cards_with_progress([1, 2], on_success=None)

    assert opened == [("upgrade", {"feature": "batch"})]
    assert background_ops == []
    assert not processor.batch_in_progress


@pytest.mark.parametrize(
    ("note", "prompts_map", "options", "expected"),
    [
        # The same graph as the cascade case above: f2's regeneration reaches
        # f3 and f4, but not manual f6, f7 behind it, or f5 and f8 beside it.
        (
            {f"f{i}": "old" for i in range(1, 9)},
            {
                "f2": "{{f1}}",
                "f3": "{{f2}} {{f8}}",
                "f4": "{{f3}}",
                "f5": "{{f1}}",
                "f6": "{{f2}}",
                "f7": "{{f6}}",
                "f8": "{{f1}}",
            },
            {"target_field": "f2", "f6": {"manual": True}},
            {"f2", "f3", "f4"},
        ),
        # Generating an empty field doesn't cascade, so only it reads Generating.
        (
            {"f1": "1", "f2": "", "f3": "old"},
            {"f2": "{{f1}}", "f3": "{{f2}}"},
            {"target_field": "f2"},
            {"f2"},
        ),
    ],
)
def test_field_button_shows_generating_on_the_fields_it_regenerates(
    monkeypatch, note, prompts_map, options, expected
):
    from src.ui.generate_affordances import fields_regenerated_with

    n = MockNote(note, note_type=NOTE_TYPE_NAME)
    setup_data(  # type: ignore
        monkeypatch=monkeypatch,
        note=n,
        prompts_map=prompts_map,
        options=options,
        allow_empty_fields=False,
    )
    card = SimpleNamespace(note=lambda: n, did=1)

    names = n.keys()
    working = fields_regenerated_with(card, options["target_field"])  # type: ignore
    assert {names[i] for i in working} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("front", "spoken"),
    [
        ("Привет [sound:hypertts-a1b2.mp3]", ["Привет"]),
        # A source holding only a sound tag has nothing to read.
        ("[sound:hypertts-a1b2.mp3]", []),
    ],
)
async def test_voice_fields_never_read_sound_tags(front, spoken, monkeypatch):
    import src.app_state
    import src.dag
    import src.field_resolver
    from src.field_resolver import FieldResolver
    from src.models.smart_fields import SmartFieldCreate, TTSSmartFieldSettings
    from src.note_proccessor import NoteProcessor
    from src.services.smart_field_service import smart_field_service

    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=DECK_ID,
            target_field_name="Audio",
            enabled=True,
            settings=TTSSmartFieldSettings(
                source_field_name="Front",
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        )
    )
    note = MockNote({"Front": front, "Audio": ""})
    providers = RecordingProviders()
    media = MagicMock()
    media.write_data.side_effect = lambda name, data: name
    config = MockConfig()
    monkeypatch.setattr(src.dag, "get_fields", lambda _: note.fields())
    monkeypatch.setattr(src.app_state, "config", config)
    monkeypatch.setattr(src.app_state, "app_state", MockAppState("medium"))
    monkeypatch.setattr(src.field_resolver, "mw", MagicMock(col=MagicMock(media=media)))
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=providers,
        tts_provider=providers,
        image_provider=providers,
    )  # type: ignore

    await NoteProcessor(field_resolver=resolver, config=config).process_note(
        note, deck_id=DECK_ID, surface="editor_edit"
    )

    assert [tts["input"] for tts in providers.tts] == spoken
    assert bool(note["Audio"]) == bool(spoken)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("uses_defaults", "sent"),
    [
        # A new install's defaults are Auto.
        (True, ("auto", "auto", "realistic")),
        (False, ("openai", "gpt-image-2.5-flare-low", "cartoon")),
    ],
)
async def test_image_request_sends_the_fields_resolved_settings(
    uses_defaults, sent, monkeypatch
):
    from dataclasses import replace

    import src.app_state
    import src.dag
    import src.field_resolver
    import src.image_provider
    from src.field_resolver import FieldResolver
    from src.models.smart_fields import ImageSmartFieldSettings, SmartFieldCreate
    from src.note_proccessor import NoteProcessor
    from src.services.smart_field_service import smart_field_service

    smart_field_service.save_image_defaults(
        replace(smart_field_service.get_image_defaults(), image_style="realistic")
    )
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=DECK_ID,
            target_field_name="Picture",
            enabled=True,
            settings=ImageSmartFieldSettings(
                prompt_text="Draw {{Front}}",
                provider="openai",
                model="gpt-image-2.5-flare-low",
                image_style="cartoon",
                uses_default_generation_settings=uses_defaults,
            ),
        )
    )
    note = MockNote({"Front": "dog", "Picture": ""})
    get_api_response = AsyncMock(
        return_value=SimpleNamespace(_body=b"image", content_type="image/png")
    )
    media = MagicMock()
    media.write_data.side_effect = lambda name, data: name
    config = MockConfig()
    monkeypatch.setattr(src.image_provider.api, "get_api_response", get_api_response)
    monkeypatch.setattr(src.dag, "get_fields", lambda _: note.fields())
    monkeypatch.setattr(src.app_state, "config", config)
    monkeypatch.setattr(src.app_state, "app_state", MockAppState("medium"))
    monkeypatch.setattr(src.field_resolver, "mw", MagicMock(col=MagicMock(media=media)))
    resolver = FieldResolver(
        openai_provider=MockOpenAIClient(),
        chat_provider=RecordingProviders(),
        tts_provider=RecordingProviders(),
        image_provider=src.image_provider.ImageProvider(),
    )  # type: ignore

    await NoteProcessor(field_resolver=resolver, config=config).process_note(
        note, deck_id=DECK_ID, surface="editor_edit"
    )

    assert note["Picture"]
    args = get_api_response.await_args.kwargs["args"]
    assert (args["provider"], args["model"], args["style"]) == sent


def _batch_harness(monkeypatch, process_notes_batch):
    """A processor whose Browser batches run `process_notes_batch` on note 1,
    with the batch check's server request and window as mocks."""
    import src.batch_check
    import src.generation_access
    from src.note_proccessor import NoteProcessor

    n = MockNote({"f1": "1", "f2": ""}, note_type=NOTE_TYPE_NAME)
    processor = NoteProcessor(field_resolver=None, config=MockConfig())  # type: ignore

    class MockMw:
        col = SimpleNamespace(db=FakeAnkiDb(cards=[(1, 1, 1)]), get_note=lambda _: n)
        progress = MockProgress()

    for module in (src.note_proccessor, src.utils.notes_utils):
        monkeypatch.setattr(module, "mw", MockMw())
    monkeypatch.setattr(processor, "_assert_valid_app_mode", lambda: True)
    monkeypatch.setattr(processor, "_process_notes_batch", process_notes_batch)
    monkeypatch.setattr(src.note_proccessor, "bump_usage_counter", lambda: None)
    monkeypatch.setattr(src.note_proccessor, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(src.note_proccessor, "run_on_main", lambda work: work())
    monkeypatch.setattr(
        src.note_proccessor, "refresh_account_if_trial_ended", lambda **_: None
    )
    monkeypatch.setattr(src.generation_access, "is_free_plan", lambda: False)
    run_background_ops_as_tasks(monkeypatch, src.note_proccessor)
    run_background_ops_as_tasks(monkeypatch, src.batch_check)
    request = AsyncMock()
    window = MagicMock()
    monkeypatch.setattr(src.batch_check.api, "get_api_response", request)
    monkeypatch.setattr(src.batch_check, "open_window", window)
    # Holds the timers a held batch starts, for the test to fire.
    monkeypatch.setattr(src.batch_check, "QTimer", MagicMock())
    return n, processor, request, window


def _fire_timers():
    import src.batch_check

    for call in src.batch_check.QTimer.singleShot.call_args_list:
        call.args[1]()


async def _run(processor):
    results = []
    processor.process_cards_with_progress([1], on_success=results.append)
    for _ in range(3):
        await asyncio.sleep(0)
    return results


def _response(answer):
    response = MagicMock()
    response.json = AsyncMock(return_value=answer)
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag, server",
    [
        # Off: no request, the batch runs as it always did.
        (False, None),
        # On, but the server has nothing to say or can't say it.
        (True, _response({})),
        (True, _response(None)),
        (True, _response({"surface": 3})),
        (True, aiohttp.ClientConnectionError()),
        (True, asyncio.TimeoutError()),
        (True, src.note_proccessor.ServerError(status=404, path="batch/check")),
    ],
)
async def test_batch_runs_unless_the_check_names_a_surface(monkeypatch, flag, server):
    import src.batch_check

    batches = []

    async def process_notes_batch(*args, **kwargs):
        batches.append(args)
        return [], [], [], False

    _, processor, request, window = _batch_harness(monkeypatch, process_notes_batch)
    monkeypatch.setattr(src.batch_check.flags, "batch_check", flag)
    if isinstance(server, Exception):
        request.side_effect = server
    else:
        request.return_value = server

    results = await _run(processor)

    assert request.called == flag
    window.assert_not_called()
    assert len(batches) == 1
    assert [r.out_of_credits for r in results] == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [True, False])
async def test_a_batch_the_check_holds_waits_for_the_web_apps_answer(monkeypatch, run):
    import src.batch_check

    batches = []

    async def process_notes_batch(*args, **kwargs):
        batches.append(args)
        return [], [], [], False

    _, processor, request, window = _batch_harness(monkeypatch, process_notes_batch)
    monkeypatch.setattr(src.batch_check.flags, "batch_check", True)
    request.return_value = _response(
        {"surface": "batchWontFit", "params": {"needs": 25000}}
    )

    await _run(processor)

    assert batches == []
    surface, params = window.call_args.args
    assert surface == "batchWontFit"
    assert params["needs"] == 25000

    # An answer for another check (a window from an earlier batch) is ignored.
    src.batch_check.answer_batch_check("stale", True)
    assert batches == []

    # Shown, the batch waits past the surface's deadline for the user.
    src.batch_check.batch_check_shown(params["checkId"])
    _fire_timers()
    assert batches == []

    src.batch_check.answer_batch_check(params["checkId"], run)
    src.batch_check.answer_batch_check(params["checkId"], True)
    for _ in range(3):
        await asyncio.sleep(0)

    assert len(batches) == (1 if run else 0)


@pytest.mark.asyncio
async def test_a_batch_out_of_credits_hands_its_progress_to_smart_notes(monkeypatch):
    import src.generation_access

    async def process_notes_batch(*args, **kwargs):
        return [n], [], [], True

    n, processor, _, _ = _batch_harness(monkeypatch, process_notes_batch)
    account = MagicMock()
    account.update_account_state.side_effect = lambda on_updated: on_updated(None)
    smart_notes = MagicMock()
    monkeypatch.setattr(src.generation_access, "app_state", account)
    monkeypatch.setattr(
        src.generation_access, "is_capacity_remaining_or_legacy", lambda: False
    )
    monkeypatch.setattr(src.generation_access, "open_window", smart_notes)

    results = await _run(processor)

    assert results == [
        BatchResult(
            updated=[n],
            failed=[],
            skipped=[],
            total=1,
            cancelled=False,
            out_of_credits=True,
        )
    ]
    smart_notes.assert_called_once_with(
        "batchStopped", {"filled": 1, "failed": 0, "skipped": 0, "total": 1}
    )


@pytest.mark.asyncio
async def test_a_held_batch_runs_when_its_surface_never_shows(monkeypatch):
    """A web build without the surface, or a window that fails to load, never
    reports showing: the batch runs once the deadline passes, and only once."""
    import src.batch_check

    batches = []

    async def process_notes_batch(*args, **kwargs):
        batches.append(args)
        return [], [], [], False

    _, processor, request, window = _batch_harness(monkeypatch, process_notes_batch)
    monkeypatch.setattr(src.batch_check.flags, "batch_check", True)
    request.return_value = _response({"surface": "batchWontFit"})

    await _run(processor)
    assert batches == []

    _fire_timers()
    check_id = window.call_args.args[1]["checkId"]
    src.batch_check.answer_batch_check(check_id, True)
    for _ in range(3):
        await asyncio.sleep(0)

    assert len(batches) == 1
