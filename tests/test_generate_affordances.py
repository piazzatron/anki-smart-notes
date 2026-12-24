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
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, cast

import pytest
from aqt.qt import QObject, sip
from fixtures import NOTE_TYPE_ID, FakeAnkiDb, use_temp_sqlite

import src.hooks as hooks
import src.ui.generate_affordances
import src.utils.notes_utils
from src import addon_files
from src.models.smart_fields import (
    ChatSmartFieldSettings,
    SmartField,
    SmartFieldCreate,
    TTSSmartFieldSettings,
)
from src.services.smart_field_service import smart_field_service
from src.ui.generate_affordances import (
    SelectionActions,
    fillable_smart_fields,
    missing_inputs,
    most_common_note_type,
    refresh_banner,
    refresh_editor,
    selection_actions,
)
from src.utils.notes_utils import note_decks

GLOBAL = -1
OTHER_DECK = 2


@pytest.fixture(autouse=True)
def sqlite_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, migrated_database: Path
) -> None:
    use_temp_sqlite(monkeypatch, tmp_path)
    monkeypatch.setattr(smart_field_service, "_get_profile_name", lambda: "__test__")
    shutil.copy(migrated_database, tmp_path / "smart_notes.sqlite3")


def install_collection(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cards: list[tuple[int, int, int]],
    notes: Optional[list[tuple[int, int, str]]] = None,
) -> None:
    """A collection of Front/Back/Audio notes with these cards and notes."""

    def get_note_type(_: int) -> dict[str, Any]:
        return {"flds": [{"name": name} for name in ("Front", "Back", "Audio")]}

    fake_mw = SimpleNamespace(
        col=SimpleNamespace(
            db=FakeAnkiDb(cards=cards, notes=notes),
            models=SimpleNamespace(get=get_note_type),
        )
    )
    monkeypatch.setattr(src.utils.notes_utils, "mw", fake_mw)
    monkeypatch.setattr(src.ui.generate_affordances, "mw", fake_mw)


def add_smart_field(
    target: str,
    *,
    prompt: str = "Define {{Front}}",
    deck_id: int = GLOBAL,
    enabled: bool = True,
) -> None:
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=deck_id,  # type: ignore
            target_field_name=target,
            enabled=enabled,
            settings=ChatSmartFieldSettings(
                prompt_text=prompt,
                provider="auto",
                model="auto",
                web_search_enabled=False,
            ),
        )
    )


def add_voice_field(target: str, source: str) -> None:
    smart_field_service.create_smart_field(
        SmartFieldCreate(
            note_type_id=NOTE_TYPE_ID,
            deck_id=GLOBAL,  # type: ignore
            target_field_name=target,
            enabled=True,
            settings=TTSSmartFieldSettings(
                source_field_name=source,
                provider="openai",
                model="tts-1",
                voice_id="alloy",
            ),
        )
    )


def smart_fields() -> list[SmartField]:
    return smart_field_service.get_smart_fields_for_note(NOTE_TYPE_ID, 1)  # type: ignore


def test_notes_resolve_by_their_last_selected_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Note 10 has cards 1 and 3 in different decks; the table returns rows out
    # of selection order.
    install_collection(monkeypatch, cards=[(1, 10, 1), (2, 20, 1), (3, 10, 2)])

    assert note_decks([3, 2, 1]) == {10: 1, 20: 1}
    assert list(note_decks([1, 2, 3]).items()) == [(10, 2), (20, 1)]


@pytest.mark.parametrize(
    ("front", "back_enabled", "include_manual", "expected"),
    [
        # Back reads Front, and the voice reads Back once it's generated.
        ("word", True, False, {"back", "audio"}),
        # Markup alone is empty, so nothing has an input.
        ("<br>", True, False, set()),
        ("[sound:word.mp3]", True, False, set()),
        # A disabled Back doesn't generate in a batch, so the voice has nothing
        # to read; targeting the voice fills Back first.
        ("word", False, False, set()),
        ("word", False, True, {"back", "audio"}),
    ],
)
def test_fillable_fields_need_an_input_with_text_or_one_generated_first(
    front: str, back_enabled: bool, include_manual: bool, expected: set[str]
) -> None:
    add_smart_field("Back", enabled=back_enabled)
    add_voice_field("Audio", "back")
    add_smart_field("Extra", prompt="A random word")

    fillable = fillable_smart_fields(
        {"front": front, "back": "", "audio": "", "extra": "filled"},
        smart_fields(),
        include_manual=include_manual,
    )

    assert fillable == expected


