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

import aiohttp
from aiohttp import web
from anki import lang
from aqt import mw

from . import env
from .api_client import UserDisplayableError, api
from .app_state import app_state
from .config import config, get_install_id
from .constants import SITE_URL_DEV
from .decks import deck_id_to_name_map
from .event_bus import (
    BrowserSelectionChanged,
    FeedbackRequested,
    StateInvalidated,
    UpgradeRequested,
    WebEvent,
    event_bus,
)
from .feature_flags import flags
from .logger import logger
from .review_claim import get_review_claim_state, send_review_claim
from .sentry import sentry
from .services import auth_service, settings_service
from .services.notes_service import describe_note_types, search_notes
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
from .services.usage_service import get_times_used
from .telemetry import track_event
from .ui.ui_utils import open_anki_browser, open_browser_on_field
from .utils import get_version
from .utils.notes_utils import get_note_types_with_fields
from .web import dto
from .web_loader import LOADING_PAGE, web_loader

# The ports the server tries, in order; the website's sign-in handoff knows
# both. 8766 was the only port through 2.27.1, but it's AnkiConnect's 8765
# plus one, the port other add-ons and MCP bridges in the same Anki process
# reach for. 24766 is unassigned by IANA and sits below both the Linux
# (32768+) and Windows (49152+) ephemeral ranges, where Windows' Hyper-V and
# WSL port reservations also land.
LOCAL_SERVER_PORTS = (24766, 8766)
LOCAL_SERVER_HOST = "127.0.0.1"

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


