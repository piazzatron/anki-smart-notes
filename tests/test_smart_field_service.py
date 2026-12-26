# type: ignore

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

import shutil

import pytest

from src.constants import GLOBAL_DECK_ID
from src.database import open_database
from src.models.smart_fields import (
    ChatSmartFieldSettings,
    ImageSmartFieldSettings,
    SmartField,
    SmartFieldCreate,
    TTSSmartFieldSettings,
)
from src.services.smart_field_service import SmartFieldService

NOTE_TYPE_ID = 123
TEST_PROFILE = "__test__"


def smart_field_service_for_profile(
    profile_name: str = TEST_PROFILE,
) -> SmartFieldService:
    return SmartFieldService(get_profile_name=lambda: profile_name)


@pytest.fixture(autouse=True)
def sqlite_database(tmp_path, monkeypatch, migrated_database):
    import src.database.connection

    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(tmp_path / "smart_notes.sqlite3"),
    )
    shutil.copy(migrated_database, tmp_path / "smart_notes.sqlite3")


def test_round_trips_typed_smart_fields() -> None:
    service = smart_field_service_for_profile()

    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Front}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=True,
                strip_html=False,
            ),
        ),
    )
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Audio",
            enabled=True,
            settings=TTSSmartFieldSettings(
                source_field_name="Back",
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        ),
    )
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Image",
            enabled=False,
            settings=ImageSmartFieldSettings(
                prompt_text="Draw {{Front}}",
                provider="openai",
                model="gpt-image-1.5-low",
                image_style="realistic",
            ),
        ),
    )

    smart_fields = {
        smart_field.target_field_name: smart_field
        for smart_field in service.get_smart_fields_for_note(
            NOTE_TYPE_ID, 1, include_global=True
        )
    }

    assert isinstance(smart_fields["Back"].settings, ChatSmartFieldSettings)
    assert smart_fields["Back"].settings.prompt_text == "{{Front}}"
    assert smart_fields["Back"].settings.web_search_enabled is True
    assert smart_fields["Back"].settings.strip_html is False

    assert isinstance(smart_fields["Audio"].settings, TTSSmartFieldSettings)
    assert smart_fields["Audio"].settings.source_field_name == "Back"

    assert isinstance(smart_fields["Image"].settings, ImageSmartFieldSettings)
    assert smart_fields["Image"].settings.strip_html is True
    assert smart_fields["Image"].enabled is False


def test_strip_html_follows_defaults_unless_the_field_pins_its_own() -> None:
    from dataclasses import replace

    service = smart_field_service_for_profile()
    for target, uses_defaults in [("Back", True), ("Pinned", False)]:
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=target,
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Front}}",
                    provider="auto",
                    model="auto",
                    web_search_enabled=False,
                    strip_html=True,
                    uses_default_generation_settings=uses_defaults,
                ),
            )
        )

    service.save_chat_defaults(replace(service.get_chat_defaults(), strip_html=False))

    strip_html = {
        field.target_field_name: field.settings.strip_html
        for field in service.get_all_smart_fields()
        if isinstance(field.settings, ChatSmartFieldSettings)
    }
    assert strip_html == {"Back": False, "Pinned": True}


def test_image_style_follows_defaults_unless_the_field_pins_its_own() -> None:
    from dataclasses import replace

    service = smart_field_service_for_profile()
    for target, uses_defaults in [("Picture", True), ("Pinned", False)]:
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=target,
                enabled=True,
                settings=ImageSmartFieldSettings(
                    prompt_text="Draw {{Front}}",
                    provider="openai",
                    model="gpt-image-1.5-low",
                    image_style="realistic",
                    uses_default_generation_settings=uses_defaults,
                ),
            )
        )

    service.save_image_defaults(
        replace(service.get_image_defaults(), image_style="none")
    )

    image_style = {
        field.target_field_name: field.settings.image_style
        for field in service.get_all_smart_fields()
        if isinstance(field.settings, ImageSmartFieldSettings)
    }
    assert image_style == {"Picture": "none", "Pinned": "realistic"}


def test_get_smart_fields_for_note_applies_global_fallback_with_deck_override() -> None:
    service = smart_field_service_for_profile()

    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="global",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Extra",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="global extra",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="deck override",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )

    smart_fields = {
        smart_field.target_field_name: smart_field
        for smart_field in service.get_smart_fields_for_note(
            NOTE_TYPE_ID, 1, include_global=True
        )
    }

    assert smart_fields.keys() == {"Back", "Extra"}
    assert isinstance(smart_fields["Back"].settings, ChatSmartFieldSettings)
    assert smart_fields["Back"].settings.prompt_text == "deck override"
    assert isinstance(smart_fields["Extra"].settings, ChatSmartFieldSettings)
    assert smart_fields["Extra"].settings.prompt_text == "global extra"


