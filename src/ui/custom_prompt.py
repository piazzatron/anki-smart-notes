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

# Note to future self / contributors:
# these classes are fairly brittle & tightly coupled, and deviate a good bit from
# existing patterns in the codebase (making heavy use of inheritance, using StateManager in an adhoc-way, etc)
import html
from collections.abc import Callable
from typing import Optional, TypedDict

from anki.decks import DeckId
from anki.notes import Note
from aqt import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpacerItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..api_client import DailyCardLimitError, UserDisplayableError
from ..app_state import allowed_voices, is_capacity_remaining
from ..field_resolver import field_resolver
from ..generation_access import open_daily_limit_upgrade_ui
from ..image_provider import ImageResponse
from ..logger import logger
from ..media_utils import ext_from_content_type, get_media_path, write_media
from ..models.smart_fields import TTSGenerationSettings, TTSSmartFieldSettings
from ..prompt_helpers import interpolate_prompt
from ..sentry import run_async_in_background_with_sentry
from ..services.smart_field_service import smart_field_service
from ..tts_utils import play_audio
from ..utils.notes_utils import (
    get_note_type,
    get_note_type_id,
    get_valid_fields_for_prompt,
)
from ..web_app import open_window
from ..web_catalog import is_voice_allowed
from .chat_options import ChatOptions
from .image_displayer import ImageDisplayer
from .image_options import ImageOptions
from .reactive_combo_box import ReactiveComboBox
from .state_manager import StateManager
from .tts_options import TTSOptions
from .ui_utils import font_small, show_message_box


class CustomPrompt(QDialog):
    _initial_prompt: Optional[str]
    _generate_button: QPushButton
    _save_button: QPushButton
    _loading: bool = False
    _prompt_window: QTextEdit
    _note: Note
    _deck_id: DeckId
    _on_success: Callable[[Optional[str]], None]
    _field_upper: str

    def __init__(
        self,
        note: Note,
        deck_id: DeckId,
        field_upper: str,
        on_success: Callable[[Optional[str]], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent=parent)
        matching_smart_field = next(
            (
                smart_field
                for smart_field in smart_field_service.get_smart_fields_for_note(
                    get_note_type_id(note), deck_id, include_global=True
                )
                if smart_field.target_field_name.lower() == field_upper.lower()
            ),
            None,
        )
        if matching_smart_field is None:
            self._initial_prompt = None
        elif isinstance(matching_smart_field.settings, TTSSmartFieldSettings):
            self._initial_prompt = (
                "{{" + matching_smart_field.settings.source_field_name + "}}"
            )
        else:
            self._initial_prompt = matching_smart_field.settings.prompt_text
        self._note = note
        self._deck_id = deck_id
        self._field_upper = field_upper
        self._on_success = on_success

        self._setup_ui()

    def on_generate(self) -> None:
        raise Exception("Not Implemented")

    def render_custom_model(self) -> QWidget:
        raise Exception("Not implemented")

    def render_to_text(self) -> Optional[str]:
        raise Exception("Not Implemented")

    def render_response_box(self) -> QWidget:
        raise Exception("Not Implemented")

    def has_output(self) -> bool:
        raise Exception("Not Implemented")

    def update_ui_states(self) -> None:
        raise Exception("Not implemented")

    def setup_ui(self) -> None:
        pass

    def _setup_ui(self) -> None:
        container = QVBoxLayout()

        box_layout = QHBoxLayout()
        box = QGroupBox()
        box.setLayout(box_layout)
        self.setWindowTitle("⚙️ Prompt Palette")
        self.setMinimumWidth(600)

        # Left
        left_container = QWidget()
        self.left_layout = QVBoxLayout()
        left_container.setLayout(self.left_layout)
        self._prompt_window = QTextEdit()
        self._prompt_window.setText(self._initial_prompt)
        self._prompt_window.textChanged.connect(self._on_prompt_changed)
        self._generate_button = QPushButton("Generate")
        self._generate_button.clicked.connect(self._on_generate)

        valid_fields = QLabel(
            "Valid fields: "
            + ", ".join(
                [
                    "{{" + field + "}} "
                    for field in get_valid_fields_for_prompt(
                        get_note_type(self._note), self._deck_id, self._field_upper
                    )
                ]
            )
        )
        valid_fields.setWordWrap(True)
        valid_fields.setFont(font_small)
        valid_fields.setMaximumWidth(600)

        self.left_layout.addWidget(QLabel("💬 Prompt"))
        self.left_layout.addWidget(self._prompt_window)
        self.left_layout.addWidget(valid_fields)
        self.left_layout.addWidget(self._generate_button)

        # Right
        self.right_container = QWidget()
        right_layout = QVBoxLayout()
        self.right_container.setLayout(right_layout)

        self._response_edit = QTextEdit()
        self._response_edit.setReadOnly(True)

        right_layout.addWidget(QLabel("✨ Response"))
        right_layout.addWidget(self.render_response_box())

        box_layout.addWidget(left_container)
        box_layout.addWidget(self.right_container)

        # Custom model

        container.addWidget(box)
        container.addItem(QSpacerItem(0, 16))
        container.addWidget(self._render_custom_model())

        self._save_button = QPushButton("Save Result")
        self._save_button.setEnabled(False)

        standard_buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)

        standard_buttons.addButton(
            self._save_button, QDialogButtonBox.ButtonRole.AcceptRole
        )

        standard_buttons.accepted.connect(self._on_save_result)
        standard_buttons.rejected.connect(self.close)
        container.addWidget(standard_buttons)

        self.setLayout(container)
        self.setup_ui()
        # Qt opens a window at no more than two thirds of the screen's height,
        # which squashed the settings rows, so open it at the size it asks for.
        screen = self.screen()
        size = self.sizeHint()
        self.resize(
            size.boundedTo(screen.availableGeometry().size()) if screen else size
        )

    def _render_custom_model(self) -> QWidget:
        container = QGroupBox("⚙️ Custom Settings")
        layout = QVBoxLayout()
        container.setLayout(layout)
        layout.addWidget(self.render_custom_model())

        return container

    def _on_save_result(self) -> None:
        res = self.render_to_text()
        if res is not None:
            self._on_success(res)
        self.accept()

    def _on_prompt_changed(self) -> None:
        self._update_ui_states()

    def reject(self):
        if not self.has_output() or show_message_box(
            "Close and lose results?", show_cancel=True
        ):
            QDialog.reject(self)

    def _close_for_upgrade(self, open_upgrade: Callable[[], None]) -> None:
        """The dialog is modal, so an upgrade sheet opens only once it has closed.
        The user can keep an unsaved result by cancelling the close."""
        self._loading = False
        self._update_ui_states()
        self.reject()
        if not self.isVisible():
            open_upgrade()

    def _on_generate(self) -> None:
        self._loading = True
        self._update_ui_states()
        self.on_generate()

    def _update_ui_states(self) -> None:
        self._save_button.setEnabled(not self._loading and self.has_output())
        self._generate_button.setEnabled(
            not self._loading and bool(self._prompt_window.toPlainText())
        )
        self.update_ui_states()


