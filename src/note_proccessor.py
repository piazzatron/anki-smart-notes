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
import contextlib
import functools
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Optional

import aiohttp
from anki.cards import Card, CardId
from anki.decks import DeckId
from anki.errors import NotFoundError
from anki.notes import Note, NoteId
from aqt import mw

from .api_client import (
    NETWORK_ERROR_MESSAGE,
    NETWORK_ERRORS,
    DailyCardLimitError,
    OutOfCreditsError,
    ServerError,
    UserDisplayableError,
)
from .app_state import has_legacy_openai_access, is_capacity_remaining
from .batch_check import check_batch
from .config import Config, bump_usage_counter
from .constants import STANDARD_BATCH_LIMIT
from .dag import generate_fields_dag
from .field_resolver import FieldResolver
from .generation_access import (
    ensure_generation_available,
    ensure_paid_feature_available,
    open_daily_limit_upgrade_ui,
    open_generation_blocked_ui,
    refresh_account_after_generation_rejected,
    refresh_account_if_trial_ended,
)
from .generation_events import (
    SkipReason,
    editor_surface,
    failure_reason,
    track_failed,
    track_reason_counts,
    track_skipped,
)
from .logger import logger
from .models import GenerationSurface
from .nodes import FieldNode
from .sentry import run_async_in_background_with_sentry
from .services.smart_field_service import smart_field_service
from .ui.i18n import native_action_text
from .ui.ui_utils import redraw_reviewer_if_showing, show_message_box
from .utils import run_on_main
from .utils.notes_utils import get_note_type_id, note_decks

# OPEN_AI rate limits
OPEN_AI_MODEL_REQ_PER_MIN = 500


# Cancellation architecture:
#
# Each operation that shows a progress dialog (a browser batch, or a single card with
# show_progress) creates its own threading.Event and passes it down to process_note.
# It is checked between DAG levels of every note the operation processes, and between
# batches of a multi-card operation. Once set, no new work starts for that operation.
# Background generation (review-time, add-time) passes no event: it has no dialog to cancel,
# and must not be stopped by another operation's cancel.
#
# _check_cancel() is the central detection point: it polls mw.progress.want_cancel(),
# and when the user clicks X it sets the operation's event AND immediately calls
# mw.progress.finish() to dismiss the dialog. (finish() is idempotent in Anki —
# it uses an internal _levels counter clamped to 0, so extra calls are safe.)
#
# For single-card operations, the event loop can be blocked inside asyncio.gather()
# waiting on API calls. A concurrent _poll_cancel() coroutine runs alongside the
# gather, checking for cancel every 0.5s so the dialog dismisses promptly even
# mid-request.


@dataclass
class BatchResult:
    """How a Browser batch ended: its notes by outcome, and whether it was
    cancelled or stopped by running out of credits."""

    updated: list[Note]
    failed: list[Note]
    skipped: list[Note]
    total: int
    cancelled: bool
    out_of_credits: bool = False


def _save_generated_field(note: Note, field: str) -> None:
    """Saves a generated field as its own undo step, into the note as the collection
    holds it now: the user, a sync or another add-on may have edited its other fields
    while the field generated. Anki folds an update of a note into the undo step before
    it when that was an update of the same note, so each save goes under a named step
    of its own. Skips a note deleted meanwhile (in the Browser, by an undo or a sync)."""
    if not mw or not mw.col:
        return
    try:
        saved = mw.col.get_note(note.id)
    except NotFoundError:
        logger.info(f"Note {note.id} was deleted while {field} generated, not saving")
        return
    saved[field] = note[field]
    undo_entry = mw.col.add_custom_undo_entry(
        native_action_text("generate_smart_field")
    )
    mw.col.update_note(saved)
    mw.col.merge_undo_entries(undo_entry)