def test_delete_smart_field_uses_id() -> None:
    service = smart_field_service_for_profile()

    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="original",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )
    smart_field_id = service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)[0].id
    service.delete_smart_field(smart_field_id)

    assert service.get_smart_fields_for_note(NOTE_TYPE_ID, 1) == []


def test_delete_smart_field_rejects_id_from_another_profile() -> None:
    profile_1_service = smart_field_service_for_profile("Profile 1")
    profile_2_service = smart_field_service_for_profile("Profile 2")
    profile_1_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="original",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )
    smart_field_id = profile_1_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)[0].id

    with pytest.raises(ValueError, match="Smart Field not found"):
        profile_2_service.delete_smart_field(smart_field_id)

    assert len(profile_1_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)) == 1


def test_update_smart_field_uses_id_when_target_changes() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="original",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )
    existing = service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)[0]

    service.update_smart_field(
        SmartField(
            id=existing.id,
            note_type_id=NOTE_TYPE_ID,
            deck_id=2,
            target_field_name="Meaning",
            enabled=False,
            settings=ImageSmartFieldSettings(
                prompt_text="updated",
                provider="openai",
                model="gpt-image-1.5-low",
                image_style="realistic",
            ),
        )
    )

    assert service.get_smart_fields_for_note(NOTE_TYPE_ID, 1) == []
    updated = service.get_smart_fields_for_note(NOTE_TYPE_ID, 2)[0]
    assert updated.id == existing.id
    assert updated.target_field_name == "Meaning"
    assert updated.enabled is False
    assert isinstance(updated.settings, ImageSmartFieldSettings)
    assert updated.settings.prompt_text == "updated"


def test_create_rejects_case_insensitive_target_collision() -> None:
    service = smart_field_service_for_profile()
    settings = ChatSmartFieldSettings(
        prompt_text="original",
        provider="openai",
        model="gpt-4o-mini",
        web_search_enabled=False,
    )
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=settings,
        )
    )

    with pytest.raises(ValueError, match="already exists"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="back",
                enabled=True,
                settings=settings,
            )
        )


def test_update_rejects_case_insensitive_target_collision() -> None:
    service = smart_field_service_for_profile()
    settings = ChatSmartFieldSettings(
        prompt_text="original",
        provider="openai",
        model="gpt-4o-mini",
        web_search_enabled=False,
    )
    for target_field_name in ("Back", "Extra"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=target_field_name,
                enabled=True,
                settings=settings,
            )
        )
    extra = next(
        field
        for field in service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)
        if field.target_field_name == "Extra"
    )

    with pytest.raises(ValueError, match="already exists"):
        service.update_smart_field(
            SmartField(
                id=extra.id,
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="back",
                enabled=True,
                settings=settings,
            )
        )


def test_create_rejects_cycle() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Extra}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Extra",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Back}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def test_update_rejects_cycle() -> None:
    service = smart_field_service_for_profile()
    for target_field_name in ("Back", "Extra"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=target_field_name,
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="original",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )
    back = next(
        field
        for field in service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)
        if field.target_field_name == "Back"
    )
    extra = next(
        field
        for field in service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)
        if field.target_field_name == "Extra"
    )
    service.update_smart_field(
        SmartField(
            id=back.id,
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Extra}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.update_smart_field(
            SmartField(
                id=extra.id,
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Extra",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Back}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def test_update_rejects_cycle_exposed_in_previous_deck() -> None:
    service = smart_field_service_for_profile()
    fields = [
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="A",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{B}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="A",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="plain",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="B",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{C}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="C",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{A}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    ]
    for field in fields:
        service.create_smart_field(field)
    deck_override = next(
        field
        for field in service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)
        if field.target_field_name == "A"
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.update_smart_field(
            SmartField(
                id=deck_override.id,
                note_type_id=NOTE_TYPE_ID,
                deck_id=2,
                target_field_name="A",
                enabled=True,
                settings=deck_override.settings,
            )
        )


def test_create_cycle_validation_applies_deck_over_global_merge() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Extra}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Extra",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Back}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def test_create_global_field_rejects_cycle_with_existing_deck_field() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Extra",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Back}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=GLOBAL_DECK_ID,
                target_field_name="Back",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Extra}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def test_create_global_field_allows_reference_shadowed_by_deck_override() -> None:
    service = smart_field_service_for_profile()
    for target_field_name, prompt_text in (("Back", "plain"), ("Extra", "{{Back}}")):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name=target_field_name,
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text=prompt_text,
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )

    # Deck 1's own Back wins over the new global Back, so deck 1 has no cycle.
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Extra}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )


