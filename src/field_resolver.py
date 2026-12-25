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

from typing import Optional, Union, cast
from uuid import uuid4
from weakref import WeakKeyDictionary

from anki.decks import DeckId
from anki.notes import Note
from aqt import mw

from .app_state import (
    allowed_voices,
    has_legacy_openai_access,
    is_capacity_remaining,
    is_free_plan,
)
from .chat_provider import ChatProvider, chat_provider
from .generation_events import new_stored_generation, remember_generation
from .image_provider import ImageProvider, ImageResponse, image_provider
from .image_utils import download_and_embed_images
from .logger import logger
from .markdown import convert_markdown_to_html
from .media_utils import ext_from_content_type, get_media_path
from .models import (
    ChatModels,
    ChatProviders,
    ChatReasoningLevel,
    ElevenVoices,
    GenerationSurface,
    ImageModels,
    ImageProviders,
    ImageStyle,
    OpenAIVoices,
    SmartFieldType,
    TTSModels,
    TTSProviders,
)
from .models.providers import StoredGeneration
from .models.smart_fields import (
    ChatSmartFieldSettings,
    ImageSmartFieldSettings,
    SmartField,
    TTSGenerationSettings,
    TTSSmartFieldSettings,
)
from .nodes import FieldNode
from .open_ai_client import OpenAIClient, openai_provider
from .prompt_helpers import (
    get_empty_prompt_fields,
    interpolate_prompt,
    strip_sound_tags,
)
from .tts_provider import TTSProvider, tts_provider
from .utils.notes_utils import get_chained_ai_fields, get_note_type
from .web_catalog import plan_voice


