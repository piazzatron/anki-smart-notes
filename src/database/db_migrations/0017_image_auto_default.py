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

# New users start on Auto, which the server resolves to a fast, low-cost image model.
# Anyone who already has an image Smart Field keeps the model they had: the defaults
# row is shared by every profile and default-backed fields inherit it, so it only
# moves to Auto when there are no image fields at all.
steps = [
    step(
        "UPDATE default_image_generation_settings SET provider = 'auto', model = 'auto' "
        "WHERE NOT EXISTS (SELECT 1 FROM image_smart_field_settings);",
        "SELECT 1;",
    ),
]
