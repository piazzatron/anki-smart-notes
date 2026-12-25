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
import time
import weakref
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, Optional
from uuid import uuid4

import aiohttp
from anki.decks import DeckId
from anki.notes import Note
from aqt import mw
from aqt.qt import QEvent, QObject

from .addon_files import unless_changing
from .feature_flags import flags
from .models import GenerationSurface
from .models.providers import StoredGeneration
from .telemetry import track_event
from .utils import run_on_main

# Why a generation the user started produced nothing without asking the server
SkipReason = Literal[
    "inputs_empty",
    "target_filled",
    "no_smart_fields",
    "free_plan_lock",
    "trial_ended",
    "locked_app",
    "too_many_at_once",
]
# Why a generation never got an answer from the server
FailReason = Literal["network", "timeout"]


def editor_surface(note: Note) -> GenerationSurface:
    """The editor generates into the Add dialog's unsaved note or a saved one."""
    return "editor_edit" if note.id else "editor_add"


def track_skipped(
    reason: SkipReason, surface: GenerationSurface, count: int = 1
) -> None:
    """Sends generation_skipped: `count` fields in the editor, or notes in a batch."""
    properties = {"reason": reason, "surface": surface, "count": count}
    run_on_main(lambda: track_event("generation_skipped", properties))


def failure_reason(error: BaseException) -> Optional[FailReason]:
    """Network or timeout for an error that never got the server's answer."""
    # aiohttp's timeouts are connection errors too, so check timeouts first.
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(error, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError)):
        return "network"
    return None


def track_failed(
    reason: FailReason, surface: GenerationSurface, count: int = 1
) -> None:
    """Sends generation_failed_client, with the reason only, never the error."""
    properties = {"reason": reason, "surface": surface, "count": count}
    run_on_main(lambda: track_event("generation_failed_client", properties))


def track_reason_counts(
    event: Literal["skipped", "failed"],
    reasons: Iterable[Any],
    surface: GenerationSurface,
) -> None:
    """One event per reason with how many notes had it, so a batch of 500 skipped
    notes is one event."""
    counts: dict[Any, int] = {}
    for reason in reasons:
        counts[reason] = counts.get(reason, 0) + 1
    track = track_skipped if event == "skipped" else track_failed
    for reason, count in counts.items():
        track(reason, surface, count)


class BackgroundOutcomes:
    """Why add-time or review-time generation left notes unfilled, which nobody
    sees happen: gathered per note and sent as one event per reason. A note's skip
    is sent once per Anki session, since review looks at the same upcoming cards
    again and again."""

    def __init__(self, surface: GenerationSurface) -> None:
        self._surface: GenerationSurface = surface
        self._seen_skips: set[tuple[int, SkipReason]] = set()
        self._skips: list[SkipReason] = []
        self._failures: list[FailReason] = []

    def skipped(self, note_id: int, reasons: Iterable[SkipReason]) -> None:
        for reason in reasons:
            # A field that's already filled is what background generation wants
            if reason == "target_filled" or (note_id, reason) in self._seen_skips:
                continue
            self._seen_skips.add((note_id, reason))
            self._skips.append(reason)

    def failed(self, error: BaseException) -> None:
        reason = failure_reason(error)
        if reason:
            self._failures.append(reason)

    def send(self) -> None:
        skips, self._skips = self._skips, []
        failures, self._failures = self._failures, []
        track_reason_counts("skipped", skips, self._surface)
        track_reason_counts("failed", failures, self._surface)


# The stored result each generated field holds, by note
_generation_ids: "weakref.WeakKeyDictionary[Note, dict[str, str]]" = (
    weakref.WeakKeyDictionary()
)


def new_stored_generation(deck_id: DeckId) -> Optional[StoredGeneration]:
    """What a generation on a card in this deck is stored under, or None while the
    server isn't keeping results: then nothing about it is sent."""
    if not flags.content_store or not mw or not mw.col:
        return None
    return {"generation_id": str(uuid4()), "deck": mw.col.decks.name(deck_id)}


def remember_generation(
    note: Note, field_name: str, stored: Optional[StoredGeneration]
) -> None:
    """Notes which stored result a field now holds, to report what becomes of it."""
    if stored:
        _generation_ids.setdefault(note, {})[field_name] = stored["generation_id"]


@dataclass
class _EditorSession:
    """Generations shown in one classic editor on one note."""

    editor: Any  # weakref.ref to the editor
    note: Any  # weakref.ref to the note, which tells a saved Add-dialog note
    note_id: int  # 0 in the Add dialog, whose reloads keep the same note object
    surface: GenerationSurface
    generated: dict[str, str] = field(default_factory=dict)
    # The run whose callbacks are coming in: one generation shows its note once
    # per field, with the same original values
    run: Optional[list[str]] = None
    generated_at: float = 0.0
    regenerated: bool = False
    edited: bool = False
    # Stored results: the one each field holds, the ones since replaced, and the
    # fields typed in after generating
    generation_ids: dict[str, str] = field(default_factory=dict)
    replaced_ids: list[str] = field(default_factory=list)
    edited_fields: set[str] = field(default_factory=set)


