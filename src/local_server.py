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
import concurrent.futures
import inspect
import json
import os
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from anki import lang
from aqt import mw
from aqt.qt import QApplication, QTimer, QWebEngineProfile
from aqt.utils import supportText

from . import env
from .api_client import (
    NETWORK_ERROR_MESSAGE,
    NETWORK_ERRORS,
    OUT_OF_CREDITS_CODE,
    UNREACHABLE_CODE,
    OutOfCreditsError,
    UserDisplayableError,
    api,
)
from .app_state import app_state
from .config import config, get_install_id
from .constants import SITE_URL_DEV, WEB_APP_DEV_URL
from .decks import deck_id_to_name_map, smart_field_decks
from .event_bus import (
    ActiveTargetChanged,
    BrowserSelectionChanged,
    OpenRequested,
    ReviewerCardChanged,
    StateInvalidated,
    TutorJournalCleared,
    TutorRecordAppended,
    WebEvent,
    event_bus,
)
from .feature_flags import flags
from .logger import logger
from .review_claim import get_review_claim_state, send_review_claim
from .sentry import sentry
from .services import (
    auth_service,
    custom_prompt_service,
    settings_service,
    store_service,
)
from .services.anki_history_service import open_profile_history, read_history
from .services.notes_service import (
    deck_card_counts,
    describe_note_types,
    field_fill_counts,
    search_notes,
)
from .services.prompt_test_service import (
    pick_random_test_card,
    prepare_image_prompt_test,
    prepare_text_prompt_test,
    prepare_tts_prompt_test,
    run_image_prompt_test,
    run_text_prompt_test,
    run_tts_prompt_test,
)
from .services.smart_field_service import smart_field_service
from .services.tutor_instructions_service import (
    tutor_instructions_service,
)
from .services.tutor_journal import tutor_journal
from .services.tutor_media import generate_media
from .services.tutor_prompt_service import tutor_prompt_service
from .services.tutor_settings_service import tutor_settings_service
from .services.tutor_target_service import tutor_target_service
from .services.usage_service import get_times_used
from .telemetry import track_event
from .ui import app_windows
from .ui.browser_session import start_browser_session
from .ui.ui_utils import open_anki_browser, open_browser_on_field
from .ui.web_app_dialog import WebAppDialog
from .utils import get_version
from .utils.notes_utils import get_note_types_with_fields
from .web import dto
from .web_catalog import window_hints
from .web_loader import LOADING_PAGE, web_loader

# The ports the server tries, in order; the website's sign-in handoff knows
# both. 8766 was the only port through 2.27.1, but it's AnkiConnect's 8765
# plus one, the port other add-ons and MCP bridges in the same Anki process
# reach for. 24766 is unassigned by IANA and sits below both the Linux
# (32768+) and Windows (49152+) ephemeral ranges, where Windows' Hyper-V and
# WSL port reservations also land.
LOCAL_SERVER_PORTS = (24766, 8766)
LOCAL_SERVER_HOST = "127.0.0.1"
# How long stop() waits for the server to shut down before profile close
# moves on without it.
STOP_TIMEOUT_SECONDS = 5

_local_server: Optional["LocalServer"] = None


def ensure_local_server_started() -> "LocalServer":
    global _local_server

    # profile_did_open fires before main_window_did_init at startup, so a
    # server usually exists already. Starting another would fail to bind and
    # clobber _local_server with a dead instance (whose session token the
    # webview would then use).
    if _local_server is None:
        _local_server = LocalServer()
        _local_server.start()

    return _local_server


def is_local_server_started() -> bool:
    return _local_server is not None


def stop_local_server() -> None:
    global _local_server

    if _local_server is None:
        return

    _local_server.stop()
    _local_server = None


def announce_addon_update() -> None:
    """Tells each open Smart Notes window that Anki is installing an update to
    this add-on, so it can ask for a restart before the server stops for it."""
    if _local_server is not None:
        _local_server.announce_addon_update()


def surface_url(surface: str, params: dict[str, Any]) -> str:
    """The web app's URL for a window opening on `surface` with `params`."""
    query = urlencode(
        {"surface": surface, **({"params": json.dumps(params)} if params else {})}
    )
    # Dev builds load the Vite dev server for HMR (`cli/sn up web`), unless told to
    # load downloaded builds like a release (`cli/sn webbuild window served`).
    if env.environment == "DEV" and not web_loader.served_in_dev:
        return f"{WEB_APP_DEV_URL}?{query}"

    requested_locale = (
        lang.current_lang if config.language == "auto" else config.language
    )
    # The web app's matchCatalogLocale owns locale normalization and fallback.
    return (
        f"{_app_base_url()}"
        f"&locale={requested_locale}"
        f"&ankiLocale={lang.current_lang}"
        f"&{query}"
    )


def open_surface(
    surface: str = app_windows.MAIN_WINDOW, params: Optional[dict[str, Any]] = None
) -> None:
    """Shows a surface of the web app: a window of its own when the web build's
    `windows.json` gives it one, else inside the main window (a screen, a
    sheet, a dialog). The web app decides what each surface is; the add-on only
    opens or raises the window that hosts it and hands it `params`.

    Only the bare main window opens before a web build is here, on the loading
    page: anything else waits for the build that says where it's shown."""
    if surface == app_windows.MAIN_WINDOW:
        _show_surface(surface, params or {})
    else:
        web_loader.when_ready(lambda: _show_surface(surface, params or {}))


def _show_surface(surface: str, params: dict[str, Any]) -> None:
    app_state.update_account_state()
    if not app_windows.any_open():
        # A build only changes while no window is open on it.
        web_loader.select_for_window()

    hints = window_hints(surface)
    window = surface if hints is not None else app_windows.MAIN_WINDOW
    if app_windows.is_open(window):
        # An open webview can't be re-pointed through its URL, so it's asked
        # over the event stream it's listening on.
        app_windows.raise_window(window)
        event_bus.publish(OpenRequested(window, surface, params))
        return

    opened = app_windows.open_window(
        window,
        surface_url(surface, params),
        hints or window_hints(app_windows.MAIN_WINDOW) or {},
    )
    if window == app_windows.MAIN_WINDOW and isinstance(opened, WebAppDialog):
        window_load = ensure_local_server_started().watch_window_load()
        # The window's child, so it goes when a closed window is deleted.
        timer = QTimer(opened)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: _report_if_never_loaded(opened, window_load))
        timer.start(WINDOW_LOAD_TIMEOUT_MS)


