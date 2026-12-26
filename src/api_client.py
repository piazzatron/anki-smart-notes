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

import asyncio
import secrets
import time
from typing import Any, Literal, Optional

import aiohttp
from aiohttp import ClientResponse
from anki import lang
from anki.buildinfo import version as anki_version
from aqt.qt import QTimeZone

from .config import config, get_install_id
from .constants import get_server_url
from .logger import logger
from .machine_id import get_machine_id_hash
from .utils import get_version
from .web_loader import web_loader


class OutOfCreditsError(Exception):
    pass


class UserDisplayableError(Exception):
    """A 4xx server rejection whose message is written for the user.

    The server decides which failures users should see (moderation blocks,
    plan restrictions, input too long, rate limits) by returning a 4xx with a
    JSON `message` or `error` string. Callers show that message and treat the
    failure as expected, so it is logged below error level and never reported
    to Sentry. 5xx responses are server failures and raise `ServerError`
    instead, even when they carry a message.
    """

    def __init__(
        self, message: str, *, status: int, code: Optional[str] = None
    ) -> None:
        super().__init__(message)
        self.status = status
        # The server's `code` for it, which the web shows its own message for.
        self.code = code


class DailyCardLimitError(UserDisplayableError):
    """A free-plan user generated today's maximum notes. User-triggered
    generation shows the upgrade sheet for it instead of the message."""


# The `code` the server puts on its 429 for the daily note cap.
DAILY_CARD_LIMIT_CODE = "daily_card_limit"
# Codes the add-on gives the web for failures it shows its own message for.
OUT_OF_CREDITS_CODE = "out_of_credits"
UNREACHABLE_CODE = "unreachable"


# The user's connection failing, timing out, or cutting off a response body
# mid-download (ClientPayloadError). Expected, so it is shown or counted as a
# failure but never reported to Sentry. Older Anki runtimes have a distinct
# asyncio.TimeoutError.
def _place_headers() -> dict[str, str]:
    """Where and on what the add-on runs, for the server's plugin_active: a VPN
    hides the country, and the web window only knows its UI language."""
    offset = time.strftime("%z")
    return {
        "x-sn-timezone": QTimeZone.systemTimeZoneId().data().decode()
        or f"{offset[:3]}:{offset[3:]}",
        "x-sn-anki-version": anki_version,
        "x-sn-anki-locale": lang.current_lang,
    }


NETWORK_ERRORS = (
    TimeoutError,
    asyncio.TimeoutError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientPayloadError,
)


def is_signed_out(error: Optional[BaseException]) -> bool:
    """Whether the server rejected the add-on's token (a 401), say because its
    account was deleted. Expected: the account refresh signs the add-on out."""
    return isinstance(error, aiohttp.ClientResponseError) and error.status == 401


NETWORK_ERROR_MESSAGE = "Smart Notes couldn't reach its server. Check your internet connection and try again."


class ServerError(Exception):
    """A 5xx server failure, worded generically so it is safe to show users.

    Unlike `UserDisplayableError`, this is an unexpected failure and callers
    report it.
    """

    def __init__(self, *, status: int, path: str) -> None:
        super().__init__("Something went wrong. Please try again soon.")
        self.status = status
        self.path = path


class APIClient:
    # The open Smart Notes window's Amplitude session ID, sent with every request
    # while the window is open so the events they cause land in its session.
    amplitude_session_id: Optional[int] = None
    # How many profiles this run of Anki has opened.
    profile_opens = 0
    _run_id = secrets.token_hex(4)

    @property
    def anki_run(self) -> str:
        """Names this run of Anki and counts its profile opens (`3f9a1c2b.2`), so
        a restart or a profile switch shows between two requests."""
        return f"{self._run_id}.{self.profile_opens}"

    async def get_api_response(
        self,
        path: str,
        args: Optional[dict[str, Any]] = None,
        timeout_sec: Optional[int] = None,
        note_id: Optional[str] = None,
        method: Literal["GET", "POST"] = "POST",
        allow_signed_out: bool = False,
    ) -> ClientResponse:
        if args is None:
            args = {}
        endpoint = f"{get_server_url()}/api/{path}"
        jwt = config.auth_token
        if not jwt and not allow_signed_out:
            logger.error("APIClient: unexpectedly no JWT")
            raise Exception("User is not authenticated! Please sign up or log in")

        logger.debug(f"Making request to {path} with args {args}")

        if timeout_sec:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
        else:
            timeout = aiohttp.ClientTimeout(total=10)

        headers = {
            "Content-Type": "application/json",
            "x-sn-install-id": get_install_id(),
            "x-sn-plugin-version": get_version(),
            "x-sn-source": "anki-plugin",
            "x-sn-anki-run": self.anki_run,
        }
        if web_loader.serving_build is not None:
            headers["x-sn-web-version"] = str(web_loader.serving_build)
        if self.amplitude_session_id is not None:
            headers["x-sn-session-id"] = str(self.amplitude_session_id)
        if jwt:
            headers["Authorization"] = f"Bearer {jwt}"
        machine_id_hash = get_machine_id_hash()
        if machine_id_hash:
            headers["x-sn-machine-id"] = machine_id_hash

        if note_id is not None:
            headers["Note-ID"] = note_id
        headers.update(_place_headers())

        async with (
            aiohttp.ClientSession() as session,
            (session.get if method == "GET" else session.post)(
                endpoint,
                headers=headers,
                json=args,
                timeout=timeout,
            ) as response,
        ):
            if response.status == 429:
                logger.warning("Got a 429 from server")

            logger.debug(f"Got response from {path}: {response.status}")
            if response.status == 402:
                raise OutOfCreditsError()
            if response.status == 401:
                response.raise_for_status()
            if response.status >= 500:
                raise ServerError(status=response.status, path=path)
            if response.status >= 400:
                try:
                    json = await response.json()
                except Exception:
                    json = None

                if isinstance(json, dict):
                    message = json.get("message") or json.get("error")
                    code = json.get("code")
                    code = code if isinstance(code, str) else None
                    if isinstance(message, str):
                        if code == DAILY_CARD_LIMIT_CODE:
                            raise DailyCardLimitError(
                                message, status=response.status, code=code
                            )
                        raise UserDisplayableError(
                            message, status=response.status, code=code
                        )

                    if response.status == 400:
                        logger.error(json)

            response.raise_for_status()

            # Read it all into memory
            await response.read()

            return response


api = APIClient()
