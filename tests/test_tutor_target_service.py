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
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, cast
from unittest.mock import MagicMock

import pytest
from anki.cards import Card
from anki.decks import DeckId
from anki.errors import NotFoundError
from aqt.editor import Editor, EditorMode

from src.api_client import OutOfCreditsError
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
    def __init__(self, before_success: Callable[[], object] | None = None) -> None:
        self._before_success = before_success
        self._success: Callable[[object], None] | None = None

    def success(self, callback: Callable[[object], None]) -> ImmediateCollectionOp:
        self._success = callback
        return self

    def failure(self, _callback: Callable[[Exception], None]) -> ImmediateCollectionOp:
        return self

    def run_in_background(self) -> None:
        # What the collection call returned, as Anki's op hands it to success.
        changes = self._before_success() if self._before_success else None
        assert self._success is not None
        self._success(SimpleNamespace() if changes is None else changes)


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

    def fields_check(self) -> int:
        # Anki's NoteFieldsCheckResult.NORMAL: not a duplicate.
        return 0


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


@pytest.mark.parametrize(
    ("current", "old_text", "new_text", "expected"),
    [
        # Only the matched span changes: the image and audio around it stay.
        (
            'Mitochondria <img src="cell.jpg"> make ATP[sound:atp.mp3]',
            "make ATP",
            "make most ATP",
            'Mitochondria <img src="cell.jpg"> make most ATP[sound:atp.mp3]',
        ),
        # An empty oldText appends, on a line of its own after what's there.
        (
            '<img src="cell.jpg">',
            "",
            "Powerhouse",
            '<img src="cell.jpg"><br>Powerhouse',
        ),
        ("", "", "Powerhouse", "Powerhouse"),
    ],
)
def test_edited_field_changes_only_the_span_it_names(
    current: str, old_text: str, new_text: str, expected: str
) -> None:
    assert target_module.edited_field(current, old_text, new_text) == expected


@pytest.mark.parametrize("old_text", ["nucleus", "ATP"])
def test_edited_field_refuses_text_that_isnt_there_exactly_once(old_text: str) -> None:
    current = 'ATP in, <img src="cell.jpg"> ATP out'
    # The error carries the field's HTML, so the model can retry in one step.
    with pytest.raises(ValueError, match=re.escape(current)):
        target_module.edited_field(current, old_text, "glucose")


@pytest.mark.asyncio
async def test_review_edit_writes_only_a_matched_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = 'Make ATP <img src="cell.jpg">[sound:atp.mp3]'
    note = TutorMockNote({"Front": "Mitochondria", "Extra": original}, note_id=42)
    card = MockCard(id=99, did=7, note=note)
    collection = SimpleNamespace(get_card=lambda _card_id: card)
    monkeypatch.setattr(target_module, "mw", fake_main_window(collection))
    update_note = MagicMock(return_value=ImmediateCollectionOp())
    monkeypatch.setattr(target_module, "update_note", update_note)
    service = TutorTargetService()

    def edit(old_text: str, new_text: str) -> Any:
        return service.edit_field(
            dto.parse_tutor_edit_field(
                {
                    "target": {"mode": "review", "cardId": 99},
                    "fieldName": "Extra",
                    "oldText": old_text,
                    "newText": new_text,
                }
            )
        )

    with pytest.raises(ValueError, match="isn't in the field"):
        await edit("Make NADH", "Make GTP")
    assert note["Extra"] == original
    update_note.assert_not_called()

    result = await edit("", "The cell's powerhouse")

    assert result == {
        "status": "updated",
        "fieldName": "Extra",
        "previousValue": original,
        "value": f"{original}<br>The cell's powerhouse",
        "regenerating": [],
    }
    assert note["Extra"] == result["value"]
    update_note.assert_called_once()


