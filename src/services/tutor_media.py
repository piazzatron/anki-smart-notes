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

import uuid
from typing import TYPE_CHECKING

from ..app_state import allowed_voices, is_capacity_remaining
from ..image_provider import image_provider
from ..logger import logger
from ..media_utils import ext_from_content_type, write_media
from ..tts_provider import tts_provider
from ..voice_catalog import get_voice_catalog, plan_voice
from .smart_field_service import smart_field_service

if TYPE_CHECKING:
    from ..web.dto.models import TutorGenerateMediaPayload


async def generate_media(request: "TutorGenerateMediaPayload") -> str:
    """Generates an image or speech with the user's default voice, or default image
    settings but for the ones the request gives, saves it to the collection's media
    folder and returns its file name, ready to go into a field. Runs off the main
    thread, like other generation."""
    kind, prompt = request["kind"], request["prompt"]
    if not prompt.strip():
        raise ValueError("Nothing to generate from")
    if not is_capacity_remaining():
        raise ValueError("Generation is unavailable for this account")
    logger.info(f"Tutor generating {kind} from {len(prompt)} characters")

    if kind == "image":
        image = smart_field_service.get_image_defaults()
        response = await image_provider.async_get_image_response(
            prompt=prompt,
            model=request.get("model", image.model),
            provider=request.get("provider", image.provider),
            style=request.get("imageStyle", image.image_style),
            note_id=None,
            surface="tutor",
        )
        data, ext = response["data"], ext_from_content_type(response["content_type"])
    else:
        # On a plan that limits voices (the free plan), speak with an allowed
        # voice in the default's language, as voice Smart Fields do.
        voice = plan_voice(
            smart_field_service.get_tts_defaults(),
            allowed_voices(),
            get_voice_catalog(),
        )
        if voice is None:
            raise ValueError("Your plan doesn't include a voice for this language")
        data = await tts_provider.async_get_tts_response(
            input=prompt,
            model=voice.model,
            provider=voice.provider,
            voice=voice.voice_id,
            surface="tutor",
        )
        ext = "wav" if voice.provider == "voicevox" else "mp3"

    file_name = write_media(f"smart-notes-tutor-{uuid.uuid4().hex[:12]}.{ext}", data)
    if file_name is None:
        raise ValueError("Anki's collection is not open")
    return file_name
