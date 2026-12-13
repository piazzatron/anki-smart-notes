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

import time
from dataclasses import dataclass
from typing import Optional

from aqt import dialogs
from aqt.browser.browser import Browser

from ..telemetry import track_event


@dataclass
class _BrowserSession:
    browser: Browser
    source: str
    started: float
    card_selections: int = 0


# The Browser Smart Notes last opened, until it closes or Anki quits.
_session: Optional[_BrowserSession] = None


def start_browser_session(source: str) -> None:
    """Follows the Browser Smart Notes just opened, and sends `browser_session_ended`
    when it closes or Anki quits: whether a card got selected in it, which the web
    UI's tester waits for, or the user gave up. Reopening a Browser already followed
    keeps its session."""
    global _session
    browser = dialogs._dialogs["Browser"][1]  # pyright: ignore[reportPrivateUsage]
    if browser is None or (_session is not None and _session.browser is browser):
        return

    _session = _BrowserSession(browser=browser, source=source, started=time.time())
    browser.destroyed.connect(lambda: _end_session("closed"))


def on_browser_row_changed(browser: Browser) -> None:
    if (
        _session is not None
        and _session.browser is browser
        and browser.table.len_selection() == 1
    ):
        _session.card_selections += 1


def on_profile_will_close() -> None:
    # Anki closes its windows after this, so the Browser's own close comes too late
    # to tell quitting from closing it.
    _end_session("anki_quit")


def _end_session(ended_by: str) -> None:
    global _session
    if _session is None:
        return

    session, _session = _session, None
    track_event(
        "browser_session_ended",
        {
            "source": session.source,
            "ended_by": ended_by,
            "card_selections": session.card_selections,
            "seconds": round(time.time() - session.started, 1),
        },
    )
