# type: ignore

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
import json
import logging
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import src.api_client
import src.generation_access
import src.local_server
import src.review_claim
from tests.fixtures import MockConfig


def _make_server():
    from src.local_server import LocalServer

    return LocalServer()


def _make_app(server=None):
    server = server or _make_server()
    app = web.Application()
    app.router.add_post("/auth/callback", server._handle_auth_callback)
    app.router.add_options("/auth/callback", server._handle_auth_preflight)
    app.router.add_get("/ping", server._handle_loopback_ping)
    app.router.add_options("/ping", server._handle_ping_preflight)
    app.router.add_get("/connect.gif", server._handle_connect_gif)
    app.router.add_get("/api/events", server._handle_events)
    app.router.add_post("/api/command", server._handle_command)
    return app


ALLOWED_ORIGIN = "https://smart-notes.xyz"


# -- /auth/callback --


def _patch_auth_callback_deps(monkeypatch):
    """Replace config/sentry/app_state so _handle_auth_callback is pure."""
    import src.local_server

    written: dict[str, Any] = {"jwt": None, "did_refresh": False}

    class FakeConfig:
        auth_token = None

    fake_config = FakeConfig()
    fake_app_state = MagicMock()

    def fake_run_on_main(fn):
        fn()
        written["jwt"] = fake_config.auth_token
        written["did_refresh"] = fake_app_state.update_account_state.call_count == 1

    fake_mw = MagicMock()
    fake_mw.taskman.run_on_main = fake_run_on_main
    monkeypatch.setattr(src.local_server, "config", fake_config)
    monkeypatch.setattr(src.local_server, "mw", fake_mw)
    monkeypatch.setattr(src.local_server, "sentry", None)
    monkeypatch.setattr(src.local_server, "app_state", fake_app_state)
    return written


@pytest.mark.asyncio
async def test_auth_callback_happy_path(monkeypatch):
    written = _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post(
            "/auth/callback",
            json={"jwt": "abc.def.ghi"},
            headers={"Origin": ALLOWED_ORIGIN},
        )
        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        assert resp.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN
        assert written["jwt"] == "abc.def.ghi"
        assert written["did_refresh"] is True


@pytest.mark.asyncio
async def test_auth_callback_rejects_bad_origin(monkeypatch):
    _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post(
            "/auth/callback",
            json={"jwt": "abc.def.ghi"},
            headers={"Origin": "https://evil.com"},
        )
        assert resp.status == 403
        assert "Access-Control-Allow-Origin" not in resp.headers


@pytest.mark.asyncio
async def test_auth_callback_rejects_missing_origin(monkeypatch):
    _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post("/auth/callback", json={"jwt": "abc.def.ghi"})
        assert resp.status == 403


@pytest.mark.asyncio
async def test_auth_callback_invalid_json(monkeypatch):
    _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post(
            "/auth/callback",
            data=b"not json",
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Content-Type": "application/json",
            },
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["error"] == "invalid_json"


@pytest.mark.asyncio
async def test_auth_callback_missing_jwt(monkeypatch):
    _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post(
            "/auth/callback", json={}, headers={"Origin": ALLOWED_ORIGIN}
        )
        assert resp.status == 400
        assert (await resp.json())["error"] == "missing_jwt"


@pytest.mark.asyncio
async def test_auth_callback_non_string_jwt(monkeypatch):
    _patch_auth_callback_deps(monkeypatch)

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post(
            "/auth/callback",
            json={"jwt": 42},
            headers={"Origin": ALLOWED_ORIGIN},
        )
        assert resp.status == 400


@pytest.mark.asyncio
async def test_auth_preflight_allowed_origin():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.options(
            "/auth/callback", headers={"Origin": ALLOWED_ORIGIN}
        )
        assert resp.status == 204
        assert resp.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN
        assert resp.headers["Access-Control-Allow-Private-Network"] == "true"
        assert "POST" in resp.headers["Access-Control-Allow-Methods"]


@pytest.mark.asyncio
async def test_auth_preflight_rejects_bad_origin():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.options(
            "/auth/callback", headers={"Origin": "https://evil.com"}
        )
        assert resp.status == 403


# -- /ping --


@pytest.mark.asyncio
async def test_loopback_ping_returns_ok():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/ping", headers={"Origin": ALLOWED_ORIGIN})
        assert resp.status == 200
        # The site posts sign-in tokens only to a server that identifies as ours.
        assert (await resp.json()) == {"ok": True, "app": "smart-notes"}
        assert resp.headers["Access-Control-Allow-Origin"] == ALLOWED_ORIGIN


@pytest.mark.asyncio
async def test_loopback_ping_open_to_any_origin():
    # Intentionally no origin allowlist — the response is a harmless no-op
    # and the PNA consent prompt is not worth protecting here.
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/ping", headers={"Origin": "https://evil.com"})
        assert resp.status == 200


@pytest.mark.asyncio
async def test_loopback_ping_preflight():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.options("/ping", headers={"Origin": ALLOWED_ORIGIN})
        assert resp.status == 204
        assert resp.headers["Access-Control-Allow-Private-Network"] == "true"


# -- /api/events --


async def _read_sse_event(resp) -> dict[str, Any]:
    event: dict[str, Any] = {}
    while True:
        line = (await resp.content.readline()).decode().strip()
        if not line:
            return event
        key, _, value = line.partition(": ")
        event[key] = value


@pytest.mark.asyncio
async def test_events_rejects_missing_token():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/api/events")
        assert resp.status == 401


@pytest.mark.asyncio
async def test_events_rejects_wrong_token():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/api/events?token=wrong")
        assert resp.status == 401


@pytest.mark.asyncio
async def test_events_rejects_non_localhost_host_header():
    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.get(
            f"/api/events?token={server.session_token}",
            headers={"Host": "evil.example.com:24766"},
        )
        assert resp.status == 403


