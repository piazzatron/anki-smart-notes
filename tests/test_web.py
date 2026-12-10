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
import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest

import src.app_state as app_state_module
from src.app_state import AppStateManager, get_plan_conditions
from src.event_bus import (
    BrowserSelectionChanged,
    EventBus,
    ReviewerCardChanged,
    StateInvalidated,
    UpgradeRequested,
    event_bus,
    republish_state,
)
from src.models.smart_fields import (
    ChatGenerationSettings,
    ChatSmartFieldSettings,
    GenerationDefaults,
    ImageGenerationSettings,
    ImageSmartFieldSettings,
    SmartField,
    TTSGenerationSettings,
    TTSSmartFieldSettings,
)
from src.services.settings_service import Settings
from src.web import dto
from tests.fixtures import DECK_ID, NOTE_TYPE_ID, MockCard, MockNote

if TYPE_CHECKING:
    from src.subscription_provider import PlanInfo

GENERATION_DEFAULTS = GenerationDefaults(
    chat=ChatGenerationSettings(
        provider="openai",
        model="gpt-5",
        reasoning_level="off",
        web_search_enabled=False,
        strip_html=False,
    ),
    tts=TTSGenerationSettings(provider="openai", model="tts-1", voice_id="alloy"),
    image=ImageGenerationSettings(
        provider="replicate", model="z-image-turbo", strip_html=True
    ),
)
SETTINGS_DTO: dto.SettingsDto = {
    "generateAtReview": True,
    "generateOnAdd": True,
    "debug": False,
    "language": "auto",
    "legacyOpenAiEnabled": False,
    "legacyOpenAiKey": None,
    "legacyOpenAiModel": "gpt-5",
    "legacyOpenAiHost": None,
    "didDismissReviewPrompt": False,
    "didDismissDiscordPrompt": False,
    "didSeeFreePlanWelcome": False,
    "didSeeGeneratedPromptTip": False,
    "didDismissTutorSmartFieldTip": False,
    "didSeeTutorWebSearchNote": False,
    "didSeeOneDeckNote": False,
    "prefersWritingPrompts": False,
}


# -- EventBus --


@pytest.mark.parametrize(
    ("legacy_support", "api_key", "expected"),
    [
        (True, "sk-test", True),
        (False, "sk-test", False),
        (None, "sk-test", False),
        (True, "", False),
    ],
)
def test_legacy_openai_access_requires_support_and_api_key(
    monkeypatch: pytest.MonkeyPatch,
    legacy_support: bool | None,
    api_key: str,
    expected: bool,
) -> None:
    monkeypatch.setattr(
        app_state_module,
        "config",
        SimpleNamespace(legacy_support=legacy_support, openai_api_key=api_key),
    )

    assert app_state_module.has_legacy_openai_access() is expected


@pytest.mark.asyncio
async def test_event_bus_delivers_across_threads():
    bus = EventBus()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    bus.subscribe(loop, queue)

    thread = threading.Thread(target=lambda: bus.publish(StateInvalidated()))
    thread.start()
    thread.join()

    event = await asyncio.wait_for(queue.get(), timeout=2)
    assert isinstance(event, StateInvalidated)


@pytest.mark.asyncio
async def test_event_bus_unsubscribe_stops_delivery():
    bus = EventBus()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    bus.subscribe(loop, queue)
    bus.unsubscribe(queue)

    bus.publish(StateInvalidated())
    await asyncio.sleep(0)
    assert queue.empty()


@pytest.mark.asyncio
async def test_event_bus_replays_latest_browser_selection_to_new_subscribers():
    bus = EventBus()
    selection = BrowserSelectionChanged({"note": {"cardId": 42}})
    bus.publish(selection)
    queue: asyncio.Queue = asyncio.Queue()

    bus.subscribe(asyncio.get_running_loop(), queue)

    assert await asyncio.wait_for(queue.get(), timeout=2) == selection


@pytest.mark.asyncio
async def test_the_card_under_review_is_replayed_until_review_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.web import hook_adapters

    bus = EventBus()
    monkeypatch.setattr(hook_adapters, "event_bus", bus)
    monkeypatch.setattr(hook_adapters, "tutor_target_service", MagicMock())
    card = MockCard(id=42, did=DECK_ID, note=MockNote({"Front": "割と"}, note_id=7))

    async def replayed() -> list[Any]:
        queue: asyncio.Queue = asyncio.Queue()
        bus.subscribe(asyncio.get_running_loop(), queue)
        await asyncio.sleep(0)
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        bus.unsubscribe(queue)
        return events

    # A screen opened mid-review learns which card is under review.
    hook_adapters.on_reviewer_did_show_question(cast(Any, card))
    assert await replayed() == [
        ReviewerCardChanged(
            {
                "note": {
                    "cardId": 42,
                    "id": 7,
                    "noteTypeId": NOTE_TYPE_ID,
                    "deckId": DECK_ID,
                    "fields": {"Front": "割と"},
                }
            }
        )
    ]

    hook_adapters.on_state_did_change("deckBrowser", "review")
    assert await replayed() == [ReviewerCardChanged({"note": None, "count": 0})]


@pytest.mark.asyncio
async def test_event_bus_can_clear_replayed_browser_selection():
    bus = EventBus()
    bus.publish(BrowserSelectionChanged({"note": {"cardId": 42}}))
    bus.clear_retained()
    queue: asyncio.Queue = asyncio.Queue()

    bus.subscribe(asyncio.get_running_loop(), queue)
    await asyncio.sleep(0)

    assert queue.empty()


