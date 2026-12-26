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

import json
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

import src.local_server as local_server
import src.ui.app_windows as app_windows
import src.ui.web_app_dialog as web_app_dialog
import src.web_app as web_app
import src.web_catalog as web_catalog
from src.event_bus import OpenRequested
from src.local_server import AppRequest, WindowLoad

# What a web build's catalog/windows.json holds: the surfaces with a window of
# their own. Every other surface is shown inside the main window.
WINDOWS = {
    "main": {"width": 1020, "height": 730},
    "tutor": {"container": "tutor", "width": 460, "height": 720},
    "noSmartFields": {"width": 420, "height": 340, "over": "active"},
}


class FakeDialog(MagicMock):
    """Stands in for the Qt dialog, which needs a display."""

    def __init__(self, *_: Any) -> None:
        super().__init__()

    def _get_child_mock(self, **kwargs: Any) -> MagicMock:
        return MagicMock(**kwargs)


class FakeTutor(FakeDialog):
    pass


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The window system with Qt and the web loader faked: `opened` is each
    window created, `published` each event sent to the open ones."""
    opened: list[Any] = []
    published: list[Any] = []

    monkeypatch.setattr(app_windows, "_windows", {})
    monkeypatch.setattr(app_windows, "WebAppDialog", FakeDialog)
    monkeypatch.setattr(app_windows, "TutorWindow", FakeTutor)
    monkeypatch.setattr(local_server, "WebAppDialog", FakeDialog)
    monkeypatch.setattr(app_windows, "config", SimpleNamespace(tutor_docked=True))
    monkeypatch.setattr(app_windows, "web_loader", MagicMock())
    monkeypatch.setattr(app_windows, "api", MagicMock())
    monkeypatch.setattr(web_catalog, "_windows", WINDOWS)
    loader = MagicMock(loading_since=None, served_in_dev=False)
    loader.when_ready.side_effect = lambda show: show()
    monkeypatch.setattr(local_server, "web_loader", loader)
    monkeypatch.setattr(local_server, "app_state", MagicMock())
    monkeypatch.setattr(local_server.env, "environment", "DEV")
    monkeypatch.setattr(local_server, "QTimer", MagicMock())
    monkeypatch.setattr(
        local_server,
        "ensure_local_server_started",
        lambda: SimpleNamespace(port=24766, watch_window_load=WindowLoad),
    )
    monkeypatch.setattr(local_server.event_bus, "publish", published.append)
    real_open = app_windows.open_window

    def open_and_record(name: str, url: str, hints: dict[str, Any]) -> Any:
        window = real_open(name, url, hints)
        window.url, window.hints = url, hints  # type: ignore[attr-defined]
        opened.append(window)
        return window

    monkeypatch.setattr(app_windows, "open_window", open_and_record)
    return SimpleNamespace(opened=opened, published=published, loader=loader)


def surface_and_params(url: str) -> tuple[str, Any]:
    query = parse_qs(urlsplit(url).query)
    params = query.get("params")
    return query["surface"][0], json.loads(params[0]) if params else None


def close_by_user(window: Any) -> None:
    """What Qt does when the user closes a dialog."""
    for call in window.finished.connect.call_args_list:
        call.args[0](0)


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


def test_a_surface_url_carries_its_params_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_server.env, "environment", "DEV")
    params = {
        "noteTypeId": 1700000000001,
        "label": "a & b = c?",
        "nested": [1, {"x": None}],
    }

    url = local_server.surface_url("noSmartFields", params)

    assert url.startswith(local_server.WEB_APP_DEV_URL)
    assert surface_and_params(url) == ("noSmartFields", params)
    assert surface_and_params(local_server.surface_url("main", {})) == ("main", None)


@pytest.mark.parametrize(
    ("language", "expected_locale"),
    [("pt-BR", "pt-BR"), ("auto", "ja")],
)
def test_production_urls_carry_the_token_and_effective_locale(
    monkeypatch: pytest.MonkeyPatch, language: str, expected_locale: str
) -> None:
    # An OS-picked fallback port: the URL must use whichever port bound. Every
    # window gets the locale: without it the Tutor falls back to English.
    monkeypatch.setattr(
        local_server,
        "_local_server",
        SimpleNamespace(session_token="session-token", port=51234),
    )
    monkeypatch.setattr(local_server.env, "environment", "PROD")
    monkeypatch.setattr(local_server, "config", SimpleNamespace(language=language))
    monkeypatch.setattr(local_server.lang, "current_lang", "ja")

    assert local_server.surface_url("tutor", {}) == (
        "http://127.0.0.1:51234/app?token=session-token"
        f"&locale={expected_locale}&ankiLocale=ja&surface=tutor"
    )


def test_a_surface_with_its_own_window_opens_it_shaped_by_the_builds_hints(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface("noSmartFields", {"noteTypeId": 7})

    (window,) = windows.opened
    assert isinstance(window, FakeDialog)
    assert window.hints == WINDOWS["noSmartFields"]
    assert surface_and_params(window.url) == ("noSmartFields", {"noteTypeId": 7})
    assert app_windows.is_open("noSmartFields") and not app_windows.is_open("main")


def test_a_surface_without_a_window_opens_the_main_window_on_it(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface("upgrade", {"feature": "batch"})

    (window,) = windows.opened
    assert window.hints == WINDOWS["main"]
    assert surface_and_params(window.url) == ("upgrade", {"feature": "batch"})
    assert app_windows.is_open("main")


def test_an_open_window_is_raised_and_asked_instead_of_opened_again(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface()
    local_server.open_surface("tutor-settings")
    local_server.open_surface("upgrade", {"feature": "voice"})

    (window,) = windows.opened
    assert window.raise_.call_count == 3  # once when opened, once per ask
    assert windows.published == [
        OpenRequested("main", "tutor-settings", {}),
        OpenRequested("main", "upgrade", {"feature": "voice"}),
    ]


def test_reopening_a_surfaces_own_window_sends_it_the_new_params(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface("noSmartFields", {"noteTypeId": 1})
    local_server.open_surface("noSmartFields", {"noteTypeId": 2})

    assert len(windows.opened) == 1
    assert windows.published == [
        OpenRequested("noSmartFields", "noSmartFields", {"noteTypeId": 2})
    ]


def test_the_tutor_opens_in_its_dock_or_window_container(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface("tutor")
    local_server.open_surface("tutor")

    (tutor,) = windows.opened
    assert isinstance(tutor, FakeTutor)
    # Raised the way the user last had it: docked.
    tutor.show.assert_called_once_with(True)


def test_a_window_closed_by_the_user_opens_fresh_next_time(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface()
    close_by_user(windows.opened[0])
    assert not app_windows.is_open("main")

    local_server.open_surface("settings")

    assert len(windows.opened) == 2
    assert windows.published == []


def test_closing_windows_by_name_and_all_at_once(windows: SimpleNamespace) -> None:
    local_server.open_surface()
    local_server.open_surface("tutor")
    local_server.open_surface("noSmartFields", {"noteTypeId": 1})
    main, tutor, small = windows.opened

    app_windows.close_window("noSmartFields")
    app_windows.close_window("noSmartFields")
    small.close_without_asking.assert_called_once_with()
    assert app_windows.is_open("main") and app_windows.is_open("tutor")

    app_windows.close_all_windows()
    main.close_without_asking.assert_called_once_with()
    tutor.close.assert_called_once_with()
    assert not app_windows.any_open()


def test_only_the_bare_main_window_opens_before_a_web_build_is_here(
    windows: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting: list[Any] = []
    windows.loader.when_ready.side_effect = waiting.append
    monkeypatch.setattr(web_catalog, "_windows", {})

    local_server.open_surface("tutor")
    local_server.open_surface()

    # The main window shows the loading page at the default size.
    (main,) = windows.opened
    assert main.hints == {}

    # The build arrives, and says the tutor has its own container.
    monkeypatch.setattr(web_catalog, "_windows", WINDOWS)
    for show in waiting:
        show()
    assert isinstance(windows.opened[1], FakeTutor)


def test_a_build_is_chosen_only_while_no_window_is_open(
    windows: SimpleNamespace,
) -> None:
    local_server.open_surface()
    local_server.open_surface("tutor")
    local_server.open_surface("settings")

    windows.loader.select_for_window.assert_called_once_with()


def test_open_window_says_so_when_the_local_server_is_not_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages: list[str] = []
    opener = MagicMock()
    monkeypatch.setattr(web_app, "is_local_server_started", lambda: False)
    monkeypatch.setattr(web_app, "show_message_box", messages.append)
    monkeypatch.setattr(web_app, "open_surface", opener)

    web_app.open_window("tutor")

    assert len(messages) == 1
    opener.assert_not_called()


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


def test_page_keeps_its_first_load_events_and_console_messages() -> None:
    page_class = web_app_dialog._SmartNotesWebPage
    page = cast(Any, SimpleNamespace(load_log=[]))
    page._note = partial(page_class._note, page)
    levels = web_app_dialog.QWebEnginePage.JavaScriptConsoleMessageLevel
    page_url = "http://127.0.0.1:24766/app?token=secret-token"

    page._note("load started")
    page_class.javaScriptConsoleMessage(
        page, levels.InfoMessageLevel, "hello", 2, page_url
    )
    for _ in range(web_app_dialog.MAX_LOAD_LOG):
        page._note("loaded")

    assert len(page.load_log) == web_app_dialog.MAX_LOAD_LOG
    assert page.load_log[:3] == [
        "load started",
        "InfoMessageLevel: hello (/app:2)",
        "loaded",
    ]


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
def test_main_window_that_never_connects_is_reported_once_while_open(
    windows: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    connected: bool,
    still_open: bool,
    loading_page: bool,
    reported: bool,
) -> None:
    load = WindowLoad(
        app_requests=[AppRequest("/app/assets/index.js", 200)],
        connected=connected,
    )
    errors: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        local_server,
        "ensure_local_server_started",
        lambda: SimpleNamespace(port=24766, watch_window_load=lambda: load),
    )
    monkeypatch.setattr(local_server, "supportText", lambda: "Anki 26.09.3")
    monkeypatch.setattr(local_server, "QWebEngineProfile", MagicMock())
    monkeypatch.setattr(local_server.logger, "error", lambda *args: errors.append(args))
    windows.loader.loading_since = 1.0 if loading_page else None

    local_server.open_surface()
    (dialog,) = windows.opened
    dialog.isVisible.return_value = still_open
    dialog.load_log.return_value = ["load started", "loaded"]
    # The timer is the window's child, so it goes when the window is deleted.
    timer = cast(MagicMock, local_server.QTimer)
    timer.assert_called_once_with(dialog)
    (check,) = timer.return_value.timeout.connect.call_args.args
    check()

    assert len(errors) == (1 if reported else 0)
    if reported:
        assert "'/app/assets/index.js 200'" in str(errors[0])
        assert "['load started', 'loaded']" in str(errors[0])
