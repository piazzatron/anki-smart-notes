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

from typing import Any, Optional

from .constants import ALREADY_RUNNING_MESSAGE
from .local_server import (
    ensure_local_server_started,
    is_local_server_started,
    open_surface,
)
from .sentry import with_sentry
from .ui.app_windows import MAIN_WINDOW
from .ui.ui_utils import show_message_box


@with_sentry
def open_window(
    surface: str = MAIN_WINDOW, params: Optional[dict[str, Any]] = None
) -> None:
    """Shows a surface of the Smart Notes web app (`open_surface`), telling the
    user instead when the local server that serves it isn't up."""
    if not is_local_server_started():
        show_message_box("Smart Notes is still starting up — try again in a moment.")
        return

    local_server = ensure_local_server_started()
    if local_server.port is None:
        if local_server.held_by_other_smart_notes:
            show_message_box(ALREADY_RUNNING_MESSAGE)
        else:
            show_message_box(
                "Smart Notes couldn't start its local server. Restart Anki and "
                "try again."
            )
        return

    open_surface(surface, params)