def test_create_rejects_tts_source_cycle() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Audio}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Audio",
                enabled=True,
                settings=TTSSmartFieldSettings(
                    source_field_name="Back",
                    provider="openai",
                    model="tts-1",
                    voice_id="alloy",
                ),
            )
        )


def test_create_rejects_self_reference() -> None:
    service = smart_field_service_for_profile()

    with pytest.raises(ValueError, match="cannot make a cycle"):
        service.create_smart_field(
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Back",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="{{Back}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def _chat_field(target: str, prompt: str, deck_id: int = 1) -> SmartFieldCreate:
    return SmartFieldCreate(
        note_type_id=NOTE_TYPE_ID,
        deck_id=deck_id,
        target_field_name=target,
        enabled=True,
        settings=ChatSmartFieldSettings(
            prompt_text=prompt,
            provider="openai",
            model="gpt-4o-mini",
            web_search_enabled=False,
        ),
    )


def _tts_field(target: str, source: str, deck_id: int = 1) -> SmartFieldCreate:
    return SmartFieldCreate(
        note_type_id=NOTE_TYPE_ID,
        deck_id=deck_id,
        target_field_name=target,
        enabled=True,
        settings=TTSSmartFieldSettings(
            source_field_name=source,
            provider="openai",
            model="tts-1",
            voice_id="alloy",
        ),
    )


def _image_field(target: str, prompt: str, deck_id: int = 1) -> SmartFieldCreate:
    return SmartFieldCreate(
        note_type_id=NOTE_TYPE_ID,
        deck_id=deck_id,
        target_field_name=target,
        enabled=True,
        settings=ImageSmartFieldSettings(
            prompt_text=prompt,
            provider="openai",
            model="gpt-image-1.5-low",
            image_style="realistic",
        ),
    )


@pytest.mark.parametrize(
    ("existing", "created"),
    [
        (_tts_field("Audio", "Front"), _chat_field("Back", "Define {{audio}}")),
        (
            _image_field("Picture", "Draw {{Front}}"),
            _image_field("Back", "{{Picture}}"),
        ),
        (_image_field("Picture", "Draw {{Front}}"), _tts_field("Audio", "Picture")),
        # The new media field is already read by an existing text field.
        (_chat_field("Back", "Define {{Audio}}"), _tts_field("Audio", "Front")),
        # A global media field is part of every deck's effective set.
        (
            _tts_field("Audio", "Front", deck_id=GLOBAL_DECK_ID),
            _chat_field("Back", "Define {{Audio}}"),
        ),
        # A new global media field reaches deck fields that read it.
        (
            _chat_field("Back", "Define {{Audio}}"),
            _tts_field("Audio", "Front", deck_id=GLOBAL_DECK_ID),
        ),
    ],
)
def test_create_rejects_media_field_input(
    existing: SmartFieldCreate, created: SmartFieldCreate
) -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(existing)

    with pytest.raises(ValueError, match="can't use"):
        service.create_smart_field(created)
    assert len(service.get_all_smart_fields()) == 1


def test_update_rejects_media_field_input() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(_tts_field("Audio", "Front"))
    service.create_smart_field(_chat_field("Back", "Define {{Front}}"))
    back = next(
        field
        for field in service.get_all_smart_fields()
        if field.target_field_name == "Back"
    )

    with pytest.raises(ValueError, match="can't use"):
        service.update_smart_field(
            SmartField(
                id=back.id,
                note_type_id=back.note_type_id,
                deck_id=back.deck_id,
                target_field_name=back.target_field_name,
                enabled=back.enabled,
                settings=ChatSmartFieldSettings(
                    prompt_text="Define {{Audio}}",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            )
        )


def test_create_allows_input_whose_global_media_field_is_overridden_by_text() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(_tts_field("Audio", "Front", deck_id=GLOBAL_DECK_ID))
    service.create_smart_field(_chat_field("Audio", "Spell out {{Front}}"))

    service.create_smart_field(_chat_field("Back", "Define {{Audio}}"))


def test_existing_media_input_does_not_block_unrelated_saves() -> None:
    service = smart_field_service_for_profile()
    # Saved before media inputs were rejected; replace_all skips validation.
    service.replace_all_smart_fields(
        [_tts_field("Audio", "Front"), _chat_field("Back", "Define {{Audio}}")]
    )

    service.create_smart_field(_chat_field("Extra", "Example for {{Front}}"))


def _update(service: SmartFieldService, target: str, **changes) -> None:
    field = next(
        field
        for field in service.get_all_smart_fields()
        if field.target_field_name == target and field.deck_id != GLOBAL_DECK_ID
    )
    service.update_smart_field(
        SmartField(
            id=field.id,
            note_type_id=field.note_type_id,
            deck_id=changes.get("deck_id", field.deck_id),
            target_field_name=changes.get("target_field_name", target),
            enabled=field.enabled,
            settings=field.settings,
        )
    )


@pytest.mark.parametrize("changes", [{"deck_id": 2}, {"target_field_name": "Spelling"}])
def test_update_rejects_exposing_a_global_media_field(changes) -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(_tts_field("Audio", "Front", deck_id=GLOBAL_DECK_ID))
    service.create_smart_field(_chat_field("Audio", "Spell out {{Front}}"))
    service.create_smart_field(_chat_field("Back", "Define {{Audio}}"))

    # Moving or renaming deck 1's text Audio leaves Back reading the global audio.
    with pytest.raises(ValueError, match="can't use"):
        _update(service, "Audio", **changes)


def test_global_save_ignores_media_input_in_a_shadowing_deck_field() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(_chat_field("Back", "{{Front}}", deck_id=GLOBAL_DECK_ID))
    service.replace_all_smart_fields(
        [
            *service.get_all_smart_fields(),
            _tts_field("Audio", "Front"),
            _chat_field("Back", "Define {{Audio}}"),
        ]
    )
    global_back = next(
        field
        for field in service.get_all_smart_fields()
        if field.deck_id == GLOBAL_DECK_ID
    )

    service.update_smart_field(
        SmartField(
            id=global_back.id,
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="Translate {{Front}}",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        )
    )


def test_smart_fields_are_scoped_to_profile() -> None:
    profile_1_service = smart_field_service_for_profile("Profile 1")
    profile_2_service = smart_field_service_for_profile("Profile 2")

    profile_1_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="first profile",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )
    profile_2_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="second profile",
                provider="openai",
                model="gpt-4o-mini",
                web_search_enabled=False,
            ),
        ),
    )

    first_fields = profile_1_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)
    second_fields = profile_2_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)

    assert len(first_fields) == 1
    assert isinstance(first_fields[0].settings, ChatSmartFieldSettings)
    assert first_fields[0].settings.prompt_text == "first profile"

    assert len(second_fields) == 1
    assert isinstance(second_fields[0].settings, ChatSmartFieldSettings)
    assert second_fields[0].settings.prompt_text == "second profile"


