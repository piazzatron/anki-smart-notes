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
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, cast

import pytest
from anki.decks import DeckId
from fixtures import FREE_PLAN_VOICES

from src.models.smart_fields import (
    ChatGenerationSettings,
    ChatSmartFieldSettings,
    SmartFieldCreate,
    TTSGenerationSettings,
    TTSSmartFieldSettings,
)
from src.services.smart_field_service import SmartFieldService
from src.subscription_provider import VoiceRule
from src.web_catalog import load_web_catalog, newest_announcement, plan_voice


def _google(voice_id: str, model: str = "standard") -> dict[str, str]:
    return {"provider": "google", "model": model, "voiceId": voice_id}


def _settings(voice: dict[str, str]) -> TTSGenerationSettings:
    return TTSGenerationSettings(
        provider=voice["provider"],  # type: ignore[arg-type]
        model=voice["model"],  # type: ignore[arg-type]
        voice_id=voice["voiceId"],
    )


def _voice(voice: dict[str, str], language: str, gender: str) -> dict[str, str]:
    return {**voice, "name": voice["voiceId"], "language": language, "gender": gender}


def _write_catalog(folder: Path, files: dict[str, Any]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (folder / name).write_text(json.dumps(content))
    return folder


VOICES = [
    _voice(_google("ja-JP-Chirp3-HD-Charon", "chirp"), "Japanese", "Male"),
    _voice(_google("cs-CZ-Chirp3-HD-Charon", "chirp"), "Czech", "Male"),
    _voice(_google("sw-KE-Chirp3-HD-Aoede", "chirp"), "Swahili", "Female"),
    _voice(_google("sw-KE-Chirp3-HD-Charon", "chirp"), "Swahili", "Male"),
    _voice(
        {"provider": "openai", "model": "gpt-4o-mini-tts", "voiceId": "ash"},
        "All",
        "Male",
    ),
]
FREE_VOICES = {
    "fallback": {
        "Male": _google("en-US-Standard-A"),
        "Female": _google("en-US-Standard-C"),
    },
    "languages": {
        "Japanese": {
            "Male": _google("ja-JP-Standard-C"),
            "Female": _google("ja-JP-Standard-A"),
        },
        # One free voice, listed for both genders.
        "Czech": {
            "Male": _google("cs-CZ-Standard-B"),
            "Female": _google("cs-CZ-Standard-B"),
        },
    },
}


@pytest.mark.parametrize(
    "saved, rules, expected",
    [
        pytest.param(
            _google("ja-JP-Chirp3-HD-Charon", "chirp"),
            None,
            "ja-JP-Chirp3-HD-Charon",
            id="paid plans keep any voice",
        ),
        pytest.param(
            _google("ja-JP-Standard-B"),
            FREE_PLAN_VOICES,
            "ja-JP-Standard-B",
            id="a free voice is kept",
        ),
        pytest.param(
            _google("ja-JP-Chirp3-HD-Charon", "chirp"),
            FREE_PLAN_VOICES,
            "ja-JP-Standard-C",
            id="the free voice for its language and gender",
        ),
        pytest.param(
            _google("cs-CZ-Chirp3-HD-Charon", "chirp"),
            FREE_PLAN_VOICES,
            "cs-CZ-Standard-B",
            id="a language's only free voice",
        ),
        pytest.param(
            _google("sw-KE-Chirp3-HD-Aoede", "chirp"),
            FREE_PLAN_VOICES,
            "en-US-Standard-C",
            id="no free voice in its language: the US English one of its gender",
        ),
        pytest.param(
            {"provider": "openai", "model": "gpt-4o-mini-tts", "voiceId": "ash"},
            FREE_PLAN_VOICES,
            "en-US-Standard-A",
            id="a voice with no single language: the US English one of its gender",
        ),
        pytest.param(
            _google("xx-XX-Wavenet-A", "wavenet"),
            FREE_PLAN_VOICES,
            "en-US-Standard-C",
            id="a voice no longer offered: the US English fallback",
        ),
    ],
)
def test_plan_voice(
    tmp_path: Path,
    saved: dict[str, str],
    rules: Optional[list[Any]],
    expected: str,
) -> None:
    load_web_catalog(
        _write_catalog(
            tmp_path / "catalog",
            {"voices.json": VOICES, "free-voices.json": FREE_VOICES},
        )
    )

    voice = plan_voice(_settings(saved), cast(Optional[list[VoiceRule]], rules))

    assert voice is not None
    assert voice.voice_id == expected


def test_plan_voice_skips_disallowed_voices_before_any_build(tmp_path: Path) -> None:
    load_web_catalog(None)

    paid = _settings(_google("ja-JP-Chirp3-HD-Charon", "chirp"))
    free = _settings(_google("ja-JP-Standard-B"))
    rules = cast(list[VoiceRule], FREE_PLAN_VOICES)
    assert plan_voice(paid, rules) is None
    assert plan_voice(free, rules) == free


def test_newest_announcement_skips_drafts(tmp_path: Path) -> None:
    load_web_catalog(
        _write_catalog(
            tmp_path / "catalog",
            {
                "changelog.json": [
                    {"id": "next", "draft": True},
                    {"id": "latest"},
                    {"id": "older"},
                ]
            },
        )
    )
    assert newest_announcement() == "latest"

    load_web_catalog(None)
    assert newest_announcement() is None


def test_catalog_with_non_ascii_text_loads_under_an_ascii_locale(
    tmp_path: Path,
) -> None:
    # Anki started without LANG gets an ASCII locale encoding (ANK-860). That
    # can't be changed inside a running interpreter, so load in a child one.
    folder = tmp_path / "catalog"
    folder.mkdir()
    (folder / "changelog.json").write_text(
        json.dumps(
            [{"id": "décembre", "title": "Voix améliorées"}], ensure_ascii=False
        ),
        encoding="utf-8",
    )
    script = (
        "import codecs, locale, os, sys\n"
        "assert codecs.lookup(locale.getpreferredencoding(False)).name == 'ascii'\n"
        # Anki's import exits unless file names are UTF-8, which macOS always
        # has whatever the locale; Linux follows the locale.
        "sys.getfilesystemencoding = lambda: 'utf-8'\n"
        "os.environ['IS_TEST'] = 'True'\n"
        "import src.app_state\n"
        "from pathlib import Path\n"
        "from src.web_catalog import load_web_catalog, newest_announcement\n"
        "load_web_catalog(Path(sys.argv[1]))\n"
        "sys.stdout.buffer.write(newest_announcement().encode('utf-8'))\n"
    )
    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }

    result = subprocess.run(
        [sys.executable, "-c", script, str(folder)],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout.decode("utf-8") == "décembre"


@pytest.fixture
def sqlite_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migrated_database: Path
) -> None:
    import src.database.connection

    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(tmp_path / "smart_notes.sqlite3"),
    )
    shutil.copy(migrated_database, tmp_path / "smart_notes.sqlite3")


