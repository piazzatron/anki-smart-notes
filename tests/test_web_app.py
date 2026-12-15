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

# pyright: reportPrivateUsage=false

from types import SimpleNamespace
from unittest.mock import ANY, MagicMock

import pytest

import src.local_server as local_server
import src.ui.app_windows as app_windows
import src.ui.web_app_dialog as web_app_dialog
import src.web_app as web_app
from src.event_bus import ScreenRequested, UpgradeRequested
from src.local_server import WindowLoad


@pytest.fixture(autouse=True)
def no_web_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    # Choosing a build reads user_files and checks our server for a new one.
    monkeypatch.setattr(
        web_app, "web_loader", MagicMock(loading_since=None, served_in_dev=False)
    )


def test_local_server_starts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeLocalServer:
        def __init__(self) -> None:
            calls.append("server_init")

        def start(self) -> None:
            calls.append("server_start")

    monkeypatch.setattr(local_server, "_local_server", None)
    monkeypatch.setattr(local_server, "LocalServer", FakeLocalServer)

    local_server.ensure_local_server_started()
    local_server.ensure_local_server_started()

    assert calls == ["server_init", "server_start"]


def test_dev_web_app_url_carries_the_requested_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_server.env, "environment", "DEV")

    assert local_server.web_app_url() == local_server.WEB_APP_DEV_URL
    assert local_server.web_app_url("tutor-settings").endswith("?screen=tutor-settings")


@pytest.mark.parametrize(
    ("language", "expected_locale"),
    [("pt-BR", "pt-BR"), ("auto", "ja")],
)
def test_production_web_app_url_uses_effective_locale(
    monkeypatch: pytest.MonkeyPatch, language: str, expected_locale: str
) -> None:
    # An OS-picked fallback port: the URL must use whichever port bound.
    monkeypatch.setattr(
        local_server,
        "_local_server",
        SimpleNamespace(session_token="session-token", port=51234),
    )
    monkeypatch.setattr(local_server.env, "environment", "PROD")
    monkeypatch.setattr(local_server, "config", SimpleNamespace(language=language))
    monkeypatch.setattr(local_server.lang, "current_lang", "ja")

    assert local_server.web_app_url() == (
        "http://127.0.0.1:51234/app?token=session-token"
        f"&locale={expected_locale}&ankiLocale=ja"
    )


def test_production_tutor_url_carries_the_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without it the Tutor window falls back to English, starter quick actions
    # included, whatever Anki's language.
    monkeypatch.setattr(
        local_server,
        "_local_server",
        SimpleNamespace(session_token="session-token", port=51234),
    )
    monkeypatch.setattr(local_server.env, "environment", "PROD")
    monkeypatch.setattr(local_server, "config", SimpleNamespace(language="auto"))
    monkeypatch.setattr(local_server.lang, "current_lang", "es")

    assert local_server.tutor_url() == (
        "http://127.0.0.1:51234/app?token=session-token"
        "&locale=es&ankiLocale=es&screen=tutor"
    )


def test_open_web_app_refreshes_account(monkeypatch: pytest.MonkeyPatch) -> None:
    account_state = MagicMock()
    opener = MagicMock()
    monkeypatch.setattr(web_app, "is_local_server_started", lambda: True)
    monkeypatch.setattr(
        web_app,
        "ensure_local_server_started",
        lambda: SimpleNamespace(port=24766, watch_window_load=WindowLoad),
    )
    monkeypatch.setattr(web_app, "web_app_url", lambda screen: "http://app")
    monkeypatch.setattr(web_app, "app_state", account_state)
    monkeypatch.setattr(web_app, "open_web_app_window", opener)
    monkeypatch.setattr(web_app, "QTimer", MagicMock())

    web_app.open_web_app()

    account_state.update_account_state.assert_called_once_with()
    opener.assert_called_once_with("http://app", None, request=None)


def test_open_web_app_window_creates_a_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = MagicMock()
    dialog_factory = MagicMock(return_value=dialog)
    monkeypatch.setattr(app_windows, "_web_app_dialog", None)
    monkeypatch.setattr(app_windows, "WebAppDialog", dialog_factory)
    loader = MagicMock()
    monkeypatch.setattr(app_windows, "web_loader", loader)

    app_windows.open_web_app_window("http://app")

    loader.select_for_window.assert_called_once_with()
    dialog_factory.assert_called_once_with("http://app", app_windows.mw)
    dialog.finished.connect.assert_called_once_with(ANY)
    dialog.show.assert_called_once_with()


