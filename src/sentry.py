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

import base64
import json
import logging
import os
import sys
import traceback
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, Optional

from aqt import mw

from . import env
from .api_client import (
    NETWORK_ERRORS,
    OutOfCreditsError,
    UserDisplayableError,
    is_signed_out,
)
from .config import config
from .logger import logger
from .tasks import run_async_in_background
from .ui.ui_utils import show_message_box
from .utils import get_file_path, get_version, is_production

if TYPE_CHECKING:
    from sentry_sdk.session import Session

# DSNs are public identifiers, not secrets. Events go through the API server,
# which forwards them to Sentry.
SENTRY_DSN = (
    "https://6fc6fd1120bfa44bdd2a360b9742bfbb@api.smart-notes.xyz/m/4507868896886784"
)


def _get_user_id_from_jwt(token: str) -> Optional[str]:
    try:
        payload = token.split(".")[1]
        padding = 4 - len(payload) % 4
        payload += "=" * padding
        decoded = json.loads(base64.urlsafe_b64decode(payload))
        return decoded.get("sub")
    except Exception:
        return None


# Based on
# https://github.com/wandb/wandb/blob/2ff422b6e5f594c1e15ee03b60baba2e8a163f80/wandb/analytics/sentry.py
class Sentry:
    # For some reason, I need to not list hub here as an instance var for typechecking to work? idk

    def __init__(self, dsn: str, release: str, env: str) -> None:
        logger.info("Initializing sentry...")
        logger.info(f"release: {release}, env: {env}")

        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration

        def before_send(event: Any, _: dict[str, Any]) -> Optional[Any]:
            if not _should_send_event(event):
                logger.info("Not sending event to sentry")
                return None

            logger.info("Sending event to sentry...")
            return event

        client = sentry_sdk.Client(
            dsn=dsn,
            release=release,
            default_integrations=False,
            # Traceback locals can contain JWTs, headers, and private note contents.
            include_local_variables=False,
            environment="production" if is_production() else "development",
            # Log lines go along with an event as breadcrumbs. Debug ones can hold
            # prompts and answers (users can turn debug logging on), so they stay.
            integrations=[LoggingIntegration(level=logging.INFO)],
            before_send=before_send,
        )
        hub = sentry_sdk.Hub(client)
        self.hub = hub
        logger.info("Sentry initialized...")

    def configure_scope(self) -> None:
        self._monekypatch_sys_excepthook()
        self.set_user()
        self._start_session()

    def set_user(self) -> None:
        user_id = None
        if config.auth_token:
            jwt_user_id = _get_user_id_from_jwt(config.auth_token)
            if jwt_user_id:
                user_id = jwt_user_id

        logger.info(f"Setting sentry user: authenticated={user_id is not None}")
        with self.hub.configure_scope() as scope:
            if user_id:
                scope.user = {"id": user_id}

    def _monekypatch_sys_excepthook(self) -> None:
        try:
            old_hook = sys.excepthook

            def new_hook(exc_type: Any, exc_value: Any, exc_traceback: Any) -> None:
                try:
                    if is_production():
                        self.capture_exception(exc_value)
                except Exception as e:
                    logger.error(f"Error in excepthook: {e}")
                old_hook(exc_type, exc_value, exc_traceback)

            sys.excepthook = new_hook
        except Exception as e:
            logger.error(f"Error getting sys.excepthook: {e}")

    def end_session(self) -> None:
        logger.info("Sentry: ending session")
        client, scope = self.hub._stack[-1]
        session = scope._session

        if session is not None and client is not None:
            self.hub.end_session()
            client.flush()

    def capture_exception(self, e: Exception) -> None:
        client, scope = self.hub._stack[-1]
        if scope and client:
            if not self._is_smartnotes_exception(e):
                logger.info("Sentry: not capturing non-Smart Notes exception")
                return

            logger.info("Sentry: capturing Smart Notes exception")
            scope.capture_exception(e)
            if scope._session:
                scope._session.update(status="crashed")
                client.flush()

    def _is_smartnotes_exception(self, e: Exception) -> bool:
        tb_str = "".join(traceback.format_exception(None, e, e.__traceback__))
        return (
            "1531888719" in tb_str
            or "smart-notes" in tb_str
            or "1531888719" in str(e)
            or "smart-notes" in str(e)
        )

    def wrap_async(
        self, fn: Callable[..., Any], show_error: bool = True
    ) -> Callable[[], Coroutine[Any, Any, Any]]:
        """Reports an unexpected failure of `fn` to Sentry and, with
        `show_error`, in Anki's error dialog; the caller's failure callback still
        gets it."""

        async def wrapped(*args: Any, **kwargs: Any):
            try:
                return await fn(*args, **kwargs)
            except (UserDisplayableError, OutOfCreditsError, *NETWORK_ERRORS):
                # Expected failures belong to each operation's failure callback:
                # user actions can explain them, while passive refreshes stay quiet.
                raise
            except Exception as e:
                if not is_production() or is_signed_out(e):
                    raise
                logger.debug(f"Sentry: capturing exception {e}")
                self.capture_exception(e)
                if show_error:
                    self._show_error_message(e)
                raise

        return wrapped

    def wrap(self, fn: Callable[..., Any]) -> Any:
        def wrapped(*args: Any, **kwargs: Any):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                if is_production():
                    logger.debug(f"Sentry: capturing exception {e}")
                    self.capture_exception(e)
                    self._show_error_message(e)
                else:
                    raise e

        return wrapped

    def _get_session(self) -> Optional["Session"]:
        _, scope = self.hub._stack[-1]
        return scope._session

    def _start_session(self) -> None:
        session = self._get_session()
        if session is None:
            self.hub.start_session()

            client, scope = self.hub._stack[-1]
            session = scope._session
            if client and session:
                client.capture_session(session)
                client.flush()

    def _show_error_message(self, e: Exception) -> None:
        if not mw:
            return

        # Show the error message on the main thread
        def show_error_message() -> None:
            show_message_box("Smart Notes has encountered an error", str(e))

        mw.taskman.run_on_main(show_error_message)


