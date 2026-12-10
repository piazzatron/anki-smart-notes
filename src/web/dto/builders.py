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

import re
from typing import TYPE_CHECKING, Any, Literal

from anki.consts import MODEL_CLOZE, QUEUE_TYPE_SUSPENDED

from ...config import config
from ...constants import GLOBAL_DECK_ID
from ...models.smart_fields import (
    ChatSmartFieldSettings,
    GenerationDefaults,
    SmartField,
    TTSSmartFieldSettings,
)
from ...prompt_fields import get_prompt_fields
from ...prompt_helpers import html_to_text
from ...services.tutor_instructions_service import (
    tutor_instructions_service,
)
from ...services.tutor_prompt_service import tutor_prompt_service
from ...services.tutor_settings_service import tutor_settings_service
from ...utils import GENERATIONS_BEFORE_REVIEW_OFFER
from .models import (
    AccountDto,
    CardTitleDto,
    ChatGenerationSettingsDto,
    ChatSmartFieldDto,
    ChatSmartFieldSettingsDto,
    DeckDto,
    ExcludedFieldsDto,
    FeatureFlagsDto,
    GenerationDefaultsDto,
    ImageGenerationSettingsDto,
    ImageSmartFieldDto,
    ImageSmartFieldSettingsDto,
    NoteCardDto,
    NoteDto,
    NoteSearchResultDto,
    NoteTemplateDto,
    NoteTypeDescriptionDto,
    NoteTypeDto,
    NoteTypeInstructionsDto,
    NoteTypesDescribeResultDto,
    SettingsDto,
    SmartFieldDto,
    StateDto,
    TTSGenerationSettingsDto,
    TTSSmartFieldDto,
    TTSSmartFieldSettingsDto,
    TutorActiveTargetDto,
    TutorFieldDto,
    TutorInstructionsDto,
    TutorPromptDto,
    TutorSettingsDto,
    TutorSmartFieldDto,
    TutorTargetDto,
)

if TYPE_CHECKING:
    from anki.cards import Card, CardId
    from anki.decks import DeckId
    from anki.notes import Note

    from ...app_state import AppState
    from ...feature_flags import FeatureFlags
    from ...services.notes_service import NoteSearchResult, NoteTypeDescription


def build_state(
    *,
    defaults: GenerationDefaults,
    note_types: list[tuple[int, str, list[str]]],
    decks: dict[DeckId, str],
    smart_fields: list[SmartField],
    account: AppState,
    auth_token: str | None,
    server_unreachable: bool,
    feature_flags: FeatureFlags,
    times_used: int,
    settings: SettingsDto,
    tutor_prompts: list[TutorPromptDto],
    tutor_settings: TutorSettingsDto,
    tutor_instructions: TutorInstructionsDto,
    tutor_excluded_fields: list[ExcludedFieldsDto],
    app_version: str,
    install_id: str,
) -> StateDto:
    """The full `state` event payload. Whole-state push: every state event
    carries everything, so consumers replace their model wholesale."""
    note_type_ids = {note_type_id for note_type_id, _, _ in note_types}
    deck_ids = set(decks)

    return StateDto(
        smartFields=[
            _smart_field_dto(field)
            for field in smart_fields
            if field.note_type_id in note_type_ids and field.deck_id in deck_ids
        ],
        # Note types and decks let the UI render names for the IDs that smart
        # fields and selection events carry (and feed authoring pickers).
        noteTypes=[
            NoteTypeDto(id=note_type_id, name=name, fields=fields)
            for note_type_id, name, fields in note_types
        ],
        decks=[
            DeckDto(id=deck_id, name=name)
            for deck_id, name in sorted(decks.items(), key=lambda item: item[1])
        ],
        # The pseudo-deck meaning "applies to all decks" — present in `decks`
        # with a friendly name, but scoping UI needs to special-case it.
        globalDeckId=GLOBAL_DECK_ID,
        account=AccountDto(
            status=account["status"],
            plan=account["plan"],
            email=account["email"],
            authToken=auth_token,
        ),
        serverUnreachable=server_unreachable,
        featureFlags=FeatureFlagsDto(
            reviewFreeMonth=feature_flags.review_free_month,
        ),
        reviewOfferUnlocked=times_used >= GENERATIONS_BEFORE_REVIEW_OFFER,
        settings=settings,
        appVersion=app_version,
        installId=install_id,
        defaults=build_generation_defaults(defaults),
        tutorPrompts=tutor_prompts,
        tutorSettings=tutor_settings,
        tutorInstructions=tutor_instructions,
        tutorExcludedFields=tutor_excluded_fields,
    )


