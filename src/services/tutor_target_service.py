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
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from anki.cards import CardId
from anki.decks import DeckId
from anki.errors import NotFoundError
from anki.notes import NoteId
from aqt import mw
from aqt.editor import EditorMode
from aqt.operations.note import add_note, update_note
from aqt.operations.scheduling import suspend_cards, unsuspend_cards
from aqt.qt import QApplication, sip

from ..app_state import is_capacity_remaining_or_legacy
from ..config import config
from ..constants import GLOBAL_DECK_ID
from ..dag import generate_fields_dag
from ..event_bus import ActiveTargetChanged, event_bus
from ..logger import logger
from ..sentry import run_async_in_background_with_sentry
from ..utils.notes_utils import get_note_type_id
from ..web import dto
from ..web.dto.models import (
    CardTitleDto,
    TutorActiveTargetDto,
    TutorActiveTargetEventDto,
    TutorAddNoteRequest,
    TutorAddTargetDto,
    TutorEditTargetDto,
    TutorGetFieldRequest,
    TutorRegenerateFieldsRequest,
    TutorReviewTargetDto,
    TutorSetSuspendedRequest,
    TutorTargetDto,
    TutorUpdateFieldRequest,
)
from . import settings_service
from .smart_field_service import smart_field_service
from .tutor_journal import tutor_journal

