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

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict, Union

from typing_extensions import NotRequired

if TYPE_CHECKING:
    from anki.decks import DeckId

    from ...models import (
        ChatModels,
        ChatProviders,
        ChatReasoningLevel,
        ImageModels,
        ImageProviders,
        ImageStyle,
        TTSModels,
        TTSProviders,
    )
    from ...subscription_provider import PlanInfo


# -- Outbound wire types (domain -> JSON). The client consumes these as
# camelCase and posts the same shapes back, so the parsers reuse them as the
# declared inbound types too. --


class NoteTypeDto(TypedDict):
    id: int
    name: str
    fields: list[str]


class DeckDto(TypedDict):
    id: DeckId
    name: str


class ChatGenerationSettingsDto(TypedDict):
    provider: ChatProviders
    model: ChatModels
    reasoningLevel: ChatReasoningLevel
    webSearchEnabled: bool
    stripHtml: bool


class TTSGenerationSettingsDto(TypedDict):
    provider: TTSProviders
    model: TTSModels
    voiceId: str


class ImageGenerationSettingsDto(TypedDict):
    provider: ImageProviders
    model: ImageModels
    stripHtml: bool
    imageStyle: ImageStyle


class GenerationDefaultsDto(TypedDict):
    chat: ChatGenerationSettingsDto
    tts: TTSGenerationSettingsDto
    image: ImageGenerationSettingsDto


class SettingsDto(TypedDict):
    generateAtReview: bool
    generateOnAdd: bool
    debug: bool
    language: str
    legacyOpenAiEnabled: bool
    legacyOpenAiKey: str | None
    legacyOpenAiModel: str
    legacyOpenAiHost: str | None
    didSeeFreePlanWelcome: bool
    # Written by tutor.setDocked and tutor.setInToolbar, not settings.save.
    tutorDocked: bool
    tutorInToolbar: bool


class ChatSmartFieldSettingsDto(TypedDict):
    promptText: str
    provider: ChatProviders
    model: ChatModels
    reasoningLevel: ChatReasoningLevel
    webSearchEnabled: bool
    usesDefaultGenerationSettings: bool
    stripHtml: bool


class TTSSmartFieldSettingsDto(TypedDict):
    sourceFieldName: str
    provider: TTSProviders
    model: TTSModels
    voiceId: str
    usesDefaultGenerationSettings: bool


class ImageSmartFieldSettingsDto(TypedDict):
    promptText: str
    provider: ImageProviders
    model: ImageModels
    usesDefaultGenerationSettings: bool
    stripHtml: bool
    imageStyle: ImageStyle


class SmartFieldBaseDto(TypedDict):
    id: str
    noteTypeId: int
    deckId: DeckId
    targetFieldName: str
    enabled: bool


class ChatSmartFieldDto(SmartFieldBaseDto):
    fieldType: Literal["chat"]
    settings: ChatSmartFieldSettingsDto


class TTSSmartFieldDto(SmartFieldBaseDto):
    fieldType: Literal["tts"]
    settings: TTSSmartFieldSettingsDto


class ImageSmartFieldDto(SmartFieldBaseDto):
    fieldType: Literal["image"]
    settings: ImageSmartFieldSettingsDto


SmartFieldDto = Union[ChatSmartFieldDto, TTSSmartFieldDto, ImageSmartFieldDto]


class FeatureFlagsDto(TypedDict):
    reviewFreeMonth: bool


class AccountDto(TypedDict):
    """Account state exposed to the web UI, including the backend JWT needed
    for direct authenticated API requests."""

    status: Literal["LOADING", "UNAUTHENTICATED", "AUTHENTICATED"]
    plan: PlanInfo | None
    email: str | None
    authToken: str | None


class OtherProfileSmartFieldsDto(TypedDict):
    profile: str
    count: int


