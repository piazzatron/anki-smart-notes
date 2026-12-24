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

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast, get_args

from anki.cards import CardId
from anki.decks import DeckId

from ...models.providers import ImageStyle
from ...models.smart_fields import (
    ChatGenerationSettings,
    ChatSmartFieldSettings,
    GenerationDefaults,
    ImageGenerationSettings,
    ImagePromptTestRequest,
    ImageSmartFieldSettings,
    RandomTestCardRequest,
    SmartField,
    SmartFieldCreate,
    SmartFieldSettings,
    TextPromptTestRequest,
    TTSGenerationSettings,
    TTSPromptTestRequest,
    TTSSmartFieldSettings,
)
from ...services.custom_prompt_service import CustomPromptRequest
from ...services.settings_service import Settings
from ...services.tutor_instructions_service import (
    NoteTypeInstructions,
    TutorInstructions,
)
from ...services.tutor_prompt_service import TutorPrompt
from ...services.tutor_settings_service import TutorSettingsChanges
from .models import (
    AuthExchangeCodePayload,
    BatchAnswerPayload,
    BatchShownPayload,
    BrowserFieldTarget,
    ChatGenerationSettingsDto,
    ChatSmartFieldSettingsDto,
    CustomPromptPayload,
    ExcludedFieldsDto,
    FeedbackPayload,
    ImageGenerationSettingsDto,
    ImageModelSuggestPayload,
    ImagePromptTestPayload,
    ImageSmartFieldSettingsDto,
    NoteSearchPayload,
    NoteSearchRequest,
    NoteTypesDescribePayload,
    PromptGeneratePayload,
    PromptGenerateRequest,
    RandomTestCardPayload,
    ReviewClaimSendPayload,
    SettingsDto,
    SmartFieldCreatePayload,
    SmartFieldIdPayload,
    SmartFieldUpdatePayload,
    TextPromptTestPayload,
    TTSGenerationSettingsDto,
    TTSPromptTestPayload,
    TTSSmartFieldSettingsDto,
    TutorAddNotePayload,
    TutorAddNoteRequest,
    TutorAddPromptPayload,
    TutorAppendPayload,
    TutorEditFieldPayload,
    TutorEditFieldRequest,
    TutorGenerateMediaPayload,
    TutorGetFieldPayload,
    TutorGetFieldRequest,
    TutorHistoryPayload,
    TutorHistoryRequest,
    TutorInstructionsDto,
    TutorPromptsPayload,
    TutorRegenerateFieldsPayload,
    TutorRegenerateFieldsRequest,
    TutorSetDockedPayload,
    TutorSetInToolbarPayload,
    TutorSetSuspendedPayload,
    TutorSetSuspendedRequest,
    TutorSettingsUpdatePayload,
    TutorUpdateFieldPayload,
    TutorUpdateFieldRequest,
    UiOpenBrowserPayload,
    UiWindowOpenedPayload,
)

if TYPE_CHECKING:
    from ...review_claim import ReviewClaimStep

# notes.search returns whole notes, fields and all: 50 is plenty for one page when
# the caller doesn't say how many it wants. The cap keeps one request
# from loading a whole collection on Anki's main thread.
DEFAULT_NOTE_SEARCH_LIMIT = 50
MAX_NOTE_SEARCH_LIMIT = 1000

# The command endpoints sit behind the local server's session-token boundary, so
# every payload comes from our own webview. We cast each raw dict to its wire
# type and trust it — no runtime revalidation of values we handed the client.
# Missing keys raise KeyError, which the command handler turns into a 400.