if TYPE_CHECKING:
    from anki.cards import Card
    from anki.notes import Note
    from aqt.editor import Editor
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

    def offer_web_search_note(self, session_id: str, call_id: str) -> None:
        """Puts, once, the note that web searches cost much more on the card
        asking about search `call_id`."""
        if config.did_see_tutor_web_search_note:
            return
        self.journal(session_id, {"type": "web_search_note", "callId": call_id})
        settings_service.mark_tutor_web_search_note_seen()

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
            self.activate_reviewer(mw.col.get_card(CardId(handle["cardId"])))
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
                resolved = self._resolve_target(request.target)
                if resolved.editor is None:
                    _require_field(resolved.note, request.field_name)
                    _finish(loop, result, {"value": resolved.note[request.field_name]})
                    return

                def read_editor_buffer() -> None:
                    try:
                        current = self._resolve_target(request.target)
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
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                main_window = mw
                if not main_window or not main_window.col:
                    raise RuntimeError("Anki collection is unavailable")
                resolved = self._resolve_target(request.target)
                if resolved.editor is not None:
                    resolved.editor.call_after_note_saved(
                        lambda: self._update_editor_field(loop, result, request),
                        keepFocus=True,
                    )
                    return

                _require_field(resolved.note, request.field_name)
                previous_value = resolved.note[request.field_name]
                resolved.note[request.field_name] = request.new_value

                def succeeded(_changes: object) -> None:
                    if self._handle == request.target:
                        self.refresh()
                    _finish(
                        loop,
                        result,
                        {
                            "status": "updated",
                            "fieldName": request.field_name,
                            "previousValue": previous_value,
                            "value": request.new_value,
                            "regenerating": self._start_regeneration(
                                request.target,
                                [request.field_name],
                                include_fields=False,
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

    async def regenerate_fields(
        self, request: TutorRegenerateFieldsRequest
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        result: asyncio.Future[dict[str, Any]] = loop.create_future()

        def start() -> None:
            try:
                note = self._resolve_target(request.target).note
                for name in request.field_names:
                    _require_field(note, name)
                _finish(
                    loop,
                    result,
                    {
                        "regenerating": self._start_regeneration(
                            request.target, request.field_names, include_fields=True
                        )
                    },
                )
            except Exception as error:
                _fail(loop, result, error)

        self._run_on_main(loop, result, start)
        return await result

    def _start_regeneration(
        self,
        target: TutorTargetDto | None,
        field_names: list[str],
        *,
        include_fields: bool,
    ) -> list[str]:
        """Regenerates, in the background, the Smart Fields that go stale when
        `field_names` change, and with `include_fields` those fields first. The
        note is saved, or the editor reloaded, as each field lands. Returns the
        fields being regenerated. Runs on the main thread."""
        resolved = self._resolve_target(target)
        note, editor = resolved.note, resolved.editor
        deck_id = resolved.deck_id or GLOBAL_DECK_ID
        smart_fields = smart_field_service.get_smart_fields_for_note(
            get_note_type_id(note), DeckId(deck_id), include_global=True
        )
        # Fields by lowercase name, which Smart Fields use, to their real names.
        note_fields = {field.lower(): field for field in note.keys()}  # noqa: SIM118 -- Note has no __iter__

        smart_targets = {f.target_field_name.lower() for f in smart_fields}
        regenerating: list[str] = []
        # Lowercase names of the Smart Fields each requested field feeds.
        stale_by_name: dict[str, set[str]] = {}
        for name in dict.fromkeys(field_names):
            if include_fields and name.lower() in smart_targets:
                regenerating.append(note_fields[name.lower()])
            stale = generate_fields_dag(
                note, smart_fields, overwrite_fields=True, downstream_of=name
            )
            stale_by_name[name] = set(stale)
            regenerating.extend(node.field_upper for node in stale.values())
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
        if (
            not regenerating
            or processor is None
            or not is_capacity_remaining_or_legacy()
        ):
            return []

        def refresh() -> None:
            if editor is not None:
                editor.loadNoteKeepingFocus()
            elif (
                mw
                and mw.state == "review"
                and mw.reviewer.card
                and mw.reviewer.card.nid == note.id
            ):
                mw.reviewer._redraw_current_card()  # pyright: ignore[reportPrivateUsage]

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
            if self._handle == target:
                self.refresh()

        run_async_in_background_with_sentry(
            regenerate,
            finished,
            lambda error: logger.error(f"Tutor regeneration failed: {error}"),
        )
        return regenerating

    def _update_editor_field(
        self,
        loop: asyncio.AbstractEventLoop,
        result: asyncio.Future[dict[str, Any]],
        request: TutorUpdateFieldRequest,
    ) -> None:
        try:
            resolved = self._resolve_target(request.target)
            if resolved.editor is None:
                raise ValueError("The editor target is stale. Ask the user to retry.")
            _require_field(resolved.note, request.field_name)
            previous_value = resolved.note[request.field_name]
            resolved.note[request.field_name] = request.new_value
            editor = resolved.editor

            def finish(status: Literal["updated", "buffered"]) -> None:
                editor.loadNoteKeepingFocus()
                if self._handle == request.target:
                    self.activate_editor(editor)
                _finish(
                    loop,
                    result,
                    {
                        "status": status,
                        "fieldName": request.field_name,
                        "previousValue": previous_value,
                        "value": request.new_value,
                        "regenerating": self._start_regeneration(
                            request.target, [request.field_name], include_fields=False
                        ),
                    },
                )

            # Only the Add window has a Save boundary the user owns. Browser and
            # Edit Current save an existing note on every edit, so write it to
            # the collection (undoably) rather than claim it is still unsaved.
            if request.target is not None and request.target["mode"] == "add":
                finish("buffered")
                return

            update_note(parent=editor.parentWindow, note=resolved.note).success(
                lambda _changes: finish("updated")
            ).failure(lambda error: _fail(loop, result, error)).run_in_background()
            _reactivate_after_progress(QApplication.activeWindow())
        except Exception as error:
            _fail(loop, result, error)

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

    def _review_target(self, card: Card, *, answer_shown: bool) -> TutorActiveTargetDto:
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
) -> TutorActiveTargetDto:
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


def _deck_name(deck_id: int | None) -> str | None:
    if deck_id is None or not mw or not mw.col:
        return None
    return mw.col.decks.name_if_exists(DeckId(deck_id))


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