class StateDto(TypedDict):
    smartFields: list[SmartFieldDto]
    # What the empty Smart Fields screen offers to copy: another profile's fields
    # that fit this collection. None once there are fields.
    otherProfileSmartFields: OtherProfileSmartFieldsDto | None
    noteTypes: list[NoteTypeDto]
    decks: list[DeckDto]
    globalDeckId: DeckId
    account: AccountDto
    serverUnreachable: bool
    featureFlags: FeatureFlagsDto
    reviewOfferUnlocked: bool
    settings: SettingsDto
    appVersion: str
    installId: str
    # This run of Anki and how many profiles it has opened, for the web app's own
    # requests to the server (`APIClient.anki_run`).
    ankiRun: str
    defaults: GenerationDefaultsDto
    tutorPrompts: list[TutorPromptDto]
    tutorSettings: TutorSettingsDto
    tutorInstructions: TutorInstructionsDto
    # Fields left out of the tutor's card context, per note type.
    tutorExcludedFields: list[ExcludedFieldsDto]
    # The web app's own key -> JSON value store for the open profile.
    store: dict[str, Any]


class NoteCardDto(TypedDict):
    cardType: str
    suspended: bool


class NoteDto(TypedDict):
    id: int
    noteTypeId: int
    fields: dict[str, str]
    tags: list[str]
    cards: list[NoteCardDto]


class AnkiHistoryDto(TypedDict):
    profiles: int
    firstReviewAt: int | None
    firstSyncedReviewAt: int | None
    syncSignedIn: bool


class NoteSearchResultDto(TypedDict):
    total: int
    notes: list[NoteDto]


class NoteTemplateDto(TypedDict):
    name: str
    front: str
    back: str


class NoteTypeDescriptionDto(TypedDict):
    id: int
    name: str
    fields: list[str]
    templates: list[NoteTemplateDto]
    css: str
    noteCount: int


class NoteTypesDescribeResultDto(TypedDict):
    noteTypes: list[NoteTypeDescriptionDto]


# -- Inbound command payloads (JSON -> domain). Each parser casts a raw dict to
# the matching type below, so the wire keys and their types are declared once
# and every field access is statically checked. --


class SmartFieldCreatePayload(TypedDict):
    noteTypeId: int
    deckId: int
    targetFieldName: str
    enabled: bool
    fieldType: str
    settings: dict[str, Any]


class SmartFieldUpdatePayload(SmartFieldCreatePayload):
    id: str


class SmartFieldIdPayload(TypedDict):
    id: str


class PromptGeneratePayload(TypedDict):
    noteTypeId: int
    deckId: int
    targetFieldName: str
    fieldType: str
    generationPrompt: str
    # An image field's style setting, which decides whether its prompt names a look.
    imageStyle: NotRequired[ImageStyle]


class TextPromptTestPayload(TypedDict):
    prompt: str
    settings: ChatGenerationSettingsDto


class ImagePromptTestPayload(TypedDict):
    prompt: str
    settings: ImageGenerationSettingsDto


class TTSPromptTestPayload(TypedDict):
    text: str
    settings: TTSGenerationSettingsDto


class CustomPromptPayload(TypedDict):
    # The target the add-on made when the prompt was opened from a field's menu.
    id: str
    fieldType: Literal["chat", "tts", "image"]
    prompt: str
    # The field type's generation settings DTO.
    settings: dict[str, Any]


class RandomTestCardPayload(TypedDict):
    noteTypeId: int
    deckId: int
    filledFieldNames: list[str]


class _NoteSearchOptions(TypedDict, total=False):
    limit: int
    offset: int


class NoteSearchPayload(_NoteSearchOptions):
    query: str


class NoteTypesDescribePayload(TypedDict, total=False):
    noteTypeIds: list[int]


class ImageModelSuggestPayload(TypedDict):
    prompt: str


class FeedbackPayload(TypedDict):
    message: str
    # Absent from web builds older than the feature/bug choice.
    kind: NotRequired[Literal["feature", "bug"]]


class AuthExchangeCodePayload(TypedDict):
    code: str