def test_offers_and_copies_the_other_profile_with_the_most_fitting_fields() -> None:
    few = smart_field_service_for_profile("Few")
    many = smart_field_service_for_profile("Many")
    opened = smart_field_service_for_profile("Open")
    few.create_smart_field(_chat_field("Back", "few"))
    many.create_smart_field(_chat_field("Back", "many"))
    many.create_smart_field(_chat_field("Extra", "many"))
    many.create_smart_field(_chat_field("Notes", "another deck", deck_id=2))
    collection = ({NOTE_TYPE_ID}, {1})

    offer = opened.find_other_profile_smart_fields(*collection)
    assert offer is not None
    assert (offer.profile_name, offer.count) == ("Many", 2)

    opened.copy_other_profile_smart_fields(*collection)

    copied = opened.get_all_smart_fields()
    assert {field.target_field_name for field in copied} == {"Back", "Extra"}
    assert len(many.get_all_smart_fields()) == 3
    # It has fields of its own now, so a second click can't copy them again.
    assert opened.find_other_profile_smart_fields(*collection) is None


def test_offers_nothing_when_no_other_profiles_fields_fit() -> None:
    smart_field_service_for_profile("Other").create_smart_field(
        _chat_field("Back", "other")
    )
    opened = smart_field_service_for_profile("Open")

    assert opened.find_other_profile_smart_fields({999}, {1}) is None
    assert opened.find_other_profile_smart_fields({NOTE_TYPE_ID}, {999}) is None


