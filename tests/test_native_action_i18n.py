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

from pathlib import Path
from typing import get_args

import pytest

import src.ui.i18n as native_i18n
from src.ui.i18n import NativeActionKey
from src.ui.native_action_translations import NATIVE_ACTION_TRANSLATIONS


@pytest.mark.parametrize(
    ("requested_locale", "expected_catalog"),
    [
        ("en_US", "en"),
        ("JA_jp", "ja"),
        ("pt_BR", "pt-BR"),
        ("pt-PT", "pt-PT"),
        ("es_MX", "es"),
        ("unsupported", "en"),
    ],
)
def test_native_action_text_matches_anki_locale(
    monkeypatch: pytest.MonkeyPatch,
    requested_locale: str,
    expected_catalog: str,
) -> None:
    monkeypatch.setattr(native_i18n.lang, "current_lang", requested_locale)

    assert (
        native_i18n.native_action_text("generate_smart_fields")
        == NATIVE_ACTION_TRANSLATIONS[expected_catalog]["generate_smart_fields"]
    )


# The web UI lives beside plugin/ in the private monorepo, not in the public repo.
WEB_LOCALES = Path(__file__).parents[2] / "web" / "src" / "lib" / "i18n" / "locales"


@pytest.mark.skipif(not WEB_LOCALES.exists(), reason="the web UI isn't in this repo")
def test_native_action_catalogs_match_web_locales() -> None:
    locale_directory = WEB_LOCALES
    web_locales = {path.stem for path in locale_directory.glob("*.json")}

    assert set(NATIVE_ACTION_TRANSLATIONS) == web_locales


def test_native_action_catalogs_are_complete_and_preserve_product_terms() -> None:
    english_keys = set(NATIVE_ACTION_TRANSLATIONS["en"])
    assert english_keys == set(get_args(NativeActionKey))

    for catalog in NATIVE_ACTION_TRANSLATIONS.values():
        assert set(catalog) == english_keys
        assert all(catalog.values())
        assert "Smart Fields" in catalog["generate_smart_fields"]
        assert "Smart Field" in catalog["generate_smart_field"]
        assert "TTS" in catalog["custom_tts"]
        assert "{count}" in catalog["notes_selected"]
        assert "{shortcut}" in catalog["generate_empty_fields_tip"]
        assert "{shortcut}" in catalog["fill_note_tip"]
        assert "{field}" in catalog["generate_field_tip"]
        assert "{field}" in catalog["regenerate_field_tip"]
        assert "{filled}" in catalog["batch_cancelled"]
        assert "{total}" in catalog["batch_cancelled"]
        assert "{filled}" in catalog["batch_filled"]
        assert "{total}" in catalog["batch_filled"]
        assert "{count}" in catalog["batch_failed"]
        assert "{count}" in catalog["batch_skipped"]
