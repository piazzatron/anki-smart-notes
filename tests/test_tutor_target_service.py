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
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, cast
from unittest.mock import MagicMock

import pytest
from anki.cards import Card
from anki.decks import DeckId
from aqt.editor import Editor, EditorMode

from src.constants import GLOBAL_DECK_ID
from src.models.smart_fields import (
    ChatSmartFieldSettings,
    SmartFieldCreate,
    TTSSmartFieldSettings,
)
from src.services import tutor_target_service as target_module
from src.services.smart_field_service import smart_field_service
from src.services.tutor_journal import TutorJournal
from src.services.tutor_target_service import TutorTargetService
from src.web import dto
from tests.fixtures import (
    NOTE_TYPE_ID,
    NOTE_TYPE_NAME,
    MockCard,
    MockNote,
    use_temp_sqlite,
)

if TYPE_CHECKING:
    from pathlib import Path

    from src.web.dto.models import CardTitleDto, TutorTargetDto


@pytest.fixture(autouse=True)
def sqlite_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migrated_database: Path
) -> None:
    # Field updates look up the Smart Fields that read the field to regenerate them.
    use_temp_sqlite(monkeypatch, tmp_path)
    monkeypatch.setattr(smart_field_service, "_get_profile_name", lambda: "__test__")
    shutil.copy(migrated_database, tmp_path / "smart_notes.sqlite3")


class ImmediateCollectionOp:
    def __init__(self, before_success: Callable[[], None] | None = None) -> None:
        self._before_success = before_success
        self._success: Callable[[object], None] | None = None

    def success(self, callback: Callable[[object], None]) -> ImmediateCollectionOp:
        self._success = callback
        return self

    def failure(self, _callback: Callable[[Exception], None]) -> ImmediateCollectionOp:
        return self

    def run_in_background(self) -> None:
        if self._before_success is not None:
            self._before_success()
        assert self._success is not None
        self._success(SimpleNamespace())


class FakeSignal:
    def connect(self, _callback: Callable[..., None]) -> None:
        pass


class FakeDecks:
    def all_names_and_ids(
        self, skip_empty_default: bool = False
    ) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(name="Default", id=1),
            SimpleNamespace(name="Study", id=7),
        ]

    def name_if_exists(self, deck_id: int) -> str | None:
        return "Study" if deck_id == 7 else None


class TutorMockNote(MockNote):
    def __init__(self, data: dict[str, Any], *, note_id: int) -> None:
        super().__init__(data, note_id=note_id)
        self.tags: list[str] = []
        self.generated_card_ids: list[int] = []

    def card_ids(self) -> list[int]:
        return self.generated_card_ids


class FakeEditor:
    def __init__(self, note: TutorMockNote, mode: EditorMode) -> None:
        self.note = note
        self.editorMode = mode
        self.card = MockCard(id=99, did=7, note=note)
        self.parentWindow = SimpleNamespace(
            destroyed=FakeSignal(),
            isActiveWindow=lambda: False,
            isVisible=lambda: True,
            deck_chooser=SimpleNamespace(selected_deck_id=7),
        )
        self.reloads = 0

    def call_after_note_saved(
        self, callback: Callable[[], None], keepFocus: bool = False
    ) -> None:
        callback()

    def loadNoteKeepingFocus(self) -> None:
        self.reloads += 1


def fake_main_window(collection: Any) -> Any:
    return SimpleNamespace(
        col=collection,
        taskman=SimpleNamespace(run_on_main=lambda callback: callback()),
    )


@pytest.mark.asyncio
async def test_review_update_is_undoable_and_returns_previous_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "Question", "Back": "Old answer"}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    collection = SimpleNamespace(get_card=lambda _card_id: card)
    monkeypatch.setattr(target_module, "mw", fake_main_window(collection))
    update_note = MagicMock(return_value=ImmediateCollectionOp())
    monkeypatch.setattr(target_module, "update_note", update_note)

    service = TutorTargetService()
    result = await service.update_field(
        dto.parse_tutor_update_field(
            {
                "target": {"mode": "review", "cardId": 99},
                "fieldName": "Back",
                "newValue": "New answer",
            }
        )
    )

    assert note["Back"] == "New answer"
    assert result == {
        "status": "updated",
        "fieldName": "Back",
        "previousValue": "Old answer",
        "value": "New answer",
        # No Smart Field reads Back, so nothing regenerates.
        "regenerating": [],
    }
    update_note.assert_called_once()


