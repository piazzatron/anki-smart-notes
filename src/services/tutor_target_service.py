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

import asyncio
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Literal, cast

from anki.cards import CardId
from anki.collection import OpChangesWithId, SearchNode
from anki.decks import DeckId
from anki.errors import NotFoundError
from anki.models import NotetypeId
from anki.notes import NoteFieldsCheckResult, NoteId
from anki.stdmodels import get_stock_notetypes
from aqt import mw
from aqt.editor import EditorMode
from aqt.operations.card import set_card_deck
from aqt.operations.deck import add_deck
from aqt.operations.note import add_note, remove_notes, update_note
from aqt.operations.notetype import add_notetype_legacy, update_notetype_legacy
from aqt.operations.scheduling import suspend_cards, unsuspend_cards
from aqt.qt import QApplication, sip

from ..api_client import (
    NETWORK_ERRORS,
    OUT_OF_CREDITS_CODE,
    UNREACHABLE_CODE,
    OutOfCreditsError,
    UserDisplayableError,
)
from ..app_state import is_capacity_remaining_or_legacy
from ..constants import GLOBAL_DECK_ID
from ..dag import generate_fields_dag
from ..event_bus import ActiveTargetChanged, event_bus
from ..field_resolver import is_plan_locked
from ..logger import logger
from ..prompt_helpers import html_to_text
from ..sentry import run_async_in_background_with_sentry
from ..utils.notes_utils import get_note_type_id
from ..web import dto
from ..web.dto.models import (
    CardTitleDto,
    TutorActiveTargetDto,
    TutorActiveTargetEventDto,
    TutorAddNoteRequest,
    TutorAddTargetDto,
    TutorEditFieldRequest,
    TutorEditTargetDto,
    TutorGetFieldRequest,
    TutorRegenerateFieldsRequest,
    TutorReviewTargetDto,
    TutorSetSuspendedRequest,
    TutorTargetDto,
    TutorUpdateFieldRequest,
)
from .smart_field_service import smart_field_service
from .tutor_journal import tutor_journal
from .tutor_settings_service import tutor_settings_service

if TYPE_CHECKING:
    from anki.cards import Card
    from anki.collection import Collection
    from anki.models import FieldDict, NotetypeDict
    from anki.notes import Note
    from aqt.editor import Editor
    from aqt.main import AnkiQt
    from aqt.qt import QWidget

    from ..note_proccessor import NoteProcessor
    from ..web.dto import TutorRecordDto

EDITOR_TARGET_MODES: dict[EditorMode, Literal["add", "edit"]] = {
    EditorMode.ADD_CARDS: "add",
    EditorMode.BROWSER: "edit",
    EditorMode.EDIT_CURRENT: "edit",
}