@pytest.mark.asyncio
async def test_event_bus_holds_an_event_for_the_next_subscriber_only():
    bus = EventBus()
    loop = asyncio.get_running_loop()
    # A connection from before the window opened, e.g. a closed webview.
    earlier: asyncio.Queue = asyncio.Queue()
    bus.subscribe(loop, earlier)
    upgrade = UpgradeRequested("batch")
    bus.publish_to_next_subscriber(upgrade)
    opening: asyncio.Queue = asyncio.Queue()
    later: asyncio.Queue = asyncio.Queue()

    bus.subscribe(loop, opening)
    bus.subscribe(loop, later)
    await asyncio.sleep(0)

    assert await asyncio.wait_for(opening.get(), timeout=2) == upgrade
    assert earlier.empty() and later.empty()


def test_account_state_change_invalidates_web_state(monkeypatch):
    publish = MagicMock()
    monkeypatch.setattr("src.app_state.event_bus.publish", publish)
    monkeypatch.setattr("src.app_state.config", SimpleNamespace(auth_token=None))

    manager = AppStateManager()
    manager.update_account_state()

    assert isinstance(publish.call_args.args[0], StateInvalidated)


def test_authenticated_account_includes_email_and_invalidates_web_state(monkeypatch):
    publish = MagicMock()
    on_updated = MagicMock()
    monkeypatch.setattr(
        "src.app_state.config", SimpleNamespace(auth_token="auth-token")
    )
    monkeypatch.setattr("src.app_state.event_bus.publish", publish)

    def complete_request(_operation, on_success, _on_failure, **_kwargs):
        on_success(
            {
                "plan": {
                    "planId": "free",
                    "planType": "trial",
                    "planName": "Free Trial",
                    "notesUsed": 12,
                    "notesLimit": 50,
                    "daysLeft": 5,
                    "textCreditsUsed": 20,
                    "textCreditsCapacity": 100,
                    "voiceCreditsUsed": 10,
                    "voiceCreditsCapacity": 100,
                    "imageCreditsUsed": 0,
                    "imageCreditsCapacity": 100,
                    "totalCreditsUsed": 30,
                    "totalCreditsCapacity": 300,
                    "subscriptionStatus": None,
                },
                "email": "person@example.com",
                "error": None,
            }
        )

    monkeypatch.setattr(
        "src.app_state.run_async_in_background_with_sentry", complete_request
    )

    manager = AppStateManager()
    manager.update_account_state(on_updated=on_updated)

    assert manager.state["status"] == "AUTHENTICATED"
    assert manager.state["email"] == "person@example.com"
    on_updated.assert_called_once_with(manager.state)
    assert isinstance(publish.call_args.args[0], StateInvalidated)


def test_plan_conditions_can_coexist() -> None:
    plan: PlanInfo = {
        "planId": "free",
        "planType": "trial",
        "planName": "Free Trial",
        "notesUsed": 50,
        "notesLimit": 50,
        "daysLeft": 0,
        "textCreditsUsed": 300,
        "textCreditsCapacity": 100,
        "voiceCreditsUsed": 0,
        "voiceCreditsCapacity": 100,
        "imageCreditsUsed": 0,
        "imageCreditsCapacity": 100,
        "totalCreditsUsed": 300,
        "totalCreditsCapacity": 300,
        "subscriptionStatus": None,
    }

    assert get_plan_conditions(plan) == {
        "expired": True,
        "note_limit_reached": True,
        "credit_limit_reached": True,
    }


# -- DTOs --


def _chat_smart_field() -> SmartField:
    return SmartField(
        id="sf-1",
        note_type_id=NOTE_TYPE_ID,
        deck_id=DECK_ID,
        target_field_name="Back",
        enabled=True,
        settings=ChatSmartFieldSettings(
            prompt_text="Define {{Front}}",
            provider="openai",
            model="gpt-5",
            web_search_enabled=False,
            reasoning_level="off",
            uses_default_generation_settings=True,
        ),
    )


def test_build_state_shape():
    account = {
        "status": "AUTHENTICATED",
        "email": "person@example.com",
        "plan": {
            "planId": "free",
            "planType": "trial",
            "planName": "Free Trial",
            "notesUsed": 12,
            "notesLimit": 50,
            "daysLeft": 5,
            "textCreditsUsed": 20,
            "textCreditsCapacity": 100,
            "voiceCreditsUsed": 10,
            "voiceCreditsCapacity": 100,
            "imageCreditsUsed": 0,
            "imageCreditsCapacity": 100,
            "totalCreditsUsed": 30,
            "totalCreditsCapacity": 300,
            "subscriptionStatus": None,
        },
    }

    state = dto.build_state(
        defaults=GENERATION_DEFAULTS,
        note_types=[(NOTE_TYPE_ID, "Basic", ["Front", "Back"])],
        decks={DECK_ID: "Spanish::Verbs"},
        smart_fields=[_chat_smart_field()],
        account=account,
        auth_token="jwt-for-analytics",
        server_unreachable=False,
        feature_flags=SimpleNamespace(review_free_month=True),
        times_used=1,
        settings=SETTINGS_DTO,
        tutor_prompts=[],
        tutor_settings={"responseLanguage": "auto"},
        tutor_instructions={"globalInstructions": None, "noteTypes": []},
        tutor_excluded_fields=[],
        app_version="2.23.9",
        install_id="install-id",
    )

    assert state["noteTypes"] == [
        {"id": NOTE_TYPE_ID, "name": "Basic", "fields": ["Front", "Back"]}
    ]
    assert state["decks"] == [{"id": DECK_ID, "name": "Spanish::Verbs"}]
    assert state["globalDeckId"] == dto.GLOBAL_DECK_ID
    assert state["account"] == {**account, "authToken": "jwt-for-analytics"}
    assert state["featureFlags"] == {"reviewFreeMonth": True}
    assert state["reviewOfferUnlocked"] is True
    assert state["settings"] == SETTINGS_DTO
    assert state["appVersion"] == "2.23.9"
    assert {
        key: state[key]
        for key in (
            "tutorPrompts",
            "tutorSettings",
            "tutorInstructions",
            "tutorExcludedFields",
        )
    } == {
        "tutorPrompts": [],
        "tutorSettings": {"responseLanguage": "auto"},
        "tutorInstructions": {"globalInstructions": None, "noteTypes": []},
        "tutorExcludedFields": [],
    }
    assert state["defaults"] == {
        "chat": {
            "provider": "openai",
            "model": "gpt-5",
            "reasoningLevel": "off",
            "webSearchEnabled": False,
            "stripHtml": False,
        },
        "tts": {"provider": "openai", "model": "tts-1", "voiceId": "alloy"},
        "image": {"provider": "replicate", "model": "z-image-turbo", "stripHtml": True},
    }
    assert state["smartFields"] == [
        {
            "id": "sf-1",
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": DECK_ID,
            "targetFieldName": "Back",
            "fieldType": "chat",
            "enabled": True,
            "settings": {
                "promptText": "Define {{Front}}",
                "provider": "openai",
                "model": "gpt-5",
                "webSearchEnabled": False,
                "reasoningLevel": "off",
                "usesDefaultGenerationSettings": True,
                "stripHtml": True,
            },
        }
    ]


