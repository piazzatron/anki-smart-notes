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

"""
Runs the one-off Custom Text, Custom TTS and Custom Image prompts.

Each time one is opened from a field's menu it gets a target: the note, the field
and how to write into it. The web window names its target by id, generates as many
times as the user likes, and saves the last result into the field.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional, Union
from uuid import uuid4

from anki.decks import DeckId
from anki.notes import Note

from ..field_resolver import field_resolver
from ..logger import logger
from ..markdown import convert_markdown_to_html
from ..media_utils import data_url, ext_from_content_type, get_media_path, write_media
from ..models.smart_fields import (
    ChatGenerationSettings,
    ImageGenerationSettings,
    TTSGenerationSettings,
)
from ..prompt_helpers import get_empty_prompt_fields, html_to_text


@dataclass(frozen=True)
class CustomPromptRequest:
    target_id: str
    prompt: str
    settings: Union[
        ChatGenerationSettings, TTSGenerationSettings, ImageGenerationSettings
    ]


@dataclass(frozen=True)
class _Media:
    data: bytes
    ext: str


# Told how writing a result went: None, or why it couldn't be written.
WriteDone = Callable[[Optional[str]], None]


@dataclass
class _Target:
    note: Note
    deck_id: DeckId
    field: str
    # Writes a value into the field, in the editor and the collection.
    write: Callable[[str, WriteDone], None]
    # The last image or audio generated, not yet in the media folder.
    media: Optional[_Media] = None


_targets: dict[str, _Target] = {}


def add_target(
    *, note: Note, deck_id: DeckId, field: str, write: Callable[[str, WriteDone], None]
) -> str:
    target_id = uuid4().hex
    _targets[target_id] = _Target(note, deck_id, field, write)
    return target_id


def clear_targets() -> None:
    _targets.clear()


def _get_target(target_id: str) -> _Target:
    target = _targets.get(target_id)
    if target is None:
        logger.info("Custom prompt refused: its window is out of date")
        raise ValueError("Open this again from the field's right-click menu.")
    return target


def field_texts(target_id: str) -> dict[str, str]:
    """The note's fields that have text, to show what a voice would read."""
    note = _get_target(target_id).note
    texts = {name: html_to_text(value) for name, value in note.items()}  # type: ignore[attr-defined]
    return {name: text for name, text in texts.items() if text}


async def generate(request: CustomPromptRequest) -> dict[str, Any]:
    """Generates for the target's note and returns the result to show, without
    touching the note. Text comes back as Markdown, which the user can edit."""
    target, settings = _get_target(request.target_id), request.settings
    # Voice reads its field as written: it's stripped on the server, not here.
    strip_html = not isinstance(settings, TTSGenerationSettings) and settings.strip_html
    empty = get_empty_prompt_fields(request.prompt, target.note, strip_html)
    if empty:
        logger.info(f"Custom prompt refused: {len(empty)} of its fields are empty")
        raise ValueError(f"This prompt uses fields with no text: {', '.join(empty)}.")

    # The settings hold model names and switches, nothing the user wrote.
    logger.info(f"Custom prompt: {len(request.prompt)} characters, {settings}")
    if isinstance(settings, ChatGenerationSettings):
        text = await field_resolver.get_chat_response(
            note=target.note,
            deck_id=target.deck_id,
            prompt=request.prompt,
            model=settings.model,
            provider=settings.provider,
            field_lower=target.field.lower(),
            should_convert_to_html=False,
            strip_html=strip_html,
            web_search=settings.web_search_enabled,
            reasoning_level=settings.reasoning_level,
            surface="custom_field",
            field=target.field,
        )
        if not text:
            raise _nothing_generated("text")
        return {"text": text.strip()}

    if isinstance(settings, ImageGenerationSettings):
        image = await field_resolver.get_image_response(
            note=target.note,
            input_text=request.prompt,
            model=settings.model,
            provider=settings.provider,
            style=settings.image_style,
            strip_html=strip_html,
            surface="custom_field",
            field=target.field,
        )
        if not image:
            raise _nothing_generated("image")
        content_type = image["content_type"]
        target.media = _Media(image["data"], ext_from_content_type(content_type))
        return {"dataUrl": data_url(image["data"], content_type)}

    audio = await field_resolver.get_tts_response(
        note=target.note,
        input_text=request.prompt,
        model=settings.model,
        provider=settings.provider,
        voice=settings.voice_id,
        surface="custom_field",
        field=target.field,
    )
    if not audio:
        raise _nothing_generated("audio")
    ext = "wav" if settings.provider == "voicevox" else "mp3"
    target.media = _Media(audio, ext)
    return {"dataUrl": data_url(audio, "audio/wav" if ext == "wav" else "audio/mpeg")}


def save(target_id: str, text: Optional[str], on_done: WriteDone) -> None:
    """Puts the result into the field: `text` as the user left it, or the last image
    or audio generated, and calls `on_done` once it's there, or with why it isn't. The
    target stays until then, so a refused result can be saved again. Main thread only."""
    target = _get_target(target_id)
    if text is not None:
        value = convert_markdown_to_html(text.strip())
    elif target.media is not None:
        media = target.media
        path = write_media(
            get_media_path(target.note, target.field, media.ext), media.data
        )
        if path is None:
            logger.info("Custom prompt result refused: the collection is closed")
            raise ValueError("Anki's collection is not open")
        is_audio = media.ext in ("mp3", "wav")
        value = f"[sound:{path}]" if is_audio else f'<img src="{path}"/>'
    else:
        logger.info("Custom prompt result refused: nothing generated")
        raise ValueError("Nothing has been generated yet")

    def on_written(problem: Optional[str]) -> None:
        if problem is None:
            _targets.pop(target_id, None)
            logger.info("Saved a custom prompt's result to its field")
        on_done(problem)

    target.write(value, on_written)


def _nothing_generated(kind: str) -> ValueError:
    logger.info(f"Custom {kind} prompt returned nothing")
    return ValueError("Nothing was generated. Check your plan's credits and try again.")