@pytest.mark.asyncio
async def test_events_sends_state_on_connect_then_forwards_events(monkeypatch):
    import src.local_server
    from src.event_bus import (
        ActiveTargetChanged,
        BrowserSelectionChanged,
        StateInvalidated,
        TutorJournalCleared,
        TutorRecordAppended,
        event_bus,
    )
    from src.web import dto

    fake_state = {"smartFields": []}
    fake_defaults = MagicMock()
    fake_note_types = [(1, "Basic", ["Front", "Back"])]
    fake_decks = {1: "Default"}
    fake_smart_fields = [MagicMock()]
    fake_account = {"status": "UNAUTHENTICATED", "plan": None, "email": None}
    fake_settings = {"generateAtReview": True}
    build_state = MagicMock(return_value=fake_state)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    monkeypatch.setattr(
        src.local_server.smart_field_service,
        "get_generation_defaults",
        MagicMock(return_value=fake_defaults),
    )
    monkeypatch.setattr(
        src.local_server.smart_field_service,
        "get_all_smart_fields",
        MagicMock(return_value=fake_smart_fields),
    )
    monkeypatch.setattr(
        src.local_server.smart_field_service,
        "find_other_profile_smart_fields",
        MagicMock(return_value=None),
    )
    monkeypatch.setattr(
        src.local_server,
        "get_note_types_with_fields",
        MagicMock(return_value=fake_note_types),
    )
    monkeypatch.setattr(
        src.local_server,
        "smart_field_decks",
        MagicMock(return_value=fake_decks),
    )
    monkeypatch.setattr(
        src.local_server,
        "app_state",
        MagicMock(state=fake_account, server_unreachable=False),
    )
    monkeypatch.setattr(
        src.local_server,
        "config",
        MagicMock(auth_token="jwt-from-plugin-config"),
    )
    monkeypatch.setattr(src.local_server, "get_times_used", lambda: 3)
    monkeypatch.setattr(
        src.local_server.store_service, "get_store", lambda: {"tipSeen": True}
    )
    monkeypatch.setattr(dto, "build_state", build_state)
    monkeypatch.setattr(dto, "build_settings", lambda: fake_settings)
    monkeypatch.setattr(dto, "build_tutor_prompts", list)
    monkeypatch.setattr(
        dto, "build_tutor_settings", lambda: {"responseLanguage": "auto"}
    )
    fake_instructions = {"globalInstructions": None, "noteTypes": []}
    monkeypatch.setattr(dto, "build_tutor_instructions", lambda: fake_instructions)
    monkeypatch.setattr(dto, "build_tutor_excluded_fields", list)
    monkeypatch.setattr(src.local_server, "get_version", lambda: "2.23.9")
    shown_card = {"target": {"mode": "review", "cardId": 7}, "encounterId": "e1"}
    monkeypatch.setattr(
        src.local_server.tutor_target_service, "current_target_event", shown_card
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.get(f"/api/events?token={server.session_token}")
        assert resp.status == 200
        assert resp.headers["Content-Type"] == "text/event-stream"

        # The snapshot is the head of the stream.
        event = await _read_sse_event(resp)
        assert event["event"] == "state"
        assert json.loads(event["data"]) == fake_state

        build_state.assert_called_with(
            defaults=fake_defaults,
            note_types=fake_note_types,
            decks=fake_decks,
            smart_fields=fake_smart_fields,
            other_profile_smart_fields=None,
            account=fake_account,
            auth_token="jwt-from-plugin-config",
            server_unreachable=False,
            feature_flags=src.local_server.flags,
            times_used=3,
            settings=fake_settings,
            tutor_prompts=[],
            tutor_settings={"responseLanguage": "auto"},
            tutor_instructions=fake_instructions,
            tutor_excluded_fields=[],
            store={"tipSeen": True},
            app_version="2.23.9",
            install_id="test-install-id",
            anki_run=src.local_server.api.anki_run,
        )

        # A tutor that connects mid-review learns which card is showing.
        event = await _read_sse_event(resp)
        assert event["event"] == "anki.activeTargetChanged"
        assert json.loads(event["data"]) == shown_card

        # Ephemeral events are forwarded with their payload.
        event_bus.publish(BrowserSelectionChanged({"note": None, "count": 2}))
        event = await _read_sse_event(resp)
        assert event["event"] == "anki.browserSelectionChanged"
        assert json.loads(event["data"]) == {"note": None, "count": 2}

        event_bus.publish(ActiveTargetChanged({"target": None, "encounterId": "e2"}))
        event = await _read_sse_event(resp)
        assert event["event"] == "anki.activeTargetChanged"
        assert json.loads(event["data"]) == {"target": None, "encounterId": "e2"}

        # Journal events are each delivered, in order, even in one batch.
        for event in (
            TutorRecordAppended({"seq": 0}),
            TutorJournalCleared(),
            TutorRecordAppended({"seq": 0}),
            TutorRecordAppended({"seq": 1}),
        ):
            event_bus.publish(event)
        delivered = [await _read_sse_event(resp) for _ in range(4)]
        assert [(e["event"], json.loads(e["data"])) for e in delivered] == [
            ("tutor.recordAppended", {"seq": 0}),
            ("tutor.cleared", {}),
            ("tutor.recordAppended", {"seq": 0}),
            ("tutor.recordAppended", {"seq": 1}),
        ]

        # Invalidation triggers a fresh whole-state push.
        event_bus.publish(StateInvalidated())
        event = await _read_sse_event(resp)
        assert event["event"] == "state"
        assert json.loads(event["data"]) == fake_state


# -- /api/command --


def _patch_command_route_deps(monkeypatch):
    import src.local_server

    fake_service = MagicMock()
    fake_dto = MagicMock()
    monkeypatch.setattr(src.local_server, "smart_field_service", fake_service)
    monkeypatch.setattr(src.local_server, "dto", fake_dto)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    return fake_service, fake_dto


def _command_request(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"command": command, "payload": payload}


@pytest.mark.asyncio
async def test_command_rejects_missing_token():
    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.post("/api/command", json={})
        assert resp.status == 401


@pytest.mark.asyncio
async def test_command_rejects_unknown_command_and_lists_valid_ones(monkeypatch):
    _patch_command_route_deps(monkeypatch)

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("smartFields.save", {}),
            headers={"X-Session-Token": server.session_token},
        )
        assert resp.status == 400
        error = (await resp.json())["error"]
        assert "Unknown command: smartFields.save" in error
        assert "smartFields.create" in error
        assert "smartFields.update" in error
        assert "smartFields.delete" in error
        assert "defaults.save" in error
        assert "defaults.chat.save" in error
        assert "prompts.test" in error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "parser", "service_method"),
    [
        ("smartFields.create", "parse_smart_field_create", "create_smart_field"),
        ("smartFields.update", "parse_smart_field_update", "update_smart_field"),
        ("smartFields.delete", "parse_smart_field_id", "delete_smart_field"),
        ("defaults.save", "parse_generation_defaults", "save_chat_defaults"),
        ("defaults.save", "parse_generation_defaults", "save_tts_defaults"),
        ("defaults.save", "parse_generation_defaults", "save_image_defaults"),
        (
            "defaults.chat.save",
            "parse_chat_generation_settings",
            "save_chat_defaults",
        ),
        (
            "defaults.image.save",
            "parse_image_generation_settings",
            "save_image_defaults",
        ),
        (
            "defaults.tts.save",
            "parse_tts_generation_settings",
            "save_tts_defaults",
        ),
    ],
)
async def test_command_routes_parsed_payload_to_service(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    parser: str,
    service_method: str,
) -> None:
    fake_service, fake_dto = _patch_command_route_deps(monkeypatch)
    parsed = MagicMock()
    parsed.chat = parsed
    parsed.tts = parsed
    parsed.image = parsed
    getattr(fake_dto, parser).return_value = parsed
    payload = {"any": "payload"}

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(command, payload),
            headers={"X-Session-Token": server.session_token},
        )

    assert resp.status == 200
    getattr(fake_dto, parser).assert_called_once_with(payload)
    getattr(fake_service, service_method).assert_called_once_with(parsed)