def build_generation_defaults(defaults: GenerationDefaults) -> GenerationDefaultsDto:
    """The default chat/TTS/image generation settings, in wire form."""
    return GenerationDefaultsDto(
        chat=ChatGenerationSettingsDto(
            provider=defaults.chat.provider,
            model=defaults.chat.model,
            reasoningLevel=defaults.chat.reasoning_level,
            webSearchEnabled=defaults.chat.web_search_enabled,
            stripHtml=defaults.chat.strip_html,
        ),
        tts=TTSGenerationSettingsDto(
            provider=defaults.tts.provider,
            model=defaults.tts.model,
            voiceId=defaults.tts.voice_id,
        ),
        image=ImageGenerationSettingsDto(
            provider=defaults.image.provider,
            model=defaults.image.model,
            stripHtml=defaults.image.strip_html,
        ),
    )


def build_settings(smart_fields: list[SmartField]) -> SettingsDto:
    """Build the web settings projection from the persisted Anki config."""
    # New text and image fields open in the prompt mode the user last saved with.
    # Before any save, someone who already has such fields wrote their prompts by
    # hand (Describe it came later); a new user starts on Describe it.
    if config.prefers_writing_prompts is None:
        config.prefers_writing_prompts = any(
            field.field_type in ("chat", "image") for field in smart_fields
        )
    return SettingsDto(
        generateAtReview=config.generate_at_review,
        generateOnAdd=config.generate_on_add,
        debug=config.debug,
        language=config.language,
        legacyOpenAiEnabled=config.legacy_support is True,
        legacyOpenAiKey=config.openai_api_key,
        legacyOpenAiModel=config.legacy_openai_model,
        legacyOpenAiHost=config.openai_endpoint,
        didDismissReviewPrompt=config.did_dismiss_review_prompt,
        didDismissDiscordPrompt=config.did_dismiss_discord_prompt,
        didSeeFreePlanWelcome=config.did_see_free_plan_welcome,
        didSeeGeneratedPromptTip=config.did_see_generated_prompt_tip,
        didDismissTutorSmartFieldTip=config.did_dismiss_tutor_smart_field_tip,
        didSeeTutorWebSearchNote=config.did_see_tutor_web_search_note,
        didSeeOneDeckNote=config.did_see_one_deck_note,
        prefersWritingPrompts=config.prefers_writing_prompts,
        tutorDocked=config.tutor_docked,
        tutorInToolbar=config.tutor_in_toolbar,
    )


def build_tutor_prompts() -> list[TutorPromptDto]:
    """The open profile's saved chat prompts, in wire form."""
    return [
        TutorPromptDto(
            id=prompt.id,
            label=prompt.label,
            prompt=prompt.prompt,
            starter=prompt.starter,
        )
        for prompt in tutor_prompt_service.get_tutor_prompts()
    ]


def build_tutor_settings() -> TutorSettingsDto:
    """The open profile's tutor settings, in wire form."""
    settings = tutor_settings_service.get_tutor_settings()
    return TutorSettingsDto(
        responseLanguage=settings.response_language,
        intelligence=settings.intelligence,
    )


def build_tutor_instructions() -> TutorInstructionsDto:
    """The open profile's tutor teaching instructions, in wire form."""
    instructions = tutor_instructions_service.get_tutor_instructions()
    return TutorInstructionsDto(
        globalInstructions=instructions.global_instructions,
        noteTypes=[
            NoteTypeInstructionsDto(
                noteTypeId=item.note_type_id,
                deckId=item.deck_id,
                instructions=item.instructions,
            )
            for item in instructions.note_types
        ],
    )


def build_tutor_excluded_fields() -> list[ExcludedFieldsDto]:
    """The fields left out of the tutor's card context, in wire form."""
    return [
        ExcludedFieldsDto(noteTypeId=note_type_id, fieldNames=field_names)
        for note_type_id, field_names in tutor_settings_service.get_excluded_fields().items()
    ]