def parse_smart_field_create(payload: dict[str, Any]) -> SmartFieldCreate:
    raw = cast(SmartFieldCreatePayload, payload)
    field_type = raw["fieldType"]

    settings: SmartFieldSettings
    if field_type == "chat":
        chat = cast(ChatSmartFieldSettingsDto, raw["settings"])
        settings = ChatSmartFieldSettings(
            prompt_text=chat["promptText"],
            provider=chat["provider"],
            model=chat["model"],
            reasoning_level=chat["reasoningLevel"],
            web_search_enabled=chat["webSearchEnabled"],
            uses_default_generation_settings=chat["usesDefaultGenerationSettings"],
            strip_html=chat["stripHtml"],
        )
    elif field_type == "tts":
        tts = cast(TTSSmartFieldSettingsDto, raw["settings"])
        settings = TTSSmartFieldSettings(
            source_field_name=tts["sourceFieldName"],
            provider=tts["provider"],
            model=tts["model"],
            voice_id=tts["voiceId"],
            uses_default_generation_settings=tts["usesDefaultGenerationSettings"],
        )
    elif field_type == "image":
        image = cast(ImageSmartFieldSettingsDto, raw["settings"])
        settings = ImageSmartFieldSettings(
            prompt_text=image["promptText"],
            provider=image["provider"],
            model=image["model"],
            image_style=_image_style(image["imageStyle"]),
            uses_default_generation_settings=image["usesDefaultGenerationSettings"],
            strip_html=image["stripHtml"],
        )
    else:
        raise ValueError(f"Unknown fieldType: {field_type}")

    return SmartFieldCreate(
        note_type_id=raw["noteTypeId"],
        deck_id=cast(DeckId, raw["deckId"]),
        target_field_name=raw["targetFieldName"],
        enabled=raw["enabled"],
        settings=settings,
    )


def parse_smart_field_update(payload: dict[str, Any]) -> SmartField:
    smart_field = parse_smart_field_create(payload)
    return SmartField(
        id=cast(SmartFieldUpdatePayload, payload)["id"],
        note_type_id=smart_field.note_type_id,
        deck_id=smart_field.deck_id,
        target_field_name=smart_field.target_field_name,
        enabled=smart_field.enabled,
        settings=smart_field.settings,
    )


def parse_smart_field_id(payload: dict[str, Any]) -> str:
    return cast(SmartFieldIdPayload, payload)["id"]


def parse_generation_defaults(payload: dict[str, Any]) -> GenerationDefaults:
    return GenerationDefaults(
        chat=parse_chat_generation_settings(payload["chat"]),
        tts=parse_tts_generation_settings(payload["tts"]),
        image=parse_image_generation_settings(payload["image"]),
    )


def parse_settings(payload: dict[str, Any]) -> Settings:
    raw = cast(SettingsDto, payload)
    return Settings(
        generate_at_review=raw["generateAtReview"],
        generate_on_add=raw["generateOnAdd"],
        debug=raw["debug"],
        language=raw["language"],
        legacy_openai_key=raw["legacyOpenAiKey"],
        legacy_openai_model=raw["legacyOpenAiModel"],
        legacy_openai_host=raw["legacyOpenAiHost"],
        did_see_free_plan_welcome=raw["didSeeFreePlanWelcome"],
    )


def parse_text_prompt_test(payload: dict[str, Any]) -> TextPromptTestRequest:
    raw = cast(TextPromptTestPayload, payload)
    prompt = raw["prompt"]
    if not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    return TextPromptTestRequest(
        card_id=_optional_card_id(payload),
        prompt=prompt,
        settings=parse_chat_generation_settings(payload["settings"]),
    )


def parse_image_prompt_test(payload: dict[str, Any]) -> ImagePromptTestRequest:
    raw = cast(ImagePromptTestPayload, payload)
    prompt = raw["prompt"]
    if not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    return ImagePromptTestRequest(
        card_id=_optional_card_id(payload),
        prompt=prompt,
        settings=parse_image_generation_settings(payload["settings"]),
    )


def parse_tts_prompt_test(payload: dict[str, Any]) -> TTSPromptTestRequest:
    text = cast(TTSPromptTestPayload, payload)["text"]
    if not text.strip():
        raise ValueError("text must be a non-empty string")
    return TTSPromptTestRequest(
        card_id=_optional_card_id(payload),
        text=text,
        settings=parse_tts_generation_settings(payload["settings"]),
    )