def test_build_state_excludes_smart_fields_with_missing_anki_references():
    valid_field = _chat_smart_field()
    state = dto.build_state(
        defaults=GENERATION_DEFAULTS,
        note_types=[(NOTE_TYPE_ID, "Basic", ["Front", "Back"])],
        decks={DECK_ID: "Spanish::Verbs"},
        smart_fields=[
            valid_field,
            replace(valid_field, id="missing-note-type", note_type_id=999),
            replace(valid_field, id="missing-deck", deck_id=999),
        ],
        account={"status": "UNAUTHENTICATED", "plan": None, "email": None},
        auth_token=None,
        server_unreachable=False,
        feature_flags=SimpleNamespace(review_free_month=False),
        times_used=0,
        settings=SETTINGS_DTO,
        tutor_prompts=[],
        tutor_settings={"responseLanguage": "auto"},
        tutor_instructions={"globalInstructions": None, "noteTypes": []},
        tutor_excluded_fields=[],
        app_version="2.23.9",
        install_id="install-id",
    )

    assert [field["id"] for field in state["smartFields"]] == ["sf-1"]


def test_build_settings_reads_config(monkeypatch):
    config = SimpleNamespace(
        generate_at_review=False,
        generate_on_add=True,
        debug=True,
        language="ja",
        legacy_support=True,
        openai_api_key="sk-test",
        legacy_openai_model="gpt-5-mini",
        openai_endpoint="https://example.com",
        did_dismiss_review_prompt=True,
        did_dismiss_discord_prompt=True,
        did_see_free_plan_welcome=True,
        did_see_generated_prompt_tip=True,
        did_dismiss_tutor_smart_field_tip=False,
        did_see_tutor_web_search_note=False,
        did_see_one_deck_note=False,
        prefers_writing_prompts=True,
        tutor_docked=True,
        tutor_in_toolbar=True,
    )
    monkeypatch.setattr(dto.builders, "config", config)

    assert dto.build_settings([]) == {
        "generateAtReview": False,
        "generateOnAdd": True,
        "debug": True,
        "language": "ja",
        "legacyOpenAiEnabled": True,
        "legacyOpenAiKey": "sk-test",
        "legacyOpenAiModel": "gpt-5-mini",
        "legacyOpenAiHost": "https://example.com",
        "didDismissReviewPrompt": True,
        "didDismissDiscordPrompt": True,
        "didSeeFreePlanWelcome": True,
        "didSeeGeneratedPromptTip": True,
        "didDismissTutorSmartFieldTip": False,
        "didSeeTutorWebSearchNote": False,
        "didSeeOneDeckNote": False,
        "prefersWritingPrompts": True,
        "tutorDocked": True,
        "tutorInToolbar": True,
    }


@pytest.mark.parametrize(
    ("smart_fields", "expected"),
    [([], False), ([_chat_smart_field()], True)],
    ids=["new user", "has a text field"],
)
def test_build_settings_seeds_the_prompt_mode_once(monkeypatch, smart_fields, expected):
    config = SimpleNamespace(
        generate_at_review=False,
        generate_on_add=True,
        debug=False,
        language="auto",
        legacy_support=False,
        openai_api_key=None,
        legacy_openai_model="gpt-5",
        openai_endpoint=None,
        did_dismiss_review_prompt=False,
        did_dismiss_discord_prompt=False,
        did_see_free_plan_welcome=False,
        did_see_generated_prompt_tip=False,
        did_dismiss_tutor_smart_field_tip=False,
        did_see_tutor_web_search_note=False,
        did_see_one_deck_note=False,
        prefers_writing_prompts=None,
        tutor_docked=True,
        tutor_in_toolbar=True,
    )
    monkeypatch.setattr(dto.builders, "config", config)

    assert dto.build_settings(smart_fields)["prefersWritingPrompts"] is expected
    assert config.prefers_writing_prompts is expected