def build_tutor_active_target(
    *,
    handle: TutorTargetDto,
    note: Note,
    deck_id: int | None,
    deck_name: str | None,
    card: Card | None,
    answer_shown: bool | None,
    smart_fields: list[SmartField],
) -> TutorActiveTargetDto:
    """The tutor target plus its up-front context: the note's fields as text,
    the card being asked when there is one (an Add buffer has none), what to call
    it, and the Smart Fields generation uses on it."""
    field_names = list(note.keys())
    note_type = note.note_type()
    if note_type is None:
        raise ValueError("Tutor target note has no note type")
    note_type_name = str(note_type["name"])
    first_field_value = _title_text(note[field_names[0]]) if field_names else ""
    question_html = card.question() if card else None
    question = None if question_html is None else _tutor_text(question_html)
    question_field = (
        _question_field_title(str(card.template()["qfmt"]), note)
        if card and note_type["type"] != MODEL_CLOZE
        else None
    )

    # Review names the card by its prompt, the first field its front shows, so
    # it gives nothing away. Cloze has no prompt field (its field holds the
    # answers), so it falls back to the question side's first line, where the
    # blanks are hidden. Outside review there's nothing to spoil.
    if handle["mode"] == "review":
        title = (
            CardTitleDto(
                text=_one_line(question_field["text"]),
                furigana=question_field["furigana"],
            )
            if question_field is not None
            else _plain_title(
                _first_line(_title_text(question_html or ""))
                or deck_name
                or note_type_name
            )
        )
    else:
        title = _plain_title(_one_line(first_field_value) or note_type_name)

    return TutorActiveTargetDto(
        handle=handle,
        noteTypeId=note.mid,
        noteTypeName=note_type_name,
        deckId=deck_id,
        deckName=deck_name,
        fieldNames=field_names,
        fields=[
            TutorFieldDto(name=name, value=text)
            for name in field_names
            if (text := _tutor_field_text(note[name]))
        ],
        question=question,
        cardType=str(card.template()["name"]) if card else None,
        answerShown=answer_shown,
        title=title,
        smartFields=[_tutor_smart_field(field) for field in smart_fields],
    )


_SMART_FIELD_KINDS: dict[str, Literal["text", "voice", "image"]] = {
    "chat": "text",
    "tts": "voice",
    "image": "image",
}


def _tutor_smart_field(field: SmartField) -> TutorSmartFieldDto:
    settings = field.settings
    voice = isinstance(settings, TTSSmartFieldSettings)
    return TutorSmartFieldDto(
        field=field.target_field_name,
        kind=_SMART_FIELD_KINDS[field.field_type],
        reads=[settings.source_field_name]
        if voice
        else get_prompt_fields(settings.prompt_text, lower=False),
        prompt=None if voice else settings.prompt_text,
        allDecks=field.deck_id == GLOBAL_DECK_ID,
        automatic=field.enabled,
    )


def _plain_title(text: str) -> CardTitleDto:
    return CardTitleDto(text=text, furigana=False)


def _first_line(value: str) -> str:
    """The first non-blank line of plain text, one line per block."""
    return next((line.strip() for line in value.split("\n") if line.strip()), "")


def _one_line(value: str) -> str:
    return " ".join(value.split())


# Sound tags in fields, and the play buttons Anki renders in their place.
_MEDIA_TAG = re.compile(r"\[(?:sound|anki:play):[^\]]*\]")


def _tutor_text(value: str) -> str:
    """Card HTML as plain text without media, which the tutor can't use."""
    return html_to_text(_MEDIA_TAG.sub("", value))


# Ruby's wrapper tags. Titles drop them before html_to_text, so its ruby pass leaves
# ruby alone and titles show plain text, never `親[しん]` brackets.
_RUBY_WRAPPER = re.compile(r"</?ruby\b[^>]*>", re.I)


def _title_text(value: str) -> str:
    """Card HTML as a title's plain text, without media or furigana brackets."""
    return _tutor_text(_RUBY_WRAPPER.sub("", value))


_IMG_TAG = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']?([^"'\s>]*)[^>]*>""", re.I)
_SOUND_REF = re.compile(r"\[sound:([^\]]*)\]")


def _tutor_field_text(value: str) -> str:
    """A field as plain text with its images and audio as `[image: file]` and
    `[audio: file]` markers: the tutor can't see or hear them, but it must know
    they're there so an edit keeps them."""
    marked = _SOUND_REF.sub(r"[audio: \1]", _IMG_TAG.sub(r"[image: \1]", value))
    return html_to_text(marked)


# A field reference in a card template, `{{Field}}` or `{{filter:Field}}`; sections
# (`{{#Field}}`, `{{^Field}}`, `{{/Field}}`) and comments (`{{!…}}`) are left out.
_TEMPLATE_FIELD = re.compile(r"\{\{([^#^/!{}][^{}]*)\}\}")
# Filters whose field isn't shown as the prompt: an answer box, a click-to-reveal
# hint, speech.
_HIDDEN_FILTERS = {"type", "hint", "tts"}


# Anki's furigana syntax, `食[た]べる`, as its kanji:, kana: and furigana: filters read it.
_FURIGANA = re.compile(r" ?([^ >]+?)\[(.+?)\]")