@pytest.mark.parametrize("reviewer_state", ["question", "answer"])
def test_reviewer_target_describes_the_card_being_asked(
    monkeypatch: pytest.MonkeyPatch, reviewer_state: str
) -> None:
    note = TutorMockNote(
        {
            "Word": "<b>食べる</b>",
            "Audio": "[sound:taberu.mp3]",
            "Notes": "",
            "Meaning": "to eat<br>to consume",
        },
        note_id=42,
    )
    card = MockCard(
        id=99,
        did=7,
        note=note,
        question="<style>.card {}</style>Reading of 食べる? [anki:play:q:0]",
        template_name="Recognition",
    )
    window = fake_main_window(SimpleNamespace(decks=FakeDecks()))
    window.reviewer = SimpleNamespace(state=reviewer_state)
    monkeypatch.setattr(target_module, "mw", window)
    bus = MagicMock()
    monkeypatch.setattr(target_module, "event_bus", bus)

    TutorTargetService().activate_reviewer(cast(Card, card))

    target = bus.publish.call_args.args[0].payload["target"]
    # Empty and media-only fields carry nothing the tutor can use.
    assert target["fields"] == [
        {"name": "Word", "value": "食べる"},
        {"name": "Meaning", "value": "to eat\nto consume"},
    ]
    assert target["fieldNames"] == ["Word", "Audio", "Notes", "Meaning"]
    assert target["question"] == "Reading of 食べる?"
    assert target["cardType"] == "Recognition"
    assert target["answerShown"] is (reviewer_state == "answer")


VOCAB = {
    "Word": "<b>食べる</b>",
    "Example": "",
    "Hint": "taberu",
    "Meaning": "to eat<br>to consume",
}


@pytest.mark.parametrize(
    ("qfmt", "cloze", "expected"),
    [
        # Sections, click-to-reveal hints and empty fields aren't the prompt.
        (
            "{{#Hint}}{{hint:Hint}}{{/Hint}}{{Example}}<div>{{furigana:Word}}</div>",
            False,
            {"text": "食べる", "furigana": True},
        ),
        # A reversed card's prompt is the meaning, wherever the template puts it.
        (
            "<div class=small>{{Deck}}</div>{{ Meaning }}",
            False,
            {"text": "to eat\nto consume", "furigana": False},
        ),
        # An answer box asks for the field rather than showing it.
        (
            "{{type:Word}}{{Meaning}}",
            False,
            {"text": "to eat\nto consume", "furigana": False},
        ),
        ("{{Example}}", False, None),
        # A cloze field holds the answers, so its card has no prompt field.
        ("{{cloze:Word}}", True, None),
    ],
)
def test_a_reviewed_card_is_named_by_the_prompt_its_template_shows(
    qfmt: str, cloze: bool, expected: CardTitleDto | None
) -> None:
    note = MockNote(VOCAB, cloze=cloze)
    card = MockCard(note=note, qfmt=qfmt)

    target = dto.build_tutor_active_target(
        handle={"mode": "review", "cardId": 1},
        note=cast(Any, note),
        deck_id=None,
        deck_name="Vocab",
        card=cast(Card, card),
        answer_shown=False,
        smart_fields=[],
    )

    # With no prompt field (and here an empty question side), the deck names it.
    assert target["title"] == (
        {**expected, "text": " ".join(expected["text"].split())}
        if expected is not None
        else {"text": "Vocab", "furigana": False}
    )


