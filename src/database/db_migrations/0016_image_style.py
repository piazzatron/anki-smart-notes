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

# Image style is a generation setting like strip_html: the singleton defaults hold it,
# default-backed fields leave it NULL and inherit, customized fields store their own.
# New users start on cartoon. Images used to be unstyled, so anyone who already has an
# image Smart Field keeps 'none' everywhere: the default-backed fields inherit the
# defaults row, so it moves to 'none' too, and nothing they generate changes.
steps = [
    step(
        "ALTER TABLE default_image_generation_settings "
        "ADD COLUMN image_style TEXT NOT NULL DEFAULT 'cartoon' "
        "CHECK (image_style IN ('none', 'realistic', 'cartoon'));",
        "SELECT 1;",
    ),
    step(
        "ALTER TABLE image_smart_field_settings "
        "ADD COLUMN image_style TEXT "
        "CHECK (image_style IN ('none', 'realistic', 'cartoon'));",
        "SELECT 1;",
    ),
    step(
        "UPDATE image_smart_field_settings SET image_style = 'none' "
        "WHERE uses_default_generation_settings = 0;",
        "SELECT 1;",
    ),
    step(
        "UPDATE default_image_generation_settings SET image_style = 'none' "
        "WHERE EXISTS (SELECT 1 FROM image_smart_field_settings);",
        "SELECT 1;",
    ),
]