def test_build_selection_changed():
    note = MockNote({"Front": "dog", "Back": ""}, note_id=42)

    payload = dto.build_selection_changed(note, card_id=99, deck_id=7)

    assert payload == {
        "note": {
            "cardId": 99,
            "id": 42,
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": 7,
            "fields": {"Front": "dog", "Back": ""},
        }
    }


def test_build_selection_cleared():
    assert dto.build_selection_cleared(3) == {"note": None, "count": 3}


# -- Command payload parsing --


def test_parse_smart_field_create_chat():
    create = dto.parse_smart_field_create(
        {
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": int(DECK_ID),
            "targetFieldName": "Back",
            "fieldType": "chat",
            "enabled": True,
            "settings": {
                "promptText": "Define {{Front}}",
                "provider": "openai",
                "model": "gpt-5",
                "reasoningLevel": "off",
                "webSearchEnabled": False,
                "usesDefaultGenerationSettings": True,
                "stripHtml": False,
            },
        }
    )

    assert create.note_type_id == NOTE_TYPE_ID
    assert create.deck_id == DECK_ID
    assert create.target_field_name == "Back"
    assert create.enabled is True
    assert create.settings == ChatSmartFieldSettings(
        prompt_text="Define {{Front}}",
        provider="openai",
        model="gpt-5",
        reasoning_level="off",
        web_search_enabled=False,
        uses_default_generation_settings=True,
        strip_html=False,
    )


def test_parse_smart_field_create_tts():
    create = dto.parse_smart_field_create(
        {
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": int(DECK_ID),
            "targetFieldName": "Audio",
            "fieldType": "tts",
            "enabled": False,
            "settings": {
                "sourceFieldName": "Front",
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "echo",
                "usesDefaultGenerationSettings": True,
            },
        }
    )

    assert create.enabled is False
    assert create.settings == TTSSmartFieldSettings(
        source_field_name="Front",
        provider="openai",
        model="tts-1",
        voice_id="echo",
        uses_default_generation_settings=True,
    )


def test_parse_smart_field_create_image():
    create = dto.parse_smart_field_create(
        {
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": int(DECK_ID),
            "targetFieldName": "Image",
            "fieldType": "image",
            "enabled": True,
            "settings": {
                "promptText": "Illustrate {{Front}}",
                "provider": "replicate",
                "model": "z-image-turbo",
                "usesDefaultGenerationSettings": False,
                "stripHtml": True,
            },
        }
    )

    assert create.settings == ImageSmartFieldSettings(
        prompt_text="Illustrate {{Front}}",
        provider="replicate",
        model="z-image-turbo",
        uses_default_generation_settings=False,
    )


def test_parse_smart_field_create_rejects_missing_setting():
    with pytest.raises(KeyError, match="provider"):
        dto.parse_smart_field_create(
            {
                "noteTypeId": NOTE_TYPE_ID,
                "deckId": int(DECK_ID),
                "targetFieldName": "Back",
                "fieldType": "chat",
                "enabled": True,
                "settings": {
                    "promptText": "Define {{Front}}",
                    "model": "gpt-5",
                    "reasoningLevel": "off",
                    "webSearchEnabled": False,
                    "usesDefaultGenerationSettings": True,
                    "stripHtml": True,
                },
            }
        )


def test_parse_smart_field_create_rejects_missing_enabled():
    with pytest.raises(KeyError, match="enabled"):
        dto.parse_smart_field_create(
            {
                "noteTypeId": NOTE_TYPE_ID,
                "deckId": int(DECK_ID),
                "targetFieldName": "Back",
                "fieldType": "chat",
                "settings": {
                    "promptText": "Define {{Front}}",
                    "provider": "openai",
                    "model": "gpt-5",
                    "reasoningLevel": "off",
                    "webSearchEnabled": False,
                    "usesDefaultGenerationSettings": True,
                    "stripHtml": True,
                },
            }
        )


def test_parse_smart_field_create_rejects_missing_prompt():
    with pytest.raises(KeyError, match="promptText"):
        dto.parse_smart_field_create(
            {
                "noteTypeId": NOTE_TYPE_ID,
                "deckId": int(DECK_ID),
                "targetFieldName": "Back",
                "fieldType": "chat",
                "enabled": True,
                "settings": {
                    "provider": "openai",
                    "model": "gpt-5",
                    "reasoningLevel": "off",
                    "webSearchEnabled": False,
                    "usesDefaultGenerationSettings": True,
                },
            }
        )


def test_parse_smart_field_create_rejects_unknown_type():
    with pytest.raises(ValueError, match="Unknown fieldType"):
        dto.parse_smart_field_create(
            {
                "noteTypeId": NOTE_TYPE_ID,
                "deckId": int(DECK_ID),
                "targetFieldName": "Back",
                "fieldType": "video",
                "enabled": True,
                "settings": {},
            }
        )


def test_parse_generation_defaults_round_trips():
    parsed = dto.parse_generation_defaults(
        {
            "chat": {
                "provider": "openai",
                "model": "gpt-5",
                "reasoningLevel": "off",
                "webSearchEnabled": False,
                "stripHtml": False,
            },
            "tts": {"provider": "openai", "model": "tts-1", "voiceId": "alloy"},
            "image": {
                "provider": "replicate",
                "model": "z-image-turbo",
                "stripHtml": True,
            },
        }
    )
    assert parsed == GENERATION_DEFAULTS


def test_parse_settings_round_trips():
    parsed = dto.parse_settings(SETTINGS_DTO)

    assert parsed.generate_at_review is True
    assert parsed.generate_on_add is True
    assert parsed.debug is False
    assert parsed.language == "auto"
    assert parsed.legacy_openai_key is None
    assert parsed.legacy_openai_model == "gpt-5"
    assert parsed.legacy_openai_host is None
    assert parsed.did_dismiss_review_prompt is False
    assert parsed.did_dismiss_discord_prompt is False
    assert parsed.did_see_free_plan_welcome is False