@pytest.mark.parametrize(
    ("handle", "first_field", "question", "qfmt", "cloze", "deck_name", "expected"),
    [
        # Review names a card by the field its front shows, on one line.
        (
            {"mode": "review", "cardId": 42},
            "mitochondria",
            "Example sentence first<br>What powers the cell?",
            "{{furigana:Prompt}}",
            False,
            "Biology",
            {"text": "What powers the cell?", "furigana": True},
        ),
        # A cloze card by its question side's first line.
        (
            {"mode": "review", "cardId": 42},
            "mitochondria",
            "<div></div>The [...] makes ATP.<br>Extra",
            "{{cloze:Prompt}}",
            True,
            "Biology",
            {"text": "The [...] makes ATP.", "furigana": False},
        ),
        # Then the deck, then the note type, when the card shows no text.
        (
            {"mode": "review", "cardId": 42},
            "mitochondria",
            "",
            "{{cloze:Prompt}}",
            True,
            "Biology",
            {"text": "Biology", "furigana": False},
        ),
        (
            {"mode": "review", "cardId": 42},
            "mitochondria",
            "",
            "{{cloze:Prompt}}",
            True,
            None,
            {"text": NOTE_TYPE_NAME, "furigana": False},
        ),
        # Outside review there's nothing to spoil: the first field, on one line.
        (
            {"mode": "edit", "noteId": 7, "bufferId": "b1"},
            "mito<br>chondria",
            "Question",
            "{{Prompt}}",
            False,
            "Biology",
            {"text": "mito chondria", "furigana": False},
        ),
        (
            {"mode": "add", "bufferId": "b1"},
            "mitochondria",
            None,
            "",
            False,
            "Biology",
            {"text": "mitochondria", "furigana": False},
        ),
        (
            {"mode": "add", "bufferId": "b1"},
            "",
            None,
            "",
            False,
            "Biology",
            {"text": NOTE_TYPE_NAME, "furigana": False},
        ),
    ],
)
def test_target_title_names_the_card(
    handle: TutorTargetDto,
    first_field: str,
    question: str | None,
    qfmt: str,
    cloze: bool,
    deck_name: str | None,
    expected: CardTitleDto,
) -> None:
    note = MockNote(
        {"Word": first_field, "Prompt": "What powers<br>the cell?"}, cloze=cloze
    )
    card = (
        None if question is None else MockCard(note=note, question=question, qfmt=qfmt)
    )

    target = dto.build_tutor_active_target(
        handle=handle,
        note=cast(Any, note),
        deck_id=2,
        deck_name=deck_name,
        card=cast(Card, card),
        answer_shown=False,
        smart_fields=[],
    )

    assert target["title"] == expected


def test_target_lists_the_smart_fields_generation_uses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def chat_field(deck_id: int, prompt: str) -> SmartFieldCreate:
        return SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=DeckId(deck_id),
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text=prompt,
                provider="openai",
                model="gpt-6-luna",
                web_search_enabled=False,
            ),
        )

    smart_field_service.create_smart_field(chat_field(GLOBAL_DECK_ID, "{{Front}}"))
    # The deck's own Smart Field on Back beats the global one.
    smart_field_service.create_smart_field(chat_field(7, "{{Front}} and {{Extra}}"))
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Audio",
            enabled=False,
            settings=TTSSmartFieldSettings(
                source_field_name="Back",
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        )
    )
    note = TutorMockNote(
        {"Front": "dog", "Extra": "", "Back": "", "Audio": ""}, note_id=42
    )
    bus = review_window(monkeypatch)

    TutorTargetService().activate_reviewer(
        cast(Card, MockCard(id=99, did=7, note=note))
    )

    target = bus.publish.call_args.args[0].payload["target"]
    assert sorted(target["smartFields"], key=lambda field: field["field"]) == [
        {"field": "Audio", "kind": "voice", "reads": ["Back"], "automatic": False},
        {
            "field": "Back",
            "kind": "text",
            "reads": ["Front", "Extra"],
            "automatic": True,
        },
    ]


def review_window(
    monkeypatch: pytest.MonkeyPatch, *cards: MockCard, state: str = "question"
) -> MagicMock:
    """Anki's main window in review over `cards`, active; returns the event bus."""
    by_id = {card.id: card for card in cards}
    window = fake_main_window(
        SimpleNamespace(decks=FakeDecks(), get_card=lambda card_id: by_id[card_id])
    )
    window.reviewer = SimpleNamespace(state=state, card=cards[0] if cards else None)
    window.state = "review"
    window.isActiveWindow = lambda: True
    monkeypatch.setattr(target_module, "mw", window)
    bus = MagicMock()
    monkeypatch.setattr(target_module, "event_bus", bus)
    return bus


def encounter_ids(bus: MagicMock) -> list[str]:
    return [call.args[0].payload["encounterId"] for call in bus.publish.call_args_list]