def parse_custom_prompt(payload: dict[str, Any]) -> CustomPromptRequest:
    raw = cast(CustomPromptPayload, payload)
    prompt = raw["prompt"]
    if not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    parse_generation_settings = {
        "chat": parse_chat_generation_settings,
        "tts": parse_tts_generation_settings,
        "image": parse_image_generation_settings,
    }[raw["fieldType"]]
    return CustomPromptRequest(
        target_id=raw["id"],
        prompt=prompt,
        settings=parse_generation_settings(raw["settings"]),
    )


def parse_random_test_card(payload: dict[str, Any]) -> RandomTestCardRequest:
    raw = cast(RandomTestCardPayload, payload)
    return RandomTestCardRequest(
        note_type_id=raw["noteTypeId"],
        deck_id=cast(DeckId, raw["deckId"]),
        filled_field_names=raw["filledFieldNames"],
    )


def parse_note_search(payload: dict[str, Any]) -> NoteSearchRequest:
    raw = cast(NoteSearchPayload, payload)
    return NoteSearchRequest(
        query=raw["query"],
        limit=min(raw.get("limit", DEFAULT_NOTE_SEARCH_LIMIT), MAX_NOTE_SEARCH_LIMIT),
        offset=raw.get("offset", 0),
    )


def parse_note_types_describe(payload: dict[str, Any]) -> list[int] | None:
    """The note type ids to describe, or None for all of them."""
    return cast(NoteTypesDescribePayload, payload).get("noteTypeIds")


def parse_prompt_generate(payload: dict[str, Any]) -> PromptGenerateRequest:
    raw = cast(PromptGeneratePayload, payload)
    field_type = raw["fieldType"]
    if field_type != "chat" and field_type != "image":
        raise ValueError("fieldType must be chat or image")
    return PromptGenerateRequest(
        note_type_id=raw["noteTypeId"],
        deck_id=cast(DeckId, raw["deckId"]),
        target_field_name=raw["targetFieldName"],
        field_type=field_type,
        generation_prompt=raw["generationPrompt"],
        image_style=_image_style(raw["imageStyle"]) if "imageStyle" in raw else None,
    )


def parse_prompt_suggest(payload: dict[str, Any]) -> PromptGenerateRequest:
    """The same target as prompt generation, with no description yet."""
    return parse_prompt_generate({**payload, "generationPrompt": ""})


def parse_image_model_suggest(payload: dict[str, Any]) -> str:
    """The image prompt to check, with its fields filled in."""
    return cast(ImageModelSuggestPayload, payload)["prompt"]


def parse_feedback_message(payload: dict[str, Any]) -> str:
    message = cast(FeedbackPayload, payload)["message"].strip()
    if not message:
        raise ValueError("message must be a non-empty string")
    return message


def parse_feedback_kind(payload: dict[str, Any]) -> str | None:
    """Whether the feedback is a feature request or a bug report, if the
    web build sent it."""
    kind = cast(FeedbackPayload, payload).get("kind")
    if kind not in (None, "feature", "bug"):
        raise ValueError("kind must be feature or bug")
    return kind


def parse_auth_exchange_code(payload: dict[str, Any]) -> str:
    code = cast(AuthExchangeCodePayload, payload)["code"].strip().upper()
    if not code:
        raise ValueError("Please enter a code.")
    return code


def parse_review_claim_step(payload: dict[str, Any]) -> ReviewClaimStep:
    step = cast(ReviewClaimSendPayload, payload)["step"]
    if step not in ("write", "claim"):
        raise ValueError(f"Unknown review claim step: {step}")
    return step


def parse_auth_logout(payload: object) -> None:
    if not isinstance(payload, dict) or payload:
        raise ValueError("auth.logout payload must be an empty object")


def parse_account_refresh(payload: object) -> None:
    if not isinstance(payload, dict) or payload:
        raise ValueError("account.refresh payload must be an empty object")