def _report_if_never_loaded(dialog: WebAppDialog, window_load: "WindowLoad") -> None:
    # A window that never opens its event stream shows nothing, whether its
    # bundle was corrupted, blocked or hung, and may throw no JS error. Report
    # it once, while it's still open, with what the server served it.
    # A window still on the loading page is waiting for its download, whose
    # failure is reported on its own.
    if (
        not dialog.isVisible()
        or window_load.connected
        or web_loader.loading_since is not None
    ):
        return

    profile = QWebEngineProfile.defaultProfile()
    logger.error(
        "Smart Notes window never loaded: %s; WebEngine: %s; app requests: %s; "
        "page: %s",
        " ".join(supportText().split()),
        profile.httpUserAgent() if profile else "unknown",
        [str(app_request) for app_request in window_load.app_requests] or "none",
        dialog.load_log() or "nothing",
    )


def _app_base_url() -> str:
    # Uses whichever port bound, which may be the fallback.
    server = ensure_local_server_started()
    return f"http://{LOCAL_SERVER_HOST}:{server.port}/app?token={server.session_token}"


# Long enough for a slow machine to load the bundle and open the event stream.
WINDOW_LOAD_TIMEOUT_MS = 15_000

# The 1×1 transparent GIF /connect.gif answers with, so the site's <img> fires
# onload.
CONNECT_PIXEL_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00"
    b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)

ALLOWED_ORIGINS = {
    "https://smart-notes.xyz",
    "https://www.smart-notes.xyz",
    SITE_URL_DEV,
}


def _run_on_main_sync(fn: Any) -> Any:
    if not mw:
        raise RuntimeError("mw not available")
    future: concurrent.futures.Future[Any] = concurrent.futures.Future()

    def work() -> None:
        try:
            future.set_result(fn())
        except Exception as e:
            future.set_exception(e)

    mw.taskman.run_on_main(work)
    return future.result(timeout=30)


OUT_OF_CREDITS_MESSAGE = "You're out of credits."


# Where a request's AppRequest is kept, for the response signal to fill in.
_APP_REQUEST = "smart_notes_app_request"


@dataclass
class AppRequest:
    """One `/app` request a loading window made, with its status once the
    server answers it."""

    path: str
    status: Optional[int] = None

    def __str__(self) -> str:
        return f"{self.path} {self.status or 'unanswered'}"


@dataclass
class WindowLoad:
    """What the server saw while one Smart Notes window loaded: each `/app`
    request from when it arrived, until the page opened its event stream."""

    app_requests: list[AppRequest] = field(default_factory=list)
    connected: bool = False


def _sse_event(name: str, data: Any) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


def _web_event(event: WebEvent) -> bytes:
    """An ephemeral event on the wire. `StateInvalidated` is sent as a fresh state
    snapshot instead."""
    if isinstance(event, BrowserSelectionChanged):
        return _sse_event("anki.browserSelectionChanged", event.payload)
    if isinstance(event, ReviewerCardChanged):
        return _sse_event("anki.reviewerCardChanged", event.payload)
    if isinstance(event, ActiveTargetChanged):
        return _sse_event("anki.activeTargetChanged", event.payload)
    if isinstance(event, OpenRequested):
        return _sse_event(
            "ui.openRequested",
            {"window": event.window, "surface": event.surface, "params": event.params},
        )
    if isinstance(event, TutorRecordAppended):
        return _sse_event("tutor.recordAppended", event.record)
    if isinstance(event, TutorJournalCleared):
        return _sse_event("tutor.cleared", {})
    raise ValueError(f"No wire form for {event}")