# -- Build/parse round trips. The client round-trips these objects (receives a
# DTO, edits it, posts it back), so parse(build(x)) must reconstruct x. One test
# per symmetric endpoint; adding a field to both sides keeps it green, dropping
# one side fails it. --


@pytest.mark.parametrize(
    "field",
    [
        SmartField(
            id="sf-chat",
            note_type_id=NOTE_TYPE_ID,
            deck_id=DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="Define {{Front}}",
                provider="openai",
                model="gpt-5",
                reasoning_level="off",
                web_search_enabled=False,
                uses_default_generation_settings=True,
            ),
        ),
        SmartField(
            id="sf-tts",
            note_type_id=NOTE_TYPE_ID,
            deck_id=DECK_ID,
            target_field_name="Audio",
            enabled=False,
            settings=TTSSmartFieldSettings(
                source_field_name="Front",
                provider="openai",
                model="tts-1",
                voice_id="echo",
                uses_default_generation_settings=True,
            ),
        ),
        SmartField(
            id="sf-image",
            note_type_id=NOTE_TYPE_ID,
            deck_id=DECK_ID,
            target_field_name="Image",
            enabled=True,
            settings=ImageSmartFieldSettings(
                prompt_text="Illustrate {{Front}}",
                provider="replicate",
                model="z-image-turbo",
                uses_default_generation_settings=False,
            ),
        ),
    ],
    ids=["chat", "tts", "image"],
)
def test_smart_field_survives_build_parse_round_trip(field):
    wire = dto.builders._smart_field_dto(field)
    assert dto.parse_smart_field_update(cast("dict[str, Any]", wire)) == field


def test_generation_defaults_survive_build_parse_round_trip():
    wire = dto.build_generation_defaults(GENERATION_DEFAULTS)
    assert (
        dto.parse_generation_defaults(cast("dict[str, Any]", wire))
        == GENERATION_DEFAULTS
    )


def test_parse_settings_keeps_the_tip_dismissal_an_older_web_build_doesnt_send(
    monkeypatch,
):
    monkeypatch.setattr(
        dto.parsers, "config", SimpleNamespace(did_dismiss_tutor_smart_field_tip=True)
    )
    older = {
        key: value
        for key, value in SETTINGS_DTO.items()
        if key != "didDismissTutorSmartFieldTip"
    }

    assert dto.parse_settings(older).did_dismiss_tutor_smart_field_tip is True


def test_settings_survive_build_parse_round_trip(monkeypatch):
    config = SimpleNamespace(
        generate_at_review=True,
        generate_on_add=False,
        debug=True,
        language="ar",
        legacy_support=True,
        openai_api_key="sk-test",
        legacy_openai_model="gpt-5-mini",
        openai_endpoint="https://example.com",
        did_dismiss_review_prompt=True,
        did_dismiss_discord_prompt=False,
        did_see_free_plan_welcome=True,
        did_see_generated_prompt_tip=True,
        did_dismiss_tutor_smart_field_tip=False,
        did_see_tutor_web_search_note=False,
        did_see_one_deck_note=False,
        prefers_writing_prompts=True,
        tutor_docked=True,
        tutor_in_toolbar=True,
    )
    monkeypatch.setattr(dto.builders, "config", config)

    settings = dto.parse_settings(cast("dict[str, Any]", dto.build_settings([])))

    assert settings == Settings(
        generate_at_review=True,
        generate_on_add=False,
        debug=True,
        language="ar",
        legacy_openai_key="sk-test",
        legacy_openai_model="gpt-5-mini",
        legacy_openai_host="https://example.com",
        did_dismiss_review_prompt=True,
        did_dismiss_discord_prompt=False,
        did_see_free_plan_welcome=True,
        did_see_generated_prompt_tip=True,
        did_dismiss_tutor_smart_field_tip=False,
        did_see_tutor_web_search_note=False,
        did_see_one_deck_note=False,
        prefers_writing_prompts=True,
    )


def test_save_settings_persists_every_field_and_republishes(monkeypatch):
    from src.services import settings_service

    config = SimpleNamespace()
    published = []
    monkeypatch.setattr(settings_service, "config", config)
    monkeypatch.setattr(event_bus, "publish", published.append)

    settings_service.save_settings(dto.parse_settings(SETTINGS_DTO))

    assert config.generate_at_review is True
    assert config.generate_on_add is True
    assert config.debug is False
    assert config.language == "auto"
    assert config.openai_api_key is None
    assert config.legacy_openai_model == "gpt-5"
    assert config.openai_endpoint is None
    assert config.did_dismiss_review_prompt is False
    assert config.did_dismiss_discord_prompt is False
    assert config.did_see_free_plan_welcome is False
    assert config.did_see_generated_prompt_tip is False
    assert config.prefers_writing_prompts is False
    assert len(published) == 1
    assert isinstance(published[0], StateInvalidated)


def test_parse_prompt_generate():
    parsed = dto.parse_prompt_generate(
        {
            "noteTypeId": NOTE_TYPE_ID,
            "deckId": int(DECK_ID),
            "targetFieldName": "Back",
            "fieldType": "chat",
            "generationPrompt": "Write a concise definition",
        }
    )

    assert parsed.note_type_id == NOTE_TYPE_ID
    assert parsed.deck_id == DECK_ID
    assert parsed.target_field_name == "Back"
    assert parsed.field_type == "chat"
    assert parsed.generation_prompt == "Write a concise definition"


