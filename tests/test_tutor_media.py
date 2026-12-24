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
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fixtures import FREE_PLAN_VOICES, sample_voice

import src.services.tutor_media as tutor_media
from src.models.smart_fields import ImageGenerationSettings, TTSGenerationSettings
from src.web.dto import parse_tutor_generate_media


def test_free_plan_tutor_speech_uses_an_allowed_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The default voice is a paid one; the free plan allows Google Standard.
    monkeypatch.setattr(tutor_media, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(tutor_media, "allowed_voices", lambda: FREE_PLAN_VOICES)
    monkeypatch.setattr(
        tutor_media,
        "get_voice_catalog",
        lambda: [
            sample_voice("google", "neural", "ja-JP-Neural2-C", "Japanese", "Male"),
            sample_voice("google", "standard", "ja-JP-Standard-C", "Japanese", "Male"),
        ],
    )
    monkeypatch.setattr(
        tutor_media.smart_field_service,
        "get_tts_defaults",
        lambda: TTSGenerationSettings(
            provider=cast(Any, "google"),
            model=cast(Any, "neural"),
            voice_id="ja-JP-Neural2-C",
        ),
    )
    speak = AsyncMock(return_value=b"mp3")
    monkeypatch.setattr(tutor_media.tts_provider, "async_get_tts_response", speak)
    monkeypatch.setattr(tutor_media, "write_media", lambda name, data: name)

    asyncio.run(tutor_media.generate_media({"kind": "audio", "prompt": "食べる"}))

    assert speak.call_args.kwargs["model"] == "standard"
    assert speak.call_args.kwargs["voice"] == "ja-JP-Standard-C"


@pytest.mark.parametrize(
    ("asked", "sent"),
    [
        ({}, ("flux-3-image-klein", "runware", "cartoon")),
        ({"imageStyle": "realistic"}, ("flux-3-image-klein", "runware", "realistic")),
        (
            {"model": "z-image-turbo", "provider": "replicate"},
            ("z-image-turbo", "replicate", "cartoon"),
        ),
    ],
)
def test_tutor_images_use_the_defaults_but_for_what_was_asked(
    monkeypatch: pytest.MonkeyPatch, asked: dict[str, str], sent: tuple[str, str, str]
) -> None:
    monkeypatch.setattr(tutor_media, "is_capacity_remaining", lambda: True)
    monkeypatch.setattr(
        tutor_media.smart_field_service,
        "get_image_defaults",
        lambda: ImageGenerationSettings(
            provider="runware",
            model="flux-3-image-klein",
            strip_html=True,
            image_style="cartoon",
        ),
    )
    draw = AsyncMock(return_value={"data": b"webp", "content_type": "image/webp"})
    monkeypatch.setattr(tutor_media.image_provider, "async_get_image_response", draw)
    monkeypatch.setattr(tutor_media, "write_media", lambda name, data: name)

    request = parse_tutor_generate_media({"kind": "image", "prompt": "a fox", **asked})
    asyncio.run(tutor_media.generate_media(request))

    call = draw.call_args.kwargs
    assert (call["model"], call["provider"], call["style"]) == sent