class LocalServer:
    def __init__(self) -> None:
        # Production webviews use a per-profile capability token. Dev builds
        # deliberately allow browser-driven testing through the fixed port.
        self.session_token = secrets.token_urlsafe(32)
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._runner: Optional[web.AppRunner] = None
        self._bound = threading.Event()
        # The port actually bound, or None when every port was taken.
        self.port: Optional[int] = None
        # Set once a failed bind finds Smart Notes in another Anki process
        # answering on the first port.
        self.held_by_other_smart_notes = False
        # The newest main window's load, for its never-loaded report.
        self.window_load: Optional[WindowLoad] = None
        # Each open window's event stream.
        self._streams: set[web.StreamResponse] = set()

    def watch_window_load(self) -> WindowLoad:
        """Start recording a newly opened window's page load."""
        self.window_load = WindowLoad()
        return self.window_load

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        # The webview URL needs the bound port, so wait for the bind (it
        # takes milliseconds) before callers can open the window.
        self._bound.wait(timeout=5)

    def announce_addon_update(self) -> None:
        if self._loop is None:
            return

        async def announce() -> None:
            await asyncio.gather(
                *(
                    stream.write(_sse_event("anki.addonUpdated", {}))
                    for stream in list(self._streams)
                ),
                return_exceptions=True,
            )

        # Runs on Anki's installer thread: wait briefly, then let the install go on.
        try:
            asyncio.run_coroutine_threadsafe(announce(), self._loop).result(timeout=1)
        except concurrent.futures.TimeoutError:
            logger.warning("Timed out telling open windows about the add-on update")

    def stop(self) -> None:
        if self._loop and self._runner:
            future = asyncio.run_coroutine_threadsafe(
                self._runner.cleanup(), self._loop
            )
            try:
                future.result(timeout=STOP_TIMEOUT_SECONDS)
            except concurrent.futures.TimeoutError:
                # The rest of profile close must still run. The loop thread is
                # a daemon, and a server that still holds its port only makes
                # the next one bind the fallback port.
                logger.warning(
                    "Local server didn't shut down within %ss "
                    "(server thread alive: %s, loop running: %s)",
                    STOP_TIMEOUT_SECONDS,
                    self._thread is not None and self._thread.is_alive(),
                    self._loop.is_running(),
                )
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            bind_errors = self._loop.run_until_complete(self._start_server())
        finally:
            self._bound.set()
        if self.port is None:
            # A task, so the slow diagnostic holds up neither start() nor
            # stop(). Kept so it isn't collected.
            self._bind_report = self._loop.create_task(
                self._report_bind_failure(bind_errors)
            )
        self._loop.run_forever()

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._note_app_request])
        app.on_response_prepare.append(self._note_app_response)
        app.router.add_post("/auth/callback", self._handle_auth_callback)
        app.router.add_options("/auth/callback", self._handle_auth_preflight)
        app.router.add_post("/subscription/refresh", self._handle_subscription_refresh)
        app.router.add_options("/subscription/refresh", self._handle_auth_preflight)
        app.router.add_get("/ping", self._handle_loopback_ping)
        app.router.add_options("/ping", self._handle_ping_preflight)
        app.router.add_get("/connect.gif", self._handle_connect_gif)
        app.router.add_get("/api/events", self._handle_events)
        app.router.add_get("/api/media/{name}", self._handle_media)
        app.router.add_post("/api/command", self._handle_command)
        app.router.add_get("/app", self._handle_app_index)
        app.router.add_get("/app/", self._handle_app_index)
        app.router.add_get("/app/{path:.+}", self._handle_app_file)
        app.router.add_get("/loading/status", self._handle_loading_status)
        app.router.add_post("/loading/retry", self._handle_loading_retry)
        return app

    async def _start_server(self) -> dict[int, OSError]:
        """Binds the first free port in LOCAL_SERVER_PORTS.

        Returns the bind error of each port it couldn't take."""
        # Short shutdown timeout: open SSE streams never finish on their own
        # and would otherwise hold graceful shutdown for 60s.
        runner = web.AppRunner(self._build_app(), shutdown_timeout=0.5)
        self._runner = runner
        await runner.setup()

        bind_errors: dict[int, OSError] = {}
        for port in LOCAL_SERVER_PORTS:
            site = web.TCPSite(runner, LOCAL_SERVER_HOST, port)
            try:
                await site.start()
            except OSError as e:
                bind_errors[port] = e
                continue
            self.port = port
            logger.info(f"Local server started on http://{LOCAL_SERVER_HOST}:{port}")
            break
        return bind_errors

    async def _report_bind_failure(self, bind_errors: dict[int, OSError]) -> None:
        # Every port is taken, which breaks the window for this session.
        # Record who holds each one (this process, another Anki, or another
        # program) so the log says why.
        reports: list[str] = []
        for port, error in bind_errors.items():
            holders, ping = await self._describe_port_holders(port)
            if port == LOCAL_SERVER_PORTS[0] and ping.endswith(" smart-notes"):
                self.held_by_other_smart_notes = True
            reports.append(f"{port}: {error} (holders: {holders}; ping: {ping})")

        # A second Anki running Smart Notes is the user's setup, not a bug:
        # open_window tells them, so don't report it.
        log = logger.info if self.held_by_other_smart_notes else logger.error
        log(
            "Local server failed to bind %s on any port (pid %s): %s",
            LOCAL_SERVER_HOST,
            os.getpid(),
            "; ".join(reports),
        )

    async def _describe_port_holders(self, port: int) -> tuple[str, str]:
        """Returns who holds the port, and how it answers our /ping."""
        # Snapshot owners before probing, so the probe's own connection isn't
        # in the snapshot.
        holders: list[str] = []
        if sys.platform == "win32":
            try:
                no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                # All protocols, so IPv6 listeners ([::]:port) show up too.
                netstat = subprocess.run(
                    ["netstat", "-ano"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=5,
                    creationflags=no_window,
                ).stdout
                # TCP rows are: proto, local address, foreign address, state, PID.
                # Keep one row per state and PID; a listener can have many
                # connections.
                rows = {
                    (parts[3], parts[4])
                    for parts in (line.split() for line in netstat.splitlines())
                    if len(parts) == 5 and parts[1].endswith(f":{port}")
                }
                images: dict[str, str] = {}
                for pid in sorted({pid for _, pid in rows if pid != "0"})[:5]:
                    tasklist = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=5,
                        creationflags=no_window,
                    ).stdout
                    # Image basename only: the first CSV column.
                    if tasklist.startswith('"'):
                        images[pid] = tasklist.split(",")[0].strip('"')
                for state, pid in sorted(rows):
                    is_self = " (this process)" if pid == str(os.getpid()) else ""
                    holders.append(f"{state} pid {pid}{is_self} {images.get(pid, '-')}")
            except Exception as lookup_error:
                holders.append(f"lookup failed: {type(lookup_error).__name__}")

        # Smart Notes answers /ping with {"ok": true} (newer versions add "app").
        # Report only whether the reply looks like ours, never another
        # program's response body.
        try:
            async with aiohttp.request(
                "GET",
                f"http://{LOCAL_SERVER_HOST}:{port}/ping",
                timeout=aiohttp.ClientTimeout(total=2),
                allow_redirects=False,
            ) as response:
                body = await response.content.read(64)
                compact = body.replace(b" ", b"")
                looks_like_ours = (
                    b'"app":"smart-notes"' in compact or compact == b'{"ok":true}'
                )
                ping = (
                    f"{response.status} {'smart-notes' if looks_like_ours else 'other'}"
                )
        except Exception as ping_error:
            ping = type(ping_error).__name__

        return str(holders[:10] or "unknown"), ping

    @web.middleware
    async def _note_app_request(
        self, request: web.Request, handler: Any
    ) -> web.StreamResponse:
        # Recorded as it arrives, so a request the server never answers shows
        # too. Only the path and the window's surface: the index URL's query
        # carries the session token.
        load = self.window_load
        if not load or load.connected or not request.path.startswith("/app"):
            return await handler(request)
        surface = request.query.get("surface")
        app_request = AppRequest(
            f"{request.path}?surface={surface}" if surface else request.path
        )
        load.app_requests.append(app_request)
        request[_APP_REQUEST] = app_request
        return await handler(request)

    async def _note_app_response(
        self, request: web.Request, response: web.StreamResponse
    ) -> None:
        # A response signal: static files settle their status (404, 304) only
        # as they're prepared.
        app_request = request.get(_APP_REQUEST)
        if app_request:
            app_request.status = response.status

    def _cors_headers(self, origin: str) -> dict[str, str]:
        # Only called once origin is confirmed to be in ALLOWED_ORIGINS.
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Private-Network": "true",
            "Access-Control-Max-Age": "600",
            "Vary": "Origin",
        }

    async def _handle_auth_preflight(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in ALLOWED_ORIGINS:
            return web.Response(status=403)
        return web.Response(status=204, headers=self._cors_headers(origin))

    async def _handle_auth_callback(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in ALLOWED_ORIGINS:
            logger.warning(f"Rejected /auth/callback from origin: {origin}")
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        headers = self._cors_headers(origin)
        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "invalid_json"}, status=400, headers=headers
            )
        jwt = body.get("jwt")
        if not isinstance(jwt, str) or not jwt:
            return web.json_response(
                {"ok": False, "error": "missing_jwt"}, status=400, headers=headers
            )

        def write_token() -> None:
            config.auth_token = jwt
            if sentry:
                sentry.set_user()
            app_state.update_account_state()

        if mw:
            mw.taskman.run_on_main(write_token)
        return web.json_response({"ok": True}, headers=headers)

    async def _handle_subscription_refresh(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in ALLOWED_ORIGINS:
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        if mw:
            mw.taskman.run_on_main(app_state.update_account_state)
        return web.json_response({"ok": True}, headers=self._cors_headers(origin))

    async def _handle_loopback_ping(self, request: web.Request) -> web.Response:
        # Browser-reachable no-op used to surface the PNA consent prompt on a
        # user gesture before the real JWT post. No origin allowlist — the
        # response carries no sensitive info and no side effect.
        # "app" lets the site tell this server from another program on the
        # same port before it posts a sign-in token.
        origin = request.headers.get("Origin", "*")
        return web.json_response(
            {"ok": True, "app": "smart-notes"}, headers=self._cors_headers(origin)
        )

    async def _handle_ping_preflight(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin", "*")
        return web.Response(status=204, headers=self._cors_headers(origin))

    async def _handle_connect_gif(self, request: web.Request) -> web.Response:
        # The site's handoff for browsers that block fetch() from its HTTPS
        # pages to loopback but allow images (Safari 18.4+). An image request
        # carries no Origin, so any page can send one: accepting it only while
        # signed out means one can't switch the add-on to another account.
        loop = asyncio.get_running_loop()
        signed_in = await loop.run_in_executor(
            None, lambda: _run_on_main_sync(lambda: bool(config.auth_token))
        )
        if signed_in:
            logger.info("Rejected /connect.gif: already signed in")
            return web.Response(status=409)
        try:
            code = dto.parse_auth_exchange_code({"code": request.query.get("code", "")})
            await _redeem_auth_code(code)
        except Exception as error:
            logger.info(f"/connect.gif couldn't redeem the code: {error}")
            return web.Response(status=400)
        logger.info("Signed in through /connect.gif")
        return web.Response(
            body=CONNECT_PIXEL_GIF,
            content_type="image/gif",
            headers={"Cache-Control": "no-store"},
        )

    def _is_dev_request(self, request: web.Request) -> bool:
        # Dev builds are driven directly from Vite in a browser. The fixed
        # loopback port identifies the real plugin server while test servers
        # and production builds continue through session authentication.
        return env.environment == "DEV" and request.host in {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
        }

    def _check_api_auth(self, request: web.Request) -> Optional[web.Response]:
        # Hostname check defeats DNS rebinding: a malicious page can point its
        # own hostname at 127.0.0.1, but the browser still sends that hostname
        # in the Host header.
        hostname = request.host.rsplit(":", 1)[0]
        if hostname not in ("127.0.0.1", "localhost"):
            return web.Response(status=403)

        if self._is_dev_request(request):
            return None

        # Query param because EventSource can't set headers; header for the
        # rest of /api/*.
        token = request.query.get("token") or request.headers.get("X-Session-Token")
        if not token or not secrets.compare_digest(token, self.session_token):
            return web.Response(status=401)
        return None

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        # web.Response is a MutableMapping, and an empty one is falsy — the
        # None check is load-bearing.
        denied = self._check_api_auth(request)
        if denied is not None:
            return denied

        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
            }
        )
        await response.prepare(request)
        self._streams.add(response)
        if self.window_load:
            self.window_load.connected = True
        web_loader.loading_finished("loaded")

        queue: asyncio.Queue[WebEvent] = asyncio.Queue()
        event_bus.subscribe(asyncio.get_running_loop(), queue)
        try:
            # The snapshot is the head of the stream: clients build their
            # entire model from this connection, so no read endpoints exist.
            await self._send_state(response)
            # A tutor opened after the card was shown still needs to know it.
            await response.write(
                _sse_event(
                    "anki.activeTargetChanged",
                    tutor_target_service.current_target_event,
                )
            )

            while True:
                # Drain the queue as a batch. Coalesced kinds (selection,
                # target, state) go out once, where the newest of each sits;
                # journal events and open requests each go out, so the batch
                # keeps its order.
                events = [await queue.get()]
                while not queue.empty():
                    events.append(queue.get_nowait())

                for index, event in enumerate(events):
                    if not isinstance(
                        event, (TutorRecordAppended, TutorJournalCleared, OpenRequested)
                    ) and any(
                        type(later) is type(event) for later in events[index + 1 :]
                    ):
                        continue
                    if isinstance(event, StateInvalidated):
                        await self._send_state(response)
                    else:
                        await response.write(_web_event(event))
        except (ConnectionResetError, ConnectionError):
            pass  # Client disconnected
        finally:
            event_bus.unsubscribe(queue)
            self._streams.discard(response)
        return response

    async def _send_state(self, response: web.StreamResponse) -> None:
        def build() -> dto.StateDto:
            smart_fields = smart_field_service.get_all_smart_fields()
            note_types = get_note_types_with_fields()
            decks = smart_field_decks()
            return dto.build_state(
                defaults=smart_field_service.get_generation_defaults(),
                note_types=note_types,
                decks=decks,
                smart_fields=smart_fields,
                other_profile_smart_fields=smart_field_service.find_other_profile_smart_fields(
                    {note_type_id for note_type_id, _, _ in note_types}, set(decks)
                ),
                account=app_state.state,
                auth_token=config.auth_token,
                server_unreachable=app_state.server_unreachable,
                feature_flags=flags,
                times_used=get_times_used(),
                settings=dto.build_settings(),
                tutor_prompts=dto.build_tutor_prompts(),
                tutor_settings=dto.build_tutor_settings(),
                tutor_instructions=dto.build_tutor_instructions(),
                tutor_excluded_fields=dto.build_tutor_excluded_fields(),
                store=store_service.get_store(),
                app_version=get_version(),
                install_id=get_install_id(),
                anki_run=api.anki_run,
            )

        # Gather one coherent domain snapshot on Anki's main thread; the
        # executor hop keeps the wait from blocking this event loop.
        state = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _run_on_main_sync(build)
        )
        await response.write(f"event: state\ndata: {json.dumps(state)}\n\n".encode())

    async def _handle_command(self, request: web.Request) -> web.Response:
        # Commands return only ack/validation errors: clients learn the new
        # state from the event stream, never from command responses.
        denied = self._check_api_auth(request)
        if denied is not None:
            return denied

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

        command = body.get("command")
        handlers = (
            {**COMMAND_HANDLERS, **_dev_command_handlers()}
            if self._is_dev_request(request)
            else COMMAND_HANDLERS
        )
        handler = handlers.get(command)
        if handler is None:
            # List valid commands so agents/tooling self-correct in one trip.
            return web.json_response(
                {
                    "ok": False,
                    "error": f"Unknown command: {command}. "
                    f"Valid commands: {', '.join(sorted(handlers))}",
                },
                status=400,
            )

        logger.debug(f"Web command: {command}")
        payload = body.get("payload", {})
        try:
            # Synchronous handlers run as one main-thread unit. Async handlers
            # own their narrower main-thread hops around Anki state access.
            if inspect.iscoroutinefunction(handler):
                result = await handler(payload)
            else:
                result = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: _run_on_main_sync(lambda: handler(payload))
                )
        except (ValueError, KeyError) as e:
            # KeyError: a trusted-client payload missing an expected wire key.
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        except UserDisplayableError as e:
            logger.info(f"Web command rejected: {command} (HTTP {e.status}): {e}")
            return web.json_response(
                {"ok": False, "error": str(e), "code": e.code}, status=e.status
            )
        except OutOfCreditsError:
            # Expected: refresh the account so the UI shows the plan screen.
            # Imported here: generation_access imports web_app, which imports
            # this module.
            from . import generation_access

            logger.info(f"Web command rejected: {command}: out of credits")
            # The tutor shows the block in its own window, so only its account
            # state needs refreshing; elsewhere the main window opens on it.
            refresh = (
                generation_access.refresh_account_quietly
                if command.startswith("tutor.")
                else generation_access.refresh_account_after_generation_rejected
            )
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: _run_on_main_sync(refresh)
            )
            return web.json_response(
                {
                    "ok": False,
                    "error": OUT_OF_CREDITS_MESSAGE,
                    "code": OUT_OF_CREDITS_CODE,
                },
                status=402,
            )
        except NETWORK_ERRORS as e:
            # The user's connection, not a bug: show it, don't report it.
            logger.info(f"Web command couldn't reach the server: {command}: {e!r}")
            return web.json_response(
                {
                    "ok": False,
                    "error": NETWORK_ERROR_MESSAGE,
                    "code": UNREACHABLE_CODE,
                },
                status=503,
            )
        except Exception as e:
            logger.exception(f"Web command failed: {command}")
            return web.json_response({"ok": False, "error": str(e)}, status=500)

        response: dict[str, Any] = {"ok": True}
        if result is not None:
            response["result"] = result
        return web.json_response(response)

    async def _handle_app_index(self, request: web.Request) -> web.StreamResponse:
        if web_loader.serving_dir is None:
            web_loader.loading_shown()
        # Never cached: a stale index.html would name another build's chunks.
        return web.FileResponse(
            web_loader.serving_dir / "index.html"
            if web_loader.serving_dir
            else LOADING_PAGE,
            headers={"Cache-Control": "no-cache"},
        )

    async def _handle_app_file(self, request: web.Request) -> web.StreamResponse:
        if web_loader.serving_dir is None:
            return web.Response(status=404)
        root = web_loader.serving_dir.resolve()
        file = (root / request.match_info["path"]).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            return web.Response(status=404)
        return web.FileResponse(file)

    # The loading page polls this until there's a build to load.
    async def _handle_loading_status(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"ready": web_loader.serving_dir is not None, "failed": web_loader.failed}
        )

    async def _handle_loading_retry(self, request: web.Request) -> web.Response:
        web_loader.loading_retries += 1
        threading.Thread(target=web_loader.check, daemon=True).start()
        return web.Response()

    async def _handle_media(self, request: web.Request) -> web.StreamResponse:
        """A file from the collection's media folder, for the tutor to show what
        it generated. <img> and <audio> can't send headers, so the token rides in
        the query."""
        denied = self._check_api_auth(request)
        if denied is not None:
            return denied
        if not mw or not mw.col:
            return web.Response(status=404)
        # The name only, so a request can't reach outside the media folder.
        path = os.path.join(
            mw.col.media.dir(), os.path.basename(request.match_info["name"])
        )
        if not os.path.isfile(path):
            return web.Response(status=404)
        return web.FileResponse(path)


