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

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, cast
from unittest.mock import MagicMock

import pytest

import src.hooks as hooks
import src.logger as logger_module
from src.note_proccessor import BatchResult, NoteProcessor


@pytest.fixture(autouse=True)
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The open profile's store, in memory."""
    values: dict[str, Any] = {}
    monkeypatch.setattr(
        hooks.store_service,
        "get_value",
        lambda key: values.get(key.name, key.fallback),
    )
    monkeypatch.setattr(
        hooks.store_service,
        "set_value",
        lambda key, value: values.update({key.name: value}),
    )
    return values


@pytest.fixture(autouse=True)
def tutor_config(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The profile cleanup remembers whether the tutor was open, in a config
    these tests don't have Anki for."""
    config = SimpleNamespace(tutor_was_open=False)
    monkeypatch.setattr(hooks, "config", config, raising=True)
    return config


@pytest.fixture(autouse=True)
def fake_note_will_be_added(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    # Keep setup_hooks from registering on Anki's real module-level hook.
    hook: list[Any] = []
    monkeypatch.setattr(hooks, "note_will_be_added", hook)
    return hook


def test_profile_switch_restarts_local_server_and_background_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure_started = MagicMock()
    monkeypatch.setattr(hooks, "ensure_local_server_started", ensure_started)
    monkeypatch.setattr(hooks, "app_windows", MagicMock())
    monkeypatch.setattr(hooks, "stop_local_server", MagicMock())
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)
    monkeypatch.setattr(hooks, "_add_time_evaluator", None)
    on_profile_did_open = hooks.on_profile_did_open(cast(NoteProcessor, object()))

    on_profile_did_open()
    first_add_time_evaluator = vars(hooks)["_add_time_evaluator"]
    hooks.cleanup()
    on_profile_did_open()

    assert ensure_started.call_count == 2
    assert first_add_time_evaluator is not None
    assert first_add_time_evaluator.is_stopped
    for name in ("_review_time_evaluator", "_add_time_evaluator"):
        evaluator = vars(hooks)[name]
        assert evaluator is not None
        assert not evaluator.is_stopped


def test_profile_switch_keeps_writing_the_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("IS_TEST", raising=False)
    monkeypatch.setattr(
        logger_module,
        "mw",
        SimpleNamespace(
            addonManager=SimpleNamespace(getConfig=lambda _: {"debug": False}),
            pm=SimpleNamespace(base=str(tmp_path)),
        ),
    )
    log_path = logger_module.log_file_path()
    monkeypatch.setattr(hooks, "ensure_local_server_started", MagicMock())
    monkeypatch.setattr(hooks, "app_windows", MagicMock())
    monkeypatch.setattr(hooks, "stop_local_server", MagicMock())
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)
    monkeypatch.setattr(hooks, "_add_time_evaluator", None)
    on_profile_did_open = hooks.on_profile_did_open(cast(NoteProcessor, object()))

    try:
        logger_module.setup_logger()
        on_profile_did_open()
        hooks.logger.info("before the switch")
        hooks.cleanup()
        on_profile_did_open()
        hooks.logger.info("after the switch")
    finally:
        logger_module.cleanup_logger()

    log_text = log_path.read_text(encoding="utf-8")
    assert "before the switch" in log_text
    assert "Shutting down loggers" in log_text
    assert "after the switch" in log_text


def test_profile_cleanup_closes_every_open_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows = MagicMock()
    stop_local_server = MagicMock()
    monkeypatch.setattr(hooks, "app_windows", windows)
    monkeypatch.setattr(hooks, "stop_local_server", stop_local_server)
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)

    hooks.cleanup()

    windows.close_all_windows.assert_called_once_with()
    stop_local_server.assert_called_once_with()