def test_every_card_shown_in_review_is_a_new_encounter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = MockCard(id=1, did=7, note=TutorMockNote({"Front": "dog"}, note_id=10))
    second = MockCard(id=2, did=7, note=TutorMockNote({"Front": "cat"}, note_id=20))
    bus = review_window(monkeypatch, first, second)
    service = TutorTargetService()

    service.on_reviewer_card_changed(cast(Card, first), new_encounter=True)
    # The question drawn again (an edit to the card) is the same encounter.
    service.on_reviewer_card_changed(cast(Card, first), new_encounter=True)
    # The same card again once it's been answered, as after Again, isn't.
    service.on_card_answered(cast(Card, first), 1)
    service.on_reviewer_card_changed(cast(Card, first), new_encounter=True)
    cast(Any, target_module.mw).reviewer.state = "answer"
    service.on_reviewer_card_changed(cast(Card, first), new_encounter=False)
    service.on_reviewer_card_changed(cast(Card, second), new_encounter=True)

    ids = encounter_ids(bus)
    assert len(ids) == 4
    assert len(set(ids)) == 3
    # Revealing the answer stays in the encounter, with the target updated.
    assert ids[2] == ids[1]
    assert bus.publish.call_args_list[2].args[0].payload["target"]["answerShown"]


def test_an_unchanged_target_is_not_republished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = MockCard(id=1, did=7, note=TutorMockNote({"Front": "dog"}, note_id=10))
    bus = review_window(monkeypatch, card)
    service = TutorTargetService()
    main_window_widget = SimpleNamespace(window=lambda: target_module.mw)

    service.activate_reviewer(cast(Card, card))
    service.on_focus_changed(cast(Any, main_window_widget))
    service.activate_reviewer(cast(Card, card))

    assert bus.publish.call_count == 1


def test_an_edit_to_the_same_buffer_is_republished_in_its_encounter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "", "Back": ""}, note_id=0)
    editor = FakeEditor(note, EditorMode.ADD_CARDS)
    bus = review_window(monkeypatch)
    service = TutorTargetService()

    service.activate_editor(cast(Editor, editor))
    note["Front"] = "dog"
    service.refresh()

    first, second = (call.args[0].payload for call in bus.publish.call_args_list)
    assert second["encounterId"] == first["encounterId"]
    assert second["target"]["title"] == {"text": "dog", "furigana": False}
    # A new note in the same editor is a new buffer, and a new encounter.
    editor.note = TutorMockNote({"Front": "", "Back": ""}, note_id=0)
    service.on_editor_loaded(cast(Editor, editor))
    service.activate_editor(cast(Editor, editor))
    assert encounter_ids(bus)[-1] != first["encounterId"]


def test_the_plugin_journals_review_events_into_the_cards_encounter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "dog", "Back": "Hund"}, note_id=10)
    card = MockCard(id=99, did=7, note=note, question="dog", qfmt="{{Front}}")
    review_window(monkeypatch, card)
    journal = TutorJournal()
    monkeypatch.setattr(target_module, "tutor_journal", journal)
    service = TutorTargetService()

    service.on_reviewer_card_changed(cast(Card, card), new_encounter=True)
    encounter_id = service.current_target_event["encounterId"]
    service._on_fields_generated(cast(Any, note), ["Back"])  # pyright: ignore[reportPrivateUsage]
    service.on_card_answered(cast(Card, card), 3)

    records = journal.history(limit=10, cursor=None)["records"]
    assert [record["message"] for record in records] == [
        {"type": "fields_generated", "fields": ["Back"]},
        {"type": "card_answered", "ease": 3},
    ]
    assert {
        (
            record["sessionId"],
            record["cardId"],
            record["deckId"],
            record["noteTypeId"],
            record["title"]["text"] if record["title"] else None,
        )
        for record in records
    } == {(encounter_id, 99, 7, NOTE_TYPE_ID, "dog")}


def test_appended_messages_get_their_encounters_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = MockCard(
        id=99,
        did=7,
        note=TutorMockNote({"Front": "dog"}, note_id=10),
        qfmt="{{Front}}",
    )
    review_window(monkeypatch, card)
    journal = TutorJournal()
    monkeypatch.setattr(target_module, "tutor_journal", journal)
    service = TutorTargetService()
    service.activate_reviewer(cast(Card, card))
    message = {"role": "user", "content": "Explain this card"}

    record = service.journal(service.current_target_event["encounterId"], message)
    unknown = service.journal("not-an-encounter", message)

    assert (record["title"], record["cardId"], record["deckId"]) == (
        {"text": "dog", "furigana": False},
        99,
        7,
    )
    assert record["noteTypeId"] == NOTE_TYPE_ID
    assert record["message"] == message
    assert (
        unknown["title"],
        unknown["cardId"],
        unknown["deckId"],
        unknown["noteTypeId"],
    ) == (None, None, None, None)