# -- Command dispatch: wire payload → dto parse → service call. Each runner
# must be called on the main thread; ValueError surfaces as a 400. The
# service's @republish_state decorator pushes fresh state to clients. --


# The tutor's target lists the Smart Fields on its note, so it's refreshed
# after each Smart Field change.


def _run_create_smart_field(payload: dict[str, Any]) -> dict[str, int]:
    smart_field = dto.parse_smart_field_create(payload)
    smart_field_service.create_smart_field(smart_field)
    tutor_target_service.refresh()
    # For the web UI's smart_field_saved event.
    return field_fill_counts(smart_field.note_type_id, smart_field.target_field_name)


def _run_update_smart_field(payload: dict[str, Any]) -> None:
    smart_field_service.update_smart_field(dto.parse_smart_field_update(payload))
    tutor_target_service.refresh()


def _run_delete_smart_field(payload: dict[str, Any]) -> None:
    smart_field_service.delete_smart_field(dto.parse_smart_field_id(payload))
    tutor_target_service.refresh()


def _run_copy_other_profile_smart_fields(_: dict[str, Any]) -> None:
    smart_field_service.copy_other_profile_smart_fields(
        {note_type_id for note_type_id, _, _ in get_note_types_with_fields()},
        set(smart_field_decks()),
    )
    tutor_target_service.refresh()