def test_profile_cleanup_stops_review_time_evaluator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did_stop = False

    class FakeReviewTimeEvaluator:
        def stop(self) -> None:
            nonlocal did_stop
            did_stop = True

    monkeypatch.setattr(hooks, "app_windows", MagicMock())
    monkeypatch.setattr(hooks, "stop_local_server", lambda: None)
    monkeypatch.setattr(
        hooks,
        "_review_time_evaluator",
        cast(Any, FakeReviewTimeEvaluator()),
    )
    monkeypatch.setattr(hooks, "cleanup_logger", lambda: None)

    hooks.cleanup()

    assert did_stop
    assert vars(hooks)["_review_time_evaluator"] is None


def test_addon_install_hook_cleans_up_current_addon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    current_package = hooks.__name__.split(".", maxsplit=1)[0]

    monkeypatch.setattr(
        hooks,
        "_cleanup_before_addon_files_change",
        lambda: calls.append("cleanup"),
    )
    monkeypatch.setattr(
        hooks, "announce_addon_update", lambda: calls.append("announce")
    )

    hooks.on_addon_manager_will_install_addon(object(), "other-addon")
    hooks.on_addon_manager_will_install_addon(object(), current_package)

    # Open windows hear of the update while the server still runs.
    assert calls == ["announce", "cleanup"]


def test_addon_delete_hook_cleans_up_current_addon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    current_package = hooks.__name__.split(".", maxsplit=1)[0]

    monkeypatch.setattr(
        hooks,
        "_cleanup_before_addon_files_change",
        lambda: calls.append("cleanup"),
    )
    monkeypatch.setattr(
        hooks, "announce_addon_update", lambda: calls.append("announce")
    )

    hooks.on_addons_dialog_will_delete_addons(object(), ["first", current_package])

    assert calls == ["cleanup"]


def test_setup_hooks_supports_anki_without_addon_install_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gui_hooks = _fake_gui_hooks(
        addons_dialog_will_delete_addons=[],
    )
    monkeypatch.setattr(hooks, "gui_hooks", fake_gui_hooks)

    hooks.setup_hooks(cast(NoteProcessor, object()))

    assert fake_gui_hooks.addons_dialog_will_delete_addons == [
        hooks.on_addons_dialog_will_delete_addons
    ]


def test_setup_hooks_supports_anki_without_addon_cleanup_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hooks, "gui_hooks", _fake_gui_hooks())

    hooks.setup_hooks(cast(NoteProcessor, object()))


def test_setup_hooks_registers_available_addon_cleanup_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gui_hooks = _fake_gui_hooks(
        addon_manager_will_install_addon=[],
        addons_dialog_will_delete_addons=[],
    )
    monkeypatch.setattr(hooks, "gui_hooks", fake_gui_hooks)

    hooks.setup_hooks(cast(NoteProcessor, object()))

    assert fake_gui_hooks.addon_manager_will_install_addon == [
        hooks.on_addon_manager_will_install_addon
    ]
    assert fake_gui_hooks.addons_dialog_will_delete_addons == [
        hooks.on_addons_dialog_will_delete_addons
    ]


def test_addon_files_change_stands_smart_notes_down_until_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        hooks, "ensure_local_server_started", lambda: calls.append("server_start")
    )
    monkeypatch.setattr(hooks, "stop_local_server", lambda: calls.append("server_stop"))
    monkeypatch.setattr(hooks, "cleanup_logger", lambda: calls.append("logger_cleanup"))
    monkeypatch.setattr(hooks.logger, "info", lambda _: None)
    monkeypatch.setattr(hooks.addon_files, "changing", False)
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)
    monkeypatch.setattr(hooks, "_add_time_evaluator", None)
    processor = cast(NoteProcessor, object())
    on_profile_did_open = hooks.on_profile_did_open(processor)
    on_editor_context = hooks.on_editor_context(processor)
    on_profile_did_open()

    vars(hooks)["_cleanup_before_addon_files_change"]()
    calls.clear()

    # An editor without `.editor` would raise if the hook body ran.
    on_editor_context(SimpleNamespace(), MagicMock())
    on_profile_did_open()

    assert calls == []
    for name in ("_review_time_evaluator", "_add_time_evaluator"):
        assert vars(hooks)[name].is_stopped