class CustomTextPrompt(CustomPrompt):
    _response_edit: QTextEdit
    _chat_options: ChatOptions
    # The response as generated, and the text the box showed for it.
    _response: str = ""
    _response_shown: str = ""

    def render_response_box(self) -> QWidget:
        self._response_edit = QTextEdit()
        self._response_edit.setReadOnly(True)
        return self._response_edit

    def on_generate(self) -> None:
        prompt = self._prompt_window.toPlainText()

        def on_success(text: str):
            self._loading = False
            self._response_edit.setText(text)
            self._response = text
            self._response_shown = self._response_edit.toPlainText()
            self._update_ui_states()

        def on_error(error: Exception):
            self._loading = False
            self._update_ui_states()
            if isinstance(error, DailyCardLimitError):
                self._close_for_upgrade(open_daily_limit_upgrade_ui)
                return

            msg = f"Error generating text: {error}"
            logger.error(msg)
            show_message_box(msg)

        async def generate_text():
            return await field_resolver.get_chat_response(
                note=self._note,
                deck_id=self._deck_id,
                prompt=prompt,
                field_lower=self._field_upper.lower(),
                model=self._chat_options.state.s["chat_model"],
                provider=self._chat_options.state.s["chat_provider"],
                should_convert_to_html=True,
                strip_html=True,
                web_search=self._chat_options.state.s["chat_web_search"],
                reasoning_level=self._chat_options.state.s["chat_reasoning_level"],
                surface="custom_field",
                field=self._field_upper,
            )

        run_async_in_background_with_sentry(generate_text, on_success, on_error)

    def render_custom_model(self) -> QWidget:
        self._chat_options = ChatOptions()
        return self._chat_options

    def has_output(self) -> bool:
        return bool(self._response_edit.toPlainText())

    def render_to_text(self) -> Optional[str]:
        # The box holds the response as a whole Qt rich text document, so save the
        # response itself, or the user's text if they edited it.
        shown = self._response_edit.toPlainText()
        if shown == self._response_shown:
            return self._response
        return html.escape(shown).replace("\n", "<br>")

    def update_ui_states(self) -> None:
        self._response_edit.setReadOnly(self._loading)