def test_the_web_search_note_goes_on_the_first_search_card_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services import settings_service

    config = SimpleNamespace(did_see_tutor_web_search_note=False)
    monkeypatch.setattr(target_module, "config", config)
    monkeypatch.setattr(settings_service, "config", config)
    journal = TutorJournal()
    monkeypatch.setattr(target_module, "tutor_journal", journal)
    service = TutorTargetService()

    service.offer_web_search_note("encounter", "call_1")
    service.offer_web_search_note("encounter", "call_2")

    records = journal.history(limit=10, cursor=None)["records"]
    assert [record["message"] for record in records] == [
        {"type": "web_search_note", "callId": "call_1"}
    ]
    assert config.did_see_tutor_web_search_note is True


def test_editing_mid_review_keeps_the_tutor_on_the_reviewed_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reversed card: its front asks Back, so Front, the note's first field, is the answer.
    note = TutorMockNote({"Front": "dog", "Back": "perro"}, note_id=42)
    card = MockCard(id=1, did=7, note=note)
    bus = review_window(monkeypatch, card)
    service = TutorTargetService()
    service.activate_reviewer(cast(Card, card))

    service.activate_editor(cast(Editor, FakeEditor(note, EditorMode.EDIT_CURRENT)))

    assert bus.publish.call_count == 1
    target = service.current_target_event["target"]
    assert target is not None and target["handle"]["mode"] == "review"


def test_coming_back_from_an_edit_keeps_the_cards_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "dog", "Back": "perro"}, note_id=42)
    card = MockCard(id=1, did=7, note=note)
    bus = review_window(monkeypatch, card)
    service = TutorTargetService()
    service.on_reviewer_card_changed(cast(Card, card), new_encounter=True)

    # Edit opens over the review, saves, and the reviewer redraws the card.
    service.activate_editor(cast(Editor, FakeEditor(note, EditorMode.EDIT_CURRENT)))
    service.on_reviewer_card_changed(cast(Card, card), new_encounter=True)
    service.on_focus_changed(
        cast(Any, SimpleNamespace(window=lambda: target_module.mw))
    )

    assert len(set(encounter_ids(bus))) == 1


@pytest.mark.parametrize("in_tutor", [True, False])
def test_focus_inside_the_docked_tutor_keeps_the_target(
    monkeypatch: pytest.MonkeyPatch, in_tutor: bool
) -> None:
    from src.web import hook_adapters

    editor = FakeEditor(
        TutorMockNote({"Front": "dog", "Back": ""}, note_id=0),
        EditorMode.ADD_CARDS,
    )
    review_window(monkeypatch)
    cast(Any, target_module.mw).state = "deckBrowser"
    service = TutorTargetService()
    monkeypatch.setattr(hook_adapters, "tutor_target_service", service)
    service.activate_editor(cast(Editor, editor))
    # Docked, the tutor is part of the main window.
    tutor_widget = SimpleNamespace(window=lambda: target_module.mw)
    monkeypatch.setattr(
        hook_adapters.app_windows, "tutor_contains", lambda _widget: in_tutor
    )

    hook_adapters.on_focus_changed(None, cast(Any, tutor_widget))

    target = service.current_target_event["target"]
    if in_tutor:
        assert target is not None and target["handle"]["mode"] == "add"
    else:
        # Elsewhere in the main window, the Add window's card is let go.
        assert target is None


