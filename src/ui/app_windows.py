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

from typing import Any, Optional, Union

from aqt import mw
from aqt.qt import QApplication, QWidget

from ..api_client import api
from ..config import config
from ..logger import logger
from ..web_loader import web_loader
from .tutor_window import TutorWindow
from .web_app_dialog import WebAppDialog

# The window every surface without one of its own is shown in.
MAIN_WINDOW = "main"

# The open Smart Notes windows, by name: a window's name is the surface it was
# opened for (the web build's `catalog/windows.json` says which have one).
_windows: dict[str, Union[WebAppDialog, TutorWindow]] = {}


def is_open(name: str) -> bool:
    return name in _windows


def any_open() -> bool:
    return bool(_windows)


def raise_window(name: str) -> None:
    """Brings an open window to the front."""
    window = _windows[name]
    if isinstance(window, TutorWindow):
        window.show(config.tutor_docked)
    else:
        window.raise_()
        window.activateWindow()


def open_window(
    name: str, url: str, hints: dict[str, Any]
) -> Union[WebAppDialog, TutorWindow]:
    """Opens window `name` on `url`, shaped by the web build's hints for it:
    `width` and `height`, `title`, `over` ("active" puts it over the window in
    front, like the Browser, instead of Anki's main window) and `container`
    ("tutor" docks it or gives it a window that sits beside Anki)."""
    window: Union[WebAppDialog, TutorWindow]
    if hints.get("container") == "tutor":
        window = TutorWindow(url, config.tutor_docked, hints)
        window.closed.connect(lambda: _forget(name, window))
    else:
        over_active = hints.get("over") == "active"
        parent = (QApplication.activeWindow() if over_active else None) or mw
        window = WebAppDialog(url, parent, hints)
        # Named so scripted checks can find it (`cli/sn qt wait smartNotesRateWindow`).
        window.setObjectName(f"smartNotes{name[0].upper()}{name[1:]}Window")
        window.finished.connect(lambda _: _forget(name, window))
        # Closing its parent (the Browser) deletes a dialog without finishing it.
        window.destroyed.connect(lambda _: _forget(name, window))
        window.show()
        # Parented to the main window, it would otherwise open behind the Add or
        # Browser window that triggered it.
        window.raise_()
        window.activateWindow()
    _windows[name] = window
    return window


def _forget(name: str, window: Union[WebAppDialog, TutorWindow]) -> None:
    if _windows.get(name) is not window:
        return
    del _windows[name]
    if name == MAIN_WINDOW:
        # The main window's Amplitude session is the add-on's (`ui.windowOpened`).
        api.amplitude_session_id = None
        web_loader.loading_finished("closed")


def close_window(name: str) -> None:
    window = _windows.get(name)
    if window is None:
        return
    logger.info(f"Closing the Smart Notes {name} window")
    # Forgotten first, so it reads as closed before Qt has finished closing it.
    _forget(name, window)
    if isinstance(window, TutorWindow):
        window.close()
    else:
        window.close_without_asking()


def close_all_windows() -> None:
    """Closes every window before its Anki profile state goes stale: the next
    profile's server also has a new session token."""
    for name in list(_windows):
        close_window(name)


def _tutor() -> Optional[TutorWindow]:
    return next(
        (window for window in _windows.values() if isinstance(window, TutorWindow)),
        None,
    )


def move_tutor(docked: bool) -> None:
    """Docks the open tutor on the main window's right, or gives it its own window."""
    tutor = _tutor()
    if tutor is not None:
        tutor.show(docked)


def tutor_contains(widget: QWidget) -> bool:
    """Whether `widget` is part of the open tutor."""
    tutor = _tutor()
    return tutor is not None and tutor.contains(widget)


def focus_tutor() -> None:
    """Gives keyboard focus back to the open tutor."""
    tutor = _tutor()
    if tutor is not None:
        tutor.focus()