class TutorTargetService:
    """Owns active-target arbitration and routes tutor field operations.

    The webapp echoes plugin-minted handles without interpreting them. This
    service is therefore the only layer that maps a handle back to a review
    note or a specific live editor buffer.

    Each time the target changes (a card shown in review, a new editor buffer,
    or no target at all) starts an encounter: the conversation segment the
    tutor journals into. The service journals the encounter's own events (cards
    answered, fields generated) and stamps every record with what the encounter
    was about.
    """

    def __init__(self) -> None:
        self._editor_bindings: dict[int, _EditorBinding] = {}
        self._encounters: dict[str, _Encounter] = {}
        # The one copy of the current target, which a tutor that connects later
        # is sent.
        self.current_target_event = self._start_encounter(None)
        # Whether the card in the current encounter has been answered: showing
        # its question again after that is a new encounter, while a redraw
        # (an edit to the card, a generated field) isn't.
        self._answered = False
        # Set at startup, once the processor exists; it regenerates Smart Fields.
        self._processor: NoteProcessor | None = None

    def set_processor(self, processor: NoteProcessor) -> None:
        self._processor = processor
        processor.on_fields_generated = self._on_fields_generated

    @property
    def _handle(self) -> TutorTargetDto | None:
        target = self.current_target_event["target"]
        return None if target is None else target["handle"]

    def journal(self, session_id: str, message: dict[str, Any]) -> TutorRecordDto:
        """Appends `message` to the conversation of encounter `session_id`."""
        encounter = self._encounters.get(session_id, _NO_ENCOUNTER)
        return tutor_journal.append(
            {
                "sessionId": session_id,
                "title": encounter.title,
                "cardId": encounter.card_id,
                "deckId": encounter.deck_id,
                "noteTypeId": encounter.note_type_id,
                "seq": 0,  # Assigned by the journal, which owns ordering.
                "message": message,
            }
        )

    def _on_fields_generated(self, note: Note, fields: list[str]) -> None:
        """Notes in the tutor's conversation when Smart Fields fill in on its card."""
        handle = self._handle
        if handle is None or not mw or not mw.col:
            return
        if handle["mode"] == "review":
            try:
                is_target = mw.col.get_card(CardId(handle["cardId"])).nid == note.id
            except Exception:
                return
        else:
            binding = self._binding_for_buffer(handle["bufferId"])
            # The Add dialog's note has no id yet, so it's matched by identity.
            is_target = binding is not None and (
                binding.editor.note is note
                or (
                    bool(note.id)
                    and getattr(binding.editor.note, "id", None) == note.id
                )
            )
        if is_target:
            self.journal(
                self.current_target_event["encounterId"],
                {"type": "fields_generated", "fields": fields},
            )

    def register_editor(self, editor: Editor) -> None:
        editor_key = id(editor)
        if editor_key in self._editor_bindings:
            return

        binding = _EditorBinding(
            editor=editor,
            buffer_id=str(uuid.uuid4()),
            note_object_id=id(editor.note) if editor.note is not None else None,
        )
        self._editor_bindings[editor_key] = binding

        # A stale buffer handle must never redirect to another editor.
        editor.parentWindow.destroyed.connect(
            lambda _object=None, key=editor_key: self.unregister_editor(key)
        )

    def unregister_editor(self, editor_key: int) -> None:
        binding = self._editor_bindings.pop(editor_key, None)
        handle = self._handle
        if (
            binding is not None
            and handle is not None
            and handle["mode"] != "review"
            and handle["bufferId"] == binding.buffer_id
        ):
            self._publish(None)

    def on_editor_loaded(self, editor: Editor) -> None:
        self.register_editor(editor)
        binding = self._editor_bindings[id(editor)]
        note_object_id = id(editor.note) if editor.note is not None else None
        if binding.note_object_id != note_object_id:
            binding.buffer_id = str(uuid.uuid4())
            binding.note_object_id = note_object_id

        if editor.parentWindow.isActiveWindow():
            self.activate_editor(editor)

    def on_focus_changed(self, widget: QWidget | None) -> None:
        if widget is None:
            return
        window = widget.window()

        for binding in list(self._editor_bindings.values()):
            try:
                if binding.editor.parentWindow is window:
                    self.activate_editor(binding.editor)
                    return
            except RuntimeError:
                self.unregister_editor(id(binding.editor))

        if mw and window is mw:
            card = getattr(getattr(mw, "reviewer", None), "card", None)
            if getattr(mw, "state", None) == "review" and card is not None:
                self.activate_reviewer(card)
                return
            # Outside review the main window shows no card, so an open
            # Browser's selection stays the tutor's card.
            browser = next(
                (
                    binding.editor
                    for binding in self._editor_bindings.values()
                    if binding.editor.editorMode == EditorMode.BROWSER
                    and binding.editor.parentWindow.isVisible()
                ),
                None,
            )
            if browser is not None:
                self.activate_editor(browser)
            else:
                self._publish(None)

    def on_reviewer_card_changed(self, card: Card, *, new_encounter: bool) -> None:
        """The reviewer showed `card`'s question (a new encounter, even for a card
        seen before) or its answer (the same one)."""
        handle = self._handle
        if (handle is not None and handle["mode"] == "review") or (
            mw and mw.isActiveWindow()
        ):
            self.activate_reviewer(card, new_encounter=new_encounter and self._answered)

    def on_reviewer_closed(self) -> None:
        handle = self._handle
        if handle is not None and handle["mode"] == "review":
            self._publish(None)

    def on_card_answered(self, card: Card, ease: int) -> None:
        """Notes the answer in the card's conversation, for its pass or fail pill."""
        if self._handle == TutorReviewTargetDto(mode="review", cardId=int(card.id)):
            encounter_id = self.current_target_event["encounterId"]
            self._answered = True
        else:
            # Answered while the tutor was on another window: the card gets an
            # encounter of its own.
            encounter_id = self._start_encounter(
                self._review_target(card, answer_shown=True)
            )["encounterId"]
        self.journal(encounter_id, {"type": "card_answered", "ease": ease})

    def refresh(self) -> None:
        """Republishes the current target if what it carries (fields, deck,
        Smart Fields) changed."""
        handle = self._handle
        if handle is None or not mw or not mw.col:
            return
        if handle["mode"] == "review":
            try:
                card = mw.col.get_card(CardId(handle["cardId"]))
            except NotFoundError:
                logger.info("Tutor target dropped: its card was deleted")
                self._publish(None)
                return
            self.activate_reviewer(card)
            return
        binding = self._binding_for_buffer(handle["bufferId"])
        if binding is not None:
            self.activate_editor(binding.editor)

    def activate_reviewer(self, card: Card, *, new_encounter: bool = False) -> None:
        reviewer = getattr(mw, "reviewer", None)
        self._publish(
            self._review_target(
                card, answer_shown=getattr(reviewer, "state", None) == "answer"
            ),
            new_encounter=new_encounter,
        )

    def activate_editor(self, editor: Editor) -> None:
        self.register_editor(editor)
        note = editor.note
        if note is None:
            self._publish(None)
            return

        binding = self._editor_bindings[id(editor)]
        mode = EDITOR_TARGET_MODES[editor.editorMode]
        # Mid-review, editing (Edit, the Browser) leaves the tutor on the card being
        # studied: an editor names its note by the first field, which can be the answer.
        if (
            mode == "edit"
            and self._handle is not None
            and self._handle["mode"] == "review"
            and getattr(mw, "state", None) == "review"
        ):
            return
        handle: TutorTargetDto = (
            TutorAddTargetDto(mode="add", bufferId=binding.buffer_id)
            if mode == "add"
            else TutorEditTargetDto(
                mode="edit", noteId=int(note.id), bufferId=binding.buffer_id
            )
        )
        # An Add buffer has no card yet; an existing note's editor shows one.
        card = None if mode == "add" else getattr(editor, "card", None)
        self._publish(
            _build_target(
                handle, note, _editor_deck_id(editor), card=card, answer_shown=None
            )
        )

    async def get_field(self, request: TutorGetFieldRequest) -> dict[str, str]:
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, str]] = loop.create_future()

        def start() -> None:
            try:
                resolved, through = self._resolve_note(request.target, request.note_id)
                if resolved.editor is None:
                    _require_field(resolved.note, request.field_name)
                    _finish(loop, result, {"value": resolved.note[request.field_name]})
                    return

                def read_editor_buffer() -> None:
                    try:
                        current = self._resolve_target(through)
                        _require_field(current.note, request.field_name)
                        _finish(
                            loop,
                            result,
                            {"value": current.note[request.field_name]},
                        )
                    except Exception as error:
                        _fail(loop, result, error)

                resolved.editor.call_after_note_saved(
                    read_editor_buffer,
                    keepFocus=True,
                )
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def update_field(self, request: TutorUpdateFieldRequest) -> dict[str, Any]:
        """Replaces a whole field on the target. Web builds older than edit_field
        still call it."""
        return await self._write_field(
            request.target,
            None,
            request.field_name,
            lambda _current: request.new_value,
        )

    async def edit_field(self, request: TutorEditFieldRequest) -> dict[str, Any]:
        """Replaces one span of a field's HTML, or appends to it, leaving the
        rest (images, audio, formatting) as it is."""
        return await self._write_field(
            request.target,
            request.note_id,
            request.field_name,
            lambda current: edited_field(current, request.old_text, request.new_text),
        )

    async def _write_field(
        self,
        target: TutorTargetDto | None,
        note_id: int | None,
        field_name: str,
        new_value: Callable[[str], str],
    ) -> dict[str, Any]:
        """Writes `new_value(current value)` into a field of the target's note, or
        of the note `note_id` names: undoably to the collection, except into an
        Add window's buffer. Returns what was written, with the previous value
        and the Smart Fields regenerating from it."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                main_window = mw
                if not main_window or not main_window.col:
                    raise RuntimeError("Anki collection is unavailable")
                resolved, through = self._resolve_note(target, note_id)
                if resolved.editor is not None:
                    resolved.editor.call_after_note_saved(
                        lambda: self._update_editor_field(
                            loop, result, through, field_name, new_value
                        ),
                        keepFocus=True,
                    )
                    return

                _require_field(resolved.note, field_name)
                previous_value = resolved.note[field_name]
                value = new_value(previous_value)
                resolved.note[field_name] = value

                def succeeded(_changes: object) -> None:
                    if through is not None and self._handle == through:
                        self.refresh()
                    _finish(
                        loop,
                        result,
                        {
                            "status": "updated",
                            "fieldName": field_name,
                            "previousValue": previous_value,
                            "value": value,
                            **self._start_regeneration(
                                resolved, through, [field_name], include_fields=False
                            ),
                        },
                    )

                update_note(parent=main_window, note=resolved.note).success(
                    succeeded
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def set_suspended(self, request: TutorSetSuspendedRequest) -> dict[str, Any]:
        """Suspends or unsuspends one note's cards, all of them or one card type's,
        as a change Anki can undo. One note per call, so a single call can't touch
        the rest of the collection."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                if not mw or not mw.col:
                    raise RuntimeError("Anki collection is unavailable")

                try:
                    note = mw.col.get_note(NoteId(request.note_id))
                except NotFoundError as error:
                    raise ValueError(f"No note with id {request.note_id}") from error
                cards = note.cards()
                card_type = request.card_type
                if card_type is not None:
                    card_types = [str(card.template()["name"]) for card in cards]
                    cards = [
                        card
                        for card in cards
                        if str(card.template()["name"]).lower() == card_type.lower()
                    ]
                    if not cards:
                        raise ValueError(
                            f"Note {request.note_id} has no card type "
                            f"{card_type}. Its card types: "
                            f"{', '.join(dict.fromkeys(card_types))}"
                        )

                def succeeded(_changes: object) -> None:
                    _finish(
                        loop,
                        result,
                        {
                            "noteId": request.note_id,
                            "suspended": request.suspended,
                            "cardTypes": [
                                str(card.template()["name"]) for card in cards
                            ],
                        },
                    )

                change = suspend_cards if request.suspended else unsuspend_cards
                change(parent=mw, card_ids=[card.id for card in cards]).success(
                    succeeded
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def delete_notes(
        self, target: TutorTargetDto | None, note_ids: list[int] | None
    ) -> dict[str, Any]:
        """Deletes notes and all their cards, the ones `note_ids` names or else
        the open card's, as one change Anki can undo. Answers with each deleted
        note's id and the start of its first field, so the tutor can say what
        went."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                assert mw
                notes = _notes_to_change(target, note_ids)
                deleted = [
                    {"id": int(note.id), "text": _note_text(note)} for note in notes
                ]
                remove_notes(parent=mw, note_ids=[note.id for note in notes]).success(
                    lambda _changes: _finish(
                        loop, result, {"deleted": len(deleted), "notes": deleted}
                    )
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def move_cards(
        self, target: TutorTargetDto | None, note_ids: list[int] | None, deck: str
    ) -> dict[str, Any]:
        """Moves every card of the notes `note_ids` names, or else of the open
        card's note, to a deck named as create_note names one, as one change
        Anki can undo."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                assert mw and mw.col
                col = mw.col
                notes = _notes_to_change(target, note_ids)
                deck_id = _resolve_deck(deck)
                card_ids = [card_id for note in notes for card_id in note.card_ids()]

                def succeeded(_changes: object) -> None:
                    # The header names the open card's deck. The Browser doesn't reload
                    # its editor's card when the card moves, so reload it here.
                    for binding in self._editor_bindings.values():
                        card = binding.editor.card
                        if card is not None and card.id in card_ids:
                            card.load()
                    self.refresh()
                    _finish(
                        loop,
                        result,
                        {
                            "deck": col.decks.name(deck_id),
                            "noteIds": [int(note.id) for note in notes],
                            "cardCount": len(card_ids),
                        },
                    )

                set_card_deck(parent=mw, card_ids=card_ids, deck_id=deck_id).success(
                    succeeded
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def add_note(self, request: TutorAddNoteRequest) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                if not mw or not mw.col:
                    raise RuntimeError("Anki collection is unavailable")

                note_type = mw.col.models.by_name(request.note_type)
                if note_type is None:
                    valid = ", ".join(
                        sorted(str(model["name"]) for model in mw.col.models.all())
                    )
                    raise ValueError(
                        f"Unknown note type: {request.note_type}. "
                        f"Valid note types: {valid}"
                    )

                deck_id = _resolve_deck(request.deck)

                note = mw.col.new_note(note_type)
                valid_fields = list(note.keys())
                unknown_fields = sorted(set(request.fields) - set(valid_fields))
                if unknown_fields:
                    raise ValueError(
                        f"Unknown fields: {', '.join(unknown_fields)}. "
                        f"Valid fields: {', '.join(valid_fields)}"
                    )
                for field_name, value in request.fields.items():
                    note[field_name] = value
                note.tags = request.tags
                # The Add window's duplicate check: a note of the same type with
                # the same first field.
                if (
                    not request.allow_duplicate
                    and note.fields_check() == NoteFieldsCheckResult.DUPLICATE
                ):
                    raise ValueError(_duplicate_error(note))

                def succeeded(_changes: object) -> None:
                    card_ids = [int(card_id) for card_id in note.card_ids()]
                    _finish(
                        loop,
                        result,
                        {
                            "noteId": int(note.id),
                            "cardIds": card_ids,
                            "cardCount": len(card_ids),
                        },
                    )

                add_note(parent=mw, note=note, target_deck_id=deck_id).success(
                    succeeded
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def list_decks(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._run_on_main(
            loop, result, lambda: _finish(loop, result, {"decks": _deck_names()})
        )
        return await result

    async def create_deck(self, name: str) -> dict[str, Any]:
        """Creates a deck by its full name (`Parent::Child`, making missing
        parents too, as Anki does), as a change Anki can undo. A deck that
        already has the name is refused."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                if not mw or not mw.col:
                    raise RuntimeError("Anki collection is unavailable")
                col = mw.col
                wanted = name.strip()
                existing = next(
                    (
                        item.name
                        for item in col.decks.all_names_and_ids(
                            skip_empty_default=False
                        )
                        if item.name.casefold() == wanted.casefold()
                    ),
                    None,
                )
                if existing is not None:
                    raise ValueError(f"Deck {existing} already exists")

                def succeeded(changes: OpChangesWithId) -> None:
                    deck_id = DeckId(changes.id)
                    _finish(
                        loop,
                        result,
                        {"name": col.decks.name(deck_id), "deckId": int(deck_id)},
                    )

                add_deck(parent=mw, name=wanted).success(succeeded).failure(
                    lambda error: _fail(loop, result, error)
                ).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def create_note_type(
        self, name: str, based_on: str, fields: list[str]
    ) -> dict[str, Any]:
        """Creates a note type from one of Anki's stock ones, as a change Anki
        can undo. The first two of `fields` take the place of the stock type's
        first two (Front and Back, or Cloze's Text and Back Extra), so its card
        types show them; the rest are added after its own fields, on no card yet.
        A new note type has no notes, so this never needs a full sync."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                col = _collection()
                wanted = name.strip()
                existing = next(
                    (
                        item.name
                        for item in col.models.all_names_and_ids()
                        if item.name.casefold() == wanted.casefold()
                    ),
                    None,
                )
                if existing is not None:
                    raise ValueError(f"Note type {existing} already exists")
                if based_on not in STOCK_NOTE_TYPES:
                    raise ValueError(
                        f"basedOn must be one of: {', '.join(STOCK_NOTE_TYPES)}"
                    )
                if len(fields) < 2:
                    raise ValueError("A note type needs at least two fields")
                _require_new_field_names(fields)

                # Stock note types come in a fixed order; their names are in
                # the user's language.
                stock = get_stock_notetypes(col)[STOCK_NOTE_TYPES.index(based_on)]
                note_type = stock[1](col)
                note_type["name"] = wanted
                renames = {
                    field["name"]: new_name
                    for field, new_name in zip(note_type["flds"][:2], fields[:2])
                }
                templates_renamed(note_type, renames)
                for field in note_type["flds"][:2]:
                    field["name"] = renames[field["name"]]
                for new_name in fields[2:]:
                    col.models.add_field(note_type, col.models.new_field(new_name))

                def succeeded(changes: OpChangesWithId) -> None:
                    _finish(
                        loop,
                        result,
                        _note_type_summary(col, NotetypeId(changes.id)),
                    )

                add_notetype_legacy(parent=_main_window(), notetype=note_type).success(
                    succeeded
                ).failure(lambda error: _fail(loop, result, error)).run_in_background()
                _reactivate_after_progress(QApplication.activeWindow())
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def add_field(self, note_type: str, name: str) -> dict[str, Any]:
        """Adds a field at the end of a note type, on no card yet, as a change
        Anki can undo. It can need a full sync: unless one is already due,
        Anki's own dialog asks the user first, and a No changes nothing."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                col = _collection()
                model = _note_type_named(col, note_type)
                _require_new_field_names([name], model)
                # Anki marks the full sync without asking, so the asking is
                # ours. Like Anki's Fields window, it asks whenever one isn't
                # already due: when a field change needs one varies by version.
                if (
                    not col.schema_changed()
                    and not _main_window().confirm_schema_modification()
                ):
                    raise ValueError(
                        "The user said no to Anki's full sync, so the field wasn't added"
                    )
                col.models.add_field(model, col.models.new_field(name.strip()))
                self._update_note_type(
                    loop,
                    result,
                    model,
                    lambda: {
                        **_note_type_summary(col, model["id"]),
                        "fullSyncDue": bool(col.schema_changed()),
                    },
                )
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def rename_field(
        self, note_type: str, old_name: str, new_name: str
    ) -> dict[str, Any]:
        """Renames a field, as a change Anki can undo. Anki renames it in the
        card templates; Smart Notes renames it in the Smart Fields (targets,
        prompts, voices' source fields) and the Tutor's Sent Fields, which
        Anki's undo doesn't reach. No full sync."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                col = _collection()
                model = _note_type_named(col, note_type)
                field = _field_named(model, old_name)
                wanted = new_name.strip()
                # A change of case only is still a rename.
                if wanted.casefold() != field["name"].casefold():
                    _require_new_field_names([wanted], model)
                previous = field["name"]
                col.models.rename_field(model, field, wanted)

                def renamed() -> dict[str, Any]:
                    # Sent Fields first: a field left out stays left out even if
                    # the Smart Field update fails.
                    tutor_settings_service.rename_excluded_field(
                        int(model["id"]), previous, wanted
                    )
                    smart_fields = smart_field_service.rename_field(
                        int(model["id"]), previous, wanted
                    )
                    return {
                        **_note_type_summary(col, model["id"]),
                        "renamed": {"from": previous, "to": wanted},
                        "smartFieldsUpdated": smart_fields,
                    }

                self._update_note_type(loop, result, model, renamed)
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    async def edit_card_template(
        self,
        note_type: str,
        card_type: str,
        side: Literal["front", "back"],
        old_text: str,
        new_text: str,
    ) -> dict[str, Any]:
        """Replaces one span of a card type's front or back template, or appends
        to it, by edit_field's rule, as a change Anki can undo. Anki refuses a
        template it can't render (an unknown field, a front with no field).
        Template text syncs normally."""
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                col = _collection()
                model = _note_type_named(col, note_type)
                template = next(
                    (
                        item
                        for item in model["tmpls"]
                        if item["name"].casefold() == card_type.strip().casefold()
                    ),
                    None,
                )
                if template is None:
                    names = ", ".join(item["name"] for item in model["tmpls"])
                    raise ValueError(
                        f"{model['name']} has no card type {card_type}. Its card types: {names}"
                    )
                key = "qfmt" if side == "front" else "afmt"
                previous = template[key]
                template[key] = edited_field(previous, old_text, new_text, "template")
                self._update_note_type(
                    loop,
                    result,
                    model,
                    lambda: {
                        "noteType": model["name"],
                        "cardType": template["name"],
                        "side": side,
                        "value": template[key],
                        "previousValue": previous,
                    },
                )
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    @staticmethod
    def _update_note_type(
        loop: asyncio.AbstractEventLoop,
        result: asyncio.Future[dict[str, Any]],
        note_type: NotetypeDict,
        value: Callable[[], dict[str, Any]],
    ) -> None:
        """Saves a changed note type through Anki's undoable operation, then
        finishes `result` with `value()`."""

        def succeeded(_changes: object) -> None:
            try:
                _finish(loop, result, value())
            except Exception as error:
                _fail(loop, result, error)

        update_notetype_legacy(parent=_main_window(), notetype=note_type).success(
            succeeded
        ).failure(lambda error: _fail(loop, result, error)).run_in_background()
        _reactivate_after_progress(QApplication.activeWindow())

    async def regenerate_fields(
        self, request: TutorRegenerateFieldsRequest
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                resolved, through = self._resolve_note(request.target, request.note_id)
                for name in request.field_names:
                    _require_field(resolved.note, name)
                regeneration = self._start_regeneration(
                    resolved, through, request.field_names, include_fields=True
                )
                if regeneration.get("regenerationSkipped") == OUT_OF_CREDITS_CODE:
                    raise OutOfCreditsError()
                _finish(loop, result, regeneration)
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    def _start_regeneration(
        self,
        resolved: _ResolvedTarget,
        target: TutorTargetDto | None,
        field_names: list[str],
        *,
        include_fields: bool,
    ) -> dict[str, Any]:
        """Regenerates, in the background, the Smart Fields that go stale when
        `field_names` change, and with `include_fields` those fields first. The
        note is saved, or the editor reloaded, as each field lands. Returns the
        fields being regenerated (`regenerating`) and, when there are any, their
        values before (`previousValues`), so the tutor can put one back. `target`
        is the tutor target the note belongs to, None for another note. Runs on
        the main thread."""
        note, editor = resolved.note, resolved.editor
        deck_id = resolved.deck_id or GLOBAL_DECK_ID
        smart_fields = smart_field_service.get_smart_fields_for_note(
            get_note_type_id(note), DeckId(deck_id), include_global=True
        )
        # Fields by lowercase name, which Smart Fields use, to their real names.
        note_fields = {field.lower(): field for field in note.keys()}  # noqa: SIM118 -- Note has no __iter__

        smart_targets = {f.target_field_name.lower(): f for f in smart_fields}
        regenerating: list[str] = []
        # Lowercase names of the Smart Fields each requested field feeds.
        stale_by_name: dict[str, set[str]] = {}
        for name in dict.fromkeys(field_names):
            requested = smart_targets.get(name.lower())
            if (
                include_fields
                and requested is not None
                and not is_plan_locked(requested)
            ):
                regenerating.append(note_fields[name.lower()])
            stale = generate_fields_dag(
                note, smart_fields, overwrite_fields=True, downstream_of=name
            )
            stale_by_name[name] = set(stale)
            # Only what will run is listed: what reads the field is skipped
            # when its automatic generation is off or the plan locks it.
            regenerating.extend(
                node.field_upper
                for node in stale.values()
                if not node.manual and not is_plan_locked(node.smart_field)
            )
        regenerating = list(dict.fromkeys(regenerating))

        # A requested field that another requested field feeds regenerates with
        # that one, so it isn't started again on its own.
        starts = [
            name
            for name in stale_by_name
            if not any(
                name.lower() in stale
                for other, stale in stale_by_name.items()
                if other != name
            )
        ]
        processor = self._processor
        if not regenerating or processor is None:
            return {"regenerating": []}
        if not is_capacity_remaining_or_legacy():
            return {"regenerating": [], "regenerationSkipped": OUT_OF_CREDITS_CODE}
        previous_values = {name: note[name] for name in regenerating}
        # The conversation it started in, which hears if it fails.
        session_id = self.current_target_event["encounterId"]

        def refresh() -> None:
            if editor is not None:
                editor.loadNoteKeepingFocus()
                return
            # Another note, by id: an editor showing it (the Browser) holds its
            # own copy, which would keep the old values and save them over the
            # new ones on the user's next edit. It reloads from the collection
            # once its own pending save is in.
            for binding in list(self._editor_bindings.values()):
                shown = binding.editor.note
                if shown is not None and shown.id == note.id:
                    reload_editor = binding.editor

                    def reload(shown: Note = shown, ed: Editor = reload_editor) -> None:
                        shown.load()
                        ed.loadNoteKeepingFocus()

                    reload_editor.call_after_note_saved(reload, keepFocus=True)

        async def regenerate() -> None:
            for name in starts:
                if include_fields and name.lower() in smart_targets:
                    # Regenerating a filled Smart Field regenerates what reads
                    # it too. A first fill doesn't, so those go separately.
                    was_filled = bool(note[note_fields[name.lower()]])
                    await processor.process_note(
                        note,
                        deck_id=DeckId(deck_id),
                        surface="tutor",
                        target_field=name,
                        on_field_update=refresh,
                    )
                    if was_filled:
                        continue
                await processor.process_note(
                    note,
                    deck_id=DeckId(deck_id),
                    surface="tutor",
                    downstream_of=name,
                    on_field_update=refresh,
                )

        def finished(_: object) -> None:
            # The tutor's context carries the fields, so it gets the new values.
            if target is not None and self._handle == target:
                self.refresh()

        def failed(error: Exception) -> None:
            code = _failure_code(error)
            if code == "error":
                logger.error(f"Tutor regeneration failed: {error!r}")
            else:
                logger.info(f"Tutor regeneration failed: {code}")
            if isinstance(error, OutOfCreditsError):
                # Imported here: generation_access imports the local server,
                # which imports this module.
                from ..generation_access import refresh_account_quietly

                # The tutor shows the block itself, without the main window.
                refresh_account_quietly()
            # The fields still holding their old values are the ones that
            # didn't regenerate; the others were saved and journaled.
            unchanged = [n for n in regenerating if note[n] == previous_values[n]]
            self.journal(
                session_id,
                {
                    "type": "fields_failed",
                    "fields": unchanged or regenerating,
                    "code": code,
                },
            )
            finished(None)

        # The transcript shows a failure, so Anki's error dialog doesn't.
        run_async_in_background_with_sentry(
            regenerate, finished, failed, show_error=False
        )
        return {"regenerating": regenerating, "previousValues": previous_values}

    def _update_editor_field(
        self,
        loop: asyncio.AbstractEventLoop,
        result: asyncio.Future[dict[str, Any]],
        target: TutorTargetDto | None,
        field_name: str,
        new_value: Callable[[str], str],
    ) -> None:
        try:
            resolved = self._resolve_target(target)
            if resolved.editor is None:
                raise ValueError("The editor target is stale. Ask the user to retry.")
            _require_field(resolved.note, field_name)
            previous_value = resolved.note[field_name]
            value = new_value(previous_value)
            resolved.note[field_name] = value
            editor = resolved.editor

            def finish(status: Literal["updated", "buffered"]) -> None:
                editor.loadNoteKeepingFocus()
                if self._handle == target:
                    self.activate_editor(editor)
                _finish(
                    loop,
                    result,
                    {
                        "status": status,
                        "fieldName": field_name,
                        "previousValue": previous_value,
                        "value": value,
                        **self._start_regeneration(
                            resolved, target, [field_name], include_fields=False
                        ),
                    },
                )

            # Only the Add window has a Save boundary the user owns. Browser and
            # Edit Current save an existing note on every edit, so write it to
            # the collection (undoably) rather than claim it is still unsaved.
            if target is not None and target["mode"] == "add":
                finish("buffered")
                return

            update_note(parent=editor.parentWindow, note=resolved.note).success(
                lambda _changes: finish("updated")
            ).failure(lambda error: _fail(loop, result, error)).run_in_background()
            _reactivate_after_progress(QApplication.activeWindow())
        except Exception as error:
            _fail(loop, result, error)

    def _resolve_note(
        self, target: TutorTargetDto | None, note_id: int | None
    ) -> tuple[_ResolvedTarget, TutorTargetDto | None]:
        """The note a field tool works on, and the tutor target it belongs to.
        Without `note_id`, or with the id of the target's own note, it's the
        target's, so an open editor's buffer isn't written behind its back.
        Otherwise it's that note in the collection, whose Smart Fields use the
        deck of its first card, with no target."""
        if note_id is None or note_id == _target_note_id(target):
            return self._resolve_target(target), target
        if not mw or not mw.col:
            raise RuntimeError("Anki collection is unavailable")
        try:
            note = mw.col.get_note(NoteId(note_id))
        except NotFoundError as error:
            raise ValueError(f"No note with id {note_id}") from error
        card_ids = note.card_ids()
        deck_id = mw.col.get_card(card_ids[0]).did if card_ids else None
        return _ResolvedTarget(note=note, editor=None, deck_id=deck_id), None

    def _resolve_target(self, target: TutorTargetDto | None) -> _ResolvedTarget:
        if not mw or not mw.col:
            raise RuntimeError("Anki collection is unavailable")
        if target is None:
            raise ValueError(
                "No active target. Ask the user to focus a reviewer card or editor."
            )
        if target["mode"] == "review":
            try:
                card = mw.col.get_card(CardId(target["cardId"]))
            except Exception as error:
                raise ValueError(
                    "The reviewed card target is stale. Ask the user to retry."
                ) from error
            return _ResolvedTarget(note=card.note(), editor=None, deck_id=card.did)

        binding = self._binding_for_buffer(target["bufferId"])
        editor = None if binding is None else binding.editor
        note = None if editor is None else editor.note
        if (
            editor is None
            or note is None
            or EDITOR_TARGET_MODES[editor.editorMode] != target["mode"]
            or (target["mode"] == "edit" and int(note.id) != target["noteId"])
        ):
            raise ValueError("The editor target is stale. Ask the user to retry.")
        return _ResolvedTarget(
            note=note, editor=editor, deck_id=_editor_deck_id(editor)
        )

    def _binding_for_buffer(self, buffer_id: str) -> _EditorBinding | None:
        return next(
            (
                binding
                for binding in self._editor_bindings.values()
                if binding.buffer_id == buffer_id
            ),
            None,
        )

    def _review_target(
        self, card: Card, *, answer_shown: bool
    ) -> TutorActiveTargetDto | None:
        return _build_target(
            TutorReviewTargetDto(mode="review", cardId=int(card.id)),
            card.note(),
            int(card.did),
            card=card,
            answer_shown=answer_shown,
        )

    def _publish(
        self, target: TutorActiveTargetDto | None, *, new_encounter: bool = False
    ) -> None:
        """Publishes `target`, in a new encounter if it's a different target or
        `new_encounter` says so. An unchanged target isn't republished: focus
        changes call this constantly."""
        current = self.current_target_event
        handle = None if target is None else target["handle"]
        if handle == self._handle and not new_encounter:
            if target == current["target"]:
                return
            event = TutorActiveTargetEventDto(
                target=target, encounterId=current["encounterId"]
            )
            # Records follow what the card is called now, like a first field
            # typed into the Add window.
            self._encounters[current["encounterId"]] = _encounter_for(target)
        else:
            event = self._start_encounter(target)
            self._answered = False
        self.current_target_event = event
        event_bus.publish(ActiveTargetChanged(cast(dict[str, Any], event)))

    def _start_encounter(
        self, target: TutorActiveTargetDto | None
    ) -> TutorActiveTargetEventDto:
        encounter_id = str(uuid.uuid4())
        self._encounters[encounter_id] = _encounter_for(target)
        return TutorActiveTargetEventDto(target=target, encounterId=encounter_id)

    @staticmethod
    def _run_on_main(
        loop: asyncio.AbstractEventLoop,
        result: asyncio.Future[Any],
        callback: Any,
    ) -> None:
        if not mw:
            _fail(loop, result, RuntimeError("Anki is unavailable"))
            return
        try:
            mw.taskman.run_on_main(callback)
        except Exception as error:
            _fail(loop, result, error)


def _encounter_for(target: TutorActiveTargetDto | None) -> _Encounter:
    """What an encounter's records say they're about."""
    if target is None:
        return _NO_ENCOUNTER
    handle = target["handle"]
    return _Encounter(
        title=target["title"],
        card_id=handle["cardId"] if handle["mode"] == "review" else None,
        deck_id=target["deckId"],
        note_type_id=target["noteTypeId"],
    )


@dataclass
class _EditorBinding:
    editor: Editor
    buffer_id: str
    note_object_id: int | None


@dataclass(frozen=True)
class _ResolvedTarget:
    note: Note
    editor: Editor | None
    deck_id: int | None


@dataclass(frozen=True)
class _Encounter:
    """What an encounter's journal records say their conversation is about,
    captured when it starts."""

    title: CardTitleDto | None
    card_id: int | None
    deck_id: int | None
    note_type_id: int | None


_NO_ENCOUNTER = _Encounter(title=None, card_id=None, deck_id=None, note_type_id=None)


def _build_target(
    handle: TutorTargetDto,
    note: Note,
    deck_id: int | None,
    *,
    card: Card | None,
    answer_shown: bool | None,
) -> TutorActiveTargetDto | None:
    """The target for `note`, or None once its note type is deleted: the reviewer
    or an open editor can still hold the note then."""
    if note.note_type() is None:
        logger.info("Tutor target dropped: its note type was deleted")
        return None
    return dto.build_tutor_active_target(
        handle=handle,
        note=note,
        deck_id=deck_id,
        deck_name=_deck_name(deck_id),
        card=card,
        answer_shown=answer_shown,
        smart_fields=smart_field_service.get_smart_fields_for_note(
            get_note_type_id(note), DeckId(deck_id or GLOBAL_DECK_ID)
        ),
    )


def _editor_deck_id(editor: Editor) -> int | None:
    if editor.editorMode == EditorMode.ADD_CARDS:
        parent = cast(Any, editor.parentWindow)
        return int(parent.deck_chooser.selected_deck_id)
    if editor.card is not None:
        return int(editor.card.did)
    cards = editor.note.cards() if editor.note is not None else []
    return int(cards[0].did) if cards else None


def _reactivate_after_progress(window: QWidget | None) -> None:
    """Gives focus back to `window` once Anki's progress popup has closed. Every
    collection operation runs under that popup, which is app-modal once it shows
    (after ~0.6s), and closing it leaves no window active on macOS."""
    if window is None or not mw:
        return
    # single_shot waits for any progress to finish before firing.
    mw.progress.single_shot(
        100,
        lambda: None if sip.isdeleted(window) else window.activateWindow(),
        False,
    )


def _deck_names() -> list[str]:
    """Every deck's full name (`Parent::Child`), sorted."""
    if not mw or not mw.col:
        raise RuntimeError("Anki collection is unavailable")
    return sorted(
        item.name for item in mw.col.decks.all_names_and_ids(skip_empty_default=False)
    )


def _resolve_deck(name: str) -> DeckId:
    """The deck the tutor names: its full name, or the last part of one when
    only one deck ends that way. Anything else is refused, so a short or
    misspelled name never lands a card in the wrong deck or a new one."""
    assert mw and mw.col
    decks = mw.col.decks.all_names_and_ids(skip_empty_default=False)
    wanted = name.strip().casefold()
    exact = [item for item in decks if item.name.casefold() == wanted]
    matches = exact or [
        item for item in decks if item.name.split("::")[-1].casefold() == wanted
    ]
    if len(matches) == 1:
        return DeckId(matches[0].id)
    if matches:
        raise ValueError(
            f"Ambiguous deck: {name} could be "
            f"{', '.join(sorted(item.name for item in matches))}. Use the full name."
        )
    raise ValueError(f"Unknown deck: {name}. Valid decks: {', '.join(_deck_names())}")


def _duplicate_error(note: Note) -> str:
    """Why a new note wasn't added: the notes that already have its first field."""
    if not mw or not mw.col:
        raise RuntimeError("Anki collection is unavailable")
    search = mw.col.build_search_string(
        SearchNode(
            dupe=SearchNode.Dupe(notetype_id=note.mid, first_field=note.fields[0])
        )
    )
    existing = ", ".join(
        f"note {note_id} ({html_to_text(mw.col.get_note(note_id).fields[0])[:100]})"
        for note_id in mw.col.find_notes(search)
    )
    return (
        f"Not added: a note of this type already has this first field: {existing}. "
        "Tell the user; to add it anyway, call again with allowDuplicate: true."
    )


def _failure_code(error: Exception) -> str:
    """What a failed regeneration came to, as a code the web has a message for:
    out of credits, the plan, the connection, or "error" for anything else."""
    if isinstance(error, OutOfCreditsError):
        return OUT_OF_CREDITS_CODE
    if isinstance(error, UserDisplayableError) and error.code:
        return error.code
    if isinstance(error, NETWORK_ERRORS):
        return UNREACHABLE_CODE
    return "error"


def _notes_to_change(
    target: TutorTargetDto | None, note_ids: list[int] | None
) -> list[Note]:
    """The notes a delete or move works on: the ones `note_ids` names, or the
    open card's. An unknown id refuses the whole change."""
    if not mw or not mw.col:
        raise RuntimeError("Anki collection is unavailable")
    if note_ids == []:
        raise ValueError("noteIds is empty: omit it for the open card's note")
    if note_ids is None:
        open_note_id = _target_note_id(target)
        if open_note_id is None:
            raise ValueError(
                "No open card in the collection (an Add window's note isn't added "
                "yet): pass noteIds from search_notes."
            )
        note_ids = [open_note_id]
    notes: list[Note] = []
    for note_id in dict.fromkeys(note_ids):
        try:
            notes.append(mw.col.get_note(NoteId(note_id)))
        except NotFoundError as error:
            raise ValueError(
                f"No note with id {note_id}, so nothing was changed"
            ) from error
    return notes


def _note_text(note: Note) -> str:
    """The start of a note's first non-empty field, as text."""
    texts = (html_to_text(value) for value in note.fields)
    return next((text for text in texts if text), "")[:100]


def _target_note_id(target: TutorTargetDto | None) -> int | None:
    """The id of the note a review or edit target shows; an Add buffer has none."""
    if target is None or target["mode"] == "add" or not mw or not mw.col:
        return None
    if target["mode"] == "edit":
        return target["noteId"]
    try:
        return int(mw.col.get_card(CardId(target["cardId"])).nid)
    except NotFoundError:
        return None


def _deck_name(deck_id: int | None) -> str | None:
    if deck_id is None or not mw or not mw.col:
        return None
    return mw.col.decks.name_if_exists(DeckId(deck_id))


def edited_field(
    current: str, old_text: str, new_text: str, what: str = "field"
) -> str:
    """The field's (or template's) HTML with `old_text`, which must occur in it
    exactly once, replaced by `new_text`. An empty `old_text` appends `new_text`
    on a line of its own. The error for a missing or repeated `old_text` carries
    the current HTML, so the model can retry without reading it again."""
    if not old_text:
        return f"{current}<br>{new_text}" if current else new_text

    matches = current.count(old_text)
    if matches != 1:
        problem = (
            f"oldText isn't in the {what}"
            if matches == 0
            else f"oldText occurs {matches} times in the {what}; include more of the text around it"
        )
        raise ValueError(
            f"{problem}, so nothing was changed. The {what}'s current HTML: {current or '(empty)'}"
        )
    return current.replace(old_text, new_text, 1)


# What create_note_type can start from, in the order of Anki's stock note types.
STOCK_NOTE_TYPES = [
    "Basic",
    "Basic (and reversed card)",
    "Basic (optional reversed card)",
    "Basic (type in the answer)",
    "Cloze",
]


def _collection() -> Collection:
    if not mw or not mw.col:
        raise RuntimeError("Anki collection is unavailable")
    return mw.col


def _main_window() -> AnkiQt:
    assert mw
    return mw


def _note_type_named(col: Collection, name: str) -> NotetypeDict:
    """The note type with this name, ignoring case."""
    wanted = name.strip().casefold()
    for item in col.models.all_names_and_ids():
        if item.name.casefold() == wanted:
            note_type = col.models.get(NotetypeId(item.id))
            assert note_type
            return note_type
    names = ", ".join(item.name for item in col.models.all_names_and_ids())
    raise ValueError(f"No note type named {name}. Note types: {names}")


def _field_named(note_type: NotetypeDict, name: str) -> FieldDict:
    wanted = name.strip().casefold()
    for field in note_type["flds"]:
        if field["name"].casefold() == wanted:
            return field
    names = ", ".join(field["name"] for field in note_type["flds"])
    raise ValueError(f"{note_type['name']} has no field {name}. Its fields: {names}")


def _require_new_field_names(
    names: list[str], note_type: NotetypeDict | None = None
) -> None:
    """Refuses names that are empty, repeat each other or, ignoring case as
    Anki does, are already the note type's."""
    taken = {f["name"].casefold() for f in note_type["flds"]} if note_type else set()
    for name in names:
        wanted = name.strip()
        if not wanted:
            raise ValueError("A field name can't be empty")
        if wanted.casefold() in taken:
            raise ValueError(f"There's already a field named {wanted}")
        taken.add(wanted.casefold())


def _field_reference(*names: str) -> re.Pattern[str]:
    """A template's references to these fields: {{Name}}, {{#Name}}, {{/Name}},
    {{^Name}} and filtered ones like {{text:Name}} or {{type:cloze:Name}}."""
    alternatives = "|".join(re.escape(name) for name in names)
    return re.compile(r"\{\{([#/^]?)((?:[^{}:]+:)*)(" + alternatives + r")\}\}")


def templates_renamed(note_type: NotetypeDict, renames: dict[str, str]) -> None:
    """Points a not yet saved note type's templates at its fields' new names, as
    Anki itself does when a saved one's fields are renamed. One pass, so names
    that trade places don't overwrite each other."""
    pattern = _field_reference(*renames)
    for template in note_type["tmpls"]:
        for key in ("qfmt", "afmt"):
            template[key] = pattern.sub(
                lambda match: f"{{{{{match[1]}{match[2]}{renames[match[3]]}}}}}",
                template[key],
            )


def _note_type_summary(col: Collection, note_type_id: int) -> dict[str, Any]:
    """A note type's name and fields, with the ones no card template shows."""
    note_type = col.models.get(NotetypeId(note_type_id))
    assert note_type
    templates = " ".join(t["qfmt"] + t["afmt"] for t in note_type["tmpls"])
    fields = [field["name"] for field in note_type["flds"]]
    return {
        "noteType": note_type["name"],
        "fields": fields,
        "cardTypes": [template["name"] for template in note_type["tmpls"]],
        "notOnAnyCard": [
            name for name in fields if not _field_reference(name).search(templates)
        ],
    }


def _require_field(note: Note, field_name: str) -> None:
    field_names = list(note.keys())
    if field_name not in field_names:
        raise ValueError(
            f"Unknown field: {field_name}. Valid fields: {', '.join(field_names)}"
        )


def _finish(
    loop: asyncio.AbstractEventLoop,
    future: asyncio.Future[Any],
    value: Any,
) -> None:
    loop.call_soon_threadsafe(_set_future_result, future, value)


def _fail(
    loop: asyncio.AbstractEventLoop,
    future: asyncio.Future[Any],
    error: BaseException,
) -> None:
    loop.call_soon_threadsafe(_set_future_exception, future, error)


def _set_future_result(future: asyncio.Future[Any], value: Any) -> None:
    if not future.done():
        future.set_result(value)


def _set_future_exception(future: asyncio.Future[Any], error: BaseException) -> None:
    if not future.done():
        future.set_exception(error)


tutor_target_service = TutorTargetService()