def parse_ui_open_browser(payload: object) -> BrowserFieldTarget | None:
    """An empty payload opens the Browser as it is; `field` opens it on that Smart
    Field's notes."""
    if not isinstance(payload, dict):
        raise ValueError("ui.openBrowser payload must be an object")
    field = cast(UiOpenBrowserPayload, payload).get("field")
    if field is None:
        return None
    return BrowserFieldTarget(
        note_type_id=int(field["noteTypeId"]),
        deck_id=int(field["deckId"]),
        field_name=str(field["fieldName"]),
    )


def parse_ui_window_opened(payload: object) -> UiWindowOpenedPayload:
    """The window's Amplitude session ID (None where Amplitude doesn't run), and
    which window it is."""
    if not isinstance(payload, dict):
        raise ValueError("ui.windowOpened payload must be an object")
    raw = cast(UiWindowOpenedPayload, payload)
    session_id = raw.get("amplitudeSessionId")
    if session_id is not None and type(session_id) is not int:
        raise ValueError("ui.windowOpened amplitudeSessionId must be an integer")
    return UiWindowOpenedPayload(
        amplitudeSessionId=session_id, window=raw.get("window", "main")
    )


def parse_chat_generation_settings(payload: dict[str, Any]) -> ChatGenerationSettings:
    raw = cast(ChatGenerationSettingsDto, payload)
    return ChatGenerationSettings(
        provider=raw["provider"],
        model=raw["model"],
        reasoning_level=raw["reasoningLevel"],
        web_search_enabled=raw["webSearchEnabled"],
        strip_html=raw["stripHtml"],
    )


def parse_image_generation_settings(payload: dict[str, Any]) -> ImageGenerationSettings:
    raw = cast(ImageGenerationSettingsDto, payload)
    return ImageGenerationSettings(
        provider=raw["provider"],
        model=raw["model"],
        strip_html=raw["stripHtml"],
        image_style=_image_style(raw["imageStyle"]),
    )


def _image_style(value: object) -> ImageStyle:
    if value not in get_args(ImageStyle):
        raise ValueError(f"imageStyle must be one of {get_args(ImageStyle)}")
    return cast(ImageStyle, value)


def parse_tts_generation_settings(payload: dict[str, Any]) -> TTSGenerationSettings:
    raw = cast(TTSGenerationSettingsDto, payload)
    return TTSGenerationSettings(
        provider=raw["provider"],
        model=raw["model"],
        voice_id=raw["voiceId"],
    )


def _optional_card_id(payload: dict[str, Any]) -> CardId | None:
    card_id = payload.get("cardId")
    return None if card_id is None else cast(CardId, card_id)


def parse_tutor_get_field(payload: dict[str, Any]) -> TutorGetFieldRequest:
    raw = cast(TutorGetFieldPayload, payload)
    return TutorGetFieldRequest(
        target=raw["target"], field_name=raw["fieldName"], note_id=raw.get("noteId")
    )


def parse_tutor_update_field(
    payload: dict[str, Any],
) -> TutorUpdateFieldRequest:
    raw = cast(TutorUpdateFieldPayload, payload)
    return TutorUpdateFieldRequest(
        target=raw["target"],
        field_name=raw["fieldName"],
        new_value=raw["newValue"],
    )


def parse_tutor_edit_field(payload: dict[str, Any]) -> TutorEditFieldRequest:
    raw = cast(TutorEditFieldPayload, payload)
    return TutorEditFieldRequest(
        target=raw["target"],
        field_name=raw["fieldName"],
        old_text=raw["oldText"],
        new_text=raw["newText"],
        note_id=raw.get("noteId"),
    )


def parse_tutor_regenerate_fields(
    payload: dict[str, Any],
) -> TutorRegenerateFieldsRequest:
    raw = cast(TutorRegenerateFieldsPayload, payload)
    return TutorRegenerateFieldsRequest(
        target=raw["target"],
        field_names=raw["fieldNames"],
        note_id=raw.get("noteId"),
    )