def test_parse_prompt_generate_rejects_non_chat_image_field_type():
    payload = {
        "noteTypeId": NOTE_TYPE_ID,
        "deckId": int(DECK_ID),
        "targetFieldName": "Back",
        "fieldType": "tts",
        "generationPrompt": "Create an illustration prompt",
    }

    with pytest.raises(ValueError, match="must be chat or image"):
        dto.parse_prompt_generate(payload)


def test_parse_feedback_kind_accepts_feature_bug_or_none():
    assert dto.parse_feedback_kind({"message": "x", "kind": "bug"}) == "bug"
    assert dto.parse_feedback_kind({"message": "x"}) is None
    with pytest.raises(ValueError):
        dto.parse_feedback_kind({"message": "x", "kind": "praise"})


def test_parse_feedback_message_strips_and_requires_content():
    assert dto.parse_feedback_message({"message": "  Please help  "}) == "Please help"

    with pytest.raises(ValueError, match="non-empty"):
        dto.parse_feedback_message({"message": "   "})


def test_parse_auth_logout_requires_empty_object():
    assert dto.parse_auth_logout({}) is None

    with pytest.raises(ValueError, match="empty object"):
        dto.parse_auth_logout({"unexpected": True})
    with pytest.raises(ValueError, match="empty object"):
        dto.parse_auth_logout(None)


def test_parse_auth_exchange_code_normalizes_code():
    assert dto.parse_auth_exchange_code({"code": " abc-123 "}) == "ABC-123"

    with pytest.raises(ValueError, match="Please enter a code"):
        dto.parse_auth_exchange_code({"code": "   "})


def test_parse_account_refresh_requires_empty_object():
    assert dto.parse_account_refresh({}) is None

    with pytest.raises(ValueError, match="empty object"):
        dto.parse_account_refresh({"unexpected": True})
    with pytest.raises(ValueError, match="empty object"):
        dto.parse_account_refresh(None)


def test_refresh_account_updates_account_state(monkeypatch):
    from src.services import auth_service

    account_state = MagicMock()
    monkeypatch.setattr(auth_service, "app_state", account_state)

    auth_service.refresh_account()

    account_state.update_account_state.assert_called_once_with()


def test_logout_clears_auth_and_refreshes_subscription(monkeypatch):
    from src.services import auth_service

    config = SimpleNamespace(auth_token="signed-in")
    app_state = MagicMock()
    sentry = MagicMock()
    monkeypatch.setattr(auth_service, "config", config)
    monkeypatch.setattr(auth_service, "app_state", app_state)
    monkeypatch.setattr(auth_service, "sentry", sentry)

    auth_service.logout()

    assert config.auth_token is None
    sentry.set_user.assert_called_once_with()
    app_state.update_account_state.assert_called_once_with()


def test_parse_text_prompt_test_validates_card_and_settings():
    parsed = dto.parse_text_prompt_test(
        {
            "cardId": 99,
            "prompt": "Define {{Front}}",
            "settings": {
                "stripHtml": False,
                "provider": "openai",
                "model": "gpt-5",
                "reasoningLevel": "high",
                "webSearchEnabled": True,
            },
        }
    )

    assert parsed.card_id == 99
    assert parsed.prompt == "Define {{Front}}"
    assert parsed.settings == ChatGenerationSettings(
        provider="openai",
        model="gpt-5",
        reasoning_level="high",
        web_search_enabled=True,
        strip_html=False,
    )


def test_parse_image_prompt_test_validates_settings():
    parsed = dto.parse_image_prompt_test(
        {
            "cardId": 99,
            "prompt": "Illustrate {{Front}}",
            "settings": {
                "provider": "openai",
                "model": "gpt-image-1.5-low",
                "stripHtml": True,
            },
        }
    )

    assert parsed.card_id == 99
    assert parsed.prompt == "Illustrate {{Front}}"
    assert parsed.settings == ImageGenerationSettings(
        provider="openai", model="gpt-image-1.5-low", strip_html=True
    )


def test_parse_tts_prompt_test_parses_card_and_settings():
    parsed = dto.parse_tts_prompt_test(
        {
            "cardId": 99,
            "text": "{{Front}}",
            "settings": {
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "alloy",
            },
        }
    )

    assert parsed.card_id == 99
    assert parsed.settings == TTSGenerationSettings(
        provider="openai", model="tts-1", voice_id="alloy"
    )

    without_card = dto.parse_tts_prompt_test(
        {
            "text": "Hello",
            "settings": {
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "alloy",
            },
        }
    )
    assert without_card.card_id is None


# -- republish_state --


def test_republish_state_publishes_after_call(monkeypatch):
    published = []
    monkeypatch.setattr(event_bus, "publish", published.append)

    @republish_state
    def mutate(value: int) -> int:
        # Publish must happen after the mutation, not before.
        assert published == []
        return value * 2

    assert mutate(21) == 42
    assert len(published) == 1
    assert isinstance(published[0], StateInvalidated)
    assert mutate.__name__ == "mutate"


def test_republish_state_does_not_publish_on_exception(monkeypatch):
    published = []
    monkeypatch.setattr(event_bus, "publish", published.append)

    @republish_state
    def explode() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError):
        explode()
    assert published == []


# -- Hook adapters --