def _run_save_defaults(payload: dict[str, Any]) -> None:
    defaults = dto.parse_generation_defaults(payload)
    smart_field_service.save_chat_defaults(defaults.chat)
    smart_field_service.save_tts_defaults(defaults.tts)
    smart_field_service.save_image_defaults(defaults.image)


def _run_save_chat_defaults(payload: dict[str, Any]) -> None:
    smart_field_service.save_chat_defaults(dto.parse_chat_generation_settings(payload))


def _run_save_image_defaults(payload: dict[str, Any]) -> None:
    smart_field_service.save_image_defaults(
        dto.parse_image_generation_settings(payload)
    )


def _run_save_tts_defaults(payload: dict[str, Any]) -> None:
    smart_field_service.save_tts_defaults(dto.parse_tts_generation_settings(payload))


def _run_save_settings(payload: dict[str, Any]) -> None:
    settings_service.save_settings(dto.parse_settings(payload))


def _run_store_set(payload: dict[str, Any]) -> None:
    store_service.set_values(payload["values"])


def _run_save_tutor_settings(payload: dict[str, Any]) -> None:
    tutor_settings_service.update_tutor_settings(
        dto.parse_tutor_settings_update(payload)
    )


def _run_save_tutor_excluded_fields(payload: dict[str, Any]) -> None:
    excluded = dto.parse_tutor_excluded_fields(payload)
    tutor_settings_service.save_excluded_fields(
        excluded["noteTypeId"], excluded["fieldNames"]
    )


