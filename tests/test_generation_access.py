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

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

import src.generation_access as generation_access


def test_generation_rejection_rechecks_availability_after_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_state = MagicMock()
    ensure_available = MagicMock(return_value=False)
    monkeypatch.setattr(generation_access, "app_state", account_state)
    monkeypatch.setattr(
        generation_access,
        "ensure_generation_available",
        ensure_available,
    )

    generation_access.refresh_account_after_generation_rejected()

    on_updated = account_state.update_account_state.call_args.kwargs["on_updated"]
    on_updated(account_state.state)
    ensure_available.assert_called_once_with(batch=None)


def _watch(
    monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any], over: bool
) -> tuple[MagicMock, MagicMock]:
    """Starts the trial-end watcher on an account with `plan`, with the trial
    over or not. Returns the stand-ins for the account and for opening Smart
    Notes."""
    account_state = MagicMock()
    account_state.state = {"status": "AUTHENTICATED", "plan": plan, "email": "a@b.c"}
    open_window = MagicMock()
    monkeypatch.setattr(generation_access, "app_state", account_state)
    monkeypatch.setattr(generation_access, "open_window", open_window)
    monkeypatch.setattr(generation_access, "_trial_is_over", lambda: over)
    monkeypatch.setattr(generation_access, "_trial_end_opened", False)
    generation_access.watch_trial_end()
    return account_state, open_window


def _changed(account_state: MagicMock) -> None:
    account_state.on_account_changed.call_args.args[0]()


def test_trial_end_opens_smart_notes_once_per_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account, open_window = _watch(
        monkeypatch, {"planType": "free", "endsAt": None}, True
    )

    _changed(account)
    _changed(account)

    open_window.assert_called_once_with()


def test_trial_end_does_nothing_while_the_trial_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account, open_window = _watch(
        monkeypatch, {"planType": "trial", "endsAt": None}, False
    )

    _changed(account)

    open_window.assert_not_called()


def test_trial_end_refreshes_the_account_when_the_trial_runs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timer = MagicMock()
    monkeypatch.setattr(generation_access, "QTimer", MagicMock(return_value=timer))
    monkeypatch.setattr(generation_access, "_cycle_end_timer", None)
    ends_at = datetime.now(timezone.utc) + timedelta(hours=2)
    account, _ = _watch(
        monkeypatch, {"planType": "trial", "endsAt": ends_at.isoformat()}, False
    )

    _changed(account)

    (ms,) = timer.start.call_args.args
    assert 2 * 3600 * 1000 < ms <= 2 * 3600 * 1000 + 5000 + 1000
    timer.timeout.connect.call_args.args[0]()
    account.update_account_state.assert_called_once_with()