class ReviewClaimSendPayload(TypedDict):
    step: str


class BrowserFieldDto(TypedDict):
    noteTypeId: int
    deckId: int
    fieldName: str


class UiOpenBrowserPayload(TypedDict, total=False):
    field: BrowserFieldDto


class _UiWindowOpenedOptions(TypedDict, total=False):
    # Only the main window sets the Amplitude session.
    window: Literal["main", "tutor", "noSmartFields"]


class UiWindowOpenedPayload(_UiWindowOpenedOptions):
    amplitudeSessionId: int | None


@dataclass(frozen=True)
class BrowserFieldTarget:
    note_type_id: int
    deck_id: int
    field_name: str


@dataclass(frozen=True)
class NoteSearchRequest:
    query: str
    limit: int
    offset: int


@dataclass(frozen=True)
class PromptGenerateRequest:
    note_type_id: int
    deck_id: DeckId
    target_field_name: str
    field_type: Literal["chat", "image"]
    generation_prompt: str
    image_style: ImageStyle | None = None


# -- Tutor: the chat transcript journal. `message` is the exact wire-format
# message the backend accepts, so a reopened session can continue rather than
# only be re-read. --


class TutorSettingsDto(TypedDict):
    responseLanguage: str
    intelligence: Literal["standard", "high", "max"]


class TutorSettingsUpdatePayload(TypedDict, total=False):
    responseLanguage: str
    intelligence: Literal["standard", "high", "max"]


class TutorPromptsPayload(TypedDict):
    prompts: list[TutorPromptDto]


class TutorAddPromptPayload(TypedDict):
    label: str
    prompt: str


class ExcludedFieldsDto(TypedDict):
    noteTypeId: int
    fieldNames: list[str]


class NoteTypeInstructionsDto(TypedDict):
    noteTypeId: int
    # None covers every deck.
    deckId: int | None
    instructions: str


class TutorInstructionsDto(TypedDict):
    # None means Smart Notes' default.
    globalInstructions: str | None
    noteTypes: list[NoteTypeInstructionsDto]


class TutorPromptDto(TypedDict):
    id: str
    label: str
    prompt: str
    # Set on an unedited starter quick action, whose label and prompt the web
    # UI shows in the UI language. Older web builds don't send it.
    starter: NotRequired[str | None]


class CardTitleDto(TypedDict):
    """A card named by its prompt. With `furigana`, `text` keeps Anki's
    `食[た]べる` readings for the UI to set as ruby."""

    text: str
    furigana: bool


class TutorRecordDto(TypedDict):
    sessionId: str
    # The card the conversation is about, for its separator in the scroll.
    title: CardTitleDto | None
    cardId: int | None
    deckId: int | None
    noteTypeId: int | None
    seq: int
    message: dict[str, Any]


class TutorHistoryDto(TypedDict):
    records: list[TutorRecordDto]
    nextCursor: int | None


class TutorReviewTargetDto(TypedDict):
    mode: Literal["review"]
    cardId: int


class TutorAddTargetDto(TypedDict):
    mode: Literal["add"]
    bufferId: str


class TutorEditTargetDto(TypedDict):
    mode: Literal["edit"]
    noteId: int
    bufferId: str


TutorTargetDto = Union[
    TutorReviewTargetDto,
    TutorAddTargetDto,
    TutorEditTargetDto,
]


class TutorFieldDto(TypedDict):
    name: str
    value: str


class TutorActiveTargetDto(TypedDict):
    handle: TutorTargetDto
    noteTypeId: int
    noteTypeName: str
    deckId: int | None
    deckName: str | None
    fieldNames: list[str]
    # Non-empty fields as plain text; media-only fields are left out.
    fields: list[TutorFieldDto]
    # The card's question side as the learner sees it, its card type and, in
    # review, whether the answer is showing. A note's fields are the same for
    # every card, so only these say which card (direction, cloze) is asked.
    question: str | None
    cardType: str | None
    answerShown: bool | None
    # What the tutor calls the card, in its header and conversation dividers.
    title: CardTitleDto
    smartFields: list[TutorSmartFieldDto]