@pytest.mark.parametrize("reviewer_state", ["question", "answer"])
def test_reviewer_target_describes_the_card_being_asked(
    monkeypatch: pytest.MonkeyPatch, reviewer_state: str
) -> None:
    note = TutorMockNote(
        {
            "Word": "<b>食べる</b>",
            "Audio": "[sound:taberu.mp3]",
            "Picture": '<img class="big" src="eat.jpg">',
            "Notes": "",
            "Meaning": "to eat<br>to consume",
            "Example": "<ruby>親<rt>しん</rt></ruby><ruby>友<rt>ゆう</rt></ruby>と食べる",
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
    # Media shows as markers, so an edit knows to keep it; empty fields are left out.
    assert target["fields"] == [
        {"name": "Word", "value": "食べる"},
        {"name": "Audio", "value": "[audio: taberu.mp3]"},
        {"name": "Picture", "value": "[image: eat.jpg]"},
        {"name": "Meaning", "value": "to eat\nto consume"},
        {"name": "Example", "value": "親[しん] 友[ゆう]と食べる"},
    ]
    assert target["fieldNames"] == [
        "Word",
        "Audio",
        "Picture",
        "Notes",
        "Meaning",
        "Example",
    ]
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
        # Ruby furigana stays out of plain titles, which would show its brackets.
        (
            {"mode": "add", "bufferId": "b1"},
            "<ruby>親<rt>しん</rt></ruby>友",
            None,
            "",
            False,
            "Biology",
            {"text": "親しん友", "furigana": False},
        ),
        (
            {"mode": "review", "cardId": 42},
            "mitochondria",
            "<ruby>親<rt>しん</rt></ruby>友 [...]",
            "{{cloze:Prompt}}",
            True,
            "Biology",
            {"text": "親しん友 [...]", "furigana": False},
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
        {
            "field": "Audio",
            "kind": "voice",
            "reads": ["Back"],
            "prompt": None,
            "allDecks": True,
            "automatic": False,
        },
        {
            "field": "Back",
            "kind": "text",
            "reads": ["Front", "Extra"],
            # The tutor edits a prompt by a span of it, so it needs the whole text.
            "prompt": "{{Front}} and {{Extra}}",
            # The model edits this deck's own one, not the all-decks one it hides.
            "allDecks": False,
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


@pytest.mark.parametrize("focused", ["browser", "reviewer", "docked tutor"])
def test_a_note_type_deleted_under_the_target_clears_it(
    monkeypatch: pytest.MonkeyPatch, focused: str
) -> None:
    from src.web import hook_adapters

    note = TutorMockNote({"Front": "dog", "Back": "perro"}, note_id=42)
    card = MockCard(id=1, did=7, note=note)
    editor = FakeEditor(note, EditorMode.BROWSER)
    review_window(monkeypatch, card)
    window = cast(Any, target_module.mw)
    service = TutorTargetService()
    monkeypatch.setattr(hook_adapters, "tutor_target_service", service)
    monkeypatch.setattr(
        hook_adapters.app_windows,
        "tutor_contains",
        lambda _widget: focused == "docked tutor",
    )
    if focused == "browser":
        window.state = "deckBrowser"
        service.activate_editor(cast(Editor, editor))
    else:
        window.reviewer.card = card
        service.activate_reviewer(cast(Card, card))
    assert service.current_target_event["target"] is not None

    # Its cards go with it, but the editor and the reviewer still hold theirs.
    def no_such_card(_card_id: int) -> None:
        raise NotFoundError("No such card", None, None, None)

    monkeypatch.setattr(note, "note_type", lambda: None)
    monkeypatch.setattr(window.col, "get_card", no_such_card)
    focused_window = editor.parentWindow if focused == "browser" else window
    hook_adapters.on_focus_changed(
        None, cast(Any, SimpleNamespace(window=lambda: focused_window))
    )

    assert service.current_target_event["target"] is None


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
        lambda run, _done, _fail, **_: background.append(run),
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


@pytest.mark.asyncio
async def test_regenerating_another_notes_fields_uses_its_deck_and_returns_old_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain_smart_fields()
    open_note = TutorMockNote({"Word": "猫"}, note_id=1)
    other = TutorMockNote(
        {
            "Word": "到底",
            "Example": '<img src="old.png">',
            "Processed": "",
            "TTS": "",
            "Image": "",
            "Meaning": "",
        },
        note_id=42,
    )
    other.generated_card_ids = [5]
    cards = {99: MockCard(id=99, did=1, note=open_note), 5: MockCard(id=5, did=7)}
    monkeypatch.setattr(
        target_module,
        "mw",
        fake_main_window(
            SimpleNamespace(get_card=cards.__getitem__, get_note=lambda _id: other)
        ),
    )
    monkeypatch.setattr("src.dag.get_fields", lambda _: other.fields())
    monkeypatch.setattr(target_module, "is_capacity_remaining_or_legacy", lambda: True)
    background: list[Callable[[], Any]] = []
    monkeypatch.setattr(
        target_module,
        "run_async_in_background_with_sentry",
        lambda run, _done, _fail, **_: background.append(run),
    )
    processed: list[tuple[object, int]] = []

    async def process_note(note: object, *, deck_id: int, **_: object) -> bool:
        processed.append((note, deck_id))
        return True

    service = TutorTargetService()
    service.set_processor(cast(Any, SimpleNamespace(process_note=process_note)))

    result = await service.regenerate_fields(
        dto.parse_tutor_regenerate_fields(
            {
                "target": {"mode": "review", "cardId": 99},
                "fieldNames": ["Example"],
                "noteId": 42,
            }
        )
    )
    await background[0]()

    # The old values are taken before anything regenerates, so the tutor can
    # put the old image back.
    assert result["previousValues"] == {
        "Example": '<img src="old.png">',
        "Processed": "",
        "Image": "",
        "TTS": "",
    }
    # That note, with the Smart Fields of its first card's deck.
    assert processed == [(other, 7)]


@pytest.mark.asyncio
async def test_regenerating_another_note_reloads_an_editor_showing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain_smart_fields()
    open_note = TutorMockNote({"Word": "猫"}, note_id=1)
    fields = {
        "Word": "到底",
        "Example": "old",
        "Processed": "",
        "TTS": "",
        "Image": "",
        "Meaning": "",
    }
    other = TutorMockNote(fields, note_id=42)
    other.generated_card_ids = [5]
    # The Browser shows the same note through its own copy.
    shown = TutorMockNote(dict(fields), note_id=42)
    loads: list[int] = []
    shown.load = lambda: loads.append(1)  # type: ignore[method-assign]
    browser = FakeEditor(shown, EditorMode.BROWSER)
    cards = {99: MockCard(id=99, did=1, note=open_note), 5: MockCard(id=5, did=7)}
    main_window = fake_main_window(
        SimpleNamespace(get_card=cards.__getitem__, get_note=lambda _id: other)
    )
    main_window.state = "deckBrowser"
    monkeypatch.setattr(target_module, "mw", main_window)
    monkeypatch.setattr("src.dag.get_fields", lambda _: other.fields())
    monkeypatch.setattr(target_module, "is_capacity_remaining_or_legacy", lambda: True)
    background: list[Callable[[], Any]] = []
    monkeypatch.setattr(
        target_module,
        "run_async_in_background_with_sentry",
        lambda run, _done, _fail, **_: background.append(run),
    )

    async def process_note(
        _note: object, *, on_field_update: Callable[[], None], **_: object
    ) -> bool:
        on_field_update()
        return True

    service = TutorTargetService()
    service.register_editor(cast(Editor, browser))
    service.set_processor(cast(Any, SimpleNamespace(process_note=process_note)))

    await service.regenerate_fields(
        dto.parse_tutor_regenerate_fields(
            {
                "target": {"mode": "review", "cardId": 99},
                "fieldNames": ["Example"],
                "noteId": 42,
            }
        )
    )
    await background[0]()

    # Left as it was, the Browser would save its old values over the new ones.
    assert loads and browser.reloads == len(loads)


def regeneration_setup(
    monkeypatch: pytest.MonkeyPatch,
    process_note: Callable[..., Any],
    *,
    capacity: bool = True,
) -> tuple[TutorTargetService, TutorMockNote, list[tuple[Any, Any, Any]]]:
    """A reviewed card on the chain of Smart Fields, whose background runs wait
    in the returned list as (run, done, fail)."""
    chain_smart_fields()
    note = TutorMockNote(
        {
            "Word": "到底",
            "Example": "例文",
            "Processed": "例",
            "TTS": "",
            "Image": "",
            "Meaning": "意味",
        },
        note_id=42,
    )
    review_window(monkeypatch, MockCard(id=99, did=7, note=note))
    monkeypatch.setattr("src.dag.get_fields", lambda _: note.fields())
    monkeypatch.setattr(
        target_module, "is_capacity_remaining_or_legacy", lambda: capacity
    )
    monkeypatch.setattr(
        target_module, "update_note", MagicMock(return_value=ImmediateCollectionOp())
    )
    background: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        target_module,
        "run_async_in_background_with_sentry",
        lambda run, done, fail, **_: background.append((run, done, fail)),
    )
    monkeypatch.setattr(target_module, "tutor_journal", TutorJournal())
    service = TutorTargetService()
    service.set_processor(cast(Any, SimpleNamespace(process_note=process_note)))
    return service, note, background


REVIEW_TARGET: TutorTargetDto = {"mode": "review", "cardId": 99}


@pytest.mark.asyncio
async def test_a_failed_regeneration_is_journaled_with_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def process_note(note: Any, **_: object) -> bool:
        raise OutOfCreditsError()

    service, _note, background = regeneration_setup(monkeypatch, process_note)
    refreshes: list[str] = []
    monkeypatch.setattr(
        "src.generation_access.refresh_account_quietly",
        lambda: refreshes.append("quiet"),
    )
    monkeypatch.setattr(
        "src.generation_access.refresh_account_after_generation_rejected",
        lambda: refreshes.append("opens Smart Notes"),
    )

    await service.regenerate_fields(
        dto.parse_tutor_regenerate_fields(
            {"target": REVIEW_TARGET, "fieldNames": ["Meaning"]}
        )
    )
    run, _done, fail = background[0]
    with pytest.raises(OutOfCreditsError) as failure:
        await run()
    fail(failure.value)

    records = target_module.tutor_journal.history(limit=10, cursor=None)["records"]
    assert [record["message"] for record in records] == [
        {"type": "fields_failed", "fields": ["Meaning"], "code": "out_of_credits"}
    ]
    # The tutor's panel follows the account, refreshed without opening the
    # main window as the editor does.
    assert refreshes == ["quiet"]


@pytest.mark.asyncio
async def test_out_of_credits_is_said_rather_than_regenerating_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def process_note(*_: object, **__: object) -> bool:
        return True

    service, _note, background = regeneration_setup(
        monkeypatch, process_note, capacity=False
    )

    with pytest.raises(OutOfCreditsError):
        await service.regenerate_fields(
            dto.parse_tutor_regenerate_fields(
                {"target": REVIEW_TARGET, "fieldNames": ["Meaning"]}
            )
        )
    # The edit itself is saved; only what reads the field is skipped.
    result = await service.edit_field(
        dto.parse_tutor_edit_field(
            {
                "target": REVIEW_TARGET,
                "fieldName": "Word",
                "oldText": "到底",
                "newText": "到着",
            }
        )
    )

    assert result["value"] == "到着"
    assert result["regenerating"] == []
    assert result["regenerationSkipped"] == "out_of_credits"
    assert background == []


@pytest.mark.asyncio
async def test_smart_fields_that_wont_run_arent_listed_as_regenerating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def process_note(*_: object, **__: object) -> bool:
        return True

    service, _note, _background = regeneration_setup(monkeypatch, process_note)
    # Meaning only generates when asked.
    meaning = next(
        field
        for field in smart_field_service.get_all_smart_fields()
        if field.target_field_name == "Meaning"
    )
    smart_field_service.update_smart_field(replace(meaning, enabled=False))

    result = await service.edit_field(
        dto.parse_tutor_edit_field(
            {
                "target": REVIEW_TARGET,
                "fieldName": "Word",
                "oldText": "到底",
                "newText": "到着",
            }
        )
    )

    assert "Meaning" not in result["regenerating"]
    assert "Example" in result["regenerating"]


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


def test_the_tutor_stands_down_while_anki_replaces_the_addon_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from src import addon_files
    from src.database import connection
    from src.web import hook_adapters

    # Anki is replacing the add-on, so its database is gone.
    opened: list[str] = []

    def vanished_database() -> str:
        opened.append("database")
        return str(tmp_path / "replaced" / "smart_notes.sqlite3")

    monkeypatch.setattr(connection, "get_database_path", vanished_database)
    monkeypatch.setattr(addon_files, "changing", True)
    window = fake_main_window(SimpleNamespace(decks=FakeDecks()))
    window.isActiveWindow = lambda: True
    monkeypatch.setattr(target_module, "mw", window)
    monkeypatch.setattr(hook_adapters, "tutor_target_service", TutorTargetService())
    note = TutorMockNote({"Front": "Question", "Back": "Answer"}, note_id=42)
    editor = FakeEditor(note, EditorMode.ADD_CARDS)
    editor.parentWindow.isActiveWindow = lambda: True

    hook_adapters.on_editor_note_loaded(cast(Editor, editor))
    hook_adapters.on_reviewer_did_show_question(
        cast(Card, MockCard(id=99, did=7, note=note))
    )

    assert opened == []


@pytest.mark.asyncio
async def test_delete_notes_deletes_only_the_named_notes_and_undoes(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "remove_notes",
        lambda *, parent, note_ids: ImmediateCollectionOp(
            lambda: col.remove_notes(note_ids)
        ),
    )
    kept = reversed_note(col, "購入")
    doomed = [reversed_note(col, "<b>購</b>読"), reversed_note(col, "購買")]

    result = await TutorTargetService().delete_notes(None, [note.id for note in doomed])

    assert result == {
        "deleted": 2,
        "notes": [
            {"id": doomed[0].id, "text": "購読"},
            {"id": doomed[1].id, "text": "購買"},
        ],
    }
    assert col.find_notes("") == [kept.id]

    # Anki's Edit > Undo brings them back, cards and all.
    col.undo()
    assert sorted(col.find_notes("")) == sorted([kept.id, *(n.id for n in doomed)])
    assert col.card_count() == 6


@pytest.mark.asyncio
async def test_delete_notes_deletes_the_open_cards_note_or_nothing(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "remove_notes",
        lambda *, parent, note_ids: ImmediateCollectionOp(
            lambda: col.remove_notes(note_ids)
        ),
    )
    note = reversed_note(col, "購")
    other = reversed_note(col, "購入")
    service = TutorTargetService()

    # An unknown id refuses the whole delete.
    with pytest.raises(ValueError, match="No note with id 123456"):
        await service.delete_notes(None, [other.id, 123456])
    with pytest.raises(ValueError, match="No open card"):
        await service.delete_notes(None, None)
    # An empty list names no notes; it never falls back to the open card's.
    with pytest.raises(ValueError, match="noteIds is empty"):
        await service.delete_notes({"mode": "review", "cardId": note.card_ids()[0]}, [])
    assert len(col.find_notes("")) == 2

    open_card: TutorTargetDto = {"mode": "review", "cardId": note.card_ids()[0]}
    result = await service.delete_notes(open_card, None)

    assert result == {"deleted": 1, "notes": [{"id": note.id, "text": "購"}]}
    assert col.find_notes("") == [other.id]


@pytest.mark.asyncio
async def test_move_cards_moves_every_card_of_the_notes_and_undoes(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "set_card_deck",
        lambda *, parent, card_ids, deck_id: ImmediateCollectionOp(
            lambda: col.set_deck(card_ids, deck_id)
        ),
    )
    col.decks.id("Japanese::Vocab")
    col.decks.id("Spanish::Vocab")
    note = reversed_note(col, "購")
    other = reversed_note(col, "購入")

    def decks(n: Any) -> list[str]:
        return [col.decks.name(card.did) for card in col.get_note(n.id).cards()]

    # Ambiguous short names are refused, as create_note refuses them.
    with pytest.raises(ValueError, match="Ambiguous deck"):
        await TutorTargetService().move_cards(None, [note.id], "Vocab")

    result = await TutorTargetService().move_cards(None, [note.id], "japanese::vocab")

    assert result == {"deck": "Japanese::Vocab", "noteIds": [note.id], "cardCount": 2}
    assert decks(note) == ["Japanese::Vocab", "Japanese::Vocab"]
    assert decks(other) == ["Default", "Default"]

    col.undo()
    assert decks(note) == ["Default", "Default"]


@pytest.mark.asyncio
async def test_moving_the_open_card_moves_the_targets_deck(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "set_card_deck",
        lambda *, parent, card_ids, deck_id: ImmediateCollectionOp(
            lambda: col.set_deck(card_ids, deck_id)
        ),
    )
    col.decks.id("Archive")
    note = reversed_note(col, "gato")
    # The Browser's editor holds its own copy of the card, which a move leaves stale.
    editor = FakeEditor(note, EditorMode.BROWSER)
    editor.card = col.get_card(note.card_ids()[0])
    service = TutorTargetService()
    bus = MagicMock()
    monkeypatch.setattr(target_module, "event_bus", bus)
    service.activate_editor(cast(Editor, editor))
    handle = bus.publish.call_args.args[0].payload["target"]["handle"]

    await service.move_cards(handle, None, "Archive")

    assert bus.publish.call_args.args[0].payload["target"]["deckName"] == "Archive"


@pytest.mark.asyncio
async def test_a_note_by_id_is_read_and_edited_in_the_collection(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "update_note",
        lambda *, parent, note: ImmediateCollectionOp(lambda: col.update_note(note)),
    )
    note = reversed_note(col, 'la <b>casa</b> <img src="casa.png">')
    other = reversed_note(col, "el perro")
    service = TutorTargetService()

    def field_tool(**payload: Any) -> dict[str, Any]:
        return {"target": None, "fieldName": "Front", "noteId": note.id, **payload}

    read = await service.get_field(dto.parse_tutor_get_field(field_tool()))
    assert read == {"value": 'la <b>casa</b> <img src="casa.png">'}

    # The whole current value as oldText replaces the whole field.
    result = await service.edit_field(
        dto.parse_tutor_edit_field(
            field_tool(oldText=read["value"], newText="la casa grande")
        )
    )

    assert result["previousValue"] == 'la <b>casa</b> <img src="casa.png">'
    assert col.get_note(note.id)["Front"] == "la casa grande"
    assert col.get_note(other.id)["Front"] == "el perro"

    with pytest.raises(ValueError, match="No note with id 123456"):
        await service.edit_field(
            dto.parse_tutor_edit_field(
                field_tool(noteId=123456, oldText="", newText="x")
            )
        )


@pytest.mark.asyncio
async def test_create_note_refuses_a_duplicate_unless_allowed(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "add_note",
        lambda *, parent, note, target_deck_id: ImmediateCollectionOp(
            lambda: col.add_note(note, target_deck_id)
        ),
    )
    existing = reversed_note(col, "<b>la casa</b>")
    service = TutorTargetService()

    def create(front: str, **options: Any) -> Any:
        return service.add_note(
            dto.parse_tutor_add_note(
                {
                    "noteType": "Basic (and reversed card)",
                    "deck": "Default",
                    "fields": {"Front": front, "Back": "house"},
                    **options,
                }
            )
        )

    # Same note type and first field, as Anki's Add window flags it.
    with pytest.raises(ValueError, match=rf"note {existing.id} \(la casa\)"):
        await create("<b>la casa</b>")
    assert col.note_count() == 1

    await create("<b>la casa</b>", allowDuplicate=True)
    await create("el perro")
    assert col.note_count() == 3


@pytest.mark.asyncio
async def test_the_open_cards_note_by_id_goes_through_its_editor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = TutorMockNote({"Front": "Question", "Back": "Typed answer"}, note_id=42)
    editor = FakeEditor(note, EditorMode.BROWSER)
    # No get_note: a lookup in the collection would bypass the editor's buffer.
    monkeypatch.setattr(
        target_module, "mw", fake_main_window(SimpleNamespace(decks=FakeDecks()))
    )
    monkeypatch.setattr(
        target_module, "update_note", MagicMock(return_value=ImmediateCollectionOp())
    )
    bus = MagicMock()
    monkeypatch.setattr(target_module, "event_bus", bus)
    service = TutorTargetService()
    service.register_editor(cast(Editor, editor))
    service.activate_editor(cast(Editor, editor))
    handle = bus.publish.call_args.args[0].payload["target"]["handle"]

    result = await service.edit_field(
        dto.parse_tutor_edit_field(
            {
                "target": handle,
                "fieldName": "Back",
                "oldText": "Typed",
                "newText": "Fixed",
                "noteId": 42,
            }
        )
    )

    assert result["value"] == "Fixed answer"
    assert note["Back"] == "Fixed answer"
    assert editor.reloads == 1


@pytest.mark.asyncio
async def test_create_deck_makes_a_new_deck_and_its_parents_only(
    suspend_collection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = suspend_collection
    monkeypatch.setattr(
        target_module,
        "add_deck",
        lambda *, parent, name: ImmediateCollectionOp(
            lambda: col.decks.add_normal_deck_with_name(name)
        ),
    )
    service = TutorTargetService()

    result = await service.create_deck("Japanese::Verbs")

    assert result == {
        "name": "Japanese::Verbs",
        "deckId": col.decks.id_for_name("Japanese::Verbs"),
    }
    assert col.decks.id_for_name("Japanese") is not None

    # Matched as create_note matches deck names, ignoring case.
    with pytest.raises(ValueError, match="Deck Japanese::Verbs already exists"):
        await service.create_deck("japanese::verbs")


@pytest.fixture
def note_type_collection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A real collection behind the tutor, whose note type changes apply at
    once, synced (so a full sync isn't due yet), with Anki's full-sync question
    answered by `col.answer_full_sync` and recorded in `col.full_sync_asked`."""
    from anki.collection import Collection

    from src.services.tutor_settings_service import tutor_settings_service

    # Any: the test hangs its answer to Anki's question on it.
    col: Any = Collection(str(tmp_path / "collection.anki2"))
    col.db.execute("update col set ls = scm + 1")
    col.answer_full_sync = True
    col.full_sync_asked = 0

    def confirm_schema_modification() -> bool:
        col.full_sync_asked += 1
        return col.answer_full_sync

    window = fake_main_window(col)
    window.confirm_schema_modification = confirm_schema_modification
    monkeypatch.setattr(target_module, "mw", window)
    monkeypatch.setattr(target_module, "_reactivate_after_progress", lambda _: None)
    monkeypatch.setattr(
        target_module,
        "add_notetype_legacy",
        lambda *, parent, notetype: ImmediateCollectionOp(
            lambda: col.models.add_dict(notetype)
        ),
    )
    monkeypatch.setattr(
        target_module,
        "update_notetype_legacy",
        lambda *, parent, notetype: ImmediateCollectionOp(
            lambda: col.models.update_dict(notetype)
        ),
    )
    monkeypatch.setattr(tutor_settings_service, "_get_profile_name", lambda: "__test__")
    yield col
    col.close()


def templates_of(col: Any, name: str) -> list[tuple[str, str, str]]:
    return [
        (template["name"], template["qfmt"], template["afmt"])
        for template in col.models.by_name(name)["tmpls"]
    ]


@pytest.mark.asyncio
async def test_create_note_type_puts_the_first_two_fields_on_the_stock_cards(
    note_type_collection: Any,
) -> None:
    col = note_type_collection
    service = TutorTargetService()

    result = await service.create_note_type(
        "German", "Basic (and reversed card)", ["Word", "Meaning", "Audio", "Notes"]
    )

    assert result == {
        "noteType": "German",
        "fields": ["Word", "Meaning", "Audio", "Notes"],
        "cardTypes": ["Card 1", "Card 2"],
        "notOnAnyCard": ["Audio", "Notes"],
    }
    (_, front_1, back_1), (_, front_2, back_2) = templates_of(col, "German")
    assert (front_1, front_2) == ("{{Word}}", "{{Meaning}}")
    assert "{{Meaning}}" in back_1 and "{{Word}}" in back_2
    assert not col.schema_changed()

    # Matched ignoring case, as Anki does.
    with pytest.raises(ValueError, match="Note type German already exists"):
        await service.create_note_type("german", "Basic", ["A", "B"])


@pytest.mark.asyncio
async def test_create_note_type_renames_filtered_references(
    note_type_collection: Any,
) -> None:
    col = note_type_collection
    service = TutorTargetService()

    await service.create_note_type("Sentences", "Cloze", ["Sentence", "Extra"])
    await service.create_note_type(
        "Spelling", "Basic (type in the answer)", ["Word", "Spelling"]
    )

    [(_, front, back)] = templates_of(col, "Sentences")
    assert front == "{{cloze:Sentence}}" and "{{Extra}}" in back
    [(_, front, _)] = templates_of(col, "Spelling")
    assert "{{type:Spelling}}" in front

    with pytest.raises(ValueError, match="There's already a field named word"):
        await service.create_note_type("Bad", "Basic", ["Word", "word"])

    # Stock names given back in another order still each keep their own side.
    await service.create_note_type("Swapped", "Basic", ["Back", "Front"])
    [(_, front, back)] = templates_of(col, "Swapped")
    assert front == "{{Back}}" and back.endswith("{{Front}}")


@pytest.mark.asyncio
async def test_add_field_asks_about_the_full_sync_until_one_is_due(
    note_type_collection: Any,
) -> None:
    col = note_type_collection
    service = TutorTargetService()

    # A No changes nothing.
    col.answer_full_sync = False
    with pytest.raises(ValueError, match="said no to Anki's full sync"):
        await service.add_field("basic", "Audio")
    assert col.models.field_names(col.models.by_name("Basic")) == ["Front", "Back"]

    col.answer_full_sync = True
    result = await service.add_field("basic", "Audio")
    assert result["fullSyncDue"] is True
    assert result["notOnAnyCard"] == ["Audio"]
    assert col.models.field_names(col.models.by_name("Basic")) == [
        "Front",
        "Back",
        "Audio",
    ]
    assert col.full_sync_asked == 2

    # Once a full sync is due, Anki asks no more.
    await service.add_field("Basic", "Notes")
    assert col.full_sync_asked == 2

    with pytest.raises(ValueError, match="There's already a field named audio"):
        await service.add_field("Basic", "audio")


@pytest.mark.asyncio
async def test_rename_field_follows_it_into_templates_and_smart_fields(
    note_type_collection: Any,
) -> None:
    from src.services.tutor_settings_service import tutor_settings_service

    col = note_type_collection
    service = TutorTargetService()
    basic = col.models.by_name("Basic")
    await service.add_field("Basic", "Audio")
    await service.add_field("Basic", "Example")
    other = col.models.by_name("Basic (and reversed card)")

    def chat(note_type_id: int, target: str, prompt: str) -> SmartFieldCreate:
        return SmartFieldCreate(
            note_type_id=note_type_id,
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

    smart_field_service.create_smart_field(
        chat(basic["id"], "Back", "Translate {{ front }} for {{Example}}.")
    )
    smart_field_service.create_smart_field(chat(basic["id"], "Example", "A sentence."))
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=basic["id"],
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Audio",
            enabled=True,
            settings=TTSSmartFieldSettings(
                source_field_name="front",
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        )
    )
    smart_field_service.create_smart_field(chat(other["id"], "Back", "{{Front}}"))
    tutor_settings_service.save_excluded_fields(basic["id"], ["Front"])
    col.db.execute("update col set ls = scm + 1")

    result = await service.rename_field("Basic", "front", "Word")

    assert result["fields"] == ["Word", "Back", "Audio", "Example"]
    assert result["smartFieldsUpdated"] == 2
    [(_, front, _)] = templates_of(col, "Basic")
    assert front == "{{Word}}"
    by_target = {
        (field.note_type_id, field.target_field_name): field.settings
        for field in smart_field_service.get_all_smart_fields()
    }
    assert by_target[(basic["id"], "Back")].prompt_text == (  # type: ignore[union-attr]
        "Translate {{Word}} for {{Example}}."
    )
    assert by_target[(basic["id"], "Audio")].source_field_name == "Word"  # type: ignore[union-attr]
    # Another note type's Front is another field.
    assert by_target[(other["id"], "Back")].prompt_text == "{{Front}}"  # type: ignore[union-attr]
    assert tutor_settings_service.get_excluded_fields() == {basic["id"]: ["Word"]}

    # A Smart Field's own field moves with it.
    await service.rename_field("Basic", "Example", "Sentence")
    assert (basic["id"], "Sentence") in {
        (field.note_type_id, field.target_field_name)
        for field in smart_field_service.get_all_smart_fields()
    }

    with pytest.raises(ValueError, match="There's already a field named Back"):
        await service.rename_field("Basic", "Word", "Back")
    # A change of case alone is allowed.
    await service.rename_field("Basic", "Word", "word")
    assert col.models.field_names(col.models.by_name("Basic"))[0] == "word"
    assert not col.schema_changed()


@pytest.mark.asyncio
async def test_edit_card_template_edits_one_span_and_anki_checks_it(
    note_type_collection: Any,
) -> None:
    col = note_type_collection
    service = TutorTargetService()
    await service.add_field("Basic", "Audio")
    col.db.execute("update col set ls = scm + 1")

    result = await service.edit_card_template(
        "Basic", "card 1", "back", "{{Back}}", "{{Back}}<br>{{Audio}}"
    )

    assert result["previousValue"].endswith("{{Back}}")
    assert result["value"].endswith("{{Back}}<br>{{Audio}}")
    [(_, _, back)] = templates_of(col, "Basic")
    assert back == result["value"]
    assert not col.schema_changed()

    with pytest.raises(ValueError, match="oldText isn't in the template"):
        await service.edit_card_template("Basic", "Card 1", "front", "{{Nope}}", "")
    # Anki refuses a template it can't render, and nothing changes.
    with pytest.raises(Exception, match="Card template"):
        await service.edit_card_template(
            "Basic", "Card 1", "front", "{{Front}}", "{{Missing}}"
        )
    [(_, front, _)] = templates_of(col, "Basic")
    assert front == "{{Front}}"
    with pytest.raises(ValueError, match="Its card types: Card 1"):
        await service.edit_card_template("Basic", "Card 2", "front", "", "x")
