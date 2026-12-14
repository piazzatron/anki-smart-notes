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

import functools
from typing import Any, Callable, TypeVar, cast

F = TypeVar("F", bound=Callable[..., Any])

# Set once Anki starts replacing or deleting this add-on's files. This code stays
# loaded until Anki restarts, but the database and web files can vanish under it,
# so entry points from Anki's hooks and our own timers stand down until then.
changing = False


def unless_changing(fn: F) -> F:
    """Wraps a hook or timer callback so it does nothing once `changing` is set."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if changing:
            return None
        return fn(*args, **kwargs)

    return cast(F, wrapper)