class FieldResolver:
    """Turns one DAG node into the text, audio, or image value written to a note."""

    def __init__(
        self,
        openai_provider: OpenAIClient,
        chat_provider: ChatProvider,
        tts_provider: TTSProvider,
        image_provider: ImageProvider,
    ):
        self.openai_provider = openai_provider
        self.chat_provider = chat_provider
        self.tts_provider = tts_provider
        self.image_provider = image_provider

    async def resolve(
        self,
        node: FieldNode,
        note: Note,
        surface: GenerationSurface,
        deck_id: DeckId,
        show_error_box: bool = False,
    ) -> Optional[str]:
        # Only show error box if we're running on the target node
        input = node.input
        field_type: SmartFieldType = node.smart_field.field_type
        settings = node.smart_field.settings
        stored = new_stored_generation(deck_id)

        # The free plan has no image generation. Skip those fields quietly
        # rather than fail every note that has one.
        if field_type == "image" and is_plan_locked(node.smart_field):
            logger.debug(f"Skipping image field {node.field} on the free plan")
            node.skip_reason = "free_plan_lock"
            return None

        if field_type == "tts":
            if not isinstance(settings, TTSSmartFieldSettings):
                raise Exception(f"Unexpected settings for TTS field {node.field}")

            if not is_capacity_remaining():
                logger.debug("Skipping TTS field for locked app")
                node.skip_reason = "locked_app"
                return None

            # A plan that limits voices (the free plan) reads the field with its
            # free voice for that language instead, leaving the saved voice for
            # when the user upgrades. Before any web build has downloaded there's
            # no free voice list, so skip quietly.
            voice = plan_voice(
                TTSGenerationSettings(
                    provider=settings.provider,
                    model=settings.model,
                    voice_id=settings.voice_id,
                ),
                allowed_voices(),
            )
            if voice is None:
                logger.debug(f"Skipping TTS field {node.field}: voice not on plan")
                node.skip_reason = "free_plan_lock"
                return None

            if not mw or not mw.col:
                return None
            media = mw.col.media
            if not media:
                logger.error("No media")
                return None

            # Anki field names are user-defined, so match case-insensitively while
            # preserving the original note field key/value.
            source_value = None
            source_field_name_lower = settings.source_field_name.lower()
            for note_field, value in note.items():  # type: ignore[attr-defined]
                if note_field.lower() == source_field_name_lower:
                    source_value = strip_sound_tags(value)
                    break
            if not source_value:
                node.skip_reason = "inputs_empty"
                return None

            tts_response = await self.get_tts_response(
                note=note,
                input_text=source_value,
                model=voice.model,
                voice=cast(Union[OpenAIVoices, ElevenVoices], voice.voice_id),
                provider=voice.provider,
                show_error_box=show_error_box,
                surface=surface,
                field=node.field_upper,
                stored=stored,
            )

            if not tts_response:
                return None

            audio_ext = "wav" if voice.provider == "voicevox" else "mp3"
            file_name = get_media_path(note, node.field, audio_ext)
            path = media.write_data(file_name, tts_response)

            remember_generation(note, node.field_upper, stored)
            return f"[sound:{path}]"

        elif field_type == "chat":
            if not isinstance(settings, ChatSmartFieldSettings):
                raise Exception(f"Unexpected settings for chat field {node.field}")

            if get_empty_prompt_fields(input, note, settings.strip_html):
                node.skip_reason = "inputs_empty"
                return None

            response = await self.get_chat_response(
                note=note,
                deck_id=node.smart_field.deck_id,
                prompt=input,
                model=settings.model,
                provider=settings.provider,
                field_lower=node.field,
                should_convert_to_html=True,
                strip_html=settings.strip_html,
                web_search=settings.web_search_enabled,
                reasoning_level=settings.reasoning_level,
                show_error_box=show_error_box,
                surface=surface,
                field=node.field_upper,
                stored=stored,
            )
            if response:
                remember_generation(note, node.field_upper, stored)
            return response

        elif field_type == "image":
            if not isinstance(settings, ImageSmartFieldSettings):
                raise Exception(f"Unexpected settings for image field {node.field}")

            if get_empty_prompt_fields(input, note, settings.strip_html):
                node.skip_reason = "inputs_empty"
                return None

            if not mw or not mw.col:
                return None

            media = mw.col.media
            if not media:
                logger.error("No media")
                return None

            image_response = await self.get_image_response(
                note=note,
                input_text=input,
                model=settings.model,
                provider=settings.provider,
                style=settings.image_style,
                strip_html=settings.strip_html,
                show_error_box=show_error_box,
                surface=surface,
                field=node.field_upper,
                stored=stored,
            )
            if not image_response:
                return None

            ext = ext_from_content_type(image_response["content_type"])
            file_name = get_media_path(note, node.field, ext)
            path = media.write_data(file_name, image_response["data"])
            remember_generation(note, node.field_upper, stored)
            return f'<img src="{path}"/>'
        else:
            raise Exception(f"Unexpected note type {field_type}")

    async def get_chat_response(
        self,
        note: Note,
        deck_id: DeckId,
        prompt: str,
        model: ChatModels,
        provider: ChatProviders,
        field_lower: str,
        should_convert_to_html: bool,
        strip_html: bool,
        surface: GenerationSurface,
        field: Optional[str] = None,
        stored: Optional[StoredGeneration] = None,
        web_search: bool = False,
        reasoning_level: ChatReasoningLevel = "off",
        show_error_box: bool = True,
        should_embed_images: bool = True,
    ) -> Optional[str]:
        interpolated_prompt = interpolate_prompt(prompt, note, strip_html)

        if not interpolated_prompt:
            return None

        resp: Optional[str] = None

        # The free plan includes Auto at Standard only. Send that instead of
        # failing, and leave the saved settings for when the user upgrades.
        if is_free_plan():
            provider, model, reasoning_level, web_search = "auto", "auto", "off", False

        if is_capacity_remaining():
            resp = await self.chat_provider.async_get_chat_response(
                interpolated_prompt,
                model=model,
                provider=provider,
                note_id=_server_note_id(note),
                web_search=web_search,
                reasoning_level=reasoning_level,
                surface=surface,
                field=field,
                stored=stored,
            )
        elif has_legacy_openai_access():
            logger.debug("On legacy path....")
            chained_fields = get_chained_ai_fields(
                note_type=get_note_type(note), deck_id=deck_id
            )
            logger.debug(f"Chained fields: {chained_fields}")
            if field_lower in chained_fields:
                logger.debug(f"Skipping chained field: ${field_lower}")
                return None

            resp = await self.openai_provider.async_get_chat_response(
                interpolated_prompt, retry_count=0
            )
        else:
            logger.error("App is at capacity + no API key")
            return None

        if resp and web_search and should_embed_images:
            resp = await download_and_embed_images(
                resp, note, field_lower, show_error_box=show_error_box
            )

        if resp and should_convert_to_html:
            # A reply ending in a newline would otherwise end the field with a <br>.
            resp = convert_markdown_to_html(resp.strip())

        return resp

    async def get_tts_response(
        self,
        note: Note,
        input_text: str,
        model: TTSModels,
        provider: TTSProviders,
        voice: str,
        surface: GenerationSurface,
        field: Optional[str] = None,
        stored: Optional[StoredGeneration] = None,
        show_error_box: bool = True,
    ) -> Optional[bytes]:
        # The server strips HTML from TTS input itself, before it bills.
        interpolated_prompt = interpolate_prompt(input_text, note, strip_html=False)

        if not interpolated_prompt:
            return None

        logger.debug(f"Resolving: {interpolated_prompt}")

        if not is_capacity_remaining():
            logger.debug("App at capacity, returning early")
            return None

        return await self.tts_provider.async_get_tts_response(
            input=interpolated_prompt,
            model=model,
            provider=provider,
            voice=voice,
            note_id=_server_note_id(note),
            surface=surface,
            field=field,
            stored=stored,
        )

    async def get_image_response(
        self,
        note: Note,
        input_text: str,
        model: ImageModels,
        provider: ImageProviders,
        style: ImageStyle,
        strip_html: bool,
        surface: GenerationSurface,
        field: Optional[str] = None,
        stored: Optional[StoredGeneration] = None,
        show_error_box: bool = True,
    ) -> Optional[ImageResponse]:
        if not is_capacity_remaining():
            logger.debug("App at capacity, returning early")
            return None

        interpolated_prompt = interpolate_prompt(input_text, note, strip_html)

        if not interpolated_prompt:
            return None

        return await self.image_provider.async_get_image_response(
            prompt=interpolated_prompt,
            model=model,
            provider=provider,
            style=style,
            note_id=_server_note_id(note),
            surface=surface,
            field=field,
            stored=stored,
        )


def is_plan_locked(smart_field: SmartField) -> bool:
    """Whether the user's plan keeps this Smart Field from generating, so the
    resolver skips it: images on the free plan, or a voice the plan can't use
    (it reads with the plan's own voice when there is one)."""
    if smart_field.field_type == "image":
        return is_free_plan()
    settings = smart_field.settings
    if isinstance(settings, TTSSmartFieldSettings):
        voice = TTSGenerationSettings(
            provider=settings.provider,
            model=settings.model,
            voice_id=settings.voice_id,
        )
        return plan_voice(voice, allowed_voices()) is None
    return False


# Notes in the Add dialog aren't saved yet and all have id 0. Each gets its own
# ID, shared by its fields, so the server counts it as one note toward daily
# and trial note limits.
_unsaved_note_ids: "WeakKeyDictionary[Note, str]" = WeakKeyDictionary()


def _server_note_id(note: Note) -> str:
    if note.id:
        return str(note.id)
    return _unsaved_note_ids.setdefault(note, str(uuid4()))


field_resolver = FieldResolver(
    openai_provider=openai_provider,
    chat_provider=chat_provider,
    tts_provider=tts_provider,
    image_provider=image_provider,
)