@pytest.mark.parametrize("browser_open", [True, False])
def test_the_main_window_keeps_an_open_browsers_card(
    monkeypatch: pytest.MonkeyPatch, browser_open: bool
) -> None:
    editor = FakeEditor(
        TutorMockNote({"Front": "dog", "Back": "perro"}, note_id=42),
        EditorMode.BROWSER,
    )
    review_window(monkeypatch)
    cast(Any, target_module.mw).state = "deckBrowser"
    service = TutorTargetService()
    service.activate_editor(cast(Editor, editor))
    editor.parentWindow.isVisible = lambda: browser_open

    service.on_focus_changed(
        cast(Any, SimpleNamespace(window=lambda: target_module.mw))
    )

    target = service.current_target_event["target"]
    if browser_open:
        assert target is not None and target["handle"]["mode"] == "edit"
    else:
        assert target is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "note_id", "status"),
    # Only the Add window leaves the commit to the user; Browser editors save an
    # existing note on every edit, so the tutor writes it undoably.
    [(EditorMode.ADD_CARDS, 0, "buffered"), (EditorMode.BROWSER, 42, "updated")],
)
async def test_editor_update_changes_the_bound_editor(
    monkeypatch: pytest.MonkeyPatch, mode: EditorMode, note_id: int, status: str
) -> None:
    note = TutorMockNote({"Front": "Question", "Back": "Old answer"}, note_id=note_id)
    editor = FakeEditor(note, mode)
    monkeypatch.setattr(
        target_module,
        "mw",
        fake_main_window(SimpleNamespace(decks=FakeDecks())),
    )
    update_note = MagicMock(return_value=ImmediateCollectionOp())
    monkeypatch.setattr(target_module, "update_note", update_note)

    service = TutorTargetService()
    service.register_editor(cast(Editor, editor))
    bus = MagicMock()
    monkeypatch.setattr(target_module, "event_bus", bus)
    service.activate_editor(cast(Editor, editor))
    published_target = bus.publish.call_args.args[0].payload["target"]
    handle = published_target["handle"]

    assert published_target["noteTypeName"] == note.note_type()["name"]
    assert published_target["deckName"] == "Study"

    result = await service.update_field(
        dto.parse_tutor_update_field(
            {
                "target": handle,
                "fieldName": "Back",
                "newValue": "Buffered answer",
            }
        )
    )

    assert note["Back"] == "Buffered answer"
    assert editor.reloads == 1
    assert result["status"] == status
    assert result["previousValue"] == "Old answer"
    assert result["regenerating"] == []
    assert update_note.called == (status == "updated")


@pytest.mark.asyncio
async def test_add_note_returns_the_generated_card_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "", "Back": ""}, note_id=0)
    note.generated_card_ids = [201, 202]
    models = SimpleNamespace(
        by_name=lambda name: {"id": 1, "name": name} if name == "Basic" else None,
        all=lambda: [{"id": 1, "name": "Basic"}],
    )
    collection = SimpleNamespace(
        decks=FakeDecks(),
        models=models,
        new_note=lambda _model: note,
    )
    monkeypatch.setattr(target_module, "mw", fake_main_window(collection))

    def mark_added() -> None:
        note.id = 101

    monkeypatch.setattr(
        target_module,
        "add_note",
        MagicMock(return_value=ImmediateCollectionOp(mark_added)),
    )

    service = TutorTargetService()
    result = await service.add_note(
        dto.parse_tutor_add_note(
            {
                "noteType": "Basic",
                "deck": "Default",
                "fields": {"Front": "Question", "Back": "Answer"},
                "tags": ["tutor-created"],
            }
        )
    )

    assert note["Front"] == "Question"
    assert note["Back"] == "Answer"
    assert note.tags == ["tutor-created"]
    assert result == {"noteId": 101, "cardIds": [201, 202], "cardCount": 2}


class SubDecks(FakeDecks):
    def all_names_and_ids(
        self, skip_empty_default: bool = False
    ) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(name="Default", id=1),
            SimpleNamespace(name="Japanese", id=2),
            SimpleNamespace(name="Japanese::Vocab", id=3),
            SimpleNamespace(name="Japanese::Grammar", id=4),
            SimpleNamespace(name="Spanish::Vocab", id=5),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deck", "deck_id", "error"),
    [
        ("Japanese::Vocab", 3, None),
        ("japanese::vocab", 3, None),
        ("Japanese", 2, None),
        # A short name that only one deck ends with is that deck.
        ("Grammar", 4, None),
        # Two decks end in Vocab, so the short name is refused, not guessed.
        (
            "Vocab",
            None,
            "Ambiguous deck: Vocab could be Japanese::Vocab, Spanish::Vocab",
        ),
        # A deck that doesn't exist is refused rather than created.
        ("Kanji", None, "Unknown deck: Kanji. Valid decks: Default, Japanese, "),
    ],
)
async def test_add_note_resolves_subdecks_by_full_or_unique_short_name(
    monkeypatch: pytest.MonkeyPatch, deck: str, deck_id: int | None, error: str | None
) -> None:
    note = TutorMockNote({"Front": ""}, note_id=0)
    collection = SimpleNamespace(
        decks=SubDecks(),
        models=SimpleNamespace(by_name=lambda name: {"id": 1, "name": name}),
        new_note=lambda _model: note,
    )
    monkeypatch.setattr(target_module, "mw", fake_main_window(collection))
    add_note = MagicMock(return_value=ImmediateCollectionOp(lambda: None))
    monkeypatch.setattr(target_module, "add_note", add_note)

    request = dto.parse_tutor_add_note(
        {"noteType": "Basic", "deck": deck, "fields": {"Front": "犬"}}
    )
    if error is None:
        await TutorTargetService().add_note(request)
        assert add_note.call_args.kwargs["target_deck_id"] == deck_id
    else:
        with pytest.raises(ValueError, match=re.escape(error)):
            await TutorTargetService().add_note(request)
        add_note.assert_not_called()