@dataclass
class WindowLoad:
    """What the server saw while one Smart Notes window loaded: each `/app`
    request with its status, until the page opened its event stream."""

    app_requests: list[str] = field(default_factory=list)
    connected: bool = False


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
        self._window_load: Optional[WindowLoad] = None

    def watch_window_load(self) -> WindowLoad:
        """Start recording a newly opened window's page load."""
        self._window_load = WindowLoad()
        return self._window_load

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        # The webview URL needs the bound port, so wait for the bind (it
        # takes milliseconds) before callers can open the window.
        self._bound.wait(timeout=5)

    def stop(self) -> None:
        if self._loop and self._runner:
            future = asyncio.run_coroutine_threadsafe(
                self._runner.cleanup(), self._loop
            )
            future.result(timeout=5)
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
        app = web.Application()
        app.on_response_prepare.append(self._note_app_response)
        app.router.add_post("/auth/callback", self._handle_auth_callback)
        app.router.add_options("/auth/callback", self._handle_auth_preflight)
        app.router.add_post("/subscription/refresh", self._handle_subscription_refresh)
        app.router.add_options("/subscription/refresh", self._handle_auth_preflight)
        app.router.add_get("/ping", self._handle_loopback_ping)
        app.router.add_options("/ping", self._handle_ping_preflight)
        app.router.add_get("/connect.gif", self._handle_connect_gif)
        app.router.add_get("/api/events", self._handle_events)
        app.router.add_post("/api/command", self._handle_command)
        app.router.add_get("/app/voice-catalog.json", self._handle_voice_catalog)
        app.router.add_get("/app", self._handle_app_index)
        app.router.add_get("/app/", self._handle_app_index)
        app.router.add_get("/app/{path:.+}", self._handle_app_file)
        app.router.add_get("/loading/status", self._handle_loading_status)
        app.router.add_post("/loading/retry", self._handle_loading_retry)
        return app

    async def _start_server(self) -> dict[int, OSError]:
        """Binds the first free port in LOCAL_SERVER_PORTS.

        Returns the bind error of each port it couldn't take."""
        runner = web.AppRunner(self._build_app())
        self._runner = runner
        await runner.setup()

        bind_errors: dict[int, OSError] = {}
        for port in LOCAL_SERVER_PORTS:
            # Short shutdown timeout: open SSE streams never finish on their
            # own and would otherwise hold graceful shutdown for 60s while
            # stop() only waits 5.
            site = web.TCPSite(runner, LOCAL_SERVER_HOST, port, shutdown_timeout=0.5)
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
        # program) so the Sentry event says why.
        reports = [
            f"{port}: {error} ({await self._describe_port_holders(port)})"
            for port, error in bind_errors.items()
        ]
        logger.error(
            "Local server failed to bind %s on any port (pid %s): %s",
            LOCAL_SERVER_HOST,
            os.getpid(),
            "; ".join(reports),
        )

    async def _describe_port_holders(self, port: int) -> str:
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

        return f"holders: {holders[:10] or 'unknown'}; ping: {ping}"

    async def _note_app_response(
        self, request: web.Request, response: web.StreamResponse
    ) -> None:
        # A response signal, not a middleware: static files settle their
        # status (404, 304) only as they're sent. Only the path: the index
        # URL's query carries the session token.
        load = self._window_load
        if load and not load.connected and request.path.startswith("/app"):
            load.app_requests.append(f"{request.path} {response.status}")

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
        if self._window_load:
            self._window_load.connected = True
        web_loader.loading_finished("loaded")

        queue: asyncio.Queue[WebEvent] = asyncio.Queue()
        event_bus.subscribe(asyncio.get_running_loop(), queue)
        try:
            # The snapshot is the head of the stream: clients build their
            # entire model from this connection, so no read endpoints exist.
            await self._send_state(response)
            await self._send_catalog(response)

            while True:
                # Drain the queue as a batch and coalesce: only the newest
                # selection matters, and any number of invalidations becomes
                # a single state push.
                events = [await queue.get()]
                while not queue.empty():
                    events.append(queue.get_nowait())

                selections = [
                    e for e in events if isinstance(e, BrowserSelectionChanged)
                ]
                if selections:
                    payload = json.dumps(selections[-1].payload)
                    await response.write(
                        f"event: anki.browserSelectionChanged\ndata: {payload}\n\n".encode()
                    )
                if any(isinstance(e, StateInvalidated) for e in events):
                    await self._send_state(response)
                upgrades = [e for e in events if isinstance(e, UpgradeRequested)]
                if upgrades:
                    payload = json.dumps({"feature": upgrades[-1].feature})
                    await response.write(
                        f"event: ui.upgradeRequested\ndata: {payload}\n\n".encode()
                    )
                if any(isinstance(e, FeedbackRequested) for e in events):
                    await response.write(b"event: ui.feedbackRequested\ndata: {}\n\n")
        except (ConnectionResetError, ConnectionError):
            pass  # Client disconnected
        finally:
            event_bus.unsubscribe(queue)
        return response

    async def _send_state(self, response: web.StreamResponse) -> None:
        def build() -> dto.StateDto:
            smart_fields = smart_field_service.get_all_smart_fields()
            return dto.build_state(
                defaults=smart_field_service.get_generation_defaults(),
                note_types=get_note_types_with_fields(),
                decks=deck_id_to_name_map(),
                smart_fields=smart_fields,
                account=app_state.state,
                auth_token=config.auth_token,
                server_unreachable=app_state.server_unreachable,
                feature_flags=flags,
                times_used=get_times_used(),
                settings=dto.build_settings(smart_fields),
                app_version=get_version(),
                install_id=get_install_id(),
            )

        # Gather one coherent domain snapshot on Anki's main thread; the
        # executor hop keeps the wait from blocking this event loop.
        state = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _run_on_main_sync(build)
        )
        await response.write(f"event: state\ndata: {json.dumps(state)}\n\n".encode())

    async def _send_catalog(self, response: web.StreamResponse) -> None:
        await response.write(
            f"event: catalog\ndata: {json.dumps(dto.build_catalog())}\n\n".encode()
        )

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
            logger.info(f"Web command rejected: {command} (HTTP {e.status})")
            return web.json_response({"ok": False, "error": str(e)}, status=e.status)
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

    async def _handle_voice_catalog(self, request: web.Request) -> web.Response:
        return web.json_response(dto.build_voice_catalog())