def test_retired_names_move_saved_settings_in_every_profile(
    tmp_path: Path, sqlite_database: None
) -> None:
    retired_voice = _google("en-US-Wavenet-A", "wavenet")
    profiles = [
        SmartFieldService(get_profile_name=lambda name=name: name)
        for name in ("User 1", "User 2")
    ]
    for service in profiles:
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=1,
                deck_id=DeckId(1),
                target_field_name="Back",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Front}}",
                    provider="anthropic",
                    model="claude-old",  # type: ignore[arg-type]
                    reasoning_level="off",
                    web_search_enabled=False,
                    strip_html=True,
                ),
            )
        )
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=1,
                deck_id=DeckId(1),
                target_field_name="Audio",
                enabled=True,
                settings=TTSSmartFieldSettings(
                    source_field_name="Front",
                    provider="google",
                    model="wavenet",  # type: ignore[arg-type]
                    voice_id="en-US-Wavenet-A",
                ),
            )
        )
    profiles[0].save_chat_defaults(
        ChatGenerationSettings(
            provider="anthropic",
            model="claude-old",  # type: ignore[arg-type]
            reasoning_level="off",
            web_search_enabled=False,
            strip_html=True,
        )
    )
    profiles[0].save_tts_defaults(_settings(retired_voice))
    catalog = _write_catalog(
        tmp_path / "catalog",
        {
            "retired-names.json": {
                "models": {"claude-old": {"provider": "openai", "model": "gpt-new"}},
                "voices": [
                    {
                        "from": retired_voice,
                        "to": _google("en-US-Chirp3-HD-Achird", "chirp"),
                    }
                ],
            }
        },
    )

    # Applying the list again, as each startup does, changes nothing more.
    load_web_catalog(catalog)
    load_web_catalog(catalog)

    defaults = profiles[0].get_generation_defaults()
    assert (defaults.chat.provider, defaults.chat.model) == ("openai", "gpt-new")
    assert defaults.tts == _settings(_google("en-US-Chirp3-HD-Achird", "chirp"))
    for service in profiles:
        settings = {
            field.target_field_name: field.settings
            for field in service.get_all_smart_fields()
        }
        assert isinstance(settings["Back"], ChatSmartFieldSettings)
        assert (settings["Back"].provider, settings["Back"].model) == (
            "openai",
            "gpt-new",
        )
        assert isinstance(settings["Audio"], TTSSmartFieldSettings)
        assert settings["Audio"].voice_id == "en-US-Chirp3-HD-Achird"