class TutorSmartFieldDto(TypedDict):
    """A Smart Field generation uses on the target's note (a deck's own beats the
    global one)."""

    field: str
    kind: Literal["text", "voice", "image"]
    # The fields its prompt references, or a voice's source field.
    reads: list[str]
    # A text or image Smart Field's prompt; None for voice.
    prompt: str | None
    # True for the Smart Field that applies to all decks, False for the one made
    # for the card's deck only.
    allDecks: bool
    # Whether automatic generation is on.
    automatic: bool


class TutorActiveTargetEventDto(TypedDict):
    target: TutorActiveTargetDto | None
    # New whenever the target changes, including to none: the conversation
    # segment the tutor journals into (`TutorRecordDto.sessionId`).
    encounterId: str


class TutorGetFieldPayload(TypedDict):
    target: TutorTargetDto | None
    fieldName: str
    # A note in the collection to work on instead of the target's.
    noteId: NotRequired[int]


class TutorUpdateFieldPayload(TutorGetFieldPayload):
    newValue: str


class TutorEditFieldPayload(TutorGetFieldPayload):
    oldText: str
    newText: str


class TutorRegenerateFieldsPayload(TypedDict):
    target: TutorTargetDto | None
    fieldNames: list[str]
    noteId: NotRequired[int]


class TutorSetSuspendedPayload(TypedDict):
    noteId: int
    suspended: bool
    cardType: NotRequired[str]


class _TutorAddNoteOptions(TypedDict, total=False):
    tags: list[str]
    allowDuplicate: bool


class TutorAddNotePayload(_TutorAddNoteOptions):
    noteType: str
    deck: str
    fields: dict[str, str]


class TutorAppendPayload(TypedDict):
    sessionId: str
    message: dict[str, Any]


class TutorHistoryPayload(TypedDict, total=False):
    limit: int
    cursor: int | None


class TutorGenerateMediaPayload(TypedDict):
    kind: Literal["image", "audio"]
    prompt: str
    # What the user asked for instead of their image defaults, when they did.
    model: NotRequired[ImageModels]
    provider: NotRequired[ImageProviders]
    imageStyle: NotRequired[ImageStyle]


class TutorSetDockedPayload(TypedDict):
    docked: bool


class BatchShownPayload(TypedDict):
    """The surface holding a Browser batch is showing."""

    checkId: str


class BatchAnswerPayload(TypedDict):
    """The web app's go or stop for a Browser batch waiting on its check."""

    checkId: str
    run: bool


class TutorSetInToolbarPayload(TypedDict):
    inToolbar: bool


@dataclass(frozen=True)
class TutorGetFieldRequest:
    target: TutorTargetDto | None
    field_name: str
    # A note in the collection to work on instead of the target's.
    note_id: int | None = None


@dataclass(frozen=True)
class TutorUpdateFieldRequest:
    target: TutorTargetDto | None
    field_name: str
    new_value: str


@dataclass(frozen=True)
class TutorEditFieldRequest:
    target: TutorTargetDto | None
    field_name: str
    old_text: str
    new_text: str
    note_id: int | None = None


@dataclass(frozen=True)
class TutorRegenerateFieldsRequest:
    target: TutorTargetDto | None
    field_names: list[str]
    note_id: int | None = None


@dataclass(frozen=True)
class TutorSetSuspendedRequest:
    note_id: int
    suspended: bool
    # None changes all of the note's cards.
    card_type: str | None


@dataclass(frozen=True)
class TutorAddNoteRequest:
    note_type: str
    deck: str
    fields: dict[str, str]
    tags: list[str]
    # Add it even when a note of its type has the same first field.
    allow_duplicate: bool = False


@dataclass(frozen=True)
class TutorHistoryRequest:
    limit: int
    cursor: int | None