@pytest.mark.asyncio
async def test_list_decks_gives_full_subdeck_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        target_module, "mw", fake_main_window(SimpleNamespace(decks=SubDecks()))
    )

    assert await TutorTargetService().list_decks() == {
        "decks": [
            "Default",
            "Japanese",
            "Japanese::Grammar",
            "Japanese::Vocab",
            "Spanish::Vocab",
        ]
    }


@pytest.mark.parametrize(
    ("clicked", "handed_back"),
    [(False, True), (True, False)],
)
def test_a_redraw_that_takes_focus_from_the_docked_tutor_gives_it_back(
    monkeypatch: pytest.MonkeyPatch, clicked: bool, handed_back: bool
) -> None:
    from aqt.qt import Qt

    from src.web import hook_adapters

    # Docked, the tutor and the reviewer share the main window.
    main_window = object()
    tutor = SimpleNamespace(window=lambda: main_window)
    reviewer = SimpleNamespace(window=lambda: main_window)
    monkeypatch.setattr(
        hook_adapters.app_windows, "tutor_contains", lambda widget: widget is tutor
    )
    focused: list[bool] = []
    monkeypatch.setattr(
        hook_adapters.app_windows, "focus_tutor", lambda: focused.append(True)
    )
    monkeypatch.setattr(
        hook_adapters.QTimer, "singleShot", lambda _ms, callback: callback()
    )
    # A click moves focus with a button down; Anki's redraw doesn't.
    monkeypatch.setattr(
        hook_adapters.QApplication,
        "mouseButtons",
        lambda: Qt.MouseButton.LeftButton if clicked else Qt.MouseButton.NoButton,
    )
    monkeypatch.setattr(hook_adapters, "tutor_target_service", MagicMock())

    hook_adapters.on_focus_changed(cast(Any, tutor), cast(Any, reviewer))

    assert focused == ([True] if handed_back else [])


def chain_smart_fields() -> None:
    """Example reads Word; Processed and Image read Example; TTS reads Processed;
    Meaning reads Word."""

    def chat(target: str, prompt: str) -> SmartFieldCreate:
        return SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name=target,
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text=prompt,
                provider="openai",
                model="gpt-6-luna",
                web_search_enabled=False,
            ),
        )

    for target, prompt in [
        ("Example", "{{Word}}"),
        ("Processed", "{{Example}}"),
        ("Image", "{{Example}}"),
        ("Meaning", "{{Word}}"),
    ]:
        smart_field_service.create_smart_field(chat(target, prompt))
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="TTS",
            enabled=True,
            settings=TTSSmartFieldSettings(
                source_field_name="Processed",
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("example", "passes"),
    [
        # Regenerating a filled field regenerates what reads it in the same pass.
        ("例文", [("Example", None), ("Meaning", None)]),
        # A first fill doesn't, so what reads it goes after.
        ("", [("Example", None), (None, "Example"), ("Meaning", None)]),
    ],
)
async def test_regenerating_several_fields_generates_each_once(
    monkeypatch: pytest.MonkeyPatch,
    example: str,
    passes: list[tuple[str | None, str | None]],
) -> None:
    chain_smart_fields()
    note = TutorMockNote(
        {
            "Word": "到底",
            "Example": example,
            "Processed": "例",
            "TTS": "",
            "Image": "",
            "Meaning": "意味",
        },
        note_id=42,
    )
    review_window(monkeypatch, MockCard(id=99, did=7, note=note))
    monkeypatch.setattr("src.dag.get_fields", lambda _: note.fields())
    monkeypatch.setattr(target_module, "is_capacity_remaining_or_legacy", lambda: True)
    background: list[Callable[[], Any]] = []
    monkeypatch.setattr(
        target_module,
        "run_async_in_background_with_sentry",
        lambda run, _done, _fail: background.append(run),
    )
    calls: list[tuple[str | None, str | None]] = []

    async def process_note(
        _note: object,
        *,
        target_field: str | None = None,
        downstream_of: str | None = None,
        **_: object,
    ) -> bool:
        calls.append((target_field, downstream_of))
        return True

    service = TutorTargetService()
    service.set_processor(cast(Any, SimpleNamespace(process_note=process_note)))

    result = await service.regenerate_fields(
        dto.parse_tutor_regenerate_fields(
            {
                "target": {"mode": "review", "cardId": 99},
                # What the tutor asked for: Example and every field it feeds.
                "fieldNames": ["Example", "Processed", "TTS", "Image", "Meaning"],
            }
        )
    )
    await background[0]()

    assert sorted(result["regenerating"]) == [
        "Example",
        "Image",
        "Meaning",
        "Processed",
        "TTS",
    ]
    assert calls == passes