_sessions: dict[int, _EditorSession] = {}


def _shows(editor: Any, session: _EditorSession) -> bool:
    shown = getattr(editor, "note", None)
    return shown is not None and (
        shown is session.note() or bool(session.note_id and shown.id == session.note_id)
    )


def record_editor_generation(
    editor: Any, note: Note, original_fields: list[str]
) -> None:
    """Notes a generation the classic editor now shows. A field generated again
    in the same session makes it `regenerated`."""
    changed = {
        name: note[name]
        for name, before in zip(note.keys(), original_fields)  # noqa: SIM118
        if note[name] != before
    }
    key = id(editor)
    session = _sessions.get(key)
    if not changed:
        # A regeneration can answer the same again, and still replaces the result
        if session and _shows(editor, session):
            _hold_results(session, note, session.generated.keys())
        return

    if session and not _shows(editor, session):
        end_editor_session(key)
        session = None
    if session is None:
        session = _EditorSession(
            editor=weakref.ref(editor),
            note=weakref.ref(note),
            note_id=note.id,
            surface=editor_surface(note),
        )
        _sessions[key] = session

    if session.run is not original_fields and session.generated.keys() & changed:
        session.regenerated = True
    _hold_results(session, note, session.generated.keys() | changed.keys())
    session.run = original_fields
    session.note = weakref.ref(note)
    session.generated.update(changed)
    session.generated_at = time.monotonic()


def _hold_results(session: _EditorSession, note: Note, names: Iterable[str]) -> None:
    """Moves the session on to the stored results these fields hold now."""
    ids = _generation_ids.get(note, {})
    for name in names:
        previous = session.generation_ids.get(name)
        if name not in ids or previous == ids[name]:
            continue
        if previous:
            session.replaced_ids.append(previous)
        session.generation_ids[name] = ids[name]
        session.edited_fields.discard(name)


@unless_changing
def on_typing(note: Note) -> None:
    """The user typed in a field: a generated one makes the session `edited`."""
    for session in _sessions.values():
        editor = session.editor()
        index = getattr(editor, "currentField", None)
        if editor is None or index is None or editor.note is not note:
            continue
        name = note.keys()[index]
        if name in session.generated:
            session.edited = True
            session.edited_fields.add(name)


@unless_changing
def on_editor_did_load_note(editor: Any) -> None:
    """The editor moved to another note (after Add, the Add dialog's next one)."""
    session = _sessions.get(id(editor))
    if session and not _shows(editor, session):
        end_editor_session(id(editor))


def end_editor_session(editor_key: int) -> None:
    """Sends generation_outcome for the session of the editor with this id(), if
    it has one."""
    session = _sessions.pop(editor_key, None)
    if not session:
        return
    note = session.note()
    if session.surface == "editor_add" and not (note and note.id):
        outcome = "discarded"
    elif session.regenerated:
        outcome = "regenerated"
    elif session.edited:
        outcome = "edited"
    else:
        outcome = "kept"
    properties: dict[str, Any] = {
        "outcome": outcome,
        "surface": session.surface,
        "seconds": round(time.monotonic() - session.generated_at, 1),
    }
    generations = _stored_outcomes(session, discarded=outcome == "discarded")
    if generations:
        properties["generations"] = generations
    track_event("generation_outcome", properties)


def _stored_outcomes(session: _EditorSession, discarded: bool) -> list[dict[str, str]]:
    """What became of each stored result in the session, for the content store."""
    outcomes = dict.fromkeys(session.replaced_ids, "regenerated")
    for name, generation_id in session.generation_ids.items():
        edited = name in session.edited_fields
        outcomes[generation_id] = "edited" if edited else "kept"
    return [
        {"id": generation_id, "outcome": "discarded" if discarded else outcome}
        for generation_id, outcome in outcomes.items()
    ]


class _EditorHideWatcher(QObject):
    """Ends the editor's session when Anki hides it: closing the Add or Edit
    dialog or the Browser clears the editor's note, which hides it."""

    def __init__(self, editor: Any) -> None:
        super().__init__(editor.widget)
        self.editor_key = id(editor)

    def eventFilter(self, a0: Optional[QObject], a1: Optional[QEvent]) -> bool:  # noqa: N802
        # A minimized window's hide is the window system's, not Anki's.
        if a1 and a1.type() == QEvent.Type.Hide and not a1.spontaneous():
            end_editor_session(self.editor_key)
        return False


def watch_editor(editor: Any) -> None:
    """Sends a generation's outcome when its editor closes."""
    editor.widget.installEventFilter(_EditorHideWatcher(editor))