def test_profile_scoping_applies_to_replacements_and_deletes() -> None:
    profile_1_service = smart_field_service_for_profile("Profile 1")
    profile_2_service = smart_field_service_for_profile("Profile 2")
    shared_field = SmartFieldCreate(
        note_type_id=NOTE_TYPE_ID,
        deck_id=1,
        target_field_name="Back",
        enabled=True,
        settings=ChatSmartFieldSettings(
            prompt_text="original",
            provider="openai",
            model="gpt-4o-mini",
            web_search_enabled=False,
        ),
    )

    profile_1_service.create_smart_field(shared_field)
    profile_2_service.create_smart_field(shared_field)

    profile_1_service.replace_all_smart_fields([])

    assert profile_1_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1) == []
    assert len(profile_2_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)) == 1

    profile_2_field_id = profile_2_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)[
        0
    ].id
    profile_2_service.delete_smart_field(profile_2_field_id)

    assert profile_2_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1) == []


def test_replace_all_smart_fields_dedupes_target_fields_case_insensitively() -> None:
    service = smart_field_service_for_profile()

    service.replace_all_smart_fields(
        [
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="Back",
                enabled=True,
                settings=ChatSmartFieldSettings(
                    prompt_text="first",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            ),
            SmartFieldCreate(
                note_type_id=NOTE_TYPE_ID,
                deck_id=1,
                target_field_name="back",
                enabled=False,
                settings=ChatSmartFieldSettings(
                    prompt_text="second",
                    provider="openai",
                    model="gpt-4o-mini",
                    web_search_enabled=False,
                ),
            ),
        ],
    )

    smart_fields = service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)

    assert len(smart_fields) == 1
    assert smart_fields[0].target_field_name == "back"
    assert smart_fields[0].enabled is False
    assert isinstance(smart_fields[0].settings, ChatSmartFieldSettings)
    assert smart_fields[0].settings.prompt_text == "second"


def test_get_chat_defaults_fails_when_seed_row_is_missing() -> None:
    with open_database() as conn:
        conn.execute("DELETE FROM default_text_generation_settings WHERE id = 1")
        conn.commit()

    with pytest.raises(
        RuntimeError, match="Missing default text generation settings row"
    ):
        smart_field_service_for_profile().get_chat_defaults()


def test_get_all_smart_fields_fails_when_default_seed_row_is_missing() -> None:
    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=1,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="{{Front}}",
                provider="auto",
                model="auto",
                web_search_enabled=False,
                uses_default_generation_settings=True,
            ),
        ),
    )
    with open_database() as conn:
        conn.execute("DELETE FROM default_text_generation_settings WHERE id = 1")
        conn.commit()

    with pytest.raises(
        RuntimeError, match="Missing default text generation settings row"
    ):
        service.get_all_smart_fields()


def test_get_tts_defaults_fails_when_seed_row_is_missing() -> None:
    with open_database() as conn:
        conn.execute("DELETE FROM default_tts_generation_settings WHERE id = 1")
        conn.commit()

    with pytest.raises(
        RuntimeError, match="Missing default TTS generation settings row"
    ):
        smart_field_service_for_profile().get_tts_defaults()


def test_get_image_defaults_fails_when_seed_row_is_missing() -> None:
    with open_database() as conn:
        conn.execute("DELETE FROM default_image_generation_settings WHERE id = 1")
        conn.commit()

    with pytest.raises(
        RuntimeError, match="Missing default image generation settings row"
    ):
        smart_field_service_for_profile().get_image_defaults()


def test_mutations_publish_state_invalidation(monkeypatch) -> None:
    import src.event_bus
    from src.event_bus import StateInvalidated

    published: list = []
    monkeypatch.setattr(src.event_bus.event_bus, "publish", published.append)

    service = smart_field_service_for_profile()
    service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL_DECK_ID,
            target_field_name="Back",
            enabled=True,
            settings=ChatSmartFieldSettings(
                prompt_text="Define {{Front}}",
                provider="openai",
                model="gpt-5",
                web_search_enabled=False,
            ),
        )
    )
    smart_field_id = service.get_smart_fields_for_note(NOTE_TYPE_ID, GLOBAL_DECK_ID)[
        0
    ].id
    service.delete_smart_field(smart_field_id)

    assert len(published) == 2
    assert all(isinstance(event, StateInvalidated) for event in published)
