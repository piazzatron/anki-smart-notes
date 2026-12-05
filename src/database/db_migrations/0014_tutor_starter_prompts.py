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

from yoyo import step

# The starter quick actions were stored as fixed English text, so they couldn't
# follow the UI language. A starter row now carries its key and the web UI
# translates it. Rows still matching the shipped English exactly are starters;
# anything the user edited stays their own text.
_STARTERS = {
    "explain": ("Explain card", "Explain this card to me."),
    "image": (
        "Add an image",
        "Generate an image to help me remember this card, then ask me if I want to save it to the card.",
    ),
    "speak": (
        "Speak it",
        "Read the key word or phrase on this card aloud, then ask me if I want to save it to the card.",
    ),
    "simplify": (
        "Simplify card",
        "Look for ways to simplify and clean up this card and suggest them. Ask me if I want to make them before you edit anything.",
    ),
}

steps = [
    step(
        "ALTER TABLE tutor_prompts ADD COLUMN starter TEXT;",
        "ALTER TABLE tutor_prompts DROP COLUMN starter;",
    ),
    *(
        step(
            f"UPDATE tutor_prompts SET starter = '{key}' "
            f"WHERE label = '{label}' AND prompt_text = '{prompt}';",
            "SELECT 1;",
        )
        for key, (label, prompt) in _STARTERS.items()
    ),
]