def _question_field_title(qfmt: str, note: Note) -> CardTitleDto | None:
    """The first field the question template shows that has text on this note: the
    card's prompt, whatever the layout, and on the front, so never the answer.
    Special fields such as `{{Deck}}` aren't note fields and are skipped. Readings
    are kept only where the template shows them (`furigana:`), as `kanji:` and
    `kana:` keep only one side."""
    for reference in _TEMPLATE_FIELD.findall(qfmt):
        *filters, name = (part.strip() for part in reference.split(":"))
        if name not in note or _HIDDEN_FILTERS.intersection(filters):
            continue
        text = _title_text(note[name])
        if "kanji" in filters:
            text = _FURIGANA.sub(r"\1", text)
        elif "kana" in filters:
            text = _FURIGANA.sub(r"\2", text)
        if text:
            return CardTitleDto(text=text, furigana="furigana" in filters)
    return None


def build_selection_changed(
    note: Note, card_id: CardId, deck_id: int | None
) -> dict[str, Any]:
    """`anki.browserSelectionChanged` payload for a single selected note."""
    return {
        "note": {
            "cardId": card_id,
            "id": note.id,
            "noteTypeId": note.mid,
            "deckId": deck_id,
            "fields": {name: note[name] for name in note.keys()},  # noqa: SIM118
        }
    }


def build_selection_cleared(count: int) -> dict[str, Any]:
    """Selection payload when the Browser does not have exactly one row selected."""
    return {"note": None, "count": count}


def build_note_search_result(result: NoteSearchResult) -> NoteSearchResultDto:
    return NoteSearchResultDto(
        total=result.total,
        notes=[
            NoteDto(
                id=note.id,
                noteTypeId=note.mid,
                fields=dict(note.items()),
                tags=list(note.tags),
                cards=[
                    NoteCardDto(
                        cardType=str(card.template()["name"]),
                        suspended=card.queue == QUEUE_TYPE_SUSPENDED,
                    )
                    for card in note.cards()
                ],
            )
            for note in result.notes
        ],
    )


def build_note_types_described(
    descriptions: list[NoteTypeDescription],
) -> NoteTypesDescribeResultDto:
    return NoteTypesDescribeResultDto(
        noteTypes=[
            NoteTypeDescriptionDto(
                id=d.note_type["id"],
                name=d.note_type["name"],
                fields=[field["name"] for field in d.note_type["flds"]],
                templates=[
                    NoteTemplateDto(
                        name=template["name"],
                        front=template["qfmt"],
                        back=template["afmt"],
                    )
                    for template in d.note_type["tmpls"]
                ],
                css=d.note_type["css"],
                noteCount=d.note_count,
            )
            for d in descriptions
        ]
    )


def _smart_field_dto(field: SmartField) -> SmartFieldDto:
    settings = field.settings
    if isinstance(settings, ChatSmartFieldSettings):
        return ChatSmartFieldDto(
            id=field.id,
            noteTypeId=field.note_type_id,
            deckId=field.deck_id,
            targetFieldName=field.target_field_name,
            fieldType="chat",
            enabled=field.enabled,
            settings=ChatSmartFieldSettingsDto(
                promptText=settings.prompt_text,
                provider=settings.provider,
                model=settings.model,
                reasoningLevel=settings.reasoning_level,
                webSearchEnabled=settings.web_search_enabled,
                usesDefaultGenerationSettings=settings.uses_default_generation_settings,
                stripHtml=settings.strip_html,
            ),
        )
    if isinstance(settings, TTSSmartFieldSettings):
        return TTSSmartFieldDto(
            id=field.id,
            noteTypeId=field.note_type_id,
            deckId=field.deck_id,
            targetFieldName=field.target_field_name,
            fieldType="tts",
            enabled=field.enabled,
            settings=TTSSmartFieldSettingsDto(
                sourceFieldName=settings.source_field_name,
                provider=settings.provider,
                model=settings.model,
                voiceId=settings.voice_id,
                usesDefaultGenerationSettings=settings.uses_default_generation_settings,
            ),
        )
    return ImageSmartFieldDto(
        id=field.id,
        noteTypeId=field.note_type_id,
        deckId=field.deck_id,
        targetFieldName=field.target_field_name,
        fieldType="image",
        enabled=field.enabled,
        settings=ImageSmartFieldSettingsDto(
            promptText=settings.prompt_text,
            provider=settings.provider,
            model=settings.model,
            usesDefaultGenerationSettings=settings.uses_default_generation_settings,
            stripHtml=settings.strip_html,
        ),
    )