def test_cleanup_before_addon_files_change_releases_non_ui_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        hooks,
        "stop_local_server",
        lambda: calls.append("server_stop"),
    )
    monkeypatch.setattr(hooks.logger, "info", lambda _: None)
    monkeypatch.setattr(hooks, "cleanup_logger", lambda: calls.append("logger_cleanup"))
    monkeypatch.setattr(hooks.addon_files, "changing", False)

    vars(hooks)["_cleanup_before_addon_files_change"]()

    # The log lives outside the add-on folder, so it stays open to record the
    # update.
    assert calls == ["server_stop"]


def test_addon_file_replacement_waits_for_a_web_build_being_unpacked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hooks, "stop_local_server", lambda: None)
    monkeypatch.setattr(hooks.addon_files, "changing", False)
    replacing = threading.Thread(
        target=vars(hooks)["_cleanup_before_addon_files_change"]
    )

    # A check thread is unpacking a build into user_files.
    with hooks.web_loader.installing:
        replacing.start()
        replacing.join(timeout=0.2)
        assert replacing.is_alive()

    replacing.join(timeout=2)
    assert not replacing.is_alive()


def _fake_gui_hooks(**addon_hooks: list[Any]) -> SimpleNamespace:
    return SimpleNamespace(
        browser_will_show_context_menu=[],
        browser_menus_did_init=[],
        browser_sidebar_will_show_context_menu=[],
        editor_did_init_shortcuts=[],
        editor_will_show_context_menu=[],
        webview_did_receive_js_message=[],
        browser_will_show=[],
        browser_did_change_row=[],
        operation_did_execute=[],
        editor_did_load_note=[],
        editor_did_fire_typing_timer=[],
        editor_did_init=[],
        overview_did_refresh=[],
        reviewer_did_show_question=[],
        reviewer_did_answer_card=[],
        main_window_did_init=[],
        profile_did_open=[],
        profile_will_close=[],
        **addon_hooks,
    )


def test_version_stamp_without_write_access_logs_below_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ReadOnlyConfig:
        last_seen_version = "2.27.0"

        def __setattr__(self, name: str, value: object) -> None:
            raise PermissionError(13, "Permission denied", "meta.json")

    error_logs: list[str] = []
    warning_logs: list[str] = []
    monkeypatch.setattr(hooks, "config", ReadOnlyConfig())
    monkeypatch.setattr(hooks, "get_version", lambda: "2.27.1")
    monkeypatch.setattr(hooks.logger, "error", error_logs.append)
    monkeypatch.setattr(hooks.logger, "warning", warning_logs.append)

    vars(hooks)["_stamp_version_and_show_first_load_window"]()

    assert error_logs == []
    assert len(warning_logs) == 1


@pytest.mark.parametrize(
    ("prior_version", "add_on_updated"),
    [("2.29.1", True), ("2.30.0", False), (None, False)],
)
def test_the_web_loader_knows_the_add_on_was_just_updated(
    monkeypatch: pytest.MonkeyPatch,
    tutor_config: SimpleNamespace,
    prior_version: Optional[str],
    add_on_updated: bool,
) -> None:
    tutor_config.last_seen_version = prior_version
    start = MagicMock()
    monkeypatch.setattr(hooks, "get_version", lambda: "2.30.0")
    monkeypatch.setattr(hooks.web_loader, "start", start)
    for name in [
        "get_install_id",
        "refresh_feature_flags",
        "watch_trial_end",
        "app_state",
        "sentry",
        "run_async_in_background",
    ]:
        monkeypatch.setattr(hooks, name, MagicMock())

    vars(hooks)["_on_start_actions"]()

    start.assert_called_once_with(add_on_updated=add_on_updated)


def test_an_upgrade_shows_the_tutor_intro_once_the_new_build_is_ready(
    monkeypatch: pytest.MonkeyPatch, tutor_config: SimpleNamespace
) -> None:
    tutor_config.last_seen_version = "2.29.1"
    tutor_config.did_see_tutor_intro = False
    waiting: list[Any] = []
    opened: list[str] = []
    monkeypatch.setattr(hooks, "get_version", lambda: "2.30.1")
    monkeypatch.setattr(hooks, "mw", MagicMock())
    monkeypatch.setattr(hooks.web_loader, "when_ready", waiting.append)
    monkeypatch.setattr(hooks, "open_window", opened.append)

    vars(hooks)["_stamp_version_and_show_first_load_window"]()
    assert opened == []

    (open_intro,) = waiting
    open_intro()
    # The intro is its own window, beside the tutor: closing it must not leave
    # the main window.
    assert opened == ["tutor", "tutorIntro"]
    assert tutor_config.did_see_tutor_intro is True