def _run_save_tutor_instructions(payload: dict[str, Any]) -> None:
    tutor_instructions_service.save_tutor_instructions(
        dto.parse_tutor_instructions(payload)
    )


def _run_save_tutor_prompts(payload: dict[str, Any]) -> None:
    tutor_prompt_service.save_tutor_prompts(dto.parse_tutor_prompts(payload))


def _run_add_tutor_prompt(payload: dict[str, Any]) -> None:
    prompt = dto.parse_tutor_add_prompt(payload)
    tutor_prompt_service.add_tutor_prompt(prompt["label"], prompt["prompt"])


async def _run_test_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    request = dto.parse_text_prompt_test(payload)
    context = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: prepare_text_prompt_test(request)),
    )
    return await run_text_prompt_test(context)


async def _run_test_image(payload: dict[str, Any]) -> dict[str, Any]:
    request = dto.parse_image_prompt_test(payload)
    context = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: prepare_image_prompt_test(request)),
    )
    return await run_image_prompt_test(context)


async def _run_test_tts(payload: dict[str, Any]) -> dict[str, str]:
    request = dto.parse_tts_prompt_test(payload)
    context = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: prepare_tts_prompt_test(request)),
    )
    return await run_tts_prompt_test(context)


async def _run_generate_custom_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    return await custom_prompt_service.generate(dto.parse_custom_prompt(payload))


def _run_custom_prompt_fields(payload: dict[str, Any]) -> dict[str, str]:
    return custom_prompt_service.field_texts(payload["id"])


# A page that closes mid-save never answers.
SAVE_TIMEOUT_SEC = 15


async def _run_save_custom_prompt(payload: dict[str, Any]) -> None:
    # The experimental editor's page answers later, on the main thread.
    loop = asyncio.get_running_loop()
    saved: asyncio.Future[Optional[str]] = loop.create_future()

    def on_done(problem: Optional[str]) -> None:
        loop.call_soon_threadsafe(
            lambda: None if saved.done() else saved.set_result(problem)
        )

    def save() -> None:
        custom_prompt_service.save(payload["id"], payload.get("text"), on_done)

    await loop.run_in_executor(None, lambda: _run_on_main_sync(save))
    try:
        problem = await asyncio.wait_for(saved, SAVE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        logger.warning("Custom prompt result: the editor's page never answered")
        problem = "Anki's editor didn't answer. Check the field, then try again."
    if problem is not None:
        raise ValueError(problem)


def _run_random_test_card(payload: dict[str, Any]) -> dict[str, Any]:
    card = pick_random_test_card(dto.parse_random_test_card(payload))
    if card is None:
        return dto.build_selection_cleared(0)
    return dto.build_selection_changed(card.note(), card.id, card.did)


def _run_search_notes(payload: dict[str, Any]) -> dto.NoteSearchResultDto:
    request = dto.parse_note_search(payload)
    return dto.build_note_search_result(
        search_notes(request.query, request.limit, request.offset)
    )


def _run_deck_card_counts(payload: dict[str, Any]) -> dict[str, dict[str, int]]:
    counts = deck_card_counts(int(payload["noteTypeId"]))
    return {"counts": {str(deck_id): count for deck_id, count in counts.items()}}


def _run_describe_note_types(
    payload: dict[str, Any],
) -> dto.NoteTypesDescribeResultDto:
    note_type_ids = dto.parse_note_types_describe(payload)
    return dto.build_note_types_described(describe_note_types(note_type_ids))


async def _run_generate_prompt(payload: dict[str, Any]) -> dict[str, str]:
    request = dto.parse_prompt_generate(payload)
    args = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: _prepare_prompt_generate_args(request)),
    )
    response = await api.get_api_response(
        path="prompt/generate",
        args=args,
        timeout_sec=30,
    )
    body = await response.json()
    if not isinstance(body, dict) or not isinstance(body.get("prompt"), str):
        raise RuntimeError("Prompt generation returned an invalid response")
    return {"prompt": body["prompt"]}


async def _run_suggest_prompt(payload: dict[str, Any]) -> dict[str, str]:
    request = dto.parse_prompt_suggest(payload)
    # Signed out, the field editor keeps its built-in example.
    if not config.auth_token:
        return {"suggestion": ""}
    args = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: _prepare_prompt_suggest_args(request)),
    )
    response = await api.get_api_response(
        path="prompt/suggest",
        args=args,
        timeout_sec=30,
    )
    body = await response.json()
    if not isinstance(body, dict) or not isinstance(body.get("suggestion"), str):
        raise RuntimeError("Prompt suggestion returned an invalid response")
    return {"suggestion": body["suggestion"]}


async def _run_suggest_image_model(payload: dict[str, Any]) -> dict[str, Any]:
    # Signed out, there's nothing to generate with, so nothing to suggest.
    if not config.auth_token:
        return {"reason": None}
    response = await api.get_api_response(
        path="prompt/image-model",
        args={"prompt": dto.parse_image_model_suggest(payload)},
        timeout_sec=10,
    )
    return {"reason": (await response.json())["reason"]}


async def _run_send_feedback(payload: dict[str, Any]) -> None:
    message = dto.parse_feedback_message(payload)
    kind = dto.parse_feedback_kind(payload)
    args = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _run_on_main_sync(lambda: _prepare_feedback_args(message)),
    )
    if kind is not None:
        args["kind"] = kind
    await api.get_api_response(path="feedback", args=args)


def _run_logout(payload: dict[str, Any]) -> None:
    dto.parse_auth_logout(payload)
    auth_service.logout()


async def _run_exchange_auth_code(payload: dict[str, Any]) -> None:
    await _redeem_auth_code(dto.parse_auth_exchange_code(payload))


async def _redeem_auth_code(code: str) -> None:
    """Trades a browser-issued code for a token and signs the add-on in."""
    jwt = await auth_service.exchange_auth_code(code)

    # Authentication state belongs to Anki's main thread even though the code
    # exchange itself is an ordinary async network request.
    def store_token() -> None:
        config.auth_token = jwt
        if sentry:
            sentry.set_user()
        app_state.update_account_state()

    await asyncio.get_running_loop().run_in_executor(
        None, lambda: _run_on_main_sync(store_token)
    )


async def _run_update_web(payload: dict[str, Any]) -> dict[str, bool]:
    # Account and Usage's Check for updates, in two calls: one checks and
    # downloads, then the page asks to switch only if Account is still showing,
    # since it reloads into the new build and would drop a draft elsewhere.
    if payload.get("apply"):
        return {"updated": web_loader.apply_update()}
    await asyncio.get_running_loop().run_in_executor(None, web_loader.check)
    return {"ready": web_loader.update_ready(), "failed": web_loader.failed}


