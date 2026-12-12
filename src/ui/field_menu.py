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

from collections.abc import Callable
from typing import Optional

from anki.cards import Card
from aqt import QAction, QMenu, browser, editor, mw

from ..generation_access import (
    ensure_generation_available,
    ensure_paid_feature_available,
)
from ..generation_events import editor_surface, record_editor_generation
from ..note_proccessor import NoteProcessor
from ..telemetry import track_click
from .custom_prompt import CustomImagePrompt, CustomTextPrompt, CustomTTSPrompt
from .generate_affordances import missing_inputs_message, show_generated_note
from .i18n import native_action_text
from .ui_utils import redraw_reviewer_if_showing, show_message_box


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

    def _make_custom_field_success(self) -> Callable[[Optional[str]], None]:
        def _on_success(res: Optional[str]) -> None:
            if res is None:
                return

            note = self.card.note()
            original_fields = [note[name] for name in note.keys()]  # noqa: SIM118
            note[self.field_upper] = res

            # Persist only if already in collection, into the note as it's saved
            # now: its other fields may have changed while the prompt ran.
            if note.id:
                saved = mw.col.get_note(note.id)  # type: ignore
                saved[self.field_upper] = res
                mw.col.update_note(saved)  # type: ignore
                redraw_reviewer_if_showing(note.id)

            # Shows it in either editor, and redraws the Browser's preview.
            show_generated_note(self.editor, note, original_fields)

        return _on_success

    def _on_custom_text(self, _: bool) -> None:
        if not ensure_generation_available("custom_field"):
            return

        CustomTextPrompt(
            note=self.card.note(),
            deck_id=self.card.did,
            field_upper=self.field_upper,
            on_success=self._make_custom_field_success(),
        ).exec()

    def _on_custom_image(self, _: bool) -> None:
        if not ensure_generation_available(
            "custom_field"
        ) or not ensure_paid_feature_available("images", "custom_field"):
            return

        # This should be called with exec instead of show, but
        # for some reason having a webview inside of this dialog
        # causes UI bugs when using exec
        CustomImagePrompt(
            note=self.card.note(),
            deck_id=self.card.did,
            field_upper=self.field_upper,
            on_success=self._make_custom_field_success(),
            parent=self.editor.parentWindow,
        ).show()

    def _on_custom_tts(self, _: bool) -> None:
        if not ensure_generation_available("custom_field"):
            return

        CustomTTSPrompt(
            note=self.card.note(),
            deck_id=self.card.did,
            field_upper=self.field_upper,
            on_success=self._make_custom_field_success(),
        ).exec()

    def run_custom(self, kind: str) -> None:
        """Opens the custom prompt `kind` ("custom_text", "custom_tts" or
        "custom_image") for the field, as its menu item does."""
        track_click(f"field_menu.{kind}")
        {
            "custom_text": self._on_custom_text,
            "custom_tts": self._on_custom_tts,
            "custom_image": self._on_custom_image,
        }[kind](False)
