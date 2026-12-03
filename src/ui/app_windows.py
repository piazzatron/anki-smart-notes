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

from aqt import mw
from aqt.qt import QWidget

from ..api_client import api
from ..config import config
from ..event_bus import (
    FeedbackRequested,
    ScreenRequested,
    UpgradeRequested,
    WebEvent,
    event_bus,
)
from ..logger import logger
from ..web_loader import web_loader
from .tutor_window import TutorWindow
from .web_app_dialog import WebAppDialog

_web_app_dialog: Optional[WebAppDialog] = None
_tutor_window: Optional[TutorWindow] = None


def open_web_app_window(
    url: str,
    screen: Optional[str] = None,
    *,
    upgrade_feature: Optional[str] = None,
    feedback: bool = False,
) -> Optional[WebAppDialog]:
    """Shows the main window at `url`, or raises the one already open, optionally
    on the upgrade sheet for a feature the account's plan doesn't include, or on
    the feedback dialog.
    Returns the window when it's newly opened.

    An open webview cannot be re-pointed through its URL, so a screen or upgrade
    sheet for one that is already up is asked for over the event channel it is
    listening on."""
    global _web_app_dialog

    request: Optional[WebEvent] = (
        UpgradeRequested(upgrade_feature)
        if upgrade_feature is not None
        else FeedbackRequested()
        if feedback
        else None
    )
    if _web_app_dialog is not None:
        _web_app_dialog.raise_()
        _web_app_dialog.activateWindow()
        if screen is not None:
            event_bus.publish(ScreenRequested(screen=screen))
        if request is not None:
            event_bus.publish(request)
        return None

    if request is not None:
        event_bus.publish_to_next_subscriber(request)

    if _tutor_window is None:
        web_loader.select_for_window()
    dialog = WebAppDialog(url, mw)
    _web_app_dialog = dialog

    def clear_web_app_dialog(_: object) -> None:
        global _web_app_dialog
        # Cleared even when close_web_app already let go of the dialog: no
        # other window has reported a session by the time this one finishes.
        api.amplitude_session_id = None
        web_loader.loading_finished("closed")
        if _web_app_dialog is dialog:
            _web_app_dialog = None

    dialog.finished.connect(clear_web_app_dialog)
    dialog.show()
    # Parented to the main window, it would otherwise open behind the Add or
    # Browser window that triggered it.
    dialog.raise_()
    dialog.activateWindow()
    return dialog


def open_tutor_window(url: str) -> None:
    """Shows the tutor, docked or in its own window as the user last chose."""
    global _tutor_window

    if _tutor_window is not None:
        _tutor_window.show(config.tutor_docked)
        return

    # A build only changes while no window is open on it.
    if _web_app_dialog is None:
        web_loader.select_for_window()
    window = TutorWindow(url, config.tutor_docked)
    _tutor_window = window

    def clear_tutor_window() -> None:
        global _tutor_window
        if _tutor_window is window:
            _tutor_window = None

    window.closed.connect(clear_tutor_window)


def move_tutor(docked: bool) -> None:
    """Docks the open tutor on the main window's right, or gives it its own window."""
    if _tutor_window is not None:
        _tutor_window.show(docked)


def tutor_contains(widget: QWidget) -> bool:
    """Whether `widget` is part of the open tutor."""
    return _tutor_window is not None and _tutor_window.contains(widget)


def focus_tutor() -> None:
    """Gives keyboard focus back to the open tutor."""
    if _tutor_window is not None:
        _tutor_window.focus()


def is_tutor_open() -> bool:
    return _tutor_window is not None


def close_tutor() -> None:
    global _tutor_window

    if _tutor_window is None:
        return

    logger.info("Closing the Smart Notes tutor")
    window = _tutor_window
    _tutor_window = None
    window.close()


def close_web_app() -> None:
    global _web_app_dialog

    if _web_app_dialog is None:
        return

    # Close the webview before its Anki profile state becomes stale. Production
    # sessions also receive a new local API token on the next profile load.
    logger.info("Closing Smart Notes web app before profile close")
    dialog = _web_app_dialog
    _web_app_dialog = None
    dialog.close()