def _run_refresh_account(payload: dict[str, Any]) -> None:
    dto.parse_account_refresh(payload)
    auth_service.refresh_account()


async def _run_get_anki_history(payload: dict[str, Any]) -> dto.AnkiHistoryDto:
    """How long this install's profiles have been studied and synced. The
    closed profiles' collections are read off the main thread."""
    loop = asyncio.get_running_loop()
    (open_reviews, others), signed_in = await loop.run_in_executor(
        None,
        lambda: _run_on_main_sync(
            lambda: (open_profile_history(), bool(mw and mw.pm and mw.pm.sync_auth()))
        ),
    )
    history = await loop.run_in_executor(
        None, lambda: read_history(open_reviews, others, sync_signed_in=signed_in)
    )
    return dto.AnkiHistoryDto(
        profiles=history.profiles,
        firstReviewAt=history.first_review_ms,
        firstSyncedReviewAt=history.first_synced_review_ms,
        syncSignedIn=history.sync_signed_in,
    )


async def _run_get_review_claim(payload: dict[str, Any]) -> dict[str, str]:
    return {"state": await get_review_claim_state()}


async def _run_send_review_claim(payload: dict[str, Any]) -> dict[str, str]:
    step = dto.parse_review_claim_step(payload)
    return {"state": await send_review_claim(step)}


async def _run_tutor_get_field(payload: dict[str, Any]) -> dict[str, str]:
    return await tutor_target_service.get_field(dto.parse_tutor_get_field(payload))