class NoteProcessor:
    def __init__(self, field_resolver: FieldResolver, config: Config):
        self.field_resolver = field_resolver
        self.config = config
        self.batch_in_progress = False
        # Told, on the main thread, which fields a single note's generation filled.
        self.on_fields_generated: Optional[Callable[[Note, list[str]], None]] = None

    def process_cards_with_progress(
        self,
        card_ids: Sequence[CardId],
        on_success: Optional[Callable[[BatchResult], None]],
        overwrite_fields: bool = False,
    ) -> None:
        """Processes notes in the background with a progress bar. process_note saves each generated field as it arrives."""

        if not mw or not mw.col:
            return

        if self.batch_in_progress:
            logger.info("A batch is already in progress.")
            return

        if not ensure_paid_feature_available("batch", "browser_batch"):
            return

        bump_usage_counter()
        did_map = note_decks(card_ids)

        if not self._assert_valid_app_mode():
            return

        check_batch(
            did_map,
            overwrite_fields,
            lambda: self._run_batch(did_map, on_success, overwrite_fields),
        )

    def _run_batch(
        self,
        did_map: dict[NoteId, DeckId],
        on_success: Optional[Callable[[BatchResult], None]],
        overwrite_fields: bool,
    ) -> None:
        # The batch check can hold a batch while another one starts.
        if not mw or not mw.col or self.batch_in_progress:
            logger.info(
                "A held batch didn't run: no collection, or another batch is running"
            )
            return

        note_ids = list(did_map)
        logger.debug("Processing notes...")

        self.batch_in_progress = True
        cancel = threading.Event()
        # Each skipped note's reasons and each failed note's network reason, sent
        # as one event per reason when the batch ends
        skip_reasons: list[SkipReason] = []
        fail_reasons: list[str] = []

        def track_outcomes() -> None:
            track_reason_counts("skipped", skip_reasons, "browser_batch")
            track_reason_counts("failed", fail_reasons, "browser_batch")

        def wrapped_on_success(
            res: tuple[list[Note], list[Note], list[Note], bool],
        ) -> None:
            updated, failed, skipped, out_of_credits = res
            self.batch_in_progress = False
            track_outcomes()
            if not mw or not mw.col:
                return
            result = BatchResult(
                updated=updated,
                failed=failed,
                skipped=skipped,
                total=len(note_ids),
                cancelled=cancel.is_set(),
                out_of_credits=out_of_credits,
            )
            if out_of_credits:
                logger.info(
                    f"Batch stopped out of credits: {len(updated)} filled, "
                    f"{len(failed)} failed of {len(note_ids)} notes"
                )
                # The web app gets how far the batch got, for a later build to
                # show; today's opens Smart Notes as it did before.
                refresh_account_after_generation_rejected(
                    batch={
                        "filled": len(updated),
                        "failed": len(failed),
                        "skipped": len(skipped),
                        "total": len(note_ids),
                    }
                )
            else:
                refresh_account_if_trial_ended(open_screen=True)
            if not on_success:
                return
            # A batch that ends within half a second of its progress dialog showing
            # has Anki close that dialog a moment later, and a modal result box
            # opened first holds it on screen until dismissed. single_shot waits
            # until the progress has closed.
            mw.progress.single_shot(
                0, functools.partial(on_success, result), requires_collection=False
            )

        def on_failure(e: Exception) -> None:
            self.batch_in_progress = False
            track_outcomes()
            show_message_box(f"Error: {e}")

        # TODO: this logic should be re-addressed when I revisit batch limits (ANK-28)
        if is_capacity_remaining():
            limit = STANDARD_BATCH_LIMIT
        else:
            limit = OPEN_AI_MODEL_REQ_PER_MIN
        logger.debug(f"Rate limit: {limit}")

        # Only show fancy progress meter for large batches
        mw.progress.start(
            label=f"✨Generating... (0/{len(note_ids)})",
            min=0,
            max=0,
            immediate=True,
        )

        def on_update(processed_count: int, finished: bool) -> None:
            if not mw:
                return

            if finished:
                logger.info("Batch finished")
                mw.progress.finish()
            elif not cancel.is_set():
                mw.progress.update(
                    label=f"✨ Generating... ({processed_count}/{len(note_ids)})",
                    value=processed_count,
                    max=len(note_ids),
                )

        async def op():
            total_updated: list[Note] = []
            total_failed: list[Note] = []
            total_skipped: list[Note] = []
            to_process_ids = note_ids[:]
            hit_out_of_credits = False

            processed_count = 0

            while len(to_process_ids) > 0:
                if self._check_cancel(cancel):
                    logger.debug("Batch cancelled by user")
                    return total_updated, total_failed, total_skipped, False

                logger.debug("Processing batch...")
                batch = to_process_ids[:limit]
                to_process_ids = to_process_ids[limit:]
                (
                    updated,
                    failed,
                    skipped,
                    out_of_credits,
                ) = await self._process_notes_batch(
                    batch,
                    overwrite_fields=overwrite_fields,
                    did_map=did_map,
                    cancel=cancel,
                    skip_reasons=skip_reasons,
                    fail_reasons=fail_reasons,
                )

                processed_count += len(batch)

                total_updated.extend(updated)
                total_failed.extend(failed)
                total_skipped.extend(skipped)

                if out_of_credits:
                    hit_out_of_credits = True

                is_finished = not to_process_ids or out_of_credits

                run_on_main(
                    lambda is_finished=is_finished,
                    processed_count=processed_count: on_update(
                        processed_count, is_finished
                    )
                )

                if is_finished:
                    break

            return total_updated, total_failed, total_skipped, hit_out_of_credits

        run_async_in_background_with_sentry(op, wrapped_on_success, on_failure)

    async def _process_notes_batch(
        self,
        note_ids: Sequence[NoteId],
        overwrite_fields: bool,
        did_map: dict[NoteId, DeckId],
        cancel: threading.Event,
        skip_reasons: list[SkipReason],
        fail_reasons: list[str],
    ) -> tuple[list[Note], list[Note], list[Note], bool]:
        """Returns updated, failed, skipped notes and whether we hit out-of-credits.
        Adds each skipped note's reasons to skip_reasons, and each note that never
        got the server's answer to fail_reasons."""
        logger.debug(f"Processing {len(note_ids)} notes...")
        if not mw or not mw.col:
            logger.error("No mw!")
            return ([], [], [], False)

        notes = [mw.col.get_note(note_id) for note_id in note_ids]

        # Only process notes that have prompts
        to_process: list[Note] = []
        skipped: list[Note] = []
        for note in notes:
            smart_fields = smart_field_service.get_smart_fields_for_note(
                get_note_type_id(note), did_map[note.id], include_global=True
            )
            if not smart_fields:
                logger.debug("Error: no prompts found for note type")
                skipped.append(note)
                skip_reasons.append("no_smart_fields")
            else:
                to_process.append(note)
        if not to_process:
            logger.debug("No notes to process")
            return ([], [], [], False)

        # Run them all in parallel
        tasks = []
        note_skips: list[list[SkipReason]] = []
        for note in to_process:
            note_skips.append([])
            tasks.append(
                self.process_note(
                    note,
                    overwrite_fields=overwrite_fields,
                    deck_id=did_map[note.id],
                    surface="browser_batch",
                    cancel=cancel,
                    skipped=note_skips[-1],
                )
            )
        results = await asyncio.gather(*tasks, return_exceptions=True)

        notes_to_update = []
        failed = []
        hit_out_of_credits = False
        for i, result in enumerate(results):
            note = to_process[i]
            if isinstance(result, OutOfCreditsError):
                hit_out_of_credits = True
                failed.append(note)
            elif isinstance(result, (UserDisplayableError, *NETWORK_ERRORS)):
                # Expected per-note failures (including a user's dropped connection or a
                # timeout) stay below error level so they don't become Sentry events
                # through the logging integration. The batch reports them as failed.
                logger.info(
                    f"Expected error processing note {note_ids[i]}: {type(result).__name__}: {result}"
                )
                failed.append(note)
                reason = failure_reason(result)
                if reason:
                    fail_reasons.append(reason)
            elif isinstance(result, Exception):
                logger.error(
                    f"Error processing note {note_ids[i]}: {result}, {''.join(traceback.format_exception(type(result), result, result.__traceback__))}"
                )
                failed.append(note)
            elif result:
                notes_to_update.append(note)
            else:
                skipped.append(note)
                skip_reasons.extend(set(note_skips[i]))

        logger.debug(
            f"Updated: {len(notes_to_update)}, Failed: {len(failed)}, Skipped: {len(skipped)}"
        )

        return (notes_to_update, failed, skipped, hit_out_of_credits)

    def process_card(
        self,
        card: Card,
        show_progress: bool,
        overwrite_fields: bool = False,
        on_success: Callable[[bool], None] = lambda _: None,
        on_failure: Optional[Callable[[Exception], None]] = None,
        target_field: Optional[str] = None,
        on_field_update: Optional[Callable[[], None]] = None,
        use_collection: bool = True,
    ) -> None:
        """Process a single note, filling in fields with prompts from the user"""
        if not self._assert_preconditions():
            return

        bump_usage_counter()

        cancel = threading.Event() if show_progress else None
        note = card.note()
        # Only the editor processes a single card.
        surface = editor_surface(note)
        skipped: list[SkipReason] = []

        def wrapped_on_success(updated: bool) -> None:
            # Generate fills only empty fields, so filled ones are no news here
            for reason in skipped:
                if reason != "target_filled":
                    track_skipped(reason, surface)
            on_success(updated)
            refresh_account_if_trial_ended(open_screen=True)

        def wrapped_failure(e: Exception) -> None:
            reason = failure_reason(e)
            if reason:
                track_failed(reason, surface)
            # Before the popup, which waits for OK, so the editor doesn't read Generating.
            if on_failure:
                on_failure(e)
            self._handle_single_card_failure(e)

        # NOTE: for some reason i can't run bump_usage_counter in this hook without causing a
        # an PyQT crash, so I'm running it in the on_success callback instead
        run_async_in_background_with_sentry(
            lambda: self.process_note(
                note,
                overwrite_fields=overwrite_fields,
                deck_id=card.did,
                surface=surface,
                target_field=target_field,
                on_field_update=on_field_update,
                show_progress=show_progress,
                cancel=cancel,
                skipped=skipped,
            ),
            wrapped_on_success,
            wrapped_failure,
            use_collection=use_collection,
        )

    # Note: one quirk is that if overwrite_fields = True AND there's a target field,
    # it will regenerate any fields up until the target field. A bit weird but
    # this combination of values doesn't really make sense anyways so it's probably fine.
    # Would be better modeled with some mode switch or something.
    async def process_note(
        self,
        note: Note,
        deck_id: DeckId,
        surface: GenerationSurface,
        overwrite_fields: bool = False,
        target_field: Optional[str] = None,
        on_field_update: Optional[Callable[[], None]] = None,
        show_progress: bool = False,
        cancel: Optional[threading.Event] = None,
        downstream_of: Optional[str] = None,
        skipped: Optional[list[SkipReason]] = None,
    ) -> bool:
        """Process a single note, returns whether any fields were updated. Optionally can target specific fields. Caller responsible for handling any exceptions.
        Adds why fields generated nothing without a request to `skipped`."""
        if skipped is None:
            skipped = []

        smart_fields = smart_field_service.get_smart_fields_for_note(
            get_note_type_id(note), deck_id, include_global=True
        )

        if not smart_fields:
            logger.debug("no prompts found for note type")
            skipped.append("no_smart_fields")
            return False

        # Topsort + parallel process the DAG
        dag = generate_fields_dag(
            note,
            smart_fields=smart_fields,
            target_field=target_field,
            overwrite_fields=overwrite_fields,
            downstream_of=downstream_of,
        )

        did_update = False
        generated: list[str] = []

        will_show_progress = show_progress and len(dag)
        if will_show_progress:
            run_on_main(
                lambda: mw.progress.start(  # type: ignore
                    label="✨ Generating...",
                    min=0,
                    max=len(dag),
                    immediate=True,
                )
            )

        try:
            while len(dag):
                if self._check_cancel(cancel):
                    logger.debug("Individual field generation cancelled by user")
                    return did_update

                next_batch: list[FieldNode] = [
                    node for node in dag.values() if not node.in_nodes
                ]
                if not next_batch:
                    # Saves reject cycles, but a cycle that reached the database
                    # some other way must not spin here forever.
                    logger.error(
                        f"Smart Field dependency cycle among: {list(dag.keys())}"
                    )
                    return did_update

                logger.debug(f"Processing next nodes: {next_batch}")
                batch_tasks = {
                    node.field: self._process_node(
                        node,
                        note,
                        surface,
                        deck_id,
                        show_error_message_box=node.is_target,
                    )
                    for node in next_batch
                }

                cancel_task = (
                    asyncio.create_task(self._poll_cancel(cancel)) if cancel else None
                )
                try:
                    # One field failing still lets the others in the batch land.
                    responses = await asyncio.gather(
                        *batch_tasks.values(), return_exceptions=True
                    )
                finally:
                    if cancel_task:
                        cancel_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await cancel_task

                if self._check_cancel(cancel):
                    logger.debug("Individual field generation cancelled by user")
                    return did_update

                failure = next(
                    (r for r in responses if isinstance(r, BaseException)), None
                )
                for field, response in zip(batch_tasks.keys(), responses):
                    node = dag[field]
                    if isinstance(response, BaseException):
                        continue
                    if node.skip_reason:
                        skipped.append(node.skip_reason)
                    if response:
                        logger.debug(
                            f"Updating field {field} with response: {response}"
                        )
                        note[node.field_upper] = response

                    if node.abort:
                        for out_node in node.out_nodes:
                            out_node.abort = True

                    for out_node in node.out_nodes:
                        out_node.in_nodes.remove(node)
                        if node.did_update:
                            out_node.input_updated = True

                    if note.id and node.did_update:
                        run_on_main(
                            lambda note=note, field=node.field_upper: (
                                _save_generated_field(note, field)
                            )
                        )
                        did_update = True
                    if node.did_update:
                        generated.append(node.field_upper)

                    dag.pop(field)
                    if on_field_update:
                        run_on_main(on_field_update)
                # The batch's other fields are saved; what reads the failed one
                # can't go on.
                if failure is not None:
                    raise failure

        finally:
            if will_show_progress:
                run_on_main(lambda: mw.progress.finish())  # type: ignore
            # Once per note, not per field, so its audio autoplays once.
            if did_update:
                run_on_main(lambda: redraw_reviewer_if_showing(note.id))
            if generated and self.on_fields_generated:
                on_generated = self.on_fields_generated
                run_on_main(lambda: on_generated(note, generated))

        return did_update

    def _handle_single_card_failure(self, e: Exception) -> None:
        logger.debug("Handling failure")

        if isinstance(e, OutOfCreditsError):
            refresh_account_after_generation_rejected()
            return

        if isinstance(e, DailyCardLimitError):
            open_daily_limit_upgrade_ui()
            return

        if isinstance(e, UserDisplayableError):
            # A paid model refused because the trial just ended opens the free
            # plan's first screen instead of the server's message.
            refresh_account_if_trial_ended(
                open_screen=True, otherwise=lambda: show_message_box(str(e))
            )
            return

        if isinstance(e, NETWORK_ERRORS):
            logger.info(f"Network error generating card: {type(e).__name__}: {e}")
            show_message_box(NETWORK_ERROR_MESSAGE)
            return

        if isinstance(e, ServerError):
            logger.error(f"Got {e.status} error from {e.path}")
            show_message_box(str(e))
            return

        openai_failure_map = {
            401: "Smart Notes Error: OpenAI returned 401, meaning there's an issue with your API key.",
            404: "Smart Notes Error: OpenAI returned 404 - did you pay for an API key? Paying for ChatGPT premium alone will not work (this is an OpenAI limitation).",
            429: "Smart Notes error: OpenAI rate limit exceeded. Ensure you have a paid API key (this plugin will not work with free API tier). Wait a few minutes and try again.",
        }

        if isinstance(e, aiohttp.ClientResponseError):
            status = e.status
            logger.debug(f"Got status: {status}")
            unknown_error = f"Smart Notes Error: Unknown error: {e}"

            if is_capacity_remaining():
                logger.debug(f"Got API error: {e}")
                if status >= 400 and status < 500:
                    logger.debug(
                        "Saw 4xx error, something wrong with some subscription"
                    )
                    refresh_account_after_generation_rejected()
                    return
                else:
                    logger.error(f"Got 500 error: {e}")
                    show_message_box(unknown_error)
            elif has_legacy_openai_access():
                if status in openai_failure_map:
                    show_message_box(openai_failure_map[status])
                else:
                    show_message_box(unknown_error)
            else:
                logger.error("Got 4xx error but app is locked & no API key")
                open_generation_blocked_ui()
        else:
            logger.error(f"Got non-HTTP error: {e}")
            show_message_box(f"Smart Notes Error: Unknown error: {e}")

    def _assert_preconditions(self) -> bool:
        valid_app_mode = self._assert_valid_app_mode()
        if not valid_app_mode:
            logger.error("Invalid app mode")
        return valid_app_mode

    def _check_cancel(self, cancel: Optional[threading.Event]) -> bool:
        if cancel is None:
            return False
        if cancel.is_set():
            return True
        if mw and mw.progress.want_cancel():
            logger.debug("Cancel check: user requested cancel via progress dialog")
            cancel.set()
            run_on_main(lambda: mw.progress.finish())  # type: ignore
        return cancel.is_set()

    async def _poll_cancel(
        self, cancel: threading.Event, interval: float = 0.5
    ) -> None:
        while not cancel.is_set():
            await asyncio.sleep(interval)
            self._check_cancel(cancel)

    def _assert_valid_app_mode(self) -> bool:
        return ensure_generation_available()

    async def _process_node(
        self,
        node: FieldNode,
        note: Note,
        surface: GenerationSurface,
        deck_id: DeckId,
        show_error_message_box: bool,
    ) -> Optional[str]:
        if node.abort:
            logger.debug(f"Skipping field {node.field}")
            return None

        logger.debug(f"Processing field {node.field}")

        value = note[node.field_upper]

        # If not target and manual, skip (but pass through existing values
        # so downstream automatic fields can still use them)
        if node.manual and not (node.is_target or node.generate_despite_manual):
            if value:
                return value
            node.abort = True
            logger.debug(f"Skipping field {node.field}")
            return None

        # A dependent of a regenerated target only regenerates once one of its
        # inputs changed, and then even if it's filled
        if node.regenerate_on_input_update:
            if not node.input_updated:
                return value
        # Skip it if there's a value and we don't want to overwrite
        elif value and not (node.is_target or node.overwrite):
            node.skip_reason = "target_filled"
            return value

        new_value = await self.field_resolver.resolve(
            node, note, surface, deck_id, show_error_message_box
        )
        if new_value:
            node.did_update = True

        return new_value
