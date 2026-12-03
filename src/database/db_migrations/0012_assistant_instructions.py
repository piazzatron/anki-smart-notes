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

steps = [
    # The tutor's teaching instructions for a profile. The row with no note type is
    # the global one; a note type row with no deck covers every deck. No row means
    # Smart Notes' default. Saves rewrite a profile's rows wholesale.
    step(
        """
        CREATE TABLE assistant_instructions (
            id INTEGER PRIMARY KEY,
            profile_name TEXT NOT NULL,
            note_type_id INTEGER,
            deck_id INTEGER,
            instructions TEXT NOT NULL,
            CHECK (note_type_id IS NOT NULL OR deck_id IS NULL)
        );
        """,
        "DROP TABLE assistant_instructions;",
    ),
    # Fields left out of the card context the tutor gets with every message, per
    # note type. Every field is sent unless it has a row here.
    step(
        """
        CREATE TABLE assistant_excluded_fields (
            profile_name TEXT NOT NULL,
            note_type_id INTEGER NOT NULL,
            field_name TEXT NOT NULL,
            PRIMARY KEY (profile_name, note_type_id, field_name)
        );
        """,
        "DROP TABLE assistant_excluded_fields;",
    ),
    # Auto's Intelligence level the tutor runs at: standard, high or max.
    step(
        "ALTER TABLE assistant_settings ADD COLUMN intelligence TEXT NOT NULL DEFAULT 'standard';",
        "ALTER TABLE assistant_settings DROP COLUMN intelligence;",
    ),
]
