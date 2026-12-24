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

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Optional

from aqt import QTimer

from .addon_files import unless_changing
from .app_state import (
    AppState,
    app_state,
    is_capacity_remaining_or_legacy,
    is_free_plan,
)
from .config import config
from .generation_events import SkipReason, track_skipped
from .logger import logger
from .models import GenerationSurface
from .subscription_provider import PlanInfo
from .web_app import open_window


def needs_free_plan_opt_in() -> bool:
    """The free plan generates nothing until the user has chosen it with
    Continue on Free on its first screen."""
    return is_free_plan() and not config.did_see_free_plan_welcome


def ensure_generation_available(
    surface: Optional[GenerationSurface] = None,
    batch: Optional[dict[str, int]] = None,
) -> bool:
    """Open the account UI and reject a user-triggered generation when blocked.
    With the surface the user generated from, a rejection sends generation_skipped.
    `batch` is how far a Browser batch got before it was blocked."""
    reason: SkipReason
    if needs_free_plan_opt_in():
        open_window()
        reason = "free_plan_lock"
    elif is_capacity_remaining_or_legacy():
        return True
    else:
        open_generation_blocked_ui(batch)
        reason = "trial_ended" if app_state.is_free_trial() else "locked_app"

    if surface:
        track_skipped(reason, surface)
    return False


def ensure_paid_feature_available(
    feature: str, surface: Optional[GenerationSurface] = None
) -> bool:
    """On the free plan, a paid feature (batch, or an image custom prompt) opens
    the upgrade sheet for it instead of running."""
    if not is_free_plan():
        return True

    open_window("upgrade", {"feature": feature})
    if surface:
        track_skipped("free_plan_lock", surface)
    return False


def open_daily_limit_upgrade_ui() -> None:
    """A free user reached today's note cap. Opening Smart Notes refreshes the
    account, so the UI shows the new count under the upgrade sheet."""
    open_window("upgrade", {"feature": "dailyLimit"})


def open_generation_blocked_ui(batch: Optional[dict[str, int]] = None) -> None:
    if batch is None:
        open_window()
    else:
        # Shown in the main window, which a web build that doesn't know the
        # surface opens as it would for none.
        open_window("batchStopped", batch)


def refresh_account_if_trial_ended(
    *, open_screen: bool, otherwise: Optional[Callable[[], object]] = None
) -> None:
    """After a generation on the trial, refresh the account: the server moves a
    user whose trial ran out to the free plan on their next request. If it did,
    a hand-started generation opens Smart Notes on the free plan's first screen;
    otherwise `otherwise` runs."""
    if not app_state.is_free_trial():
        if otherwise:
            otherwise()
        return

    def on_updated(_: AppState) -> None:
        if needs_free_plan_opt_in():
            if open_screen:
                open_window()
        elif otherwise:
            otherwise()

    app_state.update_account_state(on_updated=on_updated)


def refresh_account_quietly() -> None:
    """Refresh stale account data after a rejected generation, without opening
    Smart Notes: for the tutor, which shows the block in its own window."""
    app_state.update_account_state()


def refresh_account_after_generation_rejected(
    batch: Optional[dict[str, int]] = None,
) -> None:
    """Refresh stale account data before deciding whether to open the account UI."""

    def on_updated(_: AppState) -> None:
        ensure_generation_available(batch=batch)

    app_state.update_account_state(on_updated=on_updated)


# Whether the trial-ended screen has opened by itself this Anki session.
_trial_end_opened = False
_cycle_end_timer: Optional[QTimer] = None
# After the cycle's end, so the server has moved the user to the free plan.
CYCLE_END_GRACE_MS = 5000


def watch_trial_end() -> None:
    """Open the trial-ended screen as soon as a trial is over, however it ended:
    on the first account refresh that finds it over (Anki starting, background
    generation using it up), and at the moment the trial's time runs out while
    Anki is running. Once per Anki session, so closing the window doesn't bring
    it back on every refresh."""
    app_state.on_account_changed(_on_account_changed)


def _trial_is_over() -> bool:
    return needs_free_plan_opt_in() or (
        app_state.is_free_trial() and not is_capacity_remaining_or_legacy()
    )


def _on_account_changed() -> None:
    global _trial_end_opened
    state = app_state.state
    if state["status"] != "AUTHENTICATED":
        return
    _schedule_cycle_end(state["plan"])
    if _trial_end_opened or not _trial_is_over():
        return
    _trial_end_opened = True
    open_window()


def _schedule_cycle_end(plan: PlanInfo) -> None:
    """Refresh the account just after a trial's time runs out, which moves the
    user to the free plan and so opens the trial-ended screen."""
    global _cycle_end_timer
    if _cycle_end_timer is not None:
        _cycle_end_timer.stop()
        _cycle_end_timer = None
    ends_at = plan.get("endsAt")
    if plan["planType"] != "trial" or ends_at is None:
        return
    end = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
    ms = (end - datetime.now(timezone.utc)).total_seconds() * 1000
    # A QTimer takes at most a signed 32-bit interval, about 24 days; trials
    # and free months end sooner, or a later refresh schedules it.
    if ms <= 0 or ms + CYCLE_END_GRACE_MS > 2**31 - 1:
        return
    logger.debug(f"Trial ends in {ms / 1000:.0f}s; refreshing then")
    _cycle_end_timer = QTimer()
    _cycle_end_timer.setSingleShot(True)
    _cycle_end_timer.timeout.connect(
        unless_changing(lambda: app_state.update_account_state())
    )
    _cycle_end_timer.start(int(ms) + CYCLE_END_GRACE_MS)