class CustomImagePrompt(CustomPrompt):
    response_image: ImageDisplayer
    raw_image: Optional[ImageResponse] = None
    image_options: ImageOptions

    def render_response_box(self) -> QWidget:
        self.response_image = ImageDisplayer(parent=self)
        return self.response_image

    def on_generate(self) -> None:
        prompt = self._prompt_window.toPlainText()

        def on_success(image: ImageResponse):
            logger.debug("Got image")
            self._loading = False
            self.raw_image = image
            self._update_ui_states()

        def on_error(error: Exception):
            if isinstance(error, UserDisplayableError):
                logger.info(f"User-displayable image generation error: {error}")
                show_message_box(str(error))
                self._loading = False
                self._update_ui_states()
                return

            logger.error(f"Error generating image: {error}")
            show_message_box("Error generating image: " + str(error))
            self._loading = False
            self._update_ui_states()

        async def generate_image():
            return await field_resolver.get_image_response(
                note=self._note,
                input_text=prompt,
                model=self.image_options.state.s["image_model"],
                provider=self.image_options.state.s["image_provider"],
                style="none",
                strip_html=True,
                surface="custom_field",
                field=self._field_upper,
            )

        run_async_in_background_with_sentry(generate_image, on_success, on_error)

    def render_custom_model(self) -> QWidget:
        self.image_options = ImageOptions()
        return self.image_options

    def has_output(self) -> bool:
        return bool(self.raw_image)

    def render_to_text(self) -> Optional[str]:
        if not self.raw_image:
            return None
        ext = ext_from_content_type(self.raw_image["content_type"])
        file_name = get_media_path(self._note, self._field_upper, ext)
        path = write_media(file_name, self.raw_image["data"])
        return f'<img src="{path}"/>'

    def update_ui_states(self) -> None:
        if self.raw_image:
            self.response_image.set_image(
                self.raw_image["data"], self.raw_image["content_type"]
            )


class TTSPromptState(TypedDict):
    source_field: str
    source_fields: list[str]


class CustomTTSPrompt(CustomPrompt):
    audio: Optional[bytes] = None

    def __init__(
        self,
        note: Note,
        deck_id: DeckId,
        field_upper: str,
        on_success: Callable[[Optional[str]], None],
    ) -> None:
        self._note = note
        self._deck_id = deck_id
        self._field_upper = field_upper

        source_fields = get_valid_fields_for_prompt(
            get_note_type(self._note), self._deck_id, self._field_upper
        )
        self.state = StateManager[TTSPromptState](
            {"source_fields": source_fields, "source_field": source_fields[0]}
        )

        super().__init__(
            note=note, deck_id=deck_id, field_upper=field_upper, on_success=on_success
        )

    def render_response_box(self) -> QWidget:
        # Create a play button from a QIcon
        self.play_button = QPushButton("▶️ Play")
        self.play_button.setEnabled(False)
        return self.play_button

    def on_generate(self) -> None:
        prompt = self._prompt_window.toPlainText()
        voice = TTSGenerationSettings(
            provider=self.tts_options.state.s["tts_provider"],
            model=self.tts_options.state.s["tts_model"],
            voice_id=self.tts_options.state.s["tts_voice"],
        )

        # A voice the plan doesn't include (on the free plan, anything but a
        # Google Standard voice) opens the upgrade sheet instead.
        if not is_voice_allowed(voice, allowed_voices()):
            self._close_for_upgrade(
                lambda: open_window("upgrade", {"feature": "voice"})
            )
            return

        async def get_tts_response():
            return await field_resolver.get_tts_response(
                note=self._note,
                input_text=prompt,
                model=voice.model,
                provider=voice.provider,
                voice=voice.voice_id,
                surface="custom_field",
                field=self._field_upper,
            )

        def on_success(audio: Optional[bytes]):
            self._loading = False
            self.audio = audio

            self._update_ui_states()

            if not audio:
                # get_tts_response returns nothing when the prompt's fields are
                # empty or the account can't generate, so tell the user which.
                if not interpolate_prompt(prompt, self._note, strip_html=False):
                    msg = "Couldn't generate audio: a field this prompt uses is empty."
                elif not is_capacity_remaining():
                    msg = "Couldn't generate audio: generation is unavailable for this account (out of credits, plan expired, or signed out)."
                else:
                    msg = "Couldn't generate audio: no audio was returned. Try again."
                logger.info(f"Custom TTS prompt returned no audio: {msg}")
                show_message_box(msg)
                return

            play_audio(audio)

        def on_failure(error: Exception):
            self._loading = False
            self._update_ui_states()
            if isinstance(error, DailyCardLimitError):
                self._close_for_upgrade(open_daily_limit_upgrade_ui)

        run_async_in_background_with_sentry(
            get_tts_response, on_success=on_success, on_failure=on_failure
        )

    def render_custom_model(self) -> QWidget:
        self.tts_options = TTSOptions(extras_visible=False)
        return self.tts_options

    def has_output(self) -> bool:
        return bool(self.audio)

    def render_to_text(self) -> Optional[str]:
        if not self.audio:
            return None
        file_name = get_media_path(self._note, self._field_upper, "mp3")
        path = write_media(file_name, self.audio)
        return f"[sound:{path}]"

    def update_ui_states(self) -> None:
        self.play_button.setEnabled(not self._loading and self.has_output())

    def setup_ui(self) -> None:
        self.source_combo = ReactiveComboBox(
            self.state, "source_fields", "source_field"
        )

        def update_source_combo(pick: str):
            self._prompt_window.setText(f"{{{{{pick}}}}}")

        update_source_combo(self.state.s["source_field"])

        self.source_combo.on_change.connect(update_source_combo)
        self.left_layout.addItem(QSpacerItem(0, 16))
        self.left_layout.addWidget(QLabel("Source Field"))
        self.left_layout.addWidget(self.source_combo)
        self.right_container.hide()
