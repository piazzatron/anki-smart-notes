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
from aqt.qt import (
    QCloseEvent,
    QDockWidget,
    QObject,
    Qt,
    QUrl,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from .web_app_dialog import SmartNotesWebView

# Below this Anki's own screens clip: its top bar (with our Tutor link) and the
# deck list's columns.
MIN_MAIN_WIDTH = 560
MAX_SCREEN_USAGE_RATIO = 0.9


class _TutorDock(QDockWidget):
    closed = pyqtSignal()

    def closeEvent(self, event: Optional[QCloseEvent]) -> None:  # noqa: N802
        self.closed.emit()
        super().closeEvent(event)


class _TutorWindow(QWidget):
    """A plain `Qt.Window` rather than a `QDialog`, so it sits alongside Anki
    instead of always floating above it: the user studies and chats at once."""

    closed = pyqtSignal()

    def __init__(self, title: str, width: int, height: int) -> None:
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle(title)
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry().size()
            self.resize(
                min(width, int(available.width() * MAX_SCREEN_USAGE_RATIO)),
                min(height, int(available.height() * MAX_SCREEN_USAGE_RATIO)),
            )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

    def closeEvent(self, a0: Optional[QCloseEvent]) -> None:  # noqa: N802
        self.closed.emit()
        super().closeEvent(a0)


class TutorWindow(QObject):
    """The tutor: one web view, docked on the right of Anki's main window or in a
    window of its own. Switching moves the view, so the chat carries over. The
    web build's hints give its `title`, its window's `width` and `height`, and
    its `dockedWidth`."""

    closed = pyqtSignal()

    def __init__(self, url: str, docked: bool, hints: dict[str, Any]) -> None:
        if not mw:
            raise RuntimeError("The tutor needs Anki's main window")
        super().__init__(mw)
        self._main = mw
        self._hints = hints
        app_url = QUrl(url)
        self._view = SmartNotesWebView(app_url, mw)
        self._view.setUrl(app_url)
        self._container: Optional[Union[_TutorDock, _TutorWindow]] = None
        self.show(docked)

    @property
    def docked(self) -> bool:
        return isinstance(self._container, _TutorDock)

    def show(self, docked: bool) -> None:
        """Shows the tutor docked or in its own window, moving it if it's in the other."""
        if self._container is None or docked != self.docked:
            previous = self._container
            self._container = self._new_dock() if docked else self._new_window()
            if previous is not None:
                # Closing the old one only lets go of it: the tutor stays open.
                previous.closed.disconnect()
                previous.close()
                previous.deleteLater()

        self._container.show()
        self._container.raise_()
        self._container.activateWindow()

    def contains(self, widget: QWidget) -> bool:
        return self._container is not None and (
            widget is self._container or self._container.isAncestorOf(widget)
        )

    def focus(self) -> None:
        self._view.setFocus()

    def close(self) -> None:
        if self._container is not None:
            self._container.close()

    def _new_dock(self) -> _TutorDock:
        dock = _TutorDock(self._hints["title"], self._main)
        dock.setObjectName("smartNotesTutor")
        dock.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
        # Docked or its own window is the Tutor page's choice, so no floating.
        dock.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        dock.setWidget(self._view)
        # No Qt title bar: the tutor's own header has the close button.
        dock.setTitleBarWidget(QWidget(dock))
        dock.closed.connect(self._on_closed)
        self._widen_main_for_dock()
        self._main.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        self._main.resizeDocks(
            [dock], [self._hints["dockedWidth"]], Qt.Orientation.Horizontal
        )
        return dock

    def _widen_main_for_dock(self) -> None:
        """Widens Anki's window, as far as its screen allows, so the dock leaves
        Anki's own screens at least MIN_MAIN_WIDTH."""
        main = self._main
        central = main.centralWidget()
        screen = main.screen()
        if main.isMaximized() or main.isFullScreen() or not central or not screen:
            return
        extra = MIN_MAIN_WIDTH + self._hints["dockedWidth"] - central.width()
        if extra <= 0:
            return

        available = screen.availableGeometry()
        frame = main.frameGeometry()
        width = min(frame.width() + extra, available.width())
        main.resize(main.width() + width - frame.width(), main.height())
        # Grow leftwards when growing rightwards would run off the screen.
        main.move(min(frame.x(), available.right() + 1 - width), frame.y())

    def _new_window(self) -> _TutorWindow:
        window = _TutorWindow(
            self._hints["title"], self._hints["width"], self._hints["height"]
        )
        layout = window.layout()
        if layout is not None:
            layout.addWidget(self._view)
        window.closed.connect(self._on_closed)
        return window

    def _on_closed(self) -> None:
        # A closed dock or window is only hidden; left alive, every reopen would
        # add another live page beside the old ones.
        self.closed.emit()
        if self._container is not None:
            self._container.deleteLater()
            self._container = None
        self._view.deleteLater()
        self.deleteLater()