def test_operation_did_execute_publishes_on_notetype_or_deck_change(monkeypatch):
    from types import SimpleNamespace

    from src.web import hook_adapters

    bus = MagicMock()
    monkeypatch.setattr(hook_adapters, "event_bus", bus)
    monkeypatch.setattr(hook_adapters, "rebuild_deck_cache", lambda: None)

    hook_adapters.on_operation_did_execute(
        SimpleNamespace(notetype=False, deck=False), None
    )
    bus.publish.assert_not_called()

    hook_adapters.on_operation_did_execute(
        SimpleNamespace(notetype=False, deck=True), None
    )
    bus.publish.assert_called_once()
    assert isinstance(bus.publish.call_args.args[0], StateInvalidated)


def test_browser_selection_uses_representative_card_for_one_selected_row(monkeypatch):
    from src.web import hook_adapters

    note = MockNote({"Front": "dog"}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    browser = MagicMock()
    browser.table.len_selection.return_value = 1
    browser.table.get_single_selected_card.return_value = card
    monkeypatch.setattr(
        hook_adapters,
        "mw",
        SimpleNamespace(col=MagicMock()),
    )

    payload = hook_adapters._build_selection_payload(browser)

    assert payload["note"]["cardId"] == 99
    assert payload["note"]["deckId"] == 7
    browser.selected_cards.assert_not_called()


def test_browser_selection_counts_selected_rows(monkeypatch):
    from src.web import hook_adapters

    browser = MagicMock()
    browser.table.len_selection.return_value = 2
    browser.table.get_single_selected_card.return_value = None
    monkeypatch.setattr(hook_adapters, "mw", SimpleNamespace(col=MagicMock()))

    assert hook_adapters._build_selection_payload(browser) == {
        "note": None,
        "count": 2,
    }


@pytest.mark.asyncio
async def test_text_prompt_service_refetches_card_and_runs_without_writing(monkeypatch):
    from src.services import prompt_test_service

    monkeypatch.setattr(prompt_test_service, "is_capacity_remaining", lambda: True)
    note = MockNote({"Front": "dog"}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    request = dto.parse_text_prompt_test(
        {
            "cardId": 99,
            "prompt": "Define {{Front}}",
            "settings": {
                "stripHtml": True,
                "provider": "openai",
                "model": "gpt-5",
                "reasoningLevel": "off",
                "webSearchEnabled": False,
            },
        }
    )
    monkeypatch.setattr(
        prompt_test_service,
        "mw",
        SimpleNamespace(col=SimpleNamespace(get_card=lambda card_id: card)),
    )
    get_chat_response = MagicMock(return_value="A domesticated canine")

    async def fake_get_chat_response(**kwargs):
        get_chat_response(**kwargs)
        return "A domesticated canine"

    monkeypatch.setattr(
        prompt_test_service.field_resolver,
        "get_chat_response",
        fake_get_chat_response,
    )

    context = prompt_test_service.prepare_text_prompt_test(request)
    result = await prompt_test_service.run_text_prompt_test(context)

    assert result["text"] == "A domesticated canine"
    assert get_chat_response.call_args.kwargs["note"] is note
    assert get_chat_response.call_args.kwargs["deck_id"] == 7
    assert get_chat_response.call_args.kwargs["surface"] == "prompt_test"
    assert get_chat_response.call_args.kwargs["should_convert_to_html"] is False
    assert get_chat_response.call_args.kwargs["should_embed_images"] is False


@pytest.mark.asyncio
async def test_image_prompt_service_returns_data_url_without_writing(monkeypatch):
    from src.services import prompt_test_service

    monkeypatch.setattr(prompt_test_service, "is_capacity_remaining", lambda: True)
    note = MockNote({"Front": "dog"}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    request = dto.parse_image_prompt_test(
        {
            "cardId": 99,
            "prompt": "Illustrate {{Front}}",
            "settings": {
                "provider": "openai",
                "model": "gpt-image-1.5-low",
                "stripHtml": True,
            },
        }
    )
    monkeypatch.setattr(
        prompt_test_service,
        "mw",
        SimpleNamespace(col=SimpleNamespace(get_card=lambda card_id: card)),
    )

    async def fake_get_image_response(**kwargs):
        assert kwargs["note"] is note
        assert kwargs["show_error_box"] is False
        return {"data": b"image", "content_type": "image/png"}

    monkeypatch.setattr(
        prompt_test_service.field_resolver,
        "get_image_response",
        fake_get_image_response,
    )

    result = await prompt_test_service.run_image_prompt_test(
        prompt_test_service.prepare_image_prompt_test(request)
    )

    assert result["dataUrl"] == "data:image/png;base64,aW1hZ2U="
    # The fields as the run read them, for the test result's Sent line: the web UI's
    # copy of the card can predate edits made since it was selected.
    assert result["fields"] == {"Front": "dog"}


@pytest.mark.asyncio
async def test_tts_prompt_service_returns_audio_data_url_without_writing(monkeypatch):
    from src.services import prompt_test_service

    monkeypatch.setattr(prompt_test_service, "is_capacity_remaining", lambda: True)
    note = MockNote({"Front": "dog"}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    request = dto.parse_tts_prompt_test(
        {
            "cardId": 99,
            "text": "{{Front}}",
            "settings": {
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "alloy",
            },
        }
    )
    monkeypatch.setattr(
        prompt_test_service,
        "mw",
        SimpleNamespace(col=SimpleNamespace(get_card=lambda card_id: card)),
    )

    async def fake_get_tts_response(**kwargs):
        assert kwargs["note"] is note
        assert kwargs["show_error_box"] is False
        return b"audio"

    monkeypatch.setattr(
        prompt_test_service.field_resolver,
        "get_tts_response",
        fake_get_tts_response,
    )

    result = await prompt_test_service.run_tts_prompt_test(
        prompt_test_service.prepare_tts_prompt_test(request)
    )

    assert result["dataUrl"] == "data:audio/mpeg;base64,YXVkaW8="


@pytest.mark.asyncio
async def test_tts_prompt_service_runs_literal_text_without_a_card(monkeypatch):
    from src.services import prompt_test_service

    monkeypatch.setattr(prompt_test_service, "is_capacity_remaining", lambda: True)
    request = dto.parse_tts_prompt_test(
        {
            "text": "This is a voice test.",
            "settings": {
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "alloy",
            },
        }
    )

    async def fake_get_tts_response(**kwargs):
        assert kwargs["input"] == "This is a voice test."
        assert kwargs["note_id"] is None
        return b"audio"

    monkeypatch.setattr(
        prompt_test_service.tts_provider,
        "async_get_tts_response",
        fake_get_tts_response,
    )

    result = await prompt_test_service.run_tts_prompt_test(
        prompt_test_service.prepare_tts_prompt_test(request)
    )

    assert result == {"dataUrl": "data:audio/mpeg;base64,YXVkaW8="}


@pytest.mark.asyncio
async def test_text_prompt_service_runs_without_a_card(monkeypatch):
    """A prompt that reads no fields has nothing to read them from."""
    from src.services import prompt_test_service

    request = dto.parse_text_prompt_test(
        {
            "prompt": "Write one example sentence.",
            "settings": {
                "stripHtml": True,
                "provider": "openai",
                "model": "gpt-5-mini",
                "reasoningLevel": "off",
                "webSearchEnabled": False,
            },
        }
    )

    async def fake_get_chat_response(prompt, **kwargs):
        assert prompt == "Write one example sentence."
        assert kwargs["note_id"] is None
        return "An example."

    monkeypatch.setattr(prompt_test_service, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(
        prompt_test_service.chat_provider,
        "async_get_chat_response",
        fake_get_chat_response,
    )

    result = await prompt_test_service.run_text_prompt_test(
        prompt_test_service.prepare_text_prompt_test(request)
    )

    # No card means nothing to save the result into, so no token is minted.
    assert result == {"text": "An example.", "fields": {}}


def test_text_prompt_service_requires_a_card_for_field_references():
    from src.services import prompt_test_service

    request = dto.parse_text_prompt_test(
        {
            "prompt": "Translate {{Front}}",
            "settings": {
                "stripHtml": True,
                "provider": "openai",
                "model": "gpt-5-mini",
                "reasoningLevel": "off",
                "webSearchEnabled": False,
            },
        }
    )

    with pytest.raises(ValueError, match="Select a card to use field references"):
        prompt_test_service.prepare_text_prompt_test(request)


def test_image_prompt_service_requires_a_card_for_field_references():
    from src.services import prompt_test_service

    request = dto.parse_image_prompt_test(
        {
            "prompt": "A scene showing {{Front}}",
            "settings": {
                "provider": "openai",
                "model": "gpt-image-1.5-low",
                "stripHtml": True,
            },
        }
    )

    with pytest.raises(ValueError, match="Select a card to use field references"):
        prompt_test_service.prepare_image_prompt_test(request)


def test_tts_prompt_service_requires_a_card_for_field_references():
    from src.services import prompt_test_service

    request = dto.parse_tts_prompt_test(
        {
            "text": "{{Front}}",
            "settings": {
                "provider": "openai",
                "model": "tts-1",
                "voiceId": "alloy",
            },
        }
    )

    with pytest.raises(ValueError, match="Select a card to use field references"):
        prompt_test_service.prepare_tts_prompt_test(request)


def test_random_test_card_stays_in_the_fields_deck_and_prefers_filled_fields(
    monkeypatch, tmp_path
):
    from anki.collection import Collection

    import src.local_server
    from src.constants import GLOBAL_DECK_ID
    from src.services import prompt_test_service

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        basic = col.models.by_name("Basic")
        assert basic is not None
        field_deck = col.decks.id("Field deck")
        other_deck = col.decks.id("Other deck")
        assert field_deck is not None and other_deck is not None

        def add_note(front: str, deck_id: int) -> int:
            note = col.new_note(basic)
            note["Front"] = front
            col.add_note(note, deck_id)
            return note.cards()[0].id

        add_note("", field_deck)
        filled_in_deck = add_note("dog", field_deck)
        filled_elsewhere = add_note("cat", other_deck)
        monkeypatch.setattr(prompt_test_service, "mw", SimpleNamespace(col=col))

        def pick(deck_id: int, field_names: list[str]) -> dict[str, Any]:
            return src.local_server._run_random_test_card(
                {
                    "noteTypeId": basic["id"],
                    "deckId": deck_id,
                    "filledFieldNames": field_names,
                }
            )

        for _ in range(5):
            assert pick(field_deck, ["front"])["note"]["cardId"] == filled_in_deck
            assert pick(GLOBAL_DECK_ID, ["Front"])["note"]["cardId"] in {
                filled_in_deck,
                filled_elsewhere,
            }

        # The filled-field preference loosens; the deck never does.
        assert pick(field_deck, ["Back"])["note"]["deckId"] == field_deck
        assert pick(col.decks.id("Empty deck"), ["Front"]) == {
            "note": None,
            "count": 0,
        }

        cloze = col.models.by_name("Cloze")
        assert cloze is not None
        assert src.local_server._run_random_test_card(
            {
                "noteTypeId": cloze["id"],
                "deckId": GLOBAL_DECK_ID,
                "filledFieldNames": [],
            }
        ) == {"note": None, "count": 0}
    finally:
        col.close()