def parse_tutor_set_suspended(payload: dict[str, Any]) -> TutorSetSuspendedRequest:
    raw = cast(TutorSetSuspendedPayload, payload)
    card_type = raw.get("cardType", "").strip()
    return TutorSetSuspendedRequest(
        note_id=int(raw["noteId"]),
        suspended=bool(raw["suspended"]),
        card_type=card_type or None,
    )


def parse_tutor_add_note(payload: dict[str, Any]) -> TutorAddNoteRequest:
    raw = cast(TutorAddNotePayload, payload)
    return TutorAddNoteRequest(
        note_type=raw["noteType"].strip(),
        deck=raw["deck"].strip(),
        fields=raw["fields"],
        tags=raw.get("tags", []),
        allow_duplicate=raw.get("allowDuplicate", False),
    )


def parse_tutor_append(payload: dict[str, Any]) -> TutorAppendPayload:
    return cast(TutorAppendPayload, payload)


def parse_batch_shown(payload: dict[str, Any]) -> str:
    return cast(BatchShownPayload, payload)["checkId"]


def parse_batch_answer(payload: dict[str, Any]) -> BatchAnswerPayload:
    return cast(BatchAnswerPayload, payload)


def parse_tutor_set_docked(payload: dict[str, Any]) -> bool:
    return cast(TutorSetDockedPayload, payload)["docked"]


def parse_tutor_set_in_toolbar(payload: dict[str, Any]) -> bool:
    return cast(TutorSetInToolbarPayload, payload)["inToolbar"]


def parse_tutor_generate_media(
    payload: dict[str, Any],
) -> TutorGenerateMediaPayload:
    raw = cast(TutorGenerateMediaPayload, payload)
    if raw["kind"] not in ("image", "audio"):
        raise ValueError(f"Unknown media kind: {raw['kind']}")
    if "imageStyle" in raw:
        _image_style(raw["imageStyle"])
    return raw


def parse_tutor_excluded_fields(payload: dict[str, Any]) -> ExcludedFieldsDto:
    return cast(ExcludedFieldsDto, payload)


def parse_tutor_instructions(payload: dict[str, Any]) -> TutorInstructions:
    wire = cast(TutorInstructionsDto, payload)
    return TutorInstructions(
        global_instructions=wire["globalInstructions"],
        note_types=[
            NoteTypeInstructions(
                note_type_id=item["noteTypeId"],
                deck_id=item["deckId"],
                instructions=item["instructions"],
            )
            for item in wire["noteTypes"]
        ],
    )


def parse_tutor_settings_update(
    payload: dict[str, Any],
) -> TutorSettingsChanges:
    raw = cast(TutorSettingsUpdatePayload, payload)
    changes = TutorSettingsChanges()
    if "responseLanguage" in raw:
        changes["response_language"] = raw["responseLanguage"]
    if "intelligence" in raw:
        changes["intelligence"] = raw["intelligence"]
    return changes


def parse_tutor_prompts(payload: dict[str, Any]) -> list[TutorPrompt]:
    raw = cast(TutorPromptsPayload, payload)
    return [
        TutorPrompt(
            id=prompt["id"],
            label=_required_text(prompt["label"], "label"),
            prompt=_required_text(prompt["prompt"], "prompt text"),
            starter=prompt.get("starter"),
        )
        for prompt in raw["prompts"]
    ]


def parse_tutor_add_prompt(payload: dict[str, Any]) -> TutorAddPromptPayload:
    raw = cast(TutorAddPromptPayload, payload)
    return TutorAddPromptPayload(
        label=_required_text(raw["label"], "label"),
        prompt=_required_text(raw["prompt"], "prompt text"),
    )


def parse_tutor_history(payload: dict[str, Any]) -> TutorHistoryRequest:
    raw = cast(TutorHistoryPayload, payload)
    return TutorHistoryRequest(limit=raw.get("limit", 50), cursor=raw.get("cursor"))


def _required_text(value: str, name: str) -> str:
    """A human-typed value, trimmed; empty is a 400."""
    if not value.strip():
        raise ValueError(f"A quick action needs a {name}")
    return value.strip()