@pytest.mark.parametrize(
    ("target", "front", "back", "expected"),
    [
        # A filled field whose input is empty would regenerate nothing.
        ("back", "", "old", ["front"]),
        ("back", "<br>", "old", ["front"]),
        ("back", "", "", ["front"]),
        ("back", "word", "old", []),
        # An empty input that a generation fills first doesn't block.
        ("audio", "word", "", []),
        ("audio", "", "", ["back"]),
        ("audio", "", "old", []),
    ],
)
def test_missing_inputs_block_generating_a_field_filled_or_not(
    target: str, front: str, back: str, expected: list[str]
) -> None:
    add_smart_field("Back")
    add_voice_field("Audio", "back")

    values = {"front": front, "back": back, "audio": "x"}

    assert missing_inputs(values, smart_fields(), target) == expected


@pytest.mark.parametrize(
    ("front", "back", "audio", "audio_enabled", "expected"),
    [
        ("word", "", "", True, SelectionActions(1, True, True, True, False)),
        # Empty Smart Fields whose inputs are all empty can't generate.
        ("", "", "", True, SelectionActions(1, True, True, False, False)),
        ("word", "x", "x", True, SelectionActions(1, True, False, False, True)),
        ("word", "x", "", True, SelectionActions(1, True, True, True, True)),
        # Batch generation skips a disabled Smart Field, empty or filled.
        ("word", "x", "", False, SelectionActions(1, True, False, False, True)),
        ("word", "", "x", False, SelectionActions(1, True, True, True, False)),
    ],
)
def test_selection_offers_what_batch_generation_would_do(
    monkeypatch: pytest.MonkeyPatch,
    front: str,
    back: str,
    audio: str,
    audio_enabled: bool,
    expected: SelectionActions,
) -> None:
    add_smart_field("back")
    add_smart_field("Audio", enabled=audio_enabled)
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1)],
        notes=[(10, NOTE_TYPE_ID, "\x1f".join([front, back, audio]))],
    )

    assert selection_actions([1]) == expected


def test_banners_stand_down_once_the_addon_files_start_changing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An add-on update moves the database's folder away while Anki swaps the
    files, so the editor and Browser banners mustn't read it once that starts."""
    add_smart_field("Back")
    install_collection(
        monkeypatch, cards=[(1, 10, 1)], notes=[(10, NOTE_TYPE_ID, "hola\x1f\x1f")]
    )
    use_temp_sqlite(monkeypatch, tmp_path / "moved-away")
    monkeypatch.setattr(addon_files, "changing", True)
    scripts: list[str] = []
    note = SimpleNamespace(
        mid=NOTE_TYPE_ID,
        keys=lambda: ["Front", "Back", "Audio"],
        fields=["hola", "", ""],
    )
    editor = SimpleNamespace(
        web=SimpleNamespace(eval=scripts.append),
        note=note,
        card=SimpleNamespace(did=1),
        parentWindow=None,
    )
    browser = SimpleNamespace(findChild=lambda *_: object(), selected_cards=lambda: [1])

    # A note loading in the editor, and the Browser's selection changing.
    refresh_editor(cast(Any, editor))
    refresh_banner(cast(Any, browser))

    assert scripts == []


def test_only_disabled_smart_fields_hide_the_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_smart_field("Back", enabled=False)
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1)],
        notes=[(10, NOTE_TYPE_ID, "word\x1f\x1f")],
    )

    assert not selection_actions([1]).has_smart_fields