async def _run_tutor_update_field(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.update_field(
        dto.parse_tutor_update_field(payload)
    )


async def _run_tutor_edit_field(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.edit_field(dto.parse_tutor_edit_field(payload))


async def _run_tutor_regenerate_fields(
    payload: dict[str, Any],
) -> dict[str, Any]:
    return await tutor_target_service.regenerate_fields(
        dto.parse_tutor_regenerate_fields(payload)
    )


async def _run_tutor_set_suspended(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.set_suspended(
        dto.parse_tutor_set_suspended(payload)
    )


async def _run_tutor_add_note(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.add_note(dto.parse_tutor_add_note(payload))


async def _run_tutor_list_decks(_payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.list_decks()


async def _run_tutor_create_deck(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.create_deck(str(payload["name"]))


def _note_ids(payload: dict[str, Any]) -> Optional[list[int]]:
    """The noteIds a tutor tool names; None for the open card's note."""
    note_ids = payload.get("noteIds")
    return None if note_ids is None else [int(note_id) for note_id in note_ids]


async def _run_tutor_delete_notes(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.delete_notes(
        payload.get("target"), _note_ids(payload)
    )


async def _run_tutor_move_cards(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.move_cards(
        payload.get("target"), _note_ids(payload), str(payload["deck"])
    )


async def _run_tutor_create_note_type(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.create_note_type(
        str(payload["name"]),
        str(payload["basedOn"]),
        [str(field) for field in payload["fields"]],
    )


async def _run_tutor_add_field(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.add_field(
        str(payload["noteType"]), str(payload["name"])
    )


async def _run_tutor_rename_field(payload: dict[str, Any]) -> dict[str, Any]:
    return await tutor_target_service.rename_field(
        str(payload["noteType"]), str(payload["oldName"]), str(payload["newName"])
    )


async def _run_tutor_edit_card_template(payload: dict[str, Any]) -> dict[str, Any]:
    side = payload["side"]
    if side not in ("front", "back"):
        raise ValueError("side must be front or back")
    return await tutor_target_service.edit_card_template(
        str(payload["noteType"]),
        str(payload["cardType"]),
        side,
        str(payload["oldText"]),
        str(payload["newText"]),
    )


def _run_tutor_append(payload: dict[str, Any]) -> dto.TutorRecordDto:
    append = dto.parse_tutor_append(payload)
    return tutor_target_service.journal(append["sessionId"], append["message"])


async def _run_tutor_history(payload: dict[str, Any]) -> dto.TutorHistoryDto:
    request = dto.parse_tutor_history(payload)
    return tutor_journal.history(request.limit, request.cursor)


def _run_tutor_clear(_: dict[str, Any]) -> None:
    tutor_journal.clear()


def _run_open_browser(payload: dict[str, Any]) -> None:
    target = dto.parse_ui_open_browser(payload)
    # Only the first-field guide opens it on a field.
    if target is None:
        open_anki_browser()
        view = {"source": "other"}
    else:
        view = {
            "source": "first_field_guide",
            **open_browser_on_field(
                target.note_type_id, target.deck_id, target.field_name
            ),
        }
    track_event("ui_view", {"surface": "browser", **view})
    start_browser_session(view["source"])


def _run_window_opened(payload: dict[str, Any]) -> None:
    # Reported once the window has loaded, so the event and every request after
    # it carry the window's Amplitude session. The main window's session is the
    # one global session: the tutor and other small windows leave it alone.
    opened = dto.parse_ui_window_opened(payload)
    if opened.get("window", "main") != "main":
        track_event("smart_notes_window_opened")
        return

    api.amplitude_session_id = opened["amplitudeSessionId"]
    # Counts only: an empty collection reads differently from a note type the
    # user's cards don't use.
    note_types = mw.col.models.all_use_counts() if mw and mw.col else []
    counts = {note_type.name: note_type.use_count for note_type in note_types}
    track_event(
        "smart_notes_window_opened",
        {"note_count": sum(counts.values()), "note_type_note_counts": counts},
    )


async def _run_tutor_generate_media(payload: dict[str, Any]) -> dict[str, str]:
    request = dto.parse_tutor_generate_media(payload)
    return {"file": await generate_media(request)}


def _run_copy_text(payload: dict[str, Any]) -> None:
    # Qt's clipboard rather than the page's: the webview may not allow it.
    clipboard = QApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(str(payload["text"]))


def _run_set_tutor_in_toolbar(payload: dict[str, Any]) -> None:
    settings_service.set_tutor_in_toolbar(dto.parse_tutor_set_in_toolbar(payload))
    # The bar draws its links only when drawn, so it's drawn again now.
    if mw and mw.toolbar:
        mw.toolbar.draw()


def _run_set_tutor_docked(payload: dict[str, Any]) -> None:
    docked = dto.parse_tutor_set_docked(payload)
    settings_service.set_tutor_docked(docked)
    app_windows.move_tutor(docked)


def _run_ui_open(payload: dict[str, Any]) -> None:
    open_surface(payload["surface"], payload.get("params"))


def _run_ui_close(payload: dict[str, Any]) -> None:
    app_windows.close_window(payload["window"])


def _run_batch_shown(payload: dict[str, Any]) -> None:
    # batch_check opens windows through web_app, which imports this module.
    from .batch_check import batch_check_shown

    batch_check_shown(dto.parse_batch_shown(payload))


def _run_batch_answer(payload: dict[str, Any]) -> None:
    from .batch_check import answer_batch_check

    answer = dto.parse_batch_answer(payload)
    answer_batch_check(answer["checkId"], answer["run"])


# Command names are namespaced like event names (state, anki.*): the protocol
# is typed messages in both directions over one channel each way.
COMMAND_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "smartFields.create": _run_create_smart_field,
    "smartFields.update": _run_update_smart_field,
    "smartFields.delete": _run_delete_smart_field,
    "smartFields.copyFromOtherProfile": _run_copy_other_profile_smart_fields,
    "defaults.save": _run_save_defaults,
    "defaults.chat.save": _run_save_chat_defaults,
    "defaults.image.save": _run_save_image_defaults,
    "defaults.tts.save": _run_save_tts_defaults,
    "settings.save": _run_save_settings,
    "store.set": _run_store_set,
    "prompts.generate": _run_generate_prompt,
    "prompts.suggest": _run_suggest_prompt,
    "prompts.suggestImageModel": _run_suggest_image_model,
    "prompts.test": _run_test_prompt,
    "images.test": _run_test_image,
    "tts.test": _run_test_tts,
    "customPrompt.generate": _run_generate_custom_prompt,
    "customPrompt.fields": _run_custom_prompt_fields,
    "customPrompt.save": _run_save_custom_prompt,
    "notes.randomTestCard": _run_random_test_card,
    "notes.search": _run_search_notes,
    "noteTypes.describe": _run_describe_note_types,
    "noteTypes.deckCardCounts": _run_deck_card_counts,
    "support.sendFeedback": _run_send_feedback,
    "account.refresh": _run_refresh_account,
    "auth.exchangeCode": _run_exchange_auth_code,
    "auth.logout": _run_logout,
    "anki.history": _run_get_anki_history,
    "reviewClaim.get": _run_get_review_claim,
    "reviewClaim.send": _run_send_review_claim,
    "ui.open": _run_ui_open,
    "ui.close": _run_ui_close,
    "batch.shown": _run_batch_shown,
    "batch.answer": _run_batch_answer,
    "ui.openBrowser": _run_open_browser,
    "ui.windowOpened": _run_window_opened,
    "web.update": _run_update_web,
    "tutor.setDocked": _run_set_tutor_docked,
    "tutor.setInToolbar": _run_set_tutor_in_toolbar,
    "ui.copyText": _run_copy_text,
    "tutor.generateMedia": _run_tutor_generate_media,
    "tutor.getField": _run_tutor_get_field,
    "tutor.updateField": _run_tutor_update_field,
    "tutor.editField": _run_tutor_edit_field,
    "tutor.regenerateFields": _run_tutor_regenerate_fields,
    "tutor.setSuspended": _run_tutor_set_suspended,
    "tutor.addNote": _run_tutor_add_note,
    "tutor.listDecks": _run_tutor_list_decks,
    "tutor.createDeck": _run_tutor_create_deck,
    "tutor.deleteNotes": _run_tutor_delete_notes,
    "tutor.moveCards": _run_tutor_move_cards,
    "tutor.createNoteType": _run_tutor_create_note_type,
    "tutor.addField": _run_tutor_add_field,
    "tutor.renameField": _run_tutor_rename_field,
    "tutor.editCardTemplate": _run_tutor_edit_card_template,
    "tutor.append": _run_tutor_append,
    "tutor.addPrompt": _run_add_tutor_prompt,
    "tutor.history": _run_tutor_history,
    "tutor.clear": _run_tutor_clear,
    "tutor.savePrompts": _run_save_tutor_prompts,
    "tutor.saveSettings": _run_save_tutor_settings,
    "tutor.saveInstructions": _run_save_tutor_instructions,
    "tutor.saveExcludedFields": _run_save_tutor_excluded_fields,
}


def _dev_command_handlers() -> dict[str, Callable[[dict[str, Any]], Any]]:
    """Commands that drive Anki's native UI for scripted checks, served only
    on tokenless dev requests. The release build leaves the module out."""
    if env.environment != "DEV":
        return {}
    from .dev_commands import DEV_COMMAND_HANDLERS

    return DEV_COMMAND_HANDLERS


def _prepare_prompt_generate_args(
    request: dto.PromptGenerateRequest,
) -> dict[str, Any]:
    note_type = next(
        (
            (name, fields)
            for note_type_id, name, fields in get_note_types_with_fields()
            if note_type_id == request.note_type_id
        ),
        None,
    )
    if note_type is None:
        raise ValueError(f"Unknown noteTypeId: {request.note_type_id}")

    # A card's own deck can be one the map leaves out, like a deck with subdecks.
    deck_name = deck_id_to_name_map().get(request.deck_id) or (
        mw.col.decks.name_if_exists(request.deck_id) if mw and mw.col else None
    )
    if deck_name is None:
        raise ValueError(f"Unknown deckId: {request.deck_id}")

    note_type_name, fields = note_type
    args: dict[str, Any] = {
        "note_type": note_type_name,
        "deck_name": deck_name,
        "target_field": request.target_field_name,
        "field_type": request.field_type,
        "fields": fields,
        "generation_prompt": request.generation_prompt,
    }
    if request.image_style is not None:
        args["image_style"] = request.image_style
    return args


def _prepare_prompt_suggest_args(
    request: dto.PromptGenerateRequest,
) -> dict[str, Any]:
    args = _prepare_prompt_generate_args(request)
    del args["generation_prompt"]
    # The suggestion is shown in the UI, so it's written in the UI's language.
    args["language"] = (
        lang.current_lang if config.language == "auto" else config.language
    )

    # One note's values tell the server what language or subject the deck is about.
    if mw and mw.col:
        note_ids = mw.col.find_notes(f"mid:{request.note_type_id}")
        if note_ids:
            note = mw.col.get_note(note_ids[0])
            # The server takes at most 50 fields of 500 characters.
            args["sample_note"] = {
                name: value[:500] for name, value in list(note.items())[:50]
            }
    return args


def _prepare_feedback_args(message: str) -> dict[str, str]:
    if not config.auth_token:
        raise ValueError("You must be signed in to send feedback")
    return {
        "message": message,
        "version": get_version(),
        "platform": sys.platform,
    }