def _init_sentry() -> Optional[Sentry]:
    try:
        if os.getenv("IS_TEST"):
            return None

        release = get_version()
        if not release:
            logger.error("Sentry: no release")
            return None

        # Our bundled packages come last on sys.path, so another add-on that
        # bundles its own sentry_sdk can get it imported instead of ours, in a
        # version without the API we use. Smart Notes then runs without Sentry.
        import sentry_sdk

        sentry_sdk_path = os.path.realpath(sentry_sdk.__file__ or "")
        if not sentry_sdk_path.startswith(os.path.realpath(get_file_path(""))):
            logger.error(
                f"Sentry: disabled, another add-on's sentry_sdk was loaded: {sentry_sdk_path}"
            )
            return None

        sentry = Sentry(SENTRY_DSN, release, env.environment)

        return sentry
    except Exception as e:
        logger.error(f"Error initializing sentry: {e}")
        return None


def with_sentry(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any):
        if not sentry:
            return fn(*args, **kwargs)
        return sentry.wrap(fn)(*args, **kwargs)

    return wrapper


sentry = _init_sentry()


def _should_send_event(event: Any) -> bool:
    if not is_production():
        return False

    logger_name = event.get("logger")
    if logger_name:
        return logger_name == "smart_notes"

    exception_values = event.get("exception", {}).get("values")
    if not exception_values:
        return True

    for exception_value in exception_values:
        value = str(exception_value.get("value", ""))
        if "1531888719" in value or "smart-notes" in value:
            return True

        frames = exception_value.get("stacktrace", {}).get("frames", [])
        for frame in frames:
            module = str(frame.get("module", ""))
            frame_text = json.dumps(frame, default=str)
            if (
                module.startswith("src.")
                or "1531888719" in frame_text
                or "smart-notes" in frame_text
            ):
                return True

    return False


def run_async_in_background_with_sentry(
    op: Callable[[], Any],
    on_success: Callable[[Any], None],
    on_failure: Optional[Callable[[Exception], None]] = None,
    with_progress: bool = False,
    use_collection: bool = True,
    show_error: bool = True,
):
    """Runs an async operation in the background and calls on_success when done.
    Without `show_error`, an unexpected failure is still reported to Sentry but
    left to `on_failure` to show, rather than Anki's error dialog."""

    if not mw:
        raise Exception("Error: mw not found in run_async_in_background")

    # Wrap for sentry error reporting
    if sentry:
        op = sentry.wrap_async(op, show_error=show_error)
        on_success = sentry.wrap(on_success)
        if on_failure:
            on_failure = sentry.wrap(on_failure)

    run_async_in_background(
        op, on_success, on_failure, with_progress, use_collection=use_collection
    )
