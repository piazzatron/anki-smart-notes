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
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fixtures import MockNote

import src.services.custom_prompt_service as service
import src.ui.field_menu as field_menu
from src.web.dto import parse_custom_prompt

CHAT = {
    "provider": "auto",
    "model": "auto",
    "reasoningLevel": "off",
    "webSearchEnabled": False,
    "stripHtml": True,
}
IMAGE = {
    "provider": "openai",
    "model": "gpt-image-2.5-flare-low",
    "stripHtml": True,
    "imageStyle": "cartoon",
}


def voice(provider: str) -> dict[str, str]:
    return {"provider": provider, "model": provider, "voiceId": "1"}


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The model providers, and the media folder as the files written to it."""
    resolver = service.field_resolver
    ask, draw, speak = (
        AsyncMock(return_value="**hello**\n"),
        AsyncMock(return_value={"data": b"img", "content_type": "image/png"}),
        AsyncMock(return_value=b"audio"),
    )
    media: dict[str, bytes] = {}
    monkeypatch.setattr("src.field_resolver.is_capacity_remaining", lambda: True)
    monkeypatch.setattr("src.field_resolver.is_free_plan", lambda: False)
    monkeypatch.setattr(resolver.chat_provider, "async_get_chat_response", ask)
    monkeypatch.setattr(resolver.image_provider, "async_get_image_response", draw)
    monkeypatch.setattr(resolver.tts_provider, "async_get_tts_response", speak)
    monkeypatch.setattr(
        service, "write_media", lambda name, data: media.update({name: data}) or name
    )
    monkeypatch.setattr(service, "_targets", {})
    return {"ask": ask, "media": media}


def open_target(note: MockNote, written: list[str]) -> str:
    return service.add_target(
        note=note,  # type: ignore[arg-type]
        deck_id=1,  # type: ignore[arg-type]
        field="Back",
        write=written.append,
    )


def generate(
    target_id: str, field_type: str, settings: dict[str, Any], prompt: str
) -> dict[str, Any]:
    request = parse_custom_prompt(
        {
            "id": target_id,
            "fieldType": field_type,
            "prompt": prompt,
            "settings": settings,
        }
    )
    return asyncio.run(service.generate(request))


def test_text_fills_in_fields_and_saves_as_the_user_left_it(
    providers: dict[str, Any],
) -> None:
    written: list[str] = []
    target = open_target(MockNote({"Front": "<b>hola</b>", "Back": ""}), written)

    result = generate(target, "chat", CHAT, "Translate {{Front}}")

    assert providers["ask"].call_args.args[0] == "Translate hola"
    assert result == {"text": "**hello**"}
    assert written == []

    service.save(target, "**hello** there\nyou")
    assert written == ["<strong>hello</strong> there<br>you"]
    # The window closes on a save, so its target is gone.
    with pytest.raises(ValueError):
        service.save(target, "again")


@pytest.mark.parametrize(
    ("field_type", "settings", "ext", "start"),
    [
        ("image", IMAGE, "png", '<img src="'),
        ("tts", voice("google"), "mp3", "[sound:"),
        ("tts", voice("voicevox"), "wav", "[sound:"),
    ],
)
def test_media_reaches_the_collection_only_on_save(
    providers: dict[str, Any],
    field_type: str,
    settings: dict[str, Any],
    ext: str,
    start: str,
) -> None:
    written: list[str] = []
    target = open_target(MockNote({"Front": "hola", "Back": ""}), written)

    generate(target, field_type, settings, "hola")
    assert providers["media"] == {}

    service.save(target, None)
    (name,) = providers["media"]
    assert name.endswith(f".{ext}")
    assert written[0].startswith(f"{start}{name}")


def test_an_empty_field_is_named_instead_of_generating(
    providers: dict[str, Any],
) -> None:
    target = open_target(MockNote({"Front": "", "Back": ""}), [])

    with pytest.raises(ValueError, match="Front"):
        generate(target, "chat", CHAT, "Translate {{Front}}")
    providers["ask"].assert_not_called()


def test_a_voice_is_offered_the_fields_with_text(providers: dict[str, Any]) -> None:
    note = MockNote({"Front": "<b>hola</b>", "Sound": "[sound:a.mp3]", "Back": ""})

    assert service.field_texts(open_target(note, [])) == {"Front": "hola"}


def field_menu_on(note: MockNote, editor_note: object) -> field_menu.FieldMenu:
    return field_menu.FieldMenu(
        editor_instance=MagicMock(note=editor_note),
        menu=None,
        processor=MagicMock(),
        card=MagicMock(note=lambda: note),
        field_upper="Back",
        is_smart_field=False,
    )


@pytest.mark.parametrize("still_shown", [True, False])
def test_an_unsaved_note_is_written_only_while_its_editor_shows_it(
    monkeypatch: pytest.MonkeyPatch, still_shown: bool
) -> None:
    note = MockNote({"Front": "hola", "Back": ""}, note_id=0)
    monkeypatch.setattr(field_menu, "show_generated_note", MagicMock())
    menu = field_menu_on(note, note if still_shown else object())

    if still_shown:
        menu.write_custom_result("hello")
    else:
        with pytest.raises(ValueError):
            menu.write_custom_result("hello")
    assert note["Back"] == ("hello" if still_shown else "")


def test_a_note_added_while_the_window_was_open_keeps_its_newer_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = MockNote({"Front": "hola", "Back": ""}, note_id=0)
    menu = field_menu_on(note, object())
    saved: list[dict[str, str]] = []
    col = MagicMock(update_note=lambda n: saved.append(dict(n.items())))
    monkeypatch.setattr(field_menu, "mw", MagicMock(col=col))
    monkeypatch.setattr(field_menu, "redraw_reviewer_if_showing", MagicMock())
    monkeypatch.setattr(field_menu, "show_generated_note", MagicMock())

    note.id = 7
    note.load = lambda: note.__setitem__("Front", "adiós")  # type: ignore[attr-defined]
    menu.write_custom_result("bye")

    assert saved == [{"Front": "adiós", "Back": "bye"}]