def test_open_web_app_window_raises_and_navigates_an_open_dialog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialog = MagicMock()
    dialog_factory = MagicMock()
    published = []
    monkeypatch.setattr(app_windows, "_web_app_dialog", dialog)
    monkeypatch.setattr(app_windows, "WebAppDialog", dialog_factory)
    monkeypatch.setattr(app_windows.event_bus, "publish", published.append)

    app_windows.open_web_app_window(
        "http://app", "tutor-settings", request=UpgradeRequested("voice")
    )

    dialog.raise_.assert_called_once_with()
    dialog.activateWindow.assert_called_once_with()
    dialog_factory.assert_not_called()
    assert published == [
        ScreenRequested(screen="tutor-settings"),
        UpgradeRequested("voice"),
    ]


def test_close_web_app_closes_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    dialog = MagicMock()
    monkeypatch.setattr(app_windows, "_web_app_dialog", dialog)

    app_windows.close_web_app()
    app_windows.close_web_app()

    dialog.close.assert_called_once_with()


def test_web_ui_errors_reach_sentry_without_the_session_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[str] = []
    monkeypatch.setattr(web_app_dialog.logger, "error", errors.append)
    levels = web_app_dialog.QWebEnginePage.JavaScriptConsoleMessageLevel
    page_url = "http://127.0.0.1:24766/app?token=secret-token&locale=en"

    log = web_app_dialog._SmartNotesWebPage.javaScriptConsoleMessage
    log(MagicMock(), levels.WarningMessageLevel, "a warning", 1, page_url)
    log(MagicMock(), levels.ErrorMessageLevel, "Uncaught TypeError: x", 3, page_url)
    # Old Anki's bridge script, which it injects into every page
    log(
        MagicMock(),
        levels.ErrorMessageLevel,
        "Uncaught ReferenceError: qt is not defined",
        458,
        page_url,
    )

    assert errors == ["Web UI error: Uncaught TypeError: x (/app:3)"]


@pytest.mark.parametrize(
    ("connected", "still_open", "loading_page", "reported"),
    [
        (False, True, False, True),
        (True, True, False, False),
        (False, False, False, False),
        # Waiting for its first download, whose failure is reported on its own
        (False, True, True, False),
    ],
)
def test_window_that_never_connects_is_reported_once_while_open(
    monkeypatch: pytest.MonkeyPatch,
    connected: bool,
    still_open: bool,
    loading_page: bool,
    reported: bool,
) -> None:
    load = WindowLoad(app_requests=["/app/assets/index.js 200"], connected=connected)
    dialog = MagicMock()
    dialog.isVisible.return_value = still_open
    errors: list[tuple[object, ...]] = []
    monkeypatch.setattr(web_app, "is_local_server_started", lambda: True)
    monkeypatch.setattr(
        web_app,
        "ensure_local_server_started",
        lambda: SimpleNamespace(port=24766, watch_window_load=lambda: load),
    )
    monkeypatch.setattr(web_app, "web_app_url", lambda screen: "http://app")
    monkeypatch.setattr(web_app, "app_state", MagicMock())
    monkeypatch.setattr(web_app, "open_web_app_window", lambda *_a, **_k: dialog)
    monkeypatch.setattr(web_app, "supportText", lambda: "Anki 26.09.3")
    monkeypatch.setattr(web_app, "QWebEngineProfile", MagicMock())
    qtimer = MagicMock()
    monkeypatch.setattr(web_app, "QTimer", qtimer)
    monkeypatch.setattr(web_app.logger, "error", lambda *args: errors.append(args))
    monkeypatch.setattr(
        web_app,
        "web_loader",
        MagicMock(loading_since=1.0 if loading_page else None, served_in_dev=False),
    )

    web_app.open_web_app()
    # The timer is the window's child, so it goes when the window is deleted.
    qtimer.assert_called_once_with(dialog)
    (check,) = qtimer.return_value.timeout.connect.call_args.args
    check()

    assert len(errors) == (1 if reported else 0)
    if reported:
        assert "/app/assets/index.js 200" in str(errors[0])