@pytest.mark.parametrize(
    ("card_ids", "expected"),
    [
        # The last selected card sits in the deck with the Smart Field.
        ([1, 2], SelectionActions(1, True, True, True, False)),
        # The last selected card sits in a deck without one.
        ([2, 1], SelectionActions(1, False, False, False, False)),
    ],
)
def test_multi_card_note_counts_once_and_uses_the_generation_deck(
    monkeypatch: pytest.MonkeyPatch,
    card_ids: list[int],
    expected: SelectionActions,
) -> None:
    add_smart_field("Back", deck_id=OTHER_DECK)
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1), (2, 10, OTHER_DECK)],
        notes=[(10, NOTE_TYPE_ID, "word\x1f\x1f")],
    )

    assert selection_actions(card_ids) == expected


@pytest.mark.parametrize(
    ("page_id", "page_fields", "expected"),
    [
        # The user typed into Extra while Back was generating: both are kept.
        (None, ["word", "", "typed"], ["word", "generated", "typed"]),
        # The user wrote their own Back meanwhile: theirs wins.
        (None, ["word", "mine", ""], ["word", "mine", ""]),
        # The note was added and the page moved on to a blank one: nothing written.
        (None, ["", "", ""], None),
        # The page shows another note (a Browser editor moved on): nothing written.
        ("99", ["word", "", ""], None),
    ],
)
def test_generation_into_the_experimental_editor_respects_the_page(
    monkeypatch: pytest.MonkeyPatch,
    page_id: Optional[str],
    page_fields: list[str],
    expected: Optional[list[str]],
) -> None:
    from fixtures import MockNote

    from src.ui.generate_affordances import show_generated_note

    fake_mw = SimpleNamespace(
        col=SimpleNamespace(media=SimpleNamespace(escape_media_filenames=lambda v: v))
    )
    monkeypatch.setattr(src.ui.generate_affordances, "mw", fake_mw)
    written: list[str] = []

    class FakeWeb:
        def evalWithCallback(self, _: str, callback: Any) -> None:  # noqa: N802
            callback({"id": page_id, "mid": str(NOTE_TYPE_ID), "fields": page_fields})

        def eval(self, js: str) -> None:
            written.append(js)

    page_editor = SimpleNamespace(addMode=True, web=FakeWeb(), parentWindow=None)
    # Unsaved, as in the Add dialog.
    note = MockNote({"Front": "word", "Back": "generated", "Extra": ""}, note_id=0)

    show_generated_note(page_editor, note, ["word", "", ""])  # type: ignore

    writes = [js for js in written if "setFields(" in js]
    if expected is None:
        assert writes == []
        return
    [js] = writes
    names, values, _, _ = json.loads(re.search(r"= (\[.*\]);", js)[1])  # type: ignore
    assert names == ["Front", "Back", "Extra"]
    assert values == expected


def test_editor_script_fills_in_without_a_stray_percent_sign() -> None:
    # The script is filled in with %, so a bare % in its CSS breaks every editor.
    from src.ui.generate_affordances import (
        _EDITOR_CUES_JS,  # pyright: ignore[reportPrivateUsage]
    )

    assert '"fields": []' in _EDITOR_CUES_JS % json.dumps({"fields": []})


def test_one_note_counts_the_fields_each_button_fills() -> None:
    from src.ui.generate_affordances import note_actions

    add_smart_field("back")
    add_smart_field("Audio")
    add_smart_field("Extra", enabled=False)
    values = {"front": "word", "back": "", "audio": "x", "extra": ""}

    actions = note_actions(values, smart_fields())

    # Back can fill; Back and Audio regenerate; disabled Extra counts for neither.
    assert (actions.generate_count, actions.regenerate_count) == (1, 2)

    # With Front empty, neither has anything to regenerate from.
    blocked = note_actions({**values, "front": "", "back": "old"}, smart_fields())
    assert (blocked.regenerate_count, blocked.can_regenerate) == (0, False)


