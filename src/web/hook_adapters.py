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

# Adapters from Anki gui_hooks to the web event bus. This module owns the mw
# coupling for eventing — the local server itself never touches Anki state.

from typing import Any, Optional, cast

from anki.cards import Card
from anki.collection import OpChanges
from aqt import gui_hooks, mw
from aqt.browser.browser import Browser
from aqt.editor import Editor
from aqt.main import MainWindowState
from aqt.qt import QApplication, Qt, QTimer, QWidget

from ..addon_files import unless_changing
from ..decks import rebuild_deck_cache
from ..event_bus import (
    BrowserSelectionChanged,
    ReviewerCardChanged,
    StateInvalidated,
    event_bus,
)
from ..logger import logger
from ..services.tutor_target_service import tutor_target_service
from ..ui import app_windows, browser_session
from . import dto


def setup_web_hooks() -> None:
    gui_hooks.add_cards_did_change_deck.append(on_add_cards_deck_changed)
    gui_hooks.browser_did_change_row.append(on_browser_row_changed)
    gui_hooks.browser_did_change_row.append(browser_session.on_browser_row_changed)
    gui_hooks.profile_will_close.append(browser_session.on_profile_will_close)
    gui_hooks.editor_did_init.append(on_editor_initialized)
    gui_hooks.editor_did_load_note.append(on_editor_note_loaded)
    gui_hooks.operation_did_execute.append(on_operation_did_execute)
    gui_hooks.reviewer_did_show_question.append(on_reviewer_did_show_question)
    # Revealing the answer changes what the tutor may say about the card.
    gui_hooks.reviewer_did_show_answer.append(on_reviewer_did_show_answer)
    gui_hooks.reviewer_did_answer_card.append(on_reviewer_did_answer_card)
    gui_hooks.state_did_change.append(on_state_did_change)
    application = cast(Optional[QApplication], QApplication.instance())
    if application is not None:
        application.focusChanged.connect(on_focus_changed)


@unless_changing
def on_operation_did_execute(changes: OpChanges, handler: Optional[object]) -> None:
    # Note type and deck creates/renames/deletes change the names the web UI
    # renders. Smart-field writes already publish via @republish_state.
    if changes.notetype or changes.deck:
        rebuild_deck_cache()
        event_bus.publish(StateInvalidated())


@unless_changing
def on_reviewer_did_answer_card(_reviewer: object, card: Card, ease: int) -> None:
    try:
        tutor_target_service.on_card_answered(card, ease)
    except Exception as e:
        # Reviewer eventing is best-effort; never break review over it.
        logger.warning(f"Failed to journal answered card: {e}")


@unless_changing
def on_reviewer_did_show_question(card: Card) -> None:
    event_bus.publish(
        ReviewerCardChanged(
            dto.build_selection_changed(card.note(), card.id, card.current_deck_id())
        )
    )
    _on_reviewer_card_changed(card, new_encounter=True)


@unless_changing
def on_reviewer_did_show_answer(card: Card) -> None:
    _on_reviewer_card_changed(card, new_encounter=False)


def _on_reviewer_card_changed(card: Card, *, new_encounter: bool) -> None:
    try:
        tutor_target_service.on_reviewer_card_changed(card, new_encounter=new_encounter)
    except Exception as e:
        # Reviewer eventing is best-effort; never break review over it.
        logger.warning(f"Failed to publish reviewer card event: {e}")


@unless_changing
def on_state_did_change(new_state: MainWindowState, old_state: MainWindowState) -> None:
    if old_state == "review" and new_state != "review":
        event_bus.publish(ReviewerCardChanged({"note": None, "count": 0}))
        tutor_target_service.on_reviewer_closed()


@unless_changing
def on_browser_row_changed(browser: Browser) -> None:
    try:
        event_bus.publish(BrowserSelectionChanged(_build_selection_payload(browser)))
        # Newer Anki's experimental editor (NewEditor) has no note for the tutor to follow.
        if browser.isActiveWindow() and isinstance(browser.editor, Editor):
            tutor_target_service.activate_editor(browser.editor)
    except Exception as e:
        # Selection eventing is best-effort; never break the browser over it.
        logger.warning(f"Failed to publish browser selection event: {e}")


@unless_changing
def on_editor_initialized(editor: Editor) -> None:
    # The experimental editor (NewEditor) runs these hooks too, with no note to follow.
    if hasattr(editor, "note"):
        tutor_target_service.register_editor(editor)


@unless_changing
def on_editor_note_loaded(editor: Editor) -> None:
    if hasattr(editor, "note"):
        tutor_target_service.on_editor_loaded(editor)


@unless_changing
def on_add_cards_deck_changed(_deck_id: int) -> None:
    tutor_target_service.refresh()


@unless_changing
def on_focus_changed(old: Optional[QWidget], current: Optional[QWidget]) -> None:
    # Anki focuses the reviewer whenever it redraws the card, which the tutor's
    # own field edits (and the Smart Fields they regenerate) cause. The docked
    # tutor shares the main window, so that takes the keyboard from it and the
    # next keystrokes become reviewer shortcuts. A click sets focus with a
    # mouse button down; a redraw doesn't, so only the redraw is undone.
    if (
        old is not None
        and current is not None
        and app_windows.tutor_contains(old)
        and not app_windows.tutor_contains(current)
        and current.window() is old.window()
        and QApplication.mouseButtons() == Qt.MouseButton.NoButton
    ):
        QTimer.singleShot(0, app_windows.focus_tutor)
        return

    # The docked tutor sits inside the main window, so clicking into it would
    # otherwise read as returning to the main window and drop the card it's on.
    if current is not None and app_windows.tutor_contains(current):
        # What's typed in an editor reaches its note without any hook firing,
        # so the target is brought up to date as the user turns to the tutor.
        tutor_target_service.refresh()
        return
    tutor_target_service.on_focus_changed(current)


def _build_selection_payload(browser: Browser) -> dict[str, Any]:
    selected_row_count = browser.table.len_selection()
    card = browser.table.get_single_selected_card()
    if not mw or not mw.col or card is None:
        return dto.build_selection_cleared(selected_row_count)

    return dto.build_selection_changed(card.note(), card.id, card.did)