@pytest.fixture
def suspend_collection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A real collection behind the tutor, whose suspend changes apply at once."""
    from anki.collection import Collection

    col = Collection(str(tmp_path / "collection.anki2"))
    monkeypatch.setattr(target_module, "mw", fake_main_window(col))
    monkeypatch.setattr(target_module, "_reactivate_after_progress", lambda _: None)

    def immediate(change: Callable[[Any], object]) -> Callable[..., Any]:
        def op(*, parent: object, card_ids: list[int]) -> ImmediateCollectionOp:
            return ImmediateCollectionOp(lambda: None if change(card_ids) else None)

        return op

    monkeypatch.setattr(
        target_module, "suspend_cards", immediate(col.sched.suspend_cards)
    )
    monkeypatch.setattr(
        target_module, "unsuspend_cards", immediate(col.sched.unsuspend_cards)
    )
    yield col
    col.close()


def reversed_note(col: Any, front: str) -> Any:
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"] = front
    # Card 2 is the reverse, which needs a Back.
    note["Back"] = "meaning"
    col.add_note(note, col.decks.id("Default"))
    return note


def suspended_card_types(col: Any, note: Any) -> list[str]:
    return [
        card.template()["name"]
        for card in col.get_note(note.id).cards()
        if card.queue == -1
    ]


@pytest.mark.asyncio
async def test_set_suspended_changes_one_card_type_or_the_whole_note_only(
    suspend_collection: Any,
) -> None:
    col = suspend_collection
    note = reversed_note(col, "慣れる")
    other = reversed_note(col, "到底")
    col.sched.suspend_cards([*note.card_ids(), *other.card_ids()])
    service = TutorTargetService()

    result = await service.set_suspended(
        dto.parse_tutor_set_suspended(
            {"noteId": note.id, "suspended": False, "cardType": "card 2"}
        )
    )

    assert result == {"noteId": note.id, "suspended": False, "cardTypes": ["Card 2"]}
    assert suspended_card_types(col, note) == ["Card 1"]

    await service.set_suspended(
        dto.parse_tutor_set_suspended({"noteId": note.id, "suspended": False})
    )

    assert suspended_card_types(col, note) == []
    # Another note's cards never change.
    assert suspended_card_types(col, other) == ["Card 1", "Card 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (
            {"cardType": "Card 3"},
            "has no card type Card 3. Its card types: Card 1, Card 2",
        ),
        ({"noteId": 123456}, "No note with id 123456"),
    ],
)
async def test_set_suspended_says_what_it_could_not_find(
    suspend_collection: Any, payload: dict[str, Any], error: str
) -> None:
    note = reversed_note(suspend_collection, "慣れる")

    with pytest.raises(ValueError, match=error):
        await TutorTargetService().set_suspended(
            dto.parse_tutor_set_suspended(
                {"noteId": note.id, "suspended": True, **payload}
            )
        )

    assert suspended_card_types(suspend_collection, note) == []
