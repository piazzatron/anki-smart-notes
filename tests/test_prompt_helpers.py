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

import aqt  # noqa: F401
import pytest
from fixtures import MockConfig, MockNote


@pytest.mark.parametrize(
    "prompt, expected",
    [
        ("{{Front}}", ["front"]),
        ("{{Front}} and {{Back}}", ["front", "back"]),
        ("{{c1::answer}}", []),
        ("{{c2::word::hint}}", []),
        ("{{c10::something}}", []),
        ("{{Front}} with {{c1::answer}}", ["front"]),
        (
            "Generate a sentence using {{Word}} where the answer is {{c1::hidden}}",
            ["word"],
        ),
        ("{{Front}} {{c1::cloze1}} {{Back}} {{c2::cloze2}}", ["front", "back"]),
        ("no fields here", []),
        ("{{Field With Spaces}}", ["field with spaces"]),
    ],
)
def test_get_prompt_fields(prompt, expected):
    from src.prompt_fields import get_prompt_fields

    assert get_prompt_fields(prompt) == expected


@pytest.mark.parametrize(
    "prompt, expected",
    [
        ("{{Front}}", ["Front"]),
        ("{{c1::answer}}", []),
        ("{{Front}} {{c1::answer}}", ["Front"]),
    ],
)
def test_get_prompt_fields_no_lower(prompt, expected):
    from src.prompt_fields import get_prompt_fields

    assert get_prompt_fields(prompt, lower=False) == expected


@pytest.mark.parametrize(
    "prompt, note_data, allow_empty, expected",
    [
        ("Define {{Front}}", {"Front": "hello"}, False, "Define hello"),
        (
            "{{Front}} with {{c1::cloze}}",
            {"Front": "hello"},
            False,
            "hello with {{c1::cloze}}",
        ),
        (
            "Use {{Word}} in a sentence: {{c1::answer}} and {{c2::another::hint}}",
            {"Word": "apple"},
            False,
            "Use apple in a sentence: {{c1::answer}} and {{c2::another::hint}}",
        ),
        ("{{c1::only cloze}}", {}, False, "{{c1::only cloze}}"),
        (
            "{{Front}} and {{Back}}",
            {"Front": "hello", "Back": "world"},
            False,
            "hello and world",
        ),
        (
            "{{Front}} and {{Back}}",
            {"Front": "hello", "Back": ""},
            False,
            None,
        ),
        (
            "{{Front}} and {{Back}}",
            {"Front": "hello", "Back": ""},
            True,
            "hello and ",
        ),
    ],
)
def test_interpolate_prompt(prompt, note_data, allow_empty, expected, monkeypatch):
    import src.prompt_helpers

    monkeypatch.setattr(
        src.prompt_helpers,
        "config",
        MockConfig(allow_empty_fields=allow_empty),
    )

    from src.prompt_helpers import interpolate_prompt

    assert interpolate_prompt(prompt, MockNote(note_data), strip_html=False) == expected


@pytest.mark.parametrize(
    "prompt, note_data, allow_empty, expected",
    [
        # Named as the note names them, once each.
        ("{{back}} and {{BACK}}", {"Front": "x", "Back": ""}, False, ["Back"]),
        ("{{Front}} {{Back}}", {"Front": "", "Back": "y"}, False, ["Front"]),
        ("{{Front}} {{Back}}", {"Front": "", "Back": "y"}, True, []),
        ("{{Front}} {{Back}}", {"Front": "", "Back": ""}, True, ["Front", "Back"]),
        # Only an image is no text once stripped.
        ("{{Back}}", {"Front": "x", "Back": '<img src="a.png">'}, False, ["Back"]),
        ("{{Missing}}", {"Front": "x"}, False, ["missing"]),
        ("No fields", {"Front": ""}, False, []),
    ],
)
def test_get_empty_prompt_fields(prompt, note_data, allow_empty, expected, monkeypatch):
    import src.prompt_helpers

    monkeypatch.setattr(
        src.prompt_helpers, "config", MockConfig(allow_empty_fields=allow_empty)
    )

    from src.prompt_helpers import get_empty_prompt_fields

    assert (
        get_empty_prompt_fields(prompt, MockNote(note_data), strip_html=True)
        == expected
    )


YOMITAN_GLOSSARY = (
    '<div class="yomitan-glossary"><span><span data-sc-code="v5g">'
    '<style>.x { color: red }</style><img src="v5g.svg">'
    '<span style="display:none;line-height:var(--line-height);">Image</span></span>'
    '<div><ul data-sc-content="glossary"><li>to hurry</li><li>to rush</li></ul>'
    "</div></span></div>"
)


@pytest.mark.parametrize(
    "field, strip_html, expected",
    [
        (YOMITAN_GLOSSARY, True, "Meaning: to hurry\nto rush"),
        (YOMITAN_GLOSSARY, False, f"Meaning: {YOMITAN_GLOSSARY}"),
        ("Tom&nbsp;&amp; Jerry<br>cat &lt;3", True, "Meaning: Tom & Jerry\ncat <3"),
        # A field with nothing but markup is empty once stripped.
        ('<img src="dog.jpg">', True, None),
        # Anki sound tags are no text, with or without stripping HTML, so a
        # field holding only one is empty.
        ("word<br>[sound:hypertts-a1b2.mp3]", True, "Meaning: word"),
        ("word [sound:hypertts-a1b2.mp3]", False, "Meaning: word"),
        ("[sound:hypertts-a1b2.mp3]", True, None),
        (" [sound:hypertts-a1b2.mp3] ", False, None),
        # Ruby furigana becomes Anki's bracket syntax rather than running the
        # reading into the text ("親しん友").
        (
            "トムと<ruby>親<rt>しん</rt></ruby>友だ",
            True,
            "Meaning: トムと 親[しん]友だ",
        ),
        ("<ruby>漢<rp>(</rp><rt>かん</rt><rp>)</rp></ruby>", True, "Meaning: 漢[かん]"),
        (
            "<ruby><rb>親</rb><rt>しん</rt><rb>友</rb><rt>ゆう</rt></ruby>",
            True,
            "Meaning: 親[しん] 友[ゆう]",
        ),
    ],
)
def test_interpolate_prompt_strips_field_html(field, strip_html, expected, monkeypatch):
    import src.prompt_helpers

    monkeypatch.setattr(src.prompt_helpers, "config", MockConfig())

    from src.prompt_helpers import interpolate_prompt

    note = MockNote({"Meaning": field})
    assert interpolate_prompt("Meaning: {{Meaning}}", note, strip_html) == expected
