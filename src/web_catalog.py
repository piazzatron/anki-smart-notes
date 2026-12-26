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

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from .database.connection import open_database
from .models import TTSModels, TTSProviders
from .models.smart_fields import TTSGenerationSettings

if TYPE_CHECKING:
    from .subscription_provider import VoiceRule

# The catalog files the web build ships for the add-on (`web/src/catalog/`).
# Their names and shapes are a contract with every later web build.
_voices: dict[tuple[str, str, str], tuple[str, str]] = {}
_free_voices: dict[str, Any] = {}
_windows: dict[str, dict[str, Any]] = {}
_changelog: list[dict[str, Any]] = []


def load_web_catalog(folder: Optional[Path]) -> None:
    """Reads the voice catalogs and window hints from a web build's `catalog`
    folder into memory, and rewrites saved settings that name a retired model or voice. With no
    folder (no build downloaded yet), voices the plan doesn't allow are skipped."""
    global _voices, _free_voices, _windows, _changelog

    def read(name: str) -> Any:
        path = folder / name if folder else None
        return (
            json.loads(path.read_text(encoding="utf-8"))
            if path and path.exists()
            else None
        )

    _voices = {
        (voice["provider"], voice["model"], voice["voiceId"]): (
            voice["language"],
            voice["gender"],
        )
        for voice in read("voices.json") or []
    }
    _free_voices = read("free-voices.json") or {}
    _windows = read("windows.json") or {}
    _changelog = read("changelog.json") or []

    retired = read("retired-names.json")
    if retired:
        apply_retired_names(retired)


def window_hints(surface: str) -> Optional[dict[str, Any]]:
    """How the web build wants a surface's own window shaped (`windows.json`:
    size, title, placement), or None for a surface shown inside the main window."""
    return _windows.get(surface)


def newest_announcement() -> Optional[str]:
    """The id of the build's newest published What's New announcement
    (`changelog.json`, newest first, drafts skipped), if it has one."""
    return next((entry["id"] for entry in _changelog if not entry.get("draft")), None)


def is_voice_allowed(
    voice: TTSGenerationSettings, rules: Optional[list["VoiceRule"]]
) -> bool:
    """Whether a plan with these voice rules can use a voice. None allows every
    voice."""
    return rules is None or any(
        rule["provider"] == voice.provider
        and rule["model"] == voice.model
        and rule["voiceIdIncludes"] in voice.voice_id
        for rule in rules
    )


def plan_voice(
    voice: TTSGenerationSettings, rules: Optional[list["VoiceRule"]]
) -> Optional[TTSGenerationSettings]:
    """The voice a plan with these rules generates with: this one when it's
    allowed, else the free voice for its language and gender, or a US English one
    when its language has none. The web app picks the same way (`planVoice` in
    `voiceDefaults.ts`)."""
    if is_voice_allowed(voice, rules):
        return voice
    if not _free_voices:
        return None

    language, gender = _voices.get(
        (voice.provider, voice.model, voice.voice_id), (None, None)
    )
    by_gender = _free_voices["languages"].get(language, _free_voices["fallback"])
    free = by_gender["Male" if gender == "Male" else "Female"]
    return TTSGenerationSettings(
        provider=cast(TTSProviders, free["provider"]),
        model=cast(TTSModels, free["model"]),
        voice_id=free["voiceId"],
    )


def apply_retired_names(retired: dict[str, Any]) -> None:
    """Moves saved settings, in every profile, off retired models and voices:
    `{"models": {old: {provider, model}}, "voices": [{from, to}]}`, where a
    voice is `{provider, model, voiceId}`. Settings that follow the defaults have
    no model of their own, so only the default rows and customized ones change."""
    with open_database() as conn:
        for old, new in retired.get("models", {}).items():
            for table in (
                "default_text_generation_settings",
                "text_smart_field_settings",
                "default_image_generation_settings",
                "image_smart_field_settings",
            ):
                conn.execute(
                    f"UPDATE {table} SET provider = ?, model = ? WHERE model = ?",
                    (new["provider"], new["model"], old),
                )
        for voice in retired.get("voices", []):
            old, new = voice["from"], voice["to"]
            for table in (
                "default_tts_generation_settings",
                "tts_smart_field_settings",
            ):
                conn.execute(
                    f"UPDATE {table} SET provider = ?, model = ?, voice_id = ? "
                    "WHERE provider = ? AND model = ? AND voice_id = ?",
                    (
                        new["provider"],
                        new["model"],
                        new["voiceId"],
                        old["provider"],
                        old["model"],
                        old["voiceId"],
                    ),
                )
