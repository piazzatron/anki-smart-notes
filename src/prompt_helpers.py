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

"""Helpful functions for working with prompts and cards"""

import html
import re
from typing import Optional

from anki.notes import Note

from .config import config
from .logger import logger
from .prompt_fields import FIELD_PATTERN, get_prompt_fields
from .utils import to_lowercase_dict

# Keep in sync with web/src/features/prompt-tester/htmlToText.ts, which previews it.
_HIDDEN_CONTENT = re.compile(r"<(style|script)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
# An element styled display:none, like the "Image" label Yomitan hides behind each
# part-of-speech icon.
_DISPLAY_NONE = re.compile(
    r"<(\w+)\b[^>]*\bstyle\s*=\s*[\"'][^\"']*display\s*:\s*none[^>]*>.*?</\1\s*>",
    re.I | re.S,
)
_LINE_BREAK = re.compile(r"</?(?:br|div|p|li|ul|ol|tr|h[1-6])\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]*>")
# Anki's audio references: they play on the card, but a model or voice would read
# the file name.
_SOUND_TAG = re.compile(r"\[sound:[^\]]*\]")
# Ruby furigana, as Yomitan writes it (`<ruby>親<rt>しん</rt></ruby>`): each base and
# its reading, and the <rp> fallback parentheses and <rb> wrappers to drop. Stripping
# the tags alone runs the reading into the text ("親しん友").
_RUBY = re.compile(r"<ruby\b[^>]*>(.*?)</ruby\s*>", re.I | re.S)
_RUBY_PAIR = re.compile(r"(.*?)<rt\b[^>]*>(.*?)</rt\s*>", re.I | re.S)
_RUBY_EXTRA = re.compile(r"<rp\b[^>]*>.*?</rp\s*>|</?rb\b[^>]*>", re.I | re.S)


def html_to_text(value: str) -> str:
    """Field HTML as the text a reader sees: tags gone, entities decoded, one line per
    block, so list items and divs don't run together. Sound tags go too, and ruby
    furigana becomes Anki's ` 親[しん]` syntax."""
    text = _DISPLAY_NONE.sub("", _HIDDEN_CONTENT.sub("", value))
    text = _SOUND_TAG.sub("", _RUBY.sub(_ruby_as_brackets, text))
    text = _LINE_BREAK.sub("\n", text)
    # Anki's editor writes &nbsp; for ordinary spaces.
    text = html.unescape(_TAG.sub("", text)).replace("\xa0", " ")
    lines = (line.strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _ruby_as_brackets(ruby: re.Match[str]) -> str:
    # A space starts each base, as in Anki's syntax, so the reading belongs to that
    # base only and not to the text before it.
    return _RUBY_PAIR.sub(
        lambda pair: f" {pair.group(1).strip()}[{pair.group(2).strip()}]",
        _RUBY_EXTRA.sub("", ruby.group(1)),
    )


def strip_sound_tags(value: str) -> str:
    """A field value without its Anki sound tags, for input that keeps its HTML."""
    return _SOUND_TAG.sub("", value).strip()


def get_empty_prompt_fields(prompt: str, note: Note, strip_html: bool) -> list[str]:
    """The fields the prompt reads that are empty on this note, named as the note names
    them, when they stop it from running. allow_empty_fields lets some be empty, never
    all of them. Empty means no text once stripped, when strip_html is on."""
    fields = get_prompt_fields(prompt)
    values = _get_prompt_field_values(fields, note, strip_html)
    if all(values) or (any(values) and config.allow_empty_fields):
        return []

    names = {name.lower(): name for name in note.keys()}  # noqa: SIM118
    empty = [
        names.get(field, field) for field, value in zip(fields, values) if not value
    ]
    return list(dict.fromkeys(empty))


def interpolate_prompt(prompt: str, note: Note, strip_html: bool) -> Optional[str]:
    """Interpolates a prompt. Returns none if required source fields are empty.
    With strip_html, field values go in as plain text (`html_to_text`). Sound tags
    never go in, so a field holding only one counts as empty."""
    fields = get_prompt_fields(prompt)
    if not fields:
        return prompt

    if get_empty_prompt_fields(prompt, note, strip_html):
        logger.debug("Prompt has empty fields")
        return None

    # Lowercase field references inside {{}} while preserving cloze deletions.
    prompt = re.sub(FIELD_PATTERN, lambda x: "{{" + x.group(1).lower() + "}}", prompt)
    for field, value in zip(fields, _get_prompt_field_values(fields, note, strip_html)):
        prompt = prompt.replace("{{" + field + "}}", value)
    return prompt


def _get_prompt_field_values(
    fields: list[str], note: Note, strip_html: bool
) -> list[str]:
    all_note_fields = to_lowercase_dict(note)  # type: ignore[arg-type]
    values = [all_note_fields.get(field, "") for field in fields]
    if strip_html:
        return [html_to_text(value) for value in values]
    return [strip_sound_tags(value) for value in values]