@pytest.mark.parametrize(
    ("seen", "opened_since"),
    [(None, [None]), ("older", ["older"]), ("newest", [])],
)
def test_a_start_opens_whats_new_for_an_announcement_the_profile_hasnt_seen(
    monkeypatch: pytest.MonkeyPatch,
    tutor_config: SimpleNamespace,
    store: dict[str, Any],
    seen: Optional[str],
    opened_since: list[Optional[str]],
) -> None:
    tutor_config.last_seen_version = "2.31.0"
    tutor_config.did_see_tutor_intro = True
    store["seenAnnouncement"] = seen
    waiting: list[Any] = []
    opened: list[tuple[str, Any]] = []
    monkeypatch.setattr(hooks, "get_version", lambda: "2.31.0")
    monkeypatch.setattr(hooks, "mw", MagicMock())
    monkeypatch.setattr(hooks.web_loader, "when_ready", waiting.append)
    monkeypatch.setattr(
        hooks, "open_window", lambda surface, params: opened.append((surface, params))
    )
    monkeypatch.setattr(hooks, "newest_announcement", lambda: "newest")

    vars(hooks)["_stamp_version_and_show_first_load_window"]()
    # Not before the build is ready: its changelog.json is what's read.
    assert opened == []

    (show,) = waiting
    show()
    assert opened == [("whatsNew", {"since": since}) for since in opened_since]
    assert store == {"seenAnnouncement": "newest"}


@pytest.mark.parametrize("was_open", [True, False])
def test_profile_cleanup_remembers_whether_the_tutor_was_open(
    monkeypatch: pytest.MonkeyPatch, tutor_config: SimpleNamespace, was_open: bool
) -> None:
    windows = MagicMock()
    windows.is_open.side_effect = lambda name: name == "tutor" and was_open
    monkeypatch.setattr(hooks, "app_windows", windows)
    monkeypatch.setattr(hooks, "stop_local_server", lambda: None)
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)

    hooks.cleanup()

    assert tutor_config.tutor_was_open is was_open
    windows.close_all_windows.assert_called_once_with()


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ((3, 0, 0, False), "Filled 3 of 3 notes."),
        ((1, 1, 2, False), "Filled 1 of 4 notes. 1 failed. 2 skipped."),
        ((0, 2, 0, False), "All notes failed. Try again soon."),
        ((1, 0, 0, True), "Cancelled. 1 of 5 notes were filled."),
    ],
)
def test_batch_summary_reports_each_outcome(
    counts: tuple[int, int, int, bool], expected: str
) -> None:
    updated, failed, skipped, cancelled = counts
    result = BatchResult(
        updated=[MagicMock()] * updated,
        failed=[MagicMock()] * failed,
        skipped=[MagicMock()] * skipped,
        total=5 if cancelled else updated + failed + skipped,
        cancelled=cancelled,
    )

    assert hooks.batch_summary(result) == expected


def test_profile_cleanup_drops_a_batch_waiting_on_its_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held batch belongs to the closing profile's collection and Browser, so
    an answer that arrives afterwards runs nothing."""
    import src.batch_check as batch_check

    ran = MagicMock()
    monkeypatch.setattr(hooks, "app_windows", MagicMock())
    monkeypatch.setattr(hooks, "stop_local_server", MagicMock())
    monkeypatch.setattr(hooks, "_review_time_evaluator", None)
    waiting = batch_check._Waiting("check", ran, shown=True)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(batch_check, "_waiting", waiting)

    hooks.cleanup()
    batch_check.answer_batch_check("check", True)

    ran.assert_not_called()
