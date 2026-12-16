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
from collections.abc import Callable
from copy import deepcopy
from typing import Literal, Optional, TypedDict, Union

from .api_client import NETWORK_ERRORS, is_signed_out
from .config import config
from .event_bus import StateInvalidated, event_bus
from .logger import logger
from .sentry import run_async_in_background_with_sentry
from .subscription_provider import (
    PlanInfo,
    UserStatus,
    VoiceRule,
    subscription_provider,
)
from .ui.state_manager import StateManager


class PendingAccountState(TypedDict):
    status: Literal["LOADING", "UNAUTHENTICATED"]
    plan: None
    email: None


class AuthenticatedAccountState(TypedDict):
    status: Literal["AUTHENTICATED"]
    plan: PlanInfo
    email: str


AppState = Union[PendingAccountState, AuthenticatedAccountState]


class PlanConditions(TypedDict):
    expired: bool
    note_limit_reached: bool
    credit_limit_reached: bool


def get_plan_conditions(plan: PlanInfo) -> PlanConditions:
    notes_used = plan["notesUsed"] or 0
    notes_limit = plan["notesLimit"]
    return {
        "expired": plan["daysLeft"] <= 0,
        "note_limit_reached": notes_limit is not None and notes_used >= notes_limit,
        "credit_limit_reached": plan["totalCreditsUsed"]
        >= plan["totalCreditsCapacity"],
    }


# How long to wait before retrying an account refresh that left the state LOADING.
REFRESH_RETRY_SECONDS = 60


class AppStateManager:
    _state: StateManager[AppState]

    def __init__(self) -> None:
        self._state = StateManager[AppState](
            {"status": "LOADING", "plan": None, "email": None}
        )
        self._state.state_changed.connect(self._publish_web_state)
        self._last_refresh_at = 0.0
        # Whether the last account refresh couldn't reach the server, which
        # the web UI shows as a "can't connect" notice.
        self.server_unreachable = False

    @property
    def state(self) -> AppState:
        return deepcopy(self._state.s)

    def _publish_web_state(self, _state: AppState) -> None:
        """Keep connected webviews current when account state changes."""
        event_bus.publish(StateInvalidated())

    def _set_server_unreachable(self, unreachable: bool) -> None:
        # A failed attempt publishes even when nothing changed, so a retry
        # from the UI learns that it finished.
        if unreachable or self.server_unreachable:
            self.server_unreachable = unreachable
            event_bus.publish(StateInvalidated())

    def on_account_changed(self, callback: Callable[[], None]) -> None:
        """Run `callback` on the main thread whenever the account state changes."""
        self._state.state_changed.connect(lambda _state: callback())

    def is_free_trial(self) -> bool:
        state = self._state.s
        return (
            state["status"] == "AUTHENTICATED" and state["plan"]["planType"] == "trial"
        )

    def retry_failed_refresh(self) -> None:
        """Refresh again when a failed refresh (e.g. starting offline) left the
        account LOADING, at most once per REFRESH_RETRY_SECONDS. Background
        generation calls this so it doesn't stay blocked until Smart Notes is opened."""
        if self._state.s["status"] != "LOADING":
            return
        if time.monotonic() - self._last_refresh_at < REFRESH_RETRY_SECONDS:
            return
        self.update_account_state()

    def update_account_state(
        self,
        on_updated: Optional[Callable[[AppState], None]] = None,
    ) -> None:
        self._last_refresh_at = time.monotonic()
        if not config.auth_token:
            logger.info("User is not authenticated")
            self._state.update(
                {"status": "UNAUTHENTICATED", "plan": None, "email": None}
            )
            self._set_server_unreachable(False)
            if on_updated is not None:
                on_updated(self.state)
            return

        def on_failure(exc: Optional[Exception]) -> None:
            # The user's connection failing or timing out is expected. The
            # account state stays as it was until something triggers another
            # refresh, such as opening Smart Notes.
            is_network_error = isinstance(exc, NETWORK_ERRORS)
            self._set_server_unreachable(is_network_error)
            if is_network_error:
                logger.info(
                    f"Network error getting new status: {type(exc).__name__}: {exc}"
                )
            elif is_signed_out(exc):
                # Self-heal: a token the server rejects (its account was
                # deleted, say) blocks the signin UI's logout button. Clear it
                # so the user can re-auth without manual steps.
                logger.info("Auth token rejected by server, clearing")
                config.auth_token = None
                self._state.update(
                    {
                        "status": "UNAUTHENTICATED",
                        "plan": None,
                        "email": None,
                    }
                )
            else:
                logger.error(
                    f"Got failure getting new status: {type(exc).__name__}: {exc}"
                )

        def on_new_status(status: Optional[UserStatus]) -> None:
            logger.debug(f"Got new account status: {status}")

            if not status:
                logger.error(
                    "Got empty status. Possibly dead account. Logging user out."
                )
                config.auth_token = None
                on_failure(None)
                return

            plan = status["plan"]
            email = status["email"]

            self._state.update(
                {
                    "status": "AUTHENTICATED",
                    "plan": plan,
                    "email": email,
                }
            )
            self._set_server_unreachable(False)
            if on_updated is not None:
                on_updated(self.state)

        run_async_in_background_with_sentry(
            subscription_provider.get_user_status,
            on_new_status,
            on_failure,
            use_collection=False,
        )


app_state = AppStateManager()

# Mode selection stuff


def is_capacity_remaining() -> bool:
    state = app_state.state
    return state["status"] == "AUTHENTICATED" and not any(
        get_plan_conditions(state["plan"]).values()
    )


def is_free_plan() -> bool:
    """The free plan includes text on Auto at Standard and the voices
    `allowed_voices` lists, generated one note at a time from the editor."""
    state = app_state.state
    return state["status"] == "AUTHENTICATED" and state["plan"]["planType"] == "free"


def allowed_voices() -> Optional[list[VoiceRule]]:
    """The voices the server says the plan allows, or None when it allows every
    voice."""
    state = app_state.state
    if state["status"] != "AUTHENTICATED":
        return None
    return state["plan"].get("allowedVoices")


def has_legacy_openai_access() -> bool:
    return config.legacy_support is True and bool(config.openai_api_key)


def is_app_legacy() -> bool:
    return not is_capacity_remaining() and has_legacy_openai_access()


def is_capacity_remaining_or_legacy() -> bool:
    return is_capacity_remaining() or has_legacy_openai_access()


def can_generate_in_background() -> bool:
    """Add-time and review-time generation, which the free plan doesn't include."""
    return is_capacity_remaining_or_legacy() and not is_free_plan()