@pytest.mark.parametrize(
    ("target", "back_prompt", "fields_by_card", "expected"),
    [
        # Back reads Front: the first card has no Front, the second only markup.
        ("Back", None, [["", "", ""], ["<br>", "", ""], ["word", "", ""]], 3),
        # Already-filled cards aren't picked.
        ("Back", None, [["word", "x", ""], ["word", "", ""]], 2),
        # The voice reads Back, which generation fills first from Front.
        ("Audio", None, [["", "", ""], ["word", "", ""]], 2),
        # A prompt that reads no field fills anywhere.
        ("Back", "A random word", [["", "x", ""], ["", "", ""]], 2),
        # Nothing to fill from.
        ("Back", None, [["", "", ""]], None),
    ],
)
def test_fillable_card_is_one_whose_field_can_generate(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    back_prompt: Optional[str],
    fields_by_card: list[list[str]],
    expected: Optional[int],
) -> None:
    from src.ui.generate_affordances import fillable_card

    add_smart_field("Back", prompt=back_prompt or "Define {{Front}}")
    add_voice_field("Audio", "back")
    card_ids = list(range(1, len(fields_by_card) + 1))
    install_collection(
        monkeypatch,
        cards=[(i, 10 + i, 1) for i in card_ids],
        notes=[
            (10 + i, NOTE_TYPE_ID, "\x1f".join(fields))
            for i, fields in zip(card_ids, fields_by_card)
        ],
    )

    assert fillable_card(card_ids, target) == expected


@pytest.mark.parametrize(
    ("back_enabled", "expected"),
    [
        # The banner's Generate skips a disabled Back, so the voice has no input.
        (False, None),
        (True, 1),
    ],
)
def test_fillable_card_for_an_enabled_field_follows_the_banner(
    monkeypatch: pytest.MonkeyPatch, back_enabled: bool, expected: Optional[int]
) -> None:
    from src.ui.generate_affordances import fillable_card

    add_smart_field("Back", enabled=back_enabled)
    add_voice_field("Audio", "back")
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1)],
        notes=[(10, NOTE_TYPE_ID, "word\x1f\x1f")],
    )

    assert fillable_card([1], "Audio") == expected


def test_fillable_card_resolves_smart_fields_by_the_card_deck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.ui.generate_affordances import fillable_card

    add_smart_field("Back", deck_id=OTHER_DECK)
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1), (2, 20, OTHER_DECK)],
        notes=[(10, NOTE_TYPE_ID, "word\x1f\x1f"), (20, NOTE_TYPE_ID, "word\x1f\x1f")],
    )

    assert fillable_card([1, 2], "Back") == 2


def test_most_common_note_type_counts_each_note_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Note 10 has three cards, but notes 20 and 30 are two notes of type 2.
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1), (2, 10, 1), (3, 10, 1), (4, 20, 1), (5, 30, 1)],
        notes=[(10, 1, ""), (20, 2, ""), (30, 2, "")],
    )

    assert most_common_note_type([1, 2, 3, 4, 5]) == 2


@pytest.mark.parametrize(
    ("has_smart_field", "batched", "offered"),
    [(True, True, None), (False, False, NOTE_TYPE_ID)],
)
def test_browser_generate_offers_a_smart_field_when_none_would_fill(
    monkeypatch: pytest.MonkeyPatch,
    has_smart_field: bool,
    batched: bool,
    offered: Optional[int],
) -> None:
    if has_smart_field:
        add_smart_field("Back")
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1), (2, 20, 1), (3, 30, 1)],
        notes=[
            (10, NOTE_TYPE_ID, "word\x1f\x1f"),
            (20, NOTE_TYPE_ID, "word\x1f\x1f"),
            (30, 456, "word\x1f\x1f"),
        ],
    )
    opened: list[Any] = []
    batches: list[Any] = []
    monkeypatch.setattr(hooks, "ensure_generation_available", lambda _: True)
    monkeypatch.setattr(hooks, "open_window", lambda *args: opened.append(args))
    processor = SimpleNamespace(
        process_cards_with_progress=lambda cards, **_: batches.append(cards)
    )

    hooks.generate_selected_cards(
        cast(Any, processor), cast(Any, object()), cast(Any, [1, 2, 3])
    )

    assert (batches == [[1, 2, 3]], opened) == (
        batched,
        [("noSmartFields", {"noteTypeId": offered})] if offered else [],
    )


