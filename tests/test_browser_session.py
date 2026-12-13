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

from typing import Any
from unittest.mock import MagicMock

import pytest
from aqt import dialogs

import src.ui.browser_session as browser_session


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        browser_session, "track_event", lambda _event, props: sent.append(props)
    )
    monkeypatch.setattr(browser_session, "_session", None)
    return sent


def open_browser(monkeypatch: pytest.MonkeyPatch, selected: int) -> MagicMock:
    browser = MagicMock()
    browser.table.len_selection.return_value = selected
    monkeypatch.setitem(dialogs._dialogs, "Browser", ["Browser", browser])  # pyright: ignore[reportPrivateUsage]
    return browser


def close(browser: MagicMock) -> None:
    on_destroyed = browser.destroyed.connect.call_args.args[0]
    on_destroyed()


def test_closing_the_browser_reports_its_card_selections(
    monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]]
) -> None:
    browser = open_browser(monkeypatch, selected=1)
    browser_session.start_browser_session("other")
    browser_session.on_browser_row_changed(browser)
    browser_session.on_browser_row_changed(MagicMock())

    close(browser)

    assert len(events) == 1
    assert events[0]["source"] == "other"
    assert events[0]["ended_by"] == "closed"
    assert events[0]["card_selections"] == 1


def test_quitting_reports_once_though_anki_then_closes_the_browser(
    monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]]
) -> None:
    browser = open_browser(monkeypatch, selected=2)
    browser_session.start_browser_session("first_field_guide")
    browser_session.on_browser_row_changed(browser)

    browser_session.on_profile_will_close()
    close(browser)

    assert len(events) == 1
    assert events[0]["ended_by"] == "anki_quit"
    assert events[0]["card_selections"] == 0
