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

import aiohttp
import pytest
from fixtures import MockAppState, MockCard, MockConfig, MockNote, MockProcessor

from src.api_client import UserDisplayableError


class MockQueuedCard:
    def __init__(self, card: MockCard) -> None:
        self.card = card


class MockQueuedCards:
    def __init__(self, cards: list[MockCard]) -> None:
        self.cards = [MockQueuedCard(card) for card in cards]


class MockSched:
    def __init__(self, cards: list[MockCard]) -> None:
        self.cards = cards
        self.fetch_limits: list[int] = []

    def get_queued_cards(self, fetch_limit: int) -> MockQueuedCards:
        self.fetch_limits.append(fetch_limit)
        return MockQueuedCards(self.cards[:fetch_limit])


class MockCollection:
    def __init__(self, cards: list[MockCard]) -> None:
        self.sched = MockSched(cards)


class MockReviewer:
    def __init__(self, card: MockCard | None) -> None:
        self.card = card


class MockMw:
    def __init__(
        self, current: MockCard | None, queued: list[MockCard], state: str
    ) -> None:
        self.state = state
        self.col = MockCollection(queued)
        self.reviewer = MockReviewer(current)


def setup_review_time_evaluator(monkeypatch, current=None, queued=None, state="review"):
    import src.review_time_evaluator

    if queued is None:
        queued = []

    processor = MockProcessor()
    evaluator = src.review_time_evaluator.ReviewTimeEvaluator(processor, set())  # type: ignore
    monkeypatch.setattr(src.review_time_evaluator, "mw", MockMw(current, queued, state))
    monkeypatch.setattr(src.review_time_evaluator, "config", MockConfig())
    monkeypatch.setattr(
        src.review_time_evaluator,
        "can_generate_in_background",
        lambda: True,
    )
    monkeypatch.setattr(
        src.review_time_evaluator,
        "is_card_fully_processed",
        lambda card: card.processed,
    )
    monkeypatch.setattr(
        src.review_time_evaluator,
        "Card",
        lambda col, backend_card: backend_card,
    )
    return evaluator, processor, src.review_time_evaluator


def test_tick_sets_pending_tick_when_wave_in_progress(monkeypatch):
    evaluator, _, _ = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    evaluator.wave_in_progress = True

    evaluator.tick()

    assert evaluator.pending_tick


def test_get_queued_card_candidates_excludes_current_card(monkeypatch):
    evaluator, _, _ = setup_review_time_evaluator(
        monkeypatch,
        current=None,
        queued=[
            MockCard(id=1),
            MockCard(id=2),
            MockCard(id=3, processed=True),
        ],
    )
    evaluator.generating_notes.add(4)

    candidates, hit_end_of_queue = evaluator.get_queued_card_candidates(MockCard(id=1))

    assert [card.id for card in candidates] == [2]
    assert hit_end_of_queue


def test_tick_filters_in_flight_and_processed_cards(monkeypatch):
    started_batches = []
    current = MockCard(id=1, processed=True)
    queued = [
        MockCard(id=2),
        MockCard(id=3, processed=True),
        MockCard(id=4),
    ]
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=current,
        queued=queued,
    )
    evaluator.generating_notes.add(2)
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda op,
        on_success,
        on_failure=None,
        with_progress=False,
        use_collection=True: started_batches.append((op, use_collection)),
    )

    evaluator.tick()

    assert evaluator.generating_notes == {2, 4}
    assert evaluator.wave_in_progress
    assert len(started_batches) == 1
    assert started_batches[0][1] is False


def run_started_wave(monkeypatch, evaluator, review_time_evaluator) -> None:
    """Ticks and runs the wave it starts to completion."""
    started = []
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda op, *args, **kwargs: started.append(op),
    )
    monkeypatch.setattr(review_time_evaluator, "run_on_main", lambda work: None)
    evaluator.tick()
    for op in started:
        asyncio.run(op())


def test_note_with_several_cards_generates_once(monkeypatch):
    # A cloze or reversed note queues a card per deletion or template, and each
    # card used to generate the whole note, charging once per card.
    note = MockNote({"f1": "1"}, note_id=50)
    evaluator, processor, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1, did=10, note=note),
        queued=[
            MockCard(id=2, did=10, note=note),
            MockCard(id=3, did=10, note=note),
            MockCard(id=4, did=40),
        ],
    )

    run_started_wave(monkeypatch, evaluator, review_time_evaluator)

    assert processor.processed_cards == [10, 40]
    assert evaluator.generating_notes == set()


