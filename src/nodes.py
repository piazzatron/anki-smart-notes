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

from typing import TYPE_CHECKING, Optional

from attr import dataclass

from .models.smart_fields import (
    ChatSmartFieldSettings,
    ImageSmartFieldSettings,
    SmartField,
)

if TYPE_CHECKING:
    from .generation_events import SkipReason

# Had to put this in a separate field to resolve circular import btwn processor + field_resolver


@dataclass(repr=False)
class FieldNode:
    field: str
    field_upper: str
    existing_value: Optional[str]
    out_nodes: list["FieldNode"]
    in_nodes: list["FieldNode"]
    manual: bool
    overwrite: bool
    smart_field: SmartField
    is_target: bool = False
    generate_despite_manual: bool = False  # Used if it's pre a target field
    # Downstream of a regenerated target: regenerates once an input changed.
    regenerate_on_input_update: bool = False
    input_updated: bool = False
    did_update: bool = False
    # Why the resolver generated nothing without a request, if it knows
    skip_reason: Optional["SkipReason"] = None

    abort = False

    def __str__(self):
        return f"Node(field={self.field}, in_nodes={[n.field for n in self.in_nodes]}, out_nodes={[n.field for n in self.out_nodes]}, manual={self.manual}, overwrite={self.overwrite}, generate_despite_manual={self.generate_despite_manual}, is_target={self.is_target}, regenerate_on_input_update={self.regenerate_on_input_update}, did_update={self.did_update}"

    __repr__ = __str__

    @property
    def input(self) -> str:
        settings = self.smart_field.settings
        if isinstance(settings, ChatSmartFieldSettings):
            return settings.prompt_text
        if isinstance(settings, ImageSmartFieldSettings):
            return settings.prompt_text
        return settings.source_field_name