# -- Command dispatch: wire payload → dto parse → service call. Each runner
# must be called on the main thread; ValueError surfaces as a 400. The
# service's @republish_state decorator pushes fresh state to clients. --


def _run_create_smart_field(payload: dict[str, Any]) -> None:
    smart_field_service.create_smart_field(dto.parse_smart_field_create(payload))


def _run_update_smart_field(payload: dict[str, Any]) -> None:
    smart_field_service.update_smart_field(dto.parse_smart_field_update(payload))


def _run_delete_smart_field(payload: dict[str, Any]) -> None:
    smart_field_service.delete_smart_field(dto.parse_smart_field_id(payload))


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


def _run_random_test_card(payload: dict[str, Any]) -> dict[str, Any]:
    card = pick_random_test_card(dto.parse_random_test_card(payload))
    if card is None:
        return dto.build_selection_cleared(0)
    return dto.build_selection_changed(card.note(), card.id, card.did)


def _run_search_notes(payload: dict[str, Any]) -> dto.NoteSearchResultDto:
    request = dto.parse_note_search(payload)
    return dto.build_note_search_result(search_notes(request.query, request.limit))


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


async def _run_get_review_claim(payload: dict[str, Any]) -> dict[str, str]:
    return {"state": await get_review_claim_state()}


async def _run_send_review_claim(payload: dict[str, Any]) -> dict[str, str]:
    step = dto.parse_review_claim_step(payload)
    return {"state": await send_review_claim(step)}


def _run_open_browser(payload: dict[str, Any]) -> None:
    target = dto.parse_ui_open_browser(payload)
    if target is None:
        open_anki_browser()
    else:
        open_browser_on_field(target.note_type_id, target.deck_id, target.field_name)


def _run_window_opened(payload: dict[str, Any]) -> None:
    # Reported once the window has loaded, so the event and every request after
    # it carry the window's Amplitude session
    api.amplitude_session_id = dto.parse_ui_window_opened(payload)
    track_event("smart_notes_window_opened")


# Command names are namespaced like event names (state, anki.*): the protocol
# is typed messages in both directions over one channel each way.
COMMAND_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "smartFields.create": _run_create_smart_field,
    "smartFields.update": _run_update_smart_field,
    "smartFields.delete": _run_delete_smart_field,
    "defaults.save": _run_save_defaults,
    "defaults.chat.save": _run_save_chat_defaults,
    "defaults.image.save": _run_save_image_defaults,
    "defaults.tts.save": _run_save_tts_defaults,
    "settings.save": _run_save_settings,
    "prompts.generate": _run_generate_prompt,
    "prompts.suggest": _run_suggest_prompt,
    "prompts.test": _run_test_prompt,
    "images.test": _run_test_image,
    "tts.test": _run_test_tts,
    "notes.randomTestCard": _run_random_test_card,
    "notes.search": _run_search_notes,
    "noteTypes.describe": _run_describe_note_types,
    "support.sendFeedback": _run_send_feedback,
    "account.refresh": _run_refresh_account,
    "auth.exchangeCode": _run_exchange_auth_code,
    "auth.logout": _run_logout,
    "reviewClaim.get": _run_get_review_claim,
    "reviewClaim.send": _run_send_review_claim,
    "ui.openBrowser": _run_open_browser,
    "ui.windowOpened": _run_window_opened,
    "web.update": _run_update_web,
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

    deck_name = deck_id_to_name_map().get(request.deck_id)
    if deck_name is None:
        raise ValueError(f"Unknown deckId: {request.deck_id}")

    note_type_name, fields = note_type
    return {
        "note_type": note_type_name,
        "deck_name": deck_name,
        "target_field": request.target_field_name,
        "field_type": request.field_type,
        "fields": fields,
        "generation_prompt": request.generation_prompt,
    }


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