@pytest.mark.asyncio
async def test_stopped_wave_releases_its_notes(monkeypatch):
    evaluator, processor, _ = setup_review_time_evaluator(monkeypatch)
    evaluator.generating_notes.update({1, 2})

    evaluator.stop()
    await evaluator.run_batch([MockCard(id=1), MockCard(id=2)])

    assert evaluator.generating_notes == set()
    assert processor.processed_cards == []


def test_skips_notes_add_time_generation_is_generating(monkeypatch):
    evaluator, processor, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1, did=10),
        queued=[MockCard(id=2, did=20)],
    )
    # Add-time generation holds note 1.
    evaluator.generating_notes.add(1)

    run_started_wave(monkeypatch, evaluator, review_time_evaluator)

    assert processor.processed_cards == [20]
    assert evaluator.generating_notes == {1}


def test_tick_caps_wave_at_ten_cards_without_reducing_scheduler_lookahead(
    monkeypatch,
):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=100),
        queued=[MockCard(id=i) for i in range(1, 26)],
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert review_time_evaluator.mw.col.sched.fetch_limits == [25]
    assert evaluator.generating_notes == {100, *range(1, 10)}
    assert len(started_batches) == 1


def test_tick_caps_queued_only_wave_at_ten_cards(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=None,
        queued=[MockCard(id=i) for i in range(1, 26)],
        state="overview",
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert evaluator.generating_notes == set(range(1, 11))
    assert len(started_batches) == 1


def test_tick_skips_tiny_top_off_when_queue_has_more_cards(monkeypatch):
    started_batches = []
    queued = [
        MockCard(id=1),
        *[MockCard(id=i, processed=True) for i in range(2, 31)],
    ]
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99, processed=True),
        queued=queued,
    )
    monkeypatch.setattr(review_time_evaluator, "MIN_BATCH_SIZE", 10)
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert started_batches == []
    assert evaluator.generating_notes == set()
    assert not evaluator.wave_in_progress


def test_tick_processes_tiny_top_off_at_end_of_queue(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99, processed=True),
        queued=[MockCard(id=1)],
    )
    monkeypatch.setattr(review_time_evaluator, "MIN_BATCH_SIZE", 10)
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert len(started_batches) == 1
    assert evaluator.generating_notes == {1}
    assert evaluator.wave_in_progress


def test_tick_processes_initial_wave_from_overview(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99),
        queued=[MockCard(id=1)],
        state="overview",
    )
    monkeypatch.setattr(review_time_evaluator, "MIN_BATCH_SIZE", 10)
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert len(started_batches) == 1
    assert evaluator.generating_notes == {1}
    assert evaluator.wave_in_progress


@pytest.mark.parametrize(
    ("plan_type", "generates"), [("medium", True), ("free", False)]
)
def test_free_plan_does_not_generate_during_review(monkeypatch, plan_type, generates):
    import src.app_state

    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch, current=MockCard(id=1), queued=[]
    )
    account = MockAppState(plan_type)
    monkeypatch.setattr(src.app_state, "app_state", account)
    monkeypatch.setattr(review_time_evaluator, "app_state", account)
    monkeypatch.setattr(
        review_time_evaluator,
        "can_generate_in_background",
        src.app_state.can_generate_in_background,
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert bool(started_batches) is generates


def test_tick_ignores_non_review_states(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99),
        queued=[MockCard(id=1)],
        state="deckBrowser",
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert started_batches == []
    assert evaluator.generating_notes == set()
    assert not evaluator.wave_in_progress


def test_tick_ignores_stopped_evaluator(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99),
        queued=[MockCard(id=1)],
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.stop()
    evaluator.tick()

    assert started_batches == []
    assert evaluator.generating_notes == set()
    assert not evaluator.wave_in_progress


def test_current_card_bypasses_top_off_gate(monkeypatch):
    started_batches = []
    queued = [MockCard(id=i, processed=True) for i in range(1, 11)]
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=99),
        queued=queued,
    )
    monkeypatch.setattr(review_time_evaluator, "MIN_BATCH_SIZE", 10)
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert len(started_batches) == 1
    assert evaluator.generating_notes == {99}
    assert evaluator.wave_in_progress


