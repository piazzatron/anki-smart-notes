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
from dataclasses import dataclass
from typing import Any, Optional
from uuid import uuid4

from anki.decks import DeckId
from anki.notes import NoteId
from aqt.qt import QTimer

from .api_client import api
from .feature_flags import flags
from .logger import logger
from .models.smart_fields import (
    ChatSmartFieldSettings,
    SmartFieldSettings,
    TTSSmartFieldSettings,
)
from .prompt_helpers import html_to_text
from .sentry import run_async_in_background_with_sentry
from .ui.generate_affordances import (
    fillable_smart_fields,
    regenerable_smart_fields,
    selected_notes,
)
from .web_app import open_window

# A batch waits at most this long for the server before running anyway.
CHECK_TIMEOUT_SEC = 5
# And this long for the surface it opens to report it's showing.
SHOWN_TIMEOUT_MS = 15_000


@dataclass
class _Waiting:
    """The batch waiting on the web app: its check's id, what runs it, and
    whether its surface has reported showing (`batch.shown`)."""

    check_id: str
    run: Callable[[], None]
    shown: bool = False


_waiting: Optional[_Waiting] = None


def check_batch(
    did_map: dict[NoteId, DeckId],
    overwrite_fields: bool,
    run: Callable[[], None],
) -> None:
    """Runs a Browser batch, first asking the server about it while the
    `batch_check` flag is on. The add-on only says what the batch would
    generate; the server decides whether anything is shown. An answer that names
    a surface opens it with a `checkId`, and the batch waits for the web app's
    `batch.answer`. Any other answer, or none, runs it as before, and so does a
    surface that doesn't report showing in time."""
    if not flags.batch_check:
        run()
        return

    async def ask_server() -> Any:
        try:
            response = await api.get_api_response(
                "batch/check",
                {
                    "notes": len(did_map),
                    "groups": batch_groups(did_map, overwrite_fields),
                },
                timeout_sec=CHECK_TIMEOUT_SEC,
            )
            return await response.json()
        except Exception as e:
            # Whatever went wrong, the batch runs as it would without the check.
            logger.info(f"Batch check failed, running the batch: {type(e).__name__}")
            logger.debug(f"Batch check failure: {e}")
            return None

    def on_answer(answer: Any) -> None:
        global _waiting
        surface = answer.get("surface") if isinstance(answer, dict) else None
        if not isinstance(surface, str):
            # A failed check (answer None) has already logged why.
            if answer is not None:
                logger.info("Batch check: the server let the batch run")
            run()
            return

        if _waiting is not None:
            logger.info("Batch check: a newer batch replaces the one waiting")
        check_id = uuid4().hex
        _waiting = _Waiting(check_id, run)
        logger.info(f"Batch check: holding the batch for the {surface} surface")
        params = answer.get("params")
        params = params if isinstance(params, dict) else {}
        open_window(surface, {**params, "checkId": check_id})
        # A web build without the surface, or a window that never loads, would
        # leave the batch waiting for an answer that never comes.
        QTimer.singleShot(SHOWN_TIMEOUT_MS, lambda: _run_unless_shown(check_id))

    run_async_in_background_with_sentry(ask_server, on_answer)


def forget_waiting_batch() -> None:
    """Drops the waiting batch when its profile closes: it belongs to that
    profile's collection and Browser."""
    global _waiting
    _waiting = None


def batch_check_shown(check_id: str) -> None:
    """The surface holding a batch is showing, so the batch waits for its answer."""
    if _waiting is not None and _waiting.check_id == check_id:
        _waiting.shown = True


def answer_batch_check(check_id: str, run: bool) -> None:
    """The web app's go or stop for the waiting batch. A batch that gets no
    answer once its surface is showing (its window closed, or a newer batch's
    check replaced it) never runs."""
    global _waiting
    if _waiting is None or _waiting.check_id != check_id:
        logger.info("Batch check: ignoring an answer for a batch that isn't waiting")
        return

    run_batch = _waiting.run
    _waiting = None
    logger.info(f"Batch check: the web app answered {'run' if run else 'stop'}")
    if run:
        run_batch()


def _run_unless_shown(check_id: str) -> None:
    global _waiting
    if _waiting is None or _waiting.check_id != check_id or _waiting.shown:
        return

    run_batch = _waiting.run
    _waiting = None
    logger.info("Batch check: the surface didn't report showing, running the batch")
    run_batch()


def batch_groups(
    did_map: dict[NoteId, DeckId], overwrite_fields: bool
) -> list[dict[str, Any]]:
    """What a batch would generate: how many Smart Fields would run, grouped by
    type and generation settings, as the Browser banner counts them. A voice
    group also carries the characters of the sources it can read now (`chars`),
    and how many of its sources the batch generates first (`generatedSources`),
    whose text isn't known yet."""
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for values, smart_fields in selected_notes(did_map):
        runs = (
            regenerable_smart_fields(values, smart_fields)
            if overwrite_fields
            else fillable_smart_fields(values, smart_fields, include_manual=False)
        )

        for smart_field in smart_fields:
            if smart_field.target_field_name.lower() not in runs:
                continue
            settings = smart_field.settings
            group = _group(settings)
            entry = groups.setdefault(tuple(group.values()), {**group, "count": 0})
            entry["count"] += 1
            if isinstance(settings, TTSSmartFieldSettings):
                source = settings.source_field_name.lower()
                if source in runs:
                    entry["generatedSources"] = entry.get("generatedSources", 0) + 1
                else:
                    entry["chars"] = entry.get("chars", 0) + len(
                        html_to_text(values.get(source, ""))
                    )

    return list(groups.values())


def _group(settings: SmartFieldSettings) -> dict[str, Any]:
    if isinstance(settings, ChatSmartFieldSettings):
        return {
            "type": "chat",
            "provider": settings.provider,
            "model": settings.model,
            "reasoningLevel": settings.reasoning_level,
            "webSearch": settings.web_search_enabled,
        }
    if isinstance(settings, TTSSmartFieldSettings):
        return {
            "type": "tts",
            "provider": settings.provider,
            "model": settings.model,
            "voice": settings.voice_id,
        }
    return {
        "type": "image",
        "provider": settings.provider,
        "model": settings.model,
        "imageStyle": settings.image_style,
    }
