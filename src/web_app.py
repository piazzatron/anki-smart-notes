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

from anki import lang
from aqt import mw
from aqt.qt import QTimer, QWebEngineProfile
from aqt.utils import supportText

from . import env
from .api_client import api
from .app_state import app_state
from .config import config
from .constants import WEB_APP_DEV_URL
from .event_bus import FeedbackRequested, UpgradeRequested, WebEvent, event_bus
from .local_server import LOCAL_SERVER_HOST, LocalServer, WindowLoad
from .logger import logger
from .sentry import with_sentry
from .ui.ui_utils import show_message_box
from .ui.web_app_dialog import WebAppDialog
from .web_loader import web_loader

_local_server: Optional[LocalServer] = None
_web_app_dialog: Optional[WebAppDialog] = None

# Long enough for a slow machine to load the bundle and open the event stream.
WINDOW_LOAD_TIMEOUT_MS = 15_000


def ensure_local_server_started() -> LocalServer:
    global _local_server

    # profile_did_open fires before main_window_did_init at startup, so a
    # server usually exists already. Starting another would fail to bind and
    # clobber _local_server with a dead instance (whose session token the
    # webview would then use).
    if _local_server is None:
        _local_server = LocalServer()
        _local_server.start()

    return _local_server


@with_sentry
def open_web_app(
    *, upgrade_feature: Optional[str] = None, feedback: bool = False
) -> None:
    """Open or raise the Smart Notes window, optionally on the upgrade sheet for
    a feature the account's plan doesn't include, or on the feedback dialog."""
    global _web_app_dialog

    if _local_server is None:
        show_message_box("Smart Notes is still starting up — try again in a moment.")
        return

    local_server = ensure_local_server_started()
    if local_server.port is None:
        show_message_box(
            "Smart Notes couldn't start its local server. Restart Anki and try again."
        )
        return
    app_state.update_account_state()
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
        if request is not None:
            event_bus.publish(request)
        return

    if request is not None:
        event_bus.publish_to_next_subscriber(request)

    web_loader.select_for_window()
    # Dev builds load the Vite dev server for HMR (`cli/sn up web`), unless told to
    # load downloaded builds like a release (`cli/sn webbuild window served`).
    if env.environment == "DEV" and not web_loader.served_in_dev:
        url = WEB_APP_DEV_URL
    else:
        requested_locale = (
            lang.current_lang if config.language == "auto" else config.language
        )
        # The web app's matchCatalogLocale owns locale normalization and fallback.
        url = (
            f"http://{LOCAL_SERVER_HOST}:{local_server.port}/app"
            f"?token={local_server.session_token}"
            f"&locale={requested_locale}"
            f"&ankiLocale={lang.current_lang}"
        )
    window_load = local_server.watch_window_load()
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
    QTimer.singleShot(
        WINDOW_LOAD_TIMEOUT_MS,
        lambda: _report_if_never_loaded(dialog, window_load),
    )


def _report_if_never_loaded(dialog: WebAppDialog, window_load: WindowLoad) -> None:
    # A window that never opens its event stream shows nothing, whether its
    # bundle was corrupted, blocked or hung, and may throw no JS error. Report
    # it once, while it's still open, with what the server served it.
    # A window still on the loading page is waiting for its download, whose
    # failure is reported on its own.
    if (
        _web_app_dialog is not dialog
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


def stop_local_server() -> None:
    global _local_server

    if _local_server is None:
        return

    _local_server.stop()
    _local_server = None