def test_pending_tick_refires_after_completion(monkeypatch):
    started_batches = []
    evaluator, processor, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )
    evaluator.pending_tick = True

    evaluator.on_complete(None)

    assert not evaluator.pending_tick
    assert evaluator.wave_in_progress
    assert evaluator.generating_notes == {1}
    assert len(started_batches) == 1


def test_stopped_evaluator_drops_pending_tick(monkeypatch):
    started_batches = []
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )
    evaluator.pending_tick = True

    evaluator.stop()
    evaluator.on_complete(None)

    assert not evaluator.pending_tick
    assert not evaluator.wave_in_progress
    assert evaluator.generating_notes == set()
    assert started_batches == []


def test_tick_clears_stale_pending_tick_when_starting_batch(monkeypatch):
    started_batches = []
    evaluator, processor, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    evaluator.pending_tick = True
    monkeypatch.setattr(
        review_time_evaluator,
        "run_async_in_background_with_sentry",
        lambda *args, **kwargs: started_batches.append(args),
    )

    evaluator.tick()

    assert not evaluator.pending_tick
    assert evaluator.wave_in_progress
    assert evaluator.generating_notes == {1}
    assert len(started_batches) == 1


def test_sparkles_only_for_a_changed_current_card(monkeypatch):
    current = MockCard(id=1)
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=current,
        queued=[],
    )
    sparkles = []
    monkeypatch.setattr(review_time_evaluator, "Sparkle", lambda: sparkles.append(True))

    evaluator.maybe_sparkle(2, True)
    evaluator.maybe_sparkle(1, False)
    evaluator.maybe_sparkle(1, True)

    assert sparkles == [True]


@pytest.mark.asyncio
async def test_run_batch_updates_state_for_each_card(monkeypatch):
    evaluator, processor, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    evaluator.generating_notes.update({1, 2})
    redraws = []
    monkeypatch.setattr(
        review_time_evaluator,
        "run_on_main",
        lambda work: redraws.append(work),
    )

    await evaluator.run_batch([MockCard(id=1, did=10), MockCard(id=2, did=20)])

    assert evaluator.generating_notes == set()
    assert processor.processed_cards == [10, 20]
    assert len(redraws) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        UserDisplayableError("Try a different provider.", status=400),
        TimeoutError(),
        aiohttp.ClientOSError(10054, "connection forcibly closed by remote host"),
    ],
)
async def test_run_card_task_logs_expected_errors_without_error_level(
    monkeypatch, error
):
    class FailingProcessor(MockProcessor):
        async def process_note(self, *args, **kwargs) -> bool:
            raise error

    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )
    evaluator.processor = FailingProcessor()  # type: ignore[assignment]
    evaluator.generating_notes.add(1)
    error_logs = []
    info_logs = []
    redraws = []
    monkeypatch.setattr(review_time_evaluator.logger, "error", error_logs.append)
    monkeypatch.setattr(review_time_evaluator.logger, "info", info_logs.append)
    monkeypatch.setattr(
        review_time_evaluator, "run_on_main", lambda work: redraws.append(work)
    )

    await evaluator.run_card_task(MockCard(id=1, did=10))

    assert evaluator.generating_notes == set()
    assert error_logs == []
    assert len(info_logs) == 1
    assert len(redraws) == 1


@pytest.mark.asyncio
async def test_run_card_task_suppresses_shutdown_errors(monkeypatch):
    evaluator, _, review_time_evaluator = setup_review_time_evaluator(
        monkeypatch,
        current=MockCard(id=1),
        queued=[],
    )

    class ClosingProcessor(MockProcessor):
        async def process_note(self, *args, **kwargs) -> bool:
            evaluator.stop()
            raise RuntimeError("CollectionNotOpen")

    evaluator.processor = ClosingProcessor()  # type: ignore[assignment]
    evaluator.generating_notes.add(1)
    error_logs = []
    redraws = []
    monkeypatch.setattr(review_time_evaluator.logger, "error", error_logs.append)
    monkeypatch.setattr(review_time_evaluator.logger, "info", lambda _: None)
    monkeypatch.setattr(
        review_time_evaluator, "run_on_main", lambda work: redraws.append(work)
    )

    await evaluator.run_card_task(MockCard(id=1, did=10))

    assert evaluator.generating_notes == set()
    assert error_logs == []
    assert redraws == []
