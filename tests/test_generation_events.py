# type: ignore

from typing import Any

import pytest
from fixtures import MockNote


class FakeEditor:
    def __init__(self, note: MockNote) -> None:
        self.note = note
        self.currentField = None


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    import src.generation_events

    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        src.generation_events,
        "track_event",
        lambda event, properties: events.append((event, properties)),
    )
    monkeypatch.setattr(src.generation_events, "run_on_main", lambda work: work())
    monkeypatch.setattr(src.generation_events, "_sessions", {})
    return events


def generate(editor: FakeEditor, values: dict[str, str]) -> None:
    """A generation that wrote `values` into the editor's note."""
    from src.generation_events import record_editor_generation

    note = editor.note
    original = [note[name] for name in note.keys()]  # noqa: SIM118
    for name, value in values.items():
        note[name] = value
    record_editor_generation(editor, note, original)


@pytest.mark.parametrize(
    ("note_id", "added", "action", "outcome", "surface"),
    [
        (0, True, None, "kept", "editor_add"),
        (0, False, None, "discarded", "editor_add"),
        (0, True, "type_in_generated", "edited", "editor_add"),
        (0, True, "type_elsewhere", "kept", "editor_add"),
        (7, False, "regenerate", "regenerated", "editor_edit"),
        (7, False, "edit_then_regenerate", "regenerated", "editor_edit"),
        (7, False, "type_in_generated", "edited", "editor_edit"),
        # Discarding wins: an unsaved note's edits went nowhere
        (0, False, "type_in_generated", "discarded", "editor_add"),
    ],
)
def test_editor_session_outcome(sent, note_id, added, action, outcome, surface):
    from src.generation_events import on_editor_did_load_note, on_typing

    note = MockNote({"Word": "gato", "Meaning": ""}, note_id=note_id)
    editor = FakeEditor(note)
    generate(editor, {"Meaning": "cat"})

    if action == "regenerate":
        generate(editor, {"Meaning": "a cat"})
    elif action == "edit_then_regenerate":
        note["Meaning"] = "kitten"
        generate(editor, {"Meaning": "feline"})
    elif action:
        editor.currentField = 1 if action == "type_in_generated" else 0
        on_typing(note)
    if added:
        note.id = 1795510703110

    # The editor moves to the next note: after Add, the Add dialog's blank one
    editor.note = MockNote({"Word": "", "Meaning": ""}, note_id=0)
    on_editor_did_load_note(editor)

    ((event, properties),) = sent
    assert event == "generation_outcome"
    assert properties["outcome"] == outcome
    assert properties["surface"] == surface
    assert properties["seconds"] >= 0


def test_reloading_the_same_note_keeps_the_session(sent):
    from src.generation_events import on_editor_did_load_note

    editor = FakeEditor(MockNote({"Word": "gato", "Meaning": ""}, note_id=0))
    generate(editor, {"Meaning": "cat"})
    on_editor_did_load_note(editor)

    assert sent == []


def test_a_reloaded_copy_of_a_saved_note_keeps_the_session(sent):
    from src.generation_events import on_editor_did_load_note

    editor = FakeEditor(MockNote({"Word": "gato", "Meaning": ""}, note_id=7))
    generate(editor, {"Meaning": "cat"})
    # The Browser's previewer swaps in a fresh copy of the same note
    editor.note = MockNote({"Word": "gato", "Meaning": "cat"}, note_id=7)
    on_editor_did_load_note(editor)

    assert sent == []


def test_batch_skips_are_one_event_per_reason(sent):
    from src.generation_events import track_reason_counts

    track_reason_counts(
        "skipped",
        ["target_filled"] * 500 + ["no_smart_fields"] * 2,
        "browser_batch",
    )

    assert sent == [
        (
            "generation_skipped",
            {"reason": "target_filled", "surface": "browser_batch", "count": 500},
        ),
        (
            "generation_skipped",
            {"reason": "no_smart_fields", "surface": "browser_batch", "count": 2},
        ),
    ]


def test_background_outcomes_send_each_skip_once_and_every_failure(sent):
    from src.generation_events import BackgroundOutcomes

    outcomes = BackgroundOutcomes("review_time")
    # Review looks at note 1 on every tick, with its input still empty
    for _ in range(3):
        outcomes.skipped(1, ["inputs_empty", "target_filled"])
        outcomes.failed(TimeoutError())
        # A server's refusal is the server's own generation_failed
        outcomes.failed(ValueError("refused"))
        outcomes.send()

    skip = {"reason": "inputs_empty", "surface": "review_time", "count": 1}
    failure = {"reason": "timeout", "surface": "review_time", "count": 1}
    assert sent == [
        ("generation_skipped", skip),
        ("generation_failed_client", failure),
        ("generation_failed_client", failure),
        ("generation_failed_client", failure),
    ]
