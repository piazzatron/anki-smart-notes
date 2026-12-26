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

# Anyone on a specific image model that one of Auto's quality levels runs today moves to
# that level: the same pictures at the same cost, now with the quality slider. Models no
# level matches (GPT Image with its extras, Nano Banana) stay. Default-backed fields hold
# no model of their own (NULL) and follow the defaults row.
LEVEL_FOR_MODEL = {
    ("openai", "gpt-image-2.5-flare-low"): "auto-max",
    ("replicate", "z-image-turbo"): "auto-high",
    ("runware", "flux-3-image-klein"): "auto",
}

steps = [
    step(
        f"UPDATE {table} SET provider = 'auto', model = '{level}' "
        f"WHERE provider = '{provider}' AND model = '{model}';",
        "SELECT 1;",
    )
    for table in ("default_image_generation_settings", "image_smart_field_settings")
    for (provider, model), level in LEVEL_FOR_MODEL.items()
]