@pytest.mark.asyncio
async def test_command_returns_400_on_validation_error(monkeypatch):
    fake_service, fake_dto = _patch_command_route_deps(monkeypatch)
    fake_dto.parse_smart_field_create.side_effect = ValueError("Missing promptText")

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("smartFields.create", {}),
            headers={"X-Session-Token": server.session_token},
        )
        assert resp.status == 400
        assert (await resp.json()) == {"ok": False, "error": "Missing promptText"}
        fake_service.create_smart_field.assert_not_called()


@pytest.mark.asyncio
async def test_save_settings_command_dispatch(monkeypatch):
    import src.local_server

    _, fake_dto = _patch_command_route_deps(monkeypatch)
    parsed = object()
    fake_dto.parse_settings.return_value = parsed
    save_settings = MagicMock()
    monkeypatch.setattr(
        src.local_server.settings_service, "save_settings", save_settings
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("settings.save", {"generateAtReview": True}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        fake_dto.parse_settings.assert_called_once_with({"generateAtReview": True})
        save_settings.assert_called_once_with(parsed)


@pytest.mark.asyncio
async def test_prompt_test_command_returns_ephemeral_result(monkeypatch):
    import src.local_server

    request = object()
    context = object()
    monkeypatch.setattr(
        src.local_server.dto, "parse_text_prompt_test", lambda _: request
    )
    monkeypatch.setattr(
        src.local_server, "prepare_text_prompt_test", lambda parsed: context
    )

    async def run_text_prompt_test(prepared):
        assert prepared is context
        return {"text": "A domesticated canine"}

    monkeypatch.setattr(src.local_server, "run_text_prompt_test", run_text_prompt_test)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("prompts.test", {"cardId": 99}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {
            "ok": True,
            "result": {"text": "A domesticated canine"},
        }


@pytest.mark.asyncio
async def test_image_model_suggestion_relays_the_prompt(monkeypatch):
    import src.local_server

    monkeypatch.setattr(src.local_server, "config", MagicMock(auth_token="jwt"))
    response = MagicMock()
    response.json = AsyncMock(return_value={"reason": "diagram"})
    get_api_response = AsyncMock(return_value=response)
    monkeypatch.setattr(
        src.local_server, "api", MagicMock(get_api_response=get_api_response)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(
                "prompts.suggestImageModel", {"prompt": "A labelled heart"}
            ),
            headers={"X-Session-Token": server.session_token},
        )
        body = await resp.json()

    assert body == {"ok": True, "result": {"reason": "diagram"}}
    get_api_response.assert_awaited_once_with(
        path="prompt/image-model",
        args={"prompt": "A labelled heart"},
        timeout_sec=10,
    )


@pytest.mark.asyncio
async def test_prompt_generate_command_prepares_names_and_returns_prompt(monkeypatch):
    import src.local_server
    from src.web.dto import PromptGenerateRequest

    request = PromptGenerateRequest(
        note_type_id=123,
        deck_id=1,
        target_field_name="Back",
        field_type="chat",
        generation_prompt="Write a concise definition",
    )
    monkeypatch.setattr(
        src.local_server.dto, "parse_prompt_generate", lambda _: request
    )
    monkeypatch.setattr(
        src.local_server,
        "get_note_types_with_fields",
        lambda: [(123, "Basic", ["Front", "Back"])],
    )
    monkeypatch.setattr(src.local_server, "deck_id_to_name_map", lambda: {1: "Default"})
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    response = MagicMock()
    response.json = AsyncMock(return_value={"prompt": "Define {{Front}}"})
    get_api_response = AsyncMock(return_value=response)
    monkeypatch.setattr(
        src.local_server, "api", MagicMock(get_api_response=get_api_response)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("prompts.generate", {"noteTypeId": 123}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {
            "ok": True,
            "result": {"prompt": "Define {{Front}}"},
        }
        get_api_response.assert_awaited_once_with(
            path="prompt/generate",
            args={
                "note_type": "Basic",
                "deck_name": "Default",
                "target_field": "Back",
                "field_type": "chat",
                "fields": ["Front", "Back"],
                "generation_prompt": "Write a concise definition",
            },
            timeout_sec=30,
        )


def test_prompt_generate_takes_a_deck_the_deck_list_leaves_out(monkeypatch):
    # The list has only decks without subdecks, but a card can be in any deck.
    import src.local_server
    from src.web.dto import PromptGenerateRequest

    decks = {7: "Spanish"}
    monkeypatch.setattr(src.local_server, "mw", MagicMock())
    src.local_server.mw.col.decks.name_if_exists = decks.get
    monkeypatch.setattr(
        src.local_server, "deck_id_to_name_map", lambda: {8: "Spanish::Verbs"}
    )
    monkeypatch.setattr(
        src.local_server,
        "get_note_types_with_fields",
        lambda: [(123, "Basic", ["Front", "Back"])],
    )

    def prepare(deck_id: int) -> dict[str, Any]:
        return src.local_server._prepare_prompt_generate_args(
            PromptGenerateRequest(
                note_type_id=123,
                deck_id=deck_id,  # type: ignore[arg-type]
                target_field_name="Back",
                field_type="chat",
                generation_prompt="Define it",
            )
        )

    assert prepare(7)["deck_name"] == "Spanish"
    with pytest.raises(ValueError):
        prepare(9)


@pytest.mark.parametrize("upstream_status", [400, 403, 413, 429, 500, 503])
@pytest.mark.asyncio
async def test_prompt_generate_preserves_api_errors_and_reports_only_server_failures(
    monkeypatch, caplog, upstream_status
):
    config = MockConfig()
    config.auth_token = "synthetic-auth-token"
    monkeypatch.setattr(src.api_client, "config", config)
    monkeypatch.setattr(src.api_client, "get_version", lambda: "test")
    monkeypatch.setattr(
        src.local_server,
        "get_note_types_with_fields",
        lambda: [(123, "Basic", ["Front", "Back"])],
    )
    monkeypatch.setattr(src.local_server, "deck_id_to_name_map", lambda: {1: "Default"})
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    async def reject_prompt(request):
        assert (await request.json())["target_field"] == "Back"
        return web.json_response(
            {"message": "upstream-error-sentinel", "code": "not_on_plan"},
            status=upstream_status,
        )

    upstream = web.Application()
    upstream.router.add_post("/api/prompt/generate", reject_prompt)
    server = _make_server()
    async with (
        TestServer(upstream) as backend,
        TestClient(TestServer(_make_app(server))) as client,
    ):
        monkeypatch.setattr(
            src.api_client, "get_server_url", lambda: str(backend.make_url(""))
        )
        with caplog.at_level(logging.ERROR, logger="smart_notes"):
            response = await client.post(
                "/api/command",
                json=_command_request(
                    "prompts.generate",
                    {
                        "noteTypeId": 123,
                        "deckId": 1,
                        "targetFieldName": "Back",
                        "fieldType": "chat",
                        "generationPrompt": "Define the term",
                    },
                ),
                headers={"X-Session-Token": server.session_token},
            )

        body = await response.json()
        assert body["ok"] is False
        if upstream_status < 500:
            assert response.status == upstream_status
            assert body["error"] == "upstream-error-sentinel"
            # The web shows its own message for a code it knows.
            assert body["code"] == "not_on_plan"
        else:
            assert response.status == 500
            assert body["error"] == "Something went wrong. Please try again soon."
        reports = [
            record
            for record in caplog.records
            if record.name == "smart_notes" and record.levelno >= logging.ERROR
        ]
        assert bool(reports) == (upstream_status >= 500)
        if reports:
            assert reports[0].exc_info is not None


@pytest.mark.asyncio
async def test_prompt_suggest_sends_a_sample_note_and_no_description(monkeypatch):
    import src.local_server

    monkeypatch.setattr(
        src.local_server, "config", MagicMock(auth_token="signed-in", language="de_DE")
    )
    monkeypatch.setattr(
        src.local_server,
        "get_note_types_with_fields",
        lambda: [(123, "Japanese Vocab", ["Word", "Meaning"])],
    )
    monkeypatch.setattr(src.local_server, "deck_id_to_name_map", lambda: {1: "Default"})
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    note = MagicMock()
    note.items.return_value = [("Word", "食べる" * 300), ("Meaning", "")]
    monkeypatch.setattr(
        src.local_server,
        "mw",
        MagicMock(col=MagicMock(find_notes=lambda _: [7], get_note=lambda _: note)),
    )
    response = MagicMock(json=AsyncMock(return_value={"suggestion": "Translate Word"}))
    get_api_response = AsyncMock(return_value=response)
    monkeypatch.setattr(
        src.local_server, "api", MagicMock(get_api_response=get_api_response)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(
                "prompts.suggest",
                {
                    "noteTypeId": 123,
                    "deckId": 1,
                    "targetFieldName": "Meaning",
                    "fieldType": "chat",
                },
            ),
            headers={"X-Session-Token": server.session_token},
        )
        assert (await resp.json())["result"] == {"suggestion": "Translate Word"}

    args = get_api_response.call_args.kwargs["args"]
    assert "generation_prompt" not in args
    assert args["target_field"] == "Meaning"
    assert args["sample_note"] == {"Word": ("食べる" * 300)[:500], "Meaning": ""}
    assert args["language"] == "de_DE"


@pytest.mark.asyncio
async def test_send_feedback_command_posts_plugin_context(monkeypatch):
    import src.local_server

    monkeypatch.setattr(
        src.local_server.dto,
        "parse_feedback_message",
        lambda _: "Please add a shortcut",
    )
    monkeypatch.setattr(src.local_server, "config", MagicMock(auth_token="signed-in"))
    monkeypatch.setattr(src.local_server, "get_version", lambda: "2.23.9")
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    get_api_response = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(
        src.local_server, "api", MagicMock(get_api_response=get_api_response)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(
                "support.sendFeedback", {"message": "anything", "kind": "feature"}
            ),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        get_api_response.assert_awaited_once_with(
            path="feedback",
            args={
                "message": "Please add a shortcut",
                "version": "2.23.9",
                "platform": src.local_server.sys.platform,
                "kind": "feature",
            },
        )


@pytest.mark.asyncio
async def test_send_feedback_command_requires_authentication(monkeypatch):
    import src.local_server

    monkeypatch.setattr(
        src.local_server.dto, "parse_feedback_message", lambda _: "Please help"
    )
    monkeypatch.setattr(src.local_server, "config", MagicMock(auth_token=None))
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    get_api_response = AsyncMock()
    monkeypatch.setattr(
        src.local_server, "api", MagicMock(get_api_response=get_api_response)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("support.sendFeedback", {"message": "Please help"}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 400
        assert (await resp.json()) == {
            "ok": False,
            "error": "You must be signed in to send feedback",
        }
        get_api_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_logout_command_clears_auth_and_refreshes_state(monkeypatch):
    import src.local_server

    logout = MagicMock()
    parse_auth_logout = MagicMock()
    monkeypatch.setattr(src.local_server.auth_service, "logout", logout)
    monkeypatch.setattr(src.local_server.dto, "parse_auth_logout", parse_auth_logout)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("auth.logout", {}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        parse_auth_logout.assert_called_once_with({})
        logout.assert_called_once_with()


@pytest.mark.asyncio
async def test_exchange_auth_code_command_stores_token_and_refreshes_state(monkeypatch):
    import src.local_server

    exchange_auth_code = AsyncMock(return_value="abc.def.ghi")
    fake_config = MagicMock(auth_token=None)
    fake_sentry = MagicMock()
    fake_app_state = MagicMock()
    monkeypatch.setattr(
        src.local_server.auth_service, "exchange_auth_code", exchange_auth_code
    )
    monkeypatch.setattr(src.local_server, "config", fake_config)
    monkeypatch.setattr(src.local_server, "sentry", fake_sentry)
    monkeypatch.setattr(src.local_server, "app_state", fake_app_state)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("auth.exchangeCode", {"code": " abc123 "}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        exchange_auth_code.assert_awaited_once_with("ABC123")
        assert fake_config.auth_token == "abc.def.ghi"
        fake_sentry.set_user.assert_called_once_with()
        fake_app_state.update_account_state.assert_called_once_with()


def _patch_connect_gif_deps(monkeypatch, *, auth_token, exchange):
    import src.local_server

    fake_config = MagicMock(auth_token=auth_token)
    monkeypatch.setattr(src.local_server.auth_service, "exchange_auth_code", exchange)
    monkeypatch.setattr(src.local_server, "config", fake_config)
    monkeypatch.setattr(src.local_server, "sentry", None)
    monkeypatch.setattr(src.local_server, "app_state", MagicMock())
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    return fake_config


@pytest.mark.asyncio
async def test_connect_gif_signs_in_a_signed_out_addon(monkeypatch):
    exchange = AsyncMock(return_value="abc.def.ghi")
    fake_config = _patch_connect_gif_deps(
        monkeypatch, auth_token=None, exchange=exchange
    )

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/connect.gif?code=abc123")

        assert resp.status == 200
        assert resp.content_type == "image/gif"
        assert (await resp.read()).startswith(b"GIF89a")
        exchange.assert_awaited_once_with("ABC123")
        assert fake_config.auth_token == "abc.def.ghi"


@pytest.mark.asyncio
async def test_connect_gif_never_switches_a_signed_in_addon(monkeypatch):
    exchange = AsyncMock(return_value="attacker.jwt")
    fake_config = _patch_connect_gif_deps(
        monkeypatch, auth_token="user.jwt", exchange=exchange
    )

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/connect.gif?code=ABC123")

        assert resp.status == 409
        exchange.assert_not_awaited()
        assert fake_config.auth_token == "user.jwt"


@pytest.mark.asyncio
async def test_connect_gif_fails_the_image_when_the_code_is_rejected(monkeypatch):
    exchange = AsyncMock(side_effect=ValueError("That code is invalid"))
    fake_config = _patch_connect_gif_deps(
        monkeypatch, auth_token=None, exchange=exchange
    )

    async with TestClient(TestServer(_make_app())) as client:
        resp = await client.get("/connect.gif?code=ABC123")

        assert resp.status == 400
        assert fake_config.auth_token is None


@pytest.mark.asyncio
async def test_refresh_account_command_fetches_account_state(monkeypatch):
    import src.local_server

    refresh_account = MagicMock()
    parse_account_refresh = MagicMock()
    monkeypatch.setattr(
        src.local_server.auth_service, "refresh_account", refresh_account
    )
    monkeypatch.setattr(
        src.local_server.dto, "parse_account_refresh", parse_account_refresh
    )
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("account.refresh", {}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        parse_account_refresh.assert_called_once_with({})
        refresh_account.assert_called_once_with()


@pytest.mark.asyncio
async def test_image_test_command_returns_ephemeral_result(monkeypatch):
    import src.local_server

    request = object()
    context = object()
    monkeypatch.setattr(
        src.local_server.dto, "parse_image_prompt_test", lambda _: request
    )
    monkeypatch.setattr(
        src.local_server, "prepare_image_prompt_test", lambda parsed: context
    )

    async def run_image_prompt_test(prepared):
        assert prepared is context
        return {"dataUrl": "data:image/png;base64,aW1hZ2U="}

    monkeypatch.setattr(
        src.local_server, "run_image_prompt_test", run_image_prompt_test
    )
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("images.test", {"cardId": 99}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json())["result"]["dataUrl"].startswith("data:image/")


@pytest.mark.asyncio
async def test_open_browser_command_dispatch(monkeypatch):
    import src.local_server

    _, fake_dto = _patch_command_route_deps(monkeypatch)
    fake_dto.parse_ui_open_browser.return_value = None
    open_anki_browser = MagicMock()
    monkeypatch.setattr(src.local_server, "open_anki_browser", open_anki_browser)
    track_event = MagicMock()
    monkeypatch.setattr(src.local_server, "track_event", track_event)

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request("ui.openBrowser", {}),
            headers={"X-Session-Token": server.session_token},
        )

        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
        fake_dto.parse_ui_open_browser.assert_called_once_with({})
        open_anki_browser.assert_called_once_with()
        track_event.assert_called_once_with(
            "ui_view", {"surface": "browser", "source": "other"}
        )


@pytest.fixture
def real_collection(monkeypatch, tmp_path):
    """A real Anki collection behind the notes service, with commands run inline."""
    from anki.collection import Collection

    import src.services.notes_service

    col = Collection(str(tmp_path / "collection.anki2"))
    monkeypatch.setattr(
        src.services.notes_service, "mw", types.SimpleNamespace(col=col)
    )
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    yield col
    col.close()


async def _post_command(command: str, payload: dict[str, Any]):
    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(command, payload),
            headers={"X-Session-Token": server.session_token},
        )
        return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_notes_search_pages_through_matches_in_order(real_collection):
    col = real_collection
    basic = col.models.by_name("Basic")
    for i in range(60):
        note = col.new_note(basic)
        note["Front"] = f"word {i}"
        note.tags = ["vocab"]
        col.add_note(note, col.decks.id("Default"))
    cloze = col.new_note(col.models.by_name("Cloze"))
    cloze["Text"] = "{{c1::cat}}"
    col.add_note(cloze, col.decks.id("Default"))
    query = f"mid:{basic['id']}"

    # 50 when the caller doesn't say, and as many as it asks for when it does.
    status, body = await _post_command("notes.search", {"query": query})
    assert status == 200
    assert len(body["result"]["notes"]) == 50
    _, body = await _post_command("notes.search", {"query": query, "limit": 1000})
    result = body["result"]
    assert result["total"] == 60
    every = [note["id"] for note in result["notes"]]
    assert len(set(every)) == 60
    note = result["notes"][0]
    assert note["noteTypeId"] == basic["id"]
    assert set(note["fields"]) == {"Front", "Back"}
    assert note["fields"]["Front"].startswith("word ")
    assert note["tags"] == ["vocab"]

    # Pages of 25 add up to every match exactly once, in the same order.
    pages = []
    for offset in (0, 25, 50):
        _, body = await _post_command(
            "notes.search", {"query": query, "limit": 25, "offset": offset}
        )
        assert body["result"]["total"] == 60
        pages += [note["id"] for note in body["result"]["notes"]]
    assert pages == every


@pytest.mark.asyncio
async def test_notes_search_says_which_cards_are_suspended(real_collection):
    col = real_collection
    note = col.new_note(col.models.by_name("Basic (and reversed card)"))
    note["Front"] = "慣れる"
    note["Back"] = "to get used to"
    col.add_note(note, col.decks.id("Default"))
    col.sched.suspend_cards([note.cards()[1].id])

    _, body = await _post_command("notes.search", {"query": "慣れる"})

    assert body["result"]["notes"][0]["cards"] == [
        {"cardType": "Card 1", "suspended": False},
        {"cardType": "Card 2", "suspended": True},
    ]


@pytest.mark.asyncio
async def test_notes_search_rejects_an_invalid_anki_search(real_collection):
    status, body = await _post_command("notes.search", {"query": "(", "limit": 5})

    assert status == 400
    assert body["ok"] is False
    assert body["error"]


@pytest.mark.asyncio
async def test_note_types_describe_returns_schemas_and_note_counts(real_collection):
    col = real_collection
    basic = col.models.by_name("Basic")
    note = col.new_note(basic)
    note["Front"] = "dog"
    col.add_note(note, col.decks.id("Default"))

    _, body = await _post_command("noteTypes.describe", {})
    described = {nt["name"]: nt for nt in body["result"]["noteTypes"]}
    assert {"Basic", "Cloze"} <= set(described)
    assert described["Basic"]["fields"] == ["Front", "Back"]
    assert described["Basic"]["noteCount"] == 1
    assert described["Cloze"]["noteCount"] == 0
    [template] = described["Basic"]["templates"]
    assert "{{Front}}" in template["front"]
    assert "{{Back}}" in template["back"]
    assert described["Basic"]["css"]

    status, body = await _post_command(
        "noteTypes.describe", {"noteTypeIds": [basic["id"]]}
    )
    assert status == 200
    assert [nt["id"] for nt in body["result"]["noteTypes"]] == [basic["id"]]


@pytest.mark.asyncio
async def test_deck_card_counts_counts_a_note_types_cards_by_their_own_deck(
    real_collection,
):
    col = real_collection
    reversed_type = col.models.by_name("Basic (and reversed card)")
    vocab = col.decks.id("Vocab")
    other = col.decks.id("Other")
    for front in ("dog", "cat"):
        note = col.new_note(reversed_type)
        note["Front"] = front
        note["Back"] = front.upper()
        col.add_note(note, vocab)
    # One card moved out: each card counts in the deck it's in.
    moved = col.get_note(col.find_notes("cat")[0]).cards()[1]
    col.set_deck([moved.id], other)
    # Another note type's cards don't count.
    basic = col.new_note(col.models.by_name("Basic"))
    basic["Front"] = "fish"
    col.add_note(basic, other)

    _, body = await _post_command(
        "noteTypes.deckCardCounts", {"noteTypeId": reversed_type["id"]}
    )

    assert body["result"] == {"counts": {str(vocab): 3, str(other): 1}}


def test_server_falls_back_to_the_next_port_when_the_first_is_taken(monkeypatch):
    import socket
    import urllib.request

    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    monkeypatch.setattr(
        src.local_server, "LOCAL_SERVER_PORTS", (taken.getsockname()[1], free)
    )

    server = _make_server()
    server.start()
    try:
        assert server.port == free
        with urllib.request.urlopen(f"http://127.0.0.1:{free}/ping") as resp:
            assert json.load(resp)["app"] == "smart-notes"
    finally:
        server.stop()
        taken.close()


def test_open_windows_hear_of_an_addon_update_before_the_server_stops(monkeypatch):
    import http.client
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(src.local_server, "LOCAL_SERVER_PORTS", (port,))
    monkeypatch.setattr(
        src.local_server.LocalServer, "_send_state", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        src.local_server.tutor_target_service, "current_target_event", {}
    )

    # Another test's selection would otherwise be replayed on connect.
    src.local_server.event_bus.clear_retained()

    server = _make_server()
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", f"/api/events?token={server.session_token}")
        stream = connection.getresponse()

        def next_event() -> str:
            while not (line := stream.readline()).startswith(b"event:"):
                pass
            return line.decode()

        # The stream is open once its first event arrives.
        assert next_event() == "event: anki.activeTargetChanged\n"
        server.announce_addon_update()

        assert next_event() == "event: anki.addonUpdated\n"
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_bind_failure_reports_who_holds_each_port_on_windows(monkeypatch):
    netstat = (
        "  TCP    127.0.0.1:24766        0.0.0.0:0              LISTENING       4321\n"
        "  TCP    127.0.0.1:53001        127.0.0.1:24766        ESTABLISHED     99\n"
        "  TCP    127.0.0.1:8766         0.0.0.0:0              LISTENING       555\n"
    )

    def run(args, **kwargs):
        if args[0] == "netstat":
            return types.SimpleNamespace(stdout=netstat)
        pid = args[2].split()[-1]
        image = {"4321": "Anki.exe", "555": "node.exe"}[pid]
        return types.SimpleNamespace(
            stdout=f'"{image}","{pid}","Console","1","1 K"\r\n'
        )

    def refuse_ping(*args, **kwargs):
        raise aiohttp.ClientConnectionError()

    error_logs = []
    monkeypatch.setattr(src.local_server.aiohttp, "request", refuse_ping)
    monkeypatch.setattr(src.local_server.sys, "platform", "win32")
    monkeypatch.setattr(src.local_server.subprocess, "run", run)
    monkeypatch.setattr(
        src.local_server.logger,
        "error",
        lambda msg, *args: error_logs.append(msg % args),
    )

    in_use = OSError(10048, "only one usage of each socket address")
    await _make_server()._report_bind_failure({24766: in_use, 8766: in_use})

    assert len(error_logs) == 1
    assert "LISTENING pid 4321 Anki.exe" in error_logs[0]
    assert "LISTENING pid 555 node.exe" in error_logs[0]
    assert "ESTABLISHED pid 99" not in error_logs[0]


# -- Window load recording --


@pytest.mark.asyncio
async def test_window_load_records_app_requests_until_the_event_stream_opens(
    monkeypatch, tmp_path
):
    import src.local_server

    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index.js").write_text("console.log(1)")
    monkeypatch.setattr(src.local_server.web_loader, "serving_dir", tmp_path)
    server = _make_server()

    async def no_snapshot(response):
        pass

    monkeypatch.setattr(server, "_send_state", no_snapshot)
    # A file whose response never comes, as when opening it blocks
    answer_stuck_file = asyncio.Event()
    serve_file = server._handle_app_file

    async def serve_or_hang(request):
        if request.match_info["path"] == "assets/stuck.js":
            await answer_stuck_file.wait()
        return await serve_file(request)

    monkeypatch.setattr(server, "_handle_app_file", serve_or_hang)
    load = server.watch_window_load()

    async with TestClient(TestServer(server._build_app())) as client:
        await client.get(f"/app?token={server.session_token}&surface=main")
        await client.get("/app/assets/index.js")
        await client.get("/app/assets/missing.js")
        stuck = asyncio.create_task(client.get("/app/assets/stuck.js"))

        async def stuck_arrived():
            while len(load.app_requests) < 4:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(stuck_arrived(), timeout=5)
        while_stuck = [str(app_request) for app_request in load.app_requests]
        answer_stuck_file.set()
        await stuck
        assert not load.connected

        events = await client.get(f"/api/events?token={server.session_token}")
        assert events.status == 200
        events.close()
        await client.get("/app/assets/index.js")

    assert load.connected
    assert while_stuck == [
        "/app?surface=main 200",
        "/app/assets/index.js 200",
        "/app/assets/missing.js 404",
        "/app/assets/stuck.js unanswered",
    ]
    assert [str(app_request) for app_request in load.app_requests] == [
        *while_stuck[:3],
        "/app/assets/stuck.js 404",
    ]


# -- bind failure --


async def _other_program_ping(request):
    return web.json_response({"ok": True, "name": "other-addon"})


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["smart-notes", "other"])
async def test_bind_failure_is_reported_unless_smart_notes_holds_the_port(
    monkeypatch, caplog, holder
):
    if holder == "smart-notes":
        holder_app = _make_app()
    else:
        holder_app = web.Application()
        holder_app.router.add_get("/ping", _other_program_ping)

    async with TestServer(holder_app, host="127.0.0.1") as holder_server:
        monkeypatch.setattr(
            src.local_server, "LOCAL_SERVER_PORTS", (holder_server.port,)
        )
        server = _make_server()
        bind_errors = await server._start_server()
        with caplog.at_level(logging.INFO, logger="smart_notes"):
            await server._report_bind_failure(bind_errors)
        await server._runner.cleanup()

    assert server.port is None
    assert server.held_by_other_smart_notes == (holder == "smart-notes")
    [record] = [r for r in caplog.records if "failed to bind" in r.getMessage()]
    expected_level = logging.INFO if holder == "smart-notes" else logging.ERROR
    assert record.levelno == expected_level


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "status", "expected_session_id", "expected_events"),
    [
        (1795014265969, 200, 1795014265969, ["smart_notes_window_opened"]),
        (None, 200, None, ["smart_notes_window_opened"]),
        ("1795014265969", 400, None, []),
    ],
)
async def test_window_opened_command_attaches_the_window_session(
    monkeypatch: pytest.MonkeyPatch,
    session_id: object,
    status: int,
    expected_session_id: int | None,
    expected_events: list[str],
) -> None:
    import src.local_server

    monkeypatch.setattr(src.api_client.api, "amplitude_session_id", None)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    tracked_events: list[str] = []
    monkeypatch.setattr(
        src.local_server, "track_event", lambda event, *_: tracked_events.append(event)
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(
                "ui.windowOpened", {"amplitudeSessionId": session_id}
            ),
            headers={"X-Session-Token": server.session_token},
        )

    assert resp.status == status
    assert src.api_client.api.amplitude_session_id == expected_session_id
    assert tracked_events == expected_events


def _unreachable_server_url() -> str:
    # A port that was just free: connecting to it is refused.
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.mark.parametrize(
    ("command", "payload"),
    [
        ("reviewClaim.get", {}),
        ("auth.exchangeCode", {"code": "ABC123"}),
    ],
)
@pytest.mark.asyncio
async def test_command_shows_unreachable_server_as_connection_problem(
    monkeypatch, caplog, command, payload
):
    import src.services.auth_service

    config = MockConfig()
    config.auth_token = "synthetic-auth-token"
    monkeypatch.setattr(src.api_client, "config", config)
    monkeypatch.setattr(src.review_claim, "config", config)
    monkeypatch.setattr(src.api_client, "get_version", lambda: "test")
    url = _unreachable_server_url()
    monkeypatch.setattr(src.api_client, "get_server_url", lambda: url)
    monkeypatch.setattr(src.services.auth_service, "get_server_url", lambda: url)

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        with caplog.at_level(logging.INFO, logger="smart_notes"):
            resp = await client.post(
                "/api/command",
                json=_command_request(command, payload),
                headers={"X-Session-Token": server.session_token},
            )
            body = await resp.json()

    assert resp.status == 503
    assert body == {
        "ok": False,
        "error": src.api_client.NETWORK_ERROR_MESSAGE,
        "code": "unreachable",
    }
    assert config.auth_token == "synthetic-auth-token"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_review_claim_get_signed_out_hides_offer_without_calling_server(
    monkeypatch, caplog
):
    config = MockConfig()
    config.auth_token = ""
    monkeypatch.setattr(src.api_client, "config", config)
    monkeypatch.setattr(src.review_claim, "config", config)
    url = _unreachable_server_url()
    monkeypatch.setattr(src.api_client, "get_server_url", lambda: url)

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        with caplog.at_level(logging.INFO, logger="smart_notes"):
            resp = await client.post(
                "/api/command",
                json=_command_request("reviewClaim.get", {}),
                headers={"X-Session-Token": server.session_token},
            )
            body = await resp.json()

    assert resp.status == 200
    assert body == {"ok": True, "result": {"state": "unavailable"}}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_prompt_suggest_out_of_credits_refreshes_account_without_reporting(
    monkeypatch, caplog
):
    config = MockConfig()
    config.auth_token = "synthetic-auth-token"
    monkeypatch.setattr(src.api_client, "config", config)
    monkeypatch.setattr(src.local_server, "config", config)
    monkeypatch.setattr(src.api_client, "get_version", lambda: "test")
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    monkeypatch.setattr(src.local_server, "_prepare_prompt_suggest_args", lambda _: {})
    refreshes: list[None] = []
    monkeypatch.setattr(
        src.generation_access,
        "refresh_account_after_generation_rejected",
        lambda: refreshes.append(None),
    )

    async def out_of_credits(_request):
        return web.json_response({"error": "out_of_credits"}, status=402)

    upstream = web.Application()
    upstream.router.add_post("/api/prompt/suggest", out_of_credits)
    server = _make_server()
    async with (
        TestServer(upstream) as backend,
        TestClient(TestServer(_make_app(server))) as client,
    ):
        monkeypatch.setattr(
            src.api_client, "get_server_url", lambda: str(backend.make_url(""))
        )
        with caplog.at_level(logging.INFO, logger="smart_notes"):
            resp = await client.post(
                "/api/command",
                json=_command_request(
                    "prompts.suggest",
                    {
                        "noteTypeId": 123,
                        "deckId": 1,
                        "targetFieldName": "Back",
                        "fieldType": "chat",
                    },
                ),
                headers={"X-Session-Token": server.session_token},
            )
            body = await resp.json()

    assert resp.status == 402
    # The code is what the web shows its own message for.
    assert body == {
        "ok": False,
        "error": src.local_server.OUT_OF_CREDITS_MESSAGE,
        "code": "out_of_credits",
    }
    assert len(refreshes) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_tutor_out_of_credits_refreshes_the_account_without_opening_smart_notes(
    monkeypatch,
):
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())
    refreshes: list[str] = []
    monkeypatch.setattr(
        src.generation_access,
        "refresh_account_quietly",
        lambda: refreshes.append("quiet"),
    )
    monkeypatch.setattr(
        src.generation_access,
        "refresh_account_after_generation_rejected",
        lambda: refreshes.append("opens Smart Notes"),
    )
    monkeypatch.setattr(
        src.local_server.tutor_target_service,
        "regenerate_fields",
        AsyncMock(side_effect=src.api_client.OutOfCreditsError()),
    )

    server = _make_server()
    async with TestClient(TestServer(_make_app(server))) as client:
        resp = await client.post(
            "/api/command",
            json=_command_request(
                "tutor.regenerateFields", {"target": None, "fieldNames": ["Image"]}
            ),
            headers={"X-Session-Token": server.session_token},
        )
        body = await resp.json()

    assert resp.status == 402
    assert body["code"] == "out_of_credits"
    # The tutor shows the block itself, so the main window stays shut.
    assert refreshes == ["quiet"]


@pytest.mark.asyncio
async def test_anki_history_reads_the_open_profile_and_every_other(
    monkeypatch, tmp_path
):
    from anki.collection import Collection

    def collection(name: str, review_id: int, usn: int) -> Collection:
        (tmp_path / name).mkdir()
        col = Collection(str(tmp_path / name / "collection.anki2"))
        col.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
            " values (?, 1, ?, 3, 1, 0, 2500, 6000, 1)",
            review_id,
            usn,
        )
        return col

    collection("Old", 1_000, -1).close()
    # The open profile stays open, as Anki holds it.
    open_col = collection("Main", 5_000, 3)
    pm = types.SimpleNamespace(
        base=str(tmp_path),
        name="Main",
        profiles=lambda: ["Main", "Old", "Missing"],
        sync_auth=lambda: object(),
    )
    fake_mw = types.SimpleNamespace(pm=pm, col=open_col)
    monkeypatch.setattr(src.local_server, "mw", fake_mw)
    monkeypatch.setattr(src.services.anki_history_service, "mw", fake_mw)
    monkeypatch.setattr(src.local_server, "_run_on_main_sync", lambda fn: fn())

    status, body = await _post_command("anki.history", {})
    open_col.close()

    assert status == 200
    assert body["result"] == {
        "profiles": 2,
        "firstReviewAt": 1_000,
        "firstSyncedReviewAt": 5_000,
        "syncSignedIn": True,
    }


def _start_server_on_free_port(monkeypatch):
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(src.local_server, "LOCAL_SERVER_PORTS", (port,))
    server = _make_server()
    server.start()
    assert server.port == port
    return server


def _open_event_stream(server):
    import socket

    stream = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    stream.sendall(
        f"GET /api/events?token={server.session_token} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{server.port}\r\n\r\n".encode()
    )
    assert stream.recv(4096).startswith(b"HTTP/1.1 200")
    return stream


def test_stop_returns_promptly_with_an_open_event_stream(monkeypatch):
    import threading
    import time

    # The main thread is stuck in stop(), so the stream's state snapshot
    # never gets its main-thread hop.
    main_thread_free = threading.Event()

    def blocked_main_thread(fn):
        main_thread_free.wait(10)
        raise RuntimeError("main thread was busy")

    monkeypatch.setattr(src.local_server, "_run_on_main_sync", blocked_main_thread)
    server = _start_server_on_free_port(monkeypatch)
    stream = _open_event_stream(server)
    try:
        started = time.monotonic()
        server.stop()
        assert time.monotonic() - started < 3
    finally:
        main_thread_free.set()
        stream.close()


def test_stop_logs_and_returns_when_shutdown_times_out(monkeypatch, caplog):
    import threading

    monkeypatch.setattr(src.local_server, "STOP_TIMEOUT_SECONDS", 0.2)
    server = _start_server_on_free_port(monkeypatch)
    loop_free = threading.Event()
    server._loop.call_soon_threadsafe(loop_free.wait, 10)
    try:
        with caplog.at_level(logging.WARNING, logger=src.local_server.logger.name):
            server.stop()
        assert "didn't shut down within 0.2s" in caplog.text
    finally:
        loop_free.set()
