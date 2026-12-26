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

from aqt.qt import (
    QColor,
    QDialog,
    Qt,
    QUrl,
    QVBoxLayout,
    QWebEnginePage,
    QWebEngineSettings,
    QWebEngineView,
    QWidget,
)
from aqt.utils import openLink

from ..logger import logger

# For a window opened before any web build is here to say its size: the
# loading page's.
DEFAULT_DIALOG_WIDTH = 1020
DEFAULT_DIALOG_HEIGHT = 730
MAX_SCREEN_USAGE_RATIO = 0.9
# The web app's --color-canvas. QtWebEngine paints white until the page's first
# paint, so the window and webview start in the app's color to avoid a flash.
CANVAS_COLOR = "#100f12"
# Anki before its per-page web profiles (24.x and older) adds its pycmd bridge
# script to the default profile, which our pages share, so it runs in them too
# and fails at `qt.webChannelTransport`: they have no web channel. Harmless, and
# not our code, so it isn't reported.
ANKI_BRIDGE_ERROR = "Uncaught ReferenceError: qt is not defined"
# How many of a page's first load events and console messages it keeps for the
# never-loaded report.
MAX_LOAD_LOG = 20

# Whether the page lets its window close. One with unsaved work prevents the event's
# default, asks the user itself, and closes the window with `ui.close`.
ASK_TO_CLOSE_JS = (
    'window.dispatchEvent(new Event("smartNotesClose", { cancelable: true }))'
)


class WebAppDialog(QDialog):
    """Chrome around the Smart Notes web app — just a webview pointed at the
    local server. All state and logic live behind the URL it loads (see
    specs/web-ui-architecture.md in the top-level repo). `hints` are the web
    build's for this window: `width`, `height`, `title`, and `asksBeforeClose`
    for a page that can hold its closing to ask about unsaved work."""

    def __init__(
        self,
        url: str,
        parent: Optional[QWidget],
        hints: dict[str, Any],
    ) -> None:
        super().__init__(parent)
        self.asks_before_close = bool(hints.get("asksBeforeClose"))
        # A closed dialog is otherwise only hidden, and its page keeps its event
        # stream open. Chromium allows 6 connections to the local server, so a
        # few reopens leave none for commands or a new window's page.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(hints.get("title", "Smart Notes"))
        self.setStyleSheet(f"QDialog {{ background: {CANVAS_COLOR}; }}")
        screen = self.screen()
        if screen is None:
            raise RuntimeError("Smart Notes dialog screen is unavailable")

        available_size = screen.availableGeometry().size()
        self.resize(
            min(
                hints.get("width", DEFAULT_DIALOG_WIDTH),
                int(available_size.width() * MAX_SCREEN_USAGE_RATIO),
            ),
            min(
                hints.get("height", DEFAULT_DIALOG_HEIGHT),
                int(available_size.height() * MAX_SCREEN_USAGE_RATIO),
            ),
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        app_url = QUrl(url)
        self._web_view = SmartNotesWebView(app_url, self)
        self._web_view.setUrl(app_url)
        layout.addWidget(self._web_view)

    def reject(self) -> None:
        # Escape and the window's close button both come through here.
        page = self._web_view.page()
        if not self.asks_before_close or page is None:
            super().reject()
            return

        def on_answer(may_close: object) -> None:
            # A page that hasn't loaded, or has gone, answers with nothing.
            if may_close is not False:
                self.close_without_asking()

        page.runJavaScript(ASK_TO_CLOSE_JS, on_answer)

    def close_without_asking(self) -> None:
        self.asks_before_close = False
        self.close()

    def load_log(self) -> list[str]:
        """The page's first load events and console messages."""
        return self._web_view.app_page.load_log


class _SmartNotesWebPage(QWebEnginePage):
    """Keep Smart Notes navigation local and send external URLs to the OS."""

    def __init__(self, app_url: QUrl, parent: QWidget) -> None:
        super().__init__(parent)
        self._app_url = app_url
        self.load_log: list[str] = []
        self.loadStarted.connect(lambda: self._note("load started"))
        self.loadFinished.connect(
            lambda ok: self._note("loaded" if ok else "load failed")
        )
        self.renderProcessTerminated.connect(
            lambda status, code: self._note(f"renderer {status.name} ({code})")
        )

    def _note(self, entry: str) -> None:
        if len(self.load_log) < MAX_LOAD_LOG:
            self.load_log.append(entry)

    def acceptNavigationRequest(
        self,
        url: QUrl,
        type: QWebEnginePage.NavigationType,
        isMainFrame: bool,
    ) -> bool:
        if (
            isMainFrame
            and url.scheme() in {"http", "https", "mailto"}
            and not self._is_app_url(url)
        ):
            openLink(url)
            return False

        return super().acceptNavigationRequest(url, type, isMainFrame)

    def javaScriptConsoleMessage(
        self,
        level: QWebEnginePage.JavaScriptConsoleMessageLevel,
        message: Optional[str],
        lineNumber: int,
        sourceID: Optional[str],
    ) -> None:
        # Only the path: the page URL carries the local session token.
        source = f"{QUrl(sourceID or '').path()}:{lineNumber}"
        self._note(f"{level.name}: {message} ({source})")
        # The web UI has no Sentry of its own, so its uncaught errors and
        # console.error calls reach Sentry through the add-on's error logging.
        if (
            level == QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel
            and message != ANKI_BRIDGE_ERROR
        ):
            logger.error(f"Web UI error: {message} ({source})")

    def _is_app_url(self, url: QUrl) -> bool:
        return (
            url.scheme() == self._app_url.scheme()
            and url.host() == self._app_url.host()
            and url.port() == self._app_url.port()
        )


class SmartNotesWebView(QWebEngineView):
    """Create invisible child pages so target=_blank links reach our page policy."""

    def __init__(self, app_url: QUrl, parent: QWidget) -> None:
        super().__init__(parent)
        self._app_url = app_url
        page = _SmartNotesWebPage(app_url, self)
        page.setBackgroundColor(QColor(CANVAS_COLOR))
        self.setPage(page)
        self.app_page = page
        # Media previews and the tutor's read-aloud audio finish after an async
        # provider request, outside the gesture that asked for them. Let them play.
        web_settings = self.settings()
        if web_settings is None:
            raise RuntimeError("Smart Notes webview settings are unavailable")
        web_settings.setAttribute(
            QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture,
            False,
        )

    def createWindow(self, type: QWebEnginePage.WebWindowType) -> QWebEngineView:
        return SmartNotesWebView(self._app_url, self)
