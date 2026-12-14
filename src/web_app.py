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

from typing import Optional

from aqt.qt import QTimer, QWebEngineProfile
from aqt.utils import supportText

from .app_state import app_state
from .constants import ALREADY_RUNNING_MESSAGE
from .event_bus import WebEvent
from .local_server import (
    WindowLoad,
    ensure_local_server_started,
    is_local_server_started,
    tutor_url,
    web_app_url,
)
from .logger import logger
from .sentry import with_sentry
from .ui.app_windows import (
    open_tutor_intro_window,
    open_tutor_window,
    open_web_app_window,
)
from .ui.changelog import TUTOR_INTRO_SCREEN
from .ui.ui_utils import show_message_box
from .ui.web_app_dialog import WebAppDialog
from .web_loader import web_loader

# Long enough for a slow machine to load the bundle and open the event stream.
WINDOW_LOAD_TIMEOUT_MS = 15_000


def _prepare_window() -> bool:
    """Refreshes the account for a window about to open, unless the server isn't up."""
    if not is_local_server_started():
        show_message_box("Smart Notes is still starting up — try again in a moment.")
        return False

    local_server = ensure_local_server_started()
    if local_server.port is None:
        if local_server.held_by_other_smart_notes:
            show_message_box(ALREADY_RUNNING_MESSAGE)
        else:
            show_message_box(
                "Smart Notes couldn't start its local server. Restart Anki and "
                "try again."
            )
        return False

    app_state.update_account_state()
    return True


@with_sentry
def open_web_app(
    screen: Optional[str] = None,
    *,
    request: Optional[WebEvent] = None,
) -> None:
    """Open or raise the Smart Notes window, optionally sending it `request`, an
    ephemeral event that opens a sheet or dialog (`open_web_app_window`)."""
    if not _prepare_window():
        return

    window_load = ensure_local_server_started().watch_window_load()
    dialog = open_web_app_window(
        web_app_url(screen),
        screen,
        request=request,
    )
    if dialog is not None:
        # The window's child, so it goes when a closed window is deleted.
        timer = QTimer(dialog)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: _report_if_never_loaded(dialog, window_load))
        timer.start(WINDOW_LOAD_TIMEOUT_MS)


@with_sentry
def open_tutor() -> None:
    if _prepare_window():
        open_tutor_window(tutor_url())


@with_sentry
def open_tutor_intro() -> None:
    if _prepare_window():
        open_tutor_intro_window(web_app_url(TUTOR_INTRO_SCREEN))


def _report_if_never_loaded(dialog: WebAppDialog, window_load: WindowLoad) -> None:
    # A window that never opens its event stream shows nothing, whether its
    # bundle was corrupted, blocked or hung, and may throw no JS error. Report
    # it once, while it's still open, with what the server served it.
    # A window still on the loading page is waiting for its download, whose
    # failure is reported on its own.
    if (
        not dialog.isVisible()
        or window_load.connected
        or web_loader.loading_since is not None
    ):
        return

    profile = QWebEngineProfile.defaultProfile()
    logger.error(
        "Smart Notes window never loaded: %s; WebEngine: %s; app requests: %s",
        " ".join(supportText().split()),
        profile.httpUserAgent() if profile else "unknown",
        window_load.app_requests or "none",
    )
