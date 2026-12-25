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

from typing import Optional

from anki.cards import Card
from anki.errors import NotFoundError
from anki.notes import NoteId
from aqt import QAction, QMenu, browser, editor, mw

from ..generation_access import (
    ensure_generation_available,
    ensure_paid_feature_available,
)
from ..generation_events import editor_surface, record_editor_generation
from ..logger import logger
from ..models import SmartFieldType
from ..note_proccessor import NoteProcessor
from ..services import custom_prompt_service
from ..services.custom_prompt_service import WriteDone
from ..telemetry import track_click
from ..utils.notes_utils import get_note_type_id
from ..web_app import open_window
from . import app_windows
from .generate_affordances import (
    is_new_add,
    missing_inputs_message,
    show_generated_note,
    write_to_draft,
)
from .i18n import native_action_text
from .ui_utils import redraw_reviewer_if_showing, show_message_box

# The web app's window for each kind of one-off prompt.
CUSTOM_WINDOWS: dict[SmartFieldType, str] = {
    "chat": "customText",
    "tts": "customTts",
    "image": "customImage",
}


class FieldMenu:
    """Constructs and attaches context menu for an editor field. Without a
    menu, it only runs the custom prompts (`run_custom`), for the experimental
    editor's own in-page menu."""

    def __init__(
        self,
        *,
        editor_instance: editor.Editor,
        menu: Optional[QMenu],
        processor: NoteProcessor,
        card: Card,
        field_upper: str,
        is_smart_field: bool,
    ) -> None:
        self.editor = editor_instance
        self.processor = processor
        self.card = card
        self.field_upper = field_upper
        self.is_smart_field = is_smart_field

        if menu:
            self.menu = menu
            self._build_menu()

    # ---------------------------------------------------------------------
    # Menu construction helpers
    # ---------------------------------------------------------------------

    def _build_menu(self) -> None:
        self.menu.addSeparator()

        if self.is_smart_field:
            self._add_generate_field_action()
            self.menu.addSeparator()

        self._add_custom_actions()

    # ------------------------------------------------------------------
    # Generate Smart Field
    # ------------------------------------------------------------------

    def _add_generate_field_action(self) -> None:
        generate_item = QAction(
            f"✨ {native_action_text('generate_smart_field')}", self.menu
        )

        def wrapped() -> None:
            track_click("field_menu.generate")
            note = self.card.note()
            original_fields = [note[name] for name in note.keys()]  # noqa: SIM118
            message = missing_inputs_message(self.card, self.field_upper)
            if message:
                show_message_box(message)
                return
            if not ensure_generation_available(editor_surface(note)):
                return

            def on_success(_: bool):
                self.editor.loadNote()
                if hasattr(self.editor, "note"):
                    record_editor_generation(self.editor, note, original_fields)

                parent = self.editor.parentWindow
                if isinstance(parent, browser.Browser) and getattr(  # type: ignore
                    parent, "_previewer", None
                ):  # type: ignore
                    parent._previewer.render_card()  # type: ignore

            self.processor.process_card(
                self.card,
                overwrite_fields=False,
                target_field=self.field_upper,
                on_success=on_success,
                show_progress=True,
            )

        generate_item.triggered.connect(wrapped)
        self.menu.addAction(generate_item)

    # ------------------------------------------------------------------
    # Custom prompt helpers
    # ------------------------------------------------------------------

    def _add_custom_actions(self) -> None:
        text_item = QAction(f"💬 {native_action_text('custom_text')}", self.menu)
        tts_item = QAction(f"📣 {native_action_text('custom_tts')}", self.menu)
        image_item = QAction(f"🖼️ {native_action_text('custom_image')}", self.menu)

        text_item.triggered.connect(self._on_custom_text)
        tts_item.triggered.connect(self._on_custom_tts)
        image_item.triggered.connect(self._on_custom_image)
        for item, target in [
            (text_item, "field_menu.custom_text"),
            (tts_item, "field_menu.custom_tts"),
            (image_item, "field_menu.custom_image"),
        ]:
            item.triggered.connect(lambda _, target=target: track_click(target))

        self.menu.addAction(text_item)
        self.menu.addAction(tts_item)
        self.menu.addAction(image_item)

    # --------------------- callbacks ----------------------------

    def write_custom_result(self, value: str, on_done: WriteDone) -> None:
        """Writes a one-off result into the field, and calls `on_done` with None, or
        with why it couldn't. The window stays open beside the editor, so the note may
        have been edited or added since."""
        note = self.card.note()

        if not note.id and is_new_add(self.editor):

            def on_written(added: Optional[NoteId], problem: Optional[str]) -> None:
                if added:
                    self._write_to_saved(added, value, on_done)
                elif problem:
                    self._refuse(problem, on_done)
                else:
                    on_done(None)

            write_to_draft(self.editor, note, self.field_upper, value, on_written)
        elif note.id:
            # One that was open in the classic Add dialog has an id once it's added.
            self._write_to_saved(note.id, value, on_done)
        elif getattr(self.editor, "note", None) is note:
            original_fields = [note[name] for name in note.keys()]  # noqa: SIM118
            note[self.field_upper] = value
            show_generated_note(self.editor, note, original_fields)
            on_done(None)
        else:
            self._refuse("its editor is on another note", on_done)

    def _write_to_saved(self, note_id: NoteId, value: str, on_done: WriteDone) -> None:
        # Read again, for its other fields. The card's own note is updated in place,
        # since the editor may share it.
        note = self.card.note()
        try:
            if note.id:
                note.load()
            else:
                note = mw.col.get_note(note_id)  # type: ignore
        except NotFoundError:
            self._refuse("it was deleted", on_done)
            return
        if self.field_upper not in note:
            self._refuse("its field is gone", on_done)
            return
        original_fields = [note[name] for name in note.keys()]  # noqa: SIM118
        note[self.field_upper] = value
        mw.col.update_note(note)  # type: ignore
        redraw_reviewer_if_showing(note.id)

        # Shows it in either editor, and redraws the Browser's preview.
        show_generated_note(self.editor, note, original_fields)
        on_done(None)

    def _refuse(self, reason: str, on_done: WriteDone) -> None:
        logger.info(f"Custom prompt result refused: {reason}")
        on_done("The note or field this was for isn't there any more.")

    def _open_custom_prompt(self, field_type: SmartFieldType) -> None:
        note = self.card.note()
        if not any(app_windows.is_open(window) for window in CUSTOM_WINDOWS.values()):
            custom_prompt_service.clear_targets()
        target_id = custom_prompt_service.add_target(
            note=note,
            deck_id=self.card.did,
            field=self.field_upper,
            write=self.write_custom_result,
        )
        open_window(
            CUSTOM_WINDOWS[field_type],
            {
                "id": target_id,
                "fieldType": field_type,
                "noteTypeId": get_note_type_id(note),
                "deckId": self.card.did,
                "fieldName": self.field_upper,
            },
        )

    def _on_custom_text(self, _: bool) -> None:
        if ensure_generation_available("custom_field"):
            self._open_custom_prompt("chat")

    def _on_custom_image(self, _: bool) -> None:
        if ensure_generation_available(
            "custom_field"
        ) and ensure_paid_feature_available("images", "custom_field"):
            self._open_custom_prompt("image")

    def _on_custom_tts(self, _: bool) -> None:
        if ensure_generation_available("custom_field"):
            self._open_custom_prompt("tts")

    def run_custom(self, kind: str) -> None:
        """Opens the custom prompt `kind` ("custom_text", "custom_tts" or
        "custom_image") for the field, as its menu item does."""
        track_click(f"field_menu.{kind}")
        {
            "custom_text": self._on_custom_text,
            "custom_tts": self._on_custom_tts,
            "custom_image": self._on_custom_image,
        }[kind](False)