def test_browser_reports_its_banner_once_with_what_it_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.ui.generate_affordances import track_banner_view

    add_smart_field("Back")
    install_collection(
        monkeypatch,
        cards=[(1, 10, 1), (2, 11, 1)],
        notes=[
            (10, NOTE_TYPE_ID, "\x1fdone\x1f"),
            (11, NOTE_TYPE_ID, "\x1f\x1f"),
        ],
    )
    views: list[dict[str, Any]] = []
    monkeypatch.setattr(
        src.ui.generate_affordances, "track_event", lambda _, props: views.append(props)
    )
    browser = SimpleNamespace()

    # Back is empty on the second note, but its Front input is too.
    track_banner_view(cast(Any, browser), selection_actions([1, 2]))
    track_banner_view(cast(Any, browser), selection_actions([1]))

    assert views == [
        {
            "surface": "browser.generate_banner",
            "selected_notes": 2,
            "generate": "inputs_empty",
        }
    ]


@pytest.mark.parametrize(
    ("front", "back", "smart_field", "expected"),
    [
        # Nothing to click: Back's only input, Front, is empty.
        (
            "",
            "",
            {},
            ("inputs_empty", "nothing_to_regenerate", "inputs_empty", True),
        ),
        ("word", "", {}, ("enabled", "nothing_to_regenerate", "enabled", True)),
        ("word", "x", {}, ("all_filled", "enabled", "enabled", True)),
        # The banner counts only enabled Smart Fields; the field's button doesn't.
        (
            "word",
            "",
            {"enabled": False},
            ("hidden", "hidden", "enabled", True),
        ),
        # A Smart Field for another deck draws nothing on this card.
        (
            "word",
            "",
            {"deck_id": OTHER_DECK},
            ("hidden", "hidden", "hidden", False),
        ),
    ],
)
def test_guide_reports_what_the_selected_note_lets_the_user_click(
    front: str, back: str, smart_field: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    from src.ui.generate_affordances import guide_note_controls

    add_smart_field("Back", **smart_field)
    note = SimpleNamespace(
        mid=NOTE_TYPE_ID,
        items=lambda: [("Front", front), ("Back", back), ("Audio", "")],
    )
    card = SimpleNamespace(did=1, note=lambda: note)

    controls = guide_note_controls(cast(Any, card), "Back")

    assert (
        controls["generate"],
        controls["regenerate"],
        controls["field_button"],
        controls["pulsed"],
    ) == expected


def test_browser_banner_skips_a_browser_closed_before_an_operation_finished() -> None:
    """An operation started from the Browser can finish after the user closed it,
    and Qt has deleted the window by then."""
    browser = QObject()
    sip.delete(browser)

    refresh_banner(cast(Any, browser))


@pytest.mark.parametrize("overwrite", [False, True])
def test_batch_check_counts_what_a_batch_would_generate(
    monkeypatch: pytest.MonkeyPatch, overwrite: bool
) -> None:
    from src.batch_check import batch_groups

    add_smart_field("Back")
    # Reads a Smart Field: its text is known only when the batch doesn't fill it.
    add_voice_field("Audio", "Back")
    install_collection(
        monkeypatch,
        cards=[],
        notes=[
            (10, NOTE_TYPE_ID, "<b>dog</b>\x1f\x1f"),
            (20, NOTE_TYPE_ID, "cat\x1fa pet\x1f"),
            # Nothing to read, so nothing generates.
            (30, NOTE_TYPE_ID, "\x1f\x1f"),
        ],
    )

    groups = batch_groups({10: 1, 20: 1, 30: 1}, overwrite)  # type: ignore

    text = {
        "type": "chat",
        "provider": "auto",
        "model": "auto",
        "reasoningLevel": "off",
        "webSearch": False,
    }
    voice = {"type": "tts", "provider": "openai", "model": "tts-1", "voice": "alloy"}
    assert sorted(groups, key=lambda group: group["type"]) == (
        [{**text, "count": 2}, {**voice, "count": 2, "generatedSources": 2}]
        if overwrite
        else [
            {**text, "count": 1},
            {**voice, "count": 2, "generatedSources": 1, "chars": 5},
        ]
    )
