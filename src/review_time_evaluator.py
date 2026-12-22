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
import traceback
from typing import Any, Optional, cast

from anki.cards import Card, CardId
from anki.notes import NoteId
from anki.scheduler.v3 import Scheduler
from aqt import mw

from .api_client import NETWORK_ERRORS, OutOfCreditsError, UserDisplayableError
from .app_state import app_state, can_generate_in_background
from .config import config
from .generation_access import refresh_account_if_trial_ended
from .generation_events import BackgroundOutcomes, SkipReason
from .logger import logger
from .note_proccessor import NoteProcessor
from .sentry import run_async_in_background_with_sentry
from .ui.sparkle import Sparkle
from .utils import run_on_main
from .utils.notes_utils import is_card_fully_processed

# Number of upcoming scheduler cards to inspect on each review tick.
LOOKAHEAD = 25

# Maximum number of cards processed concurrently in one review-time wave.
MAX_WAVE_SIZE = 10

# Minimum number of uncovered queued cards required before firing a normal
# top-off batch. Smaller batches still run when they flush the end of the queue.
MIN_BATCH_SIZE = 5


class ReviewTimeEvaluator:
    """Keeps review-time Smart Field generation ahead of the reviewer.

    Each overview or reviewer tick evaluates the current card plus the scheduler
    lookahead queue, starts one background generation wave when useful, and
    redraws only the currently visible card as individual card tasks complete.
    A note generates once however many of its cards are queued, and not while
    `generating_notes` (shared with add-time generation) holds it.
    """

    def __init__(self, processor: NoteProcessor, generating_notes: set[NoteId]) -> None:
        self.processor = processor
        self.generating_notes = generating_notes
        self.outcomes = BackgroundOutcomes("review_time")
        self.wave_in_progress = False
        self.pending_tick = False
        self.is_stopped = False

    def stop(self) -> None:
        self.is_stopped = True
        self.pending_tick = False
        self.wave_in_progress = False

    def tick(self) -> None:
        # Overview and review hooks call tick() when the deck overview loads or
        # the current card changes/is answered. The evaluator keeps a small
        # generation buffer ahead of the reviewer: include the current card if
        # review mode has one that still needs fields, scan Anki's scheduler
        # lookahead for more eligible cards, and start one background wave for
        # the uncovered cards.
        #
        # Only one review wave may run at a time. If a prior review wave is active,
        # remember that another tick is needed and replay it when the active wave
        # completes. Otherwise, wait until enough uncovered cards have accumulated,
        # unless the scheduler returned fewer than LOOKAHEAD cards and this wave should
        # flush the end-of-queue leftovers.
        if self.is_stopped:
            return

        if not mw or not mw.col or mw.state not in {"overview", "review"}:
            return

        if not config.generate_at_review:
            return

        if not can_generate_in_background():
            app_state.retry_failed_refresh()
            return

        if self.wave_in_progress:
            self.pending_tick = True
            return

        self.pending_tick = False
        logger.info("Starting review-time evaluation tick")

        reviewer = mw.reviewer if mw.state == "review" else None
        current_card = reviewer.card if reviewer else None
        current_card_candidate = (
            current_card
            if current_card and self.is_card_eligible(current_card)
            else None
        )
        queued_card_candidates, hit_end_of_queue = self.get_queued_card_candidates(
            current_card_candidate
        )

        logger.debug(
            f"Current card eligible={current_card_candidate is not None}; found {len(queued_card_candidates)} eligible queued card(s) for review-time evaluation"
        )

        candidates = (
            [current_card_candidate, *queued_card_candidates]
            if current_card_candidate is not None
            else queued_card_candidates
        )

        if not candidates:
            logger.info("Zero eligible cards found for review-time evaluation")
            return

        if (
            current_card_candidate is None
            and len(queued_card_candidates) < MIN_BATCH_SIZE
            and not hit_end_of_queue
        ):
            logger.info(
                "Not enough eligible cards to start review-time evaluation wave"
            )
            return

        for card in candidates:
            self.generating_notes.add(card.nid)

        # tick() runs synchronously on the main thread, so another hook cannot
        # enter between the early wave_in_progress check and this assignment.
        self.wave_in_progress = True

        run_async_in_background_with_sentry(
            lambda: self.run_batch(candidates),
            self.on_complete,
            self.on_complete_error,
            use_collection=False,
        )

    def get_queued_card_candidates(
        self, current_card_candidate: Optional[Card]
    ) -> tuple[list[Card], bool]:
        if not mw or not mw.col:
            return ([], False)

        candidates: list[Card] = []
        candidate_note_ids = (
            {current_card_candidate.nid}
            if current_card_candidate is not None
            else set()
        )
        available_slots = MAX_WAVE_SIZE - len(candidate_note_ids)
        scheduler = cast(Scheduler, mw.col.sched)

        queued_cards = scheduler.get_queued_cards(fetch_limit=LOOKAHEAD).cards

        hit_end_of_queue = len(queued_cards) < LOOKAHEAD

        for queued_card in queued_cards:
            card = Card(mw.col, backend_card=queued_card.card)

            # The current card can also appear in Anki's lookahead queue, and a
            # note's sibling cards (reversed cards, cloze deletions) all queue,
            # so keep only the first card of each note in this wave.
            if card.nid in candidate_note_ids:
                continue

            # Skip notes an earlier review wave or add-time generation is still
            # generating.
            if card.nid in self.generating_notes:
                continue

            # Already-processed cards don't need to be included in the next
            # generation batch.
            if is_card_fully_processed(card):
                continue

            candidates.append(card)
            candidate_note_ids.add(card.nid)
            if len(candidates) >= available_slots:
                break

        return (candidates, hit_end_of_queue)

    def is_card_eligible(self, card: Card) -> bool:
        if card.nid in self.generating_notes:
            return False
        return not is_card_fully_processed(card)

    async def run_batch(self, candidates: list[Card]) -> None:
        if self.is_stopped:
            for card in candidates:
                self.generating_notes.discard(card.nid)
            return

        logger.info(f"Starting review-time evaluation wave for {len(candidates)} cards")
        results = await asyncio.gather(
            *[self.run_card_task(card) for card in candidates],
            return_exceptions=True,
        )
        if self.is_stopped:
            return

        if any(isinstance(result, OutOfCreditsError) for result in results):
            raise OutOfCreditsError()

    async def run_card_task(self, card: Card) -> None:
        if self.is_stopped:
            self.generating_notes.discard(card.nid)
            return

        did_change = False
        skipped: list[SkipReason] = []
        try:
            did_change = await self.processor.process_note(
                card.note(),
                deck_id=card.did,
                surface="review_time",
                overwrite_fields=False,
                skipped=skipped,
            )
        except OutOfCreditsError:
            if self.is_stopped:
                return
            raise
        except Exception as e:
            if self.is_stopped:
                logger.info(
                    f"Stopped review-time card task {card.id} during profile cleanup"
                )
                return

            self.outcomes.failed(e)
            if isinstance(e, (UserDisplayableError, *NETWORK_ERRORS)):
                # Keep this below error level so expected per-card failures do not
                # become Sentry events through the logging integration.
                logger.info(
                    f"Expected error prepping card {card.id}: {type(e).__name__}: {e}"
                )
            else:
                logger.error(
                    f"Error prepping card {card.id}: {e}, {''.join(traceback.format_exception(type(e), e, e.__traceback__))}"
                )
        finally:
            self.generating_notes.discard(card.nid)
            self.outcomes.skipped(card.nid, skipped)

        if self.is_stopped:
            return

        run_on_main(
            lambda card_id=card.id, did_change=did_change: self.maybe_sparkle(
                card_id, did_change
            )
        )

    def on_complete(self, _: Any) -> None:
        self.wave_in_progress = False
        if self.is_stopped:
            return
        self.outcomes.send()
        refresh_account_if_trial_ended(open_screen=False)
        self.process_pending_tick()

    def on_complete_error(self, e: Exception) -> None:
        self.wave_in_progress = False
        if self.is_stopped:
            return
        self.outcomes.send()
        if isinstance(e, OutOfCreditsError):
            app_state.update_account_state()
        self.process_pending_tick()

    def process_pending_tick(self) -> None:
        if self.is_stopped:
            self.pending_tick = False
            return

        if not self.pending_tick:
            return

        self.pending_tick = False
        self.tick()

    def maybe_sparkle(self, card_id: CardId, did_change: bool) -> None:
        """Sparkles when the card on screen changed. process_note has redrawn it."""
        if not did_change or not mw or not mw.reviewer:
            return

        current_card = mw.reviewer.card
        if current_card is not None and current_card.id == card_id:
            Sparkle()
