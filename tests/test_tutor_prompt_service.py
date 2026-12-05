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

from pathlib import Path

import pytest
from yoyo import read_migrations

import src.database.migrations
from src.database.connection import get_sqlite_backend, open_database
from src.database.migrations import apply_database_migrations
from src.services.tutor_prompt_service import (
    MAX_TUTOR_PROMPTS,
    STARTER_PROMPTS,
    TutorPrompt,
    TutorPromptService,
)

TEST_PROFILE = "__test__"


def prompt_service_for_profile(
    profile_name: str = TEST_PROFILE,
) -> TutorPromptService:
    return TutorPromptService(get_profile_name=lambda: profile_name)


@pytest.fixture(autouse=True)
def sqlite_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import src.database.connection

    monkeypatch.setattr(
        src.database.connection,
        "get_database_path",
        lambda: str(tmp_path / "smart_notes.sqlite3"),
    )
    apply_database_migrations()


def test_seeds_the_starter_prompt_for_a_new_profile() -> None:
    prompts = prompt_service_for_profile().get_tutor_prompts()

    assert [prompt.label for prompt in prompts] == [
        label for label, _ in STARTER_PROMPTS.values()
    ]


def test_seeded_prompts_are_starters_until_the_user_edits_one() -> None:
    service = prompt_service_for_profile()
    [explain, *rest] = service.get_tutor_prompts()
    assert [explain.starter, *(prompt.starter for prompt in rest)] == list(
        STARTER_PROMPTS
    )

    # Web builds from before starters send an edited row with its key still set.
    service.save_tutor_prompts(
        [
            TutorPrompt(
                id=explain.id,
                label="Förklara",
                prompt="Förklara kortet.",
                starter="explain",
            ),
            *rest,
        ]
    )

    assert [
        (prompt.label, prompt.starter) for prompt in service.get_tutor_prompts()
    ] == [
        ("Förklara", None),
        *((prompt.label, prompt.starter) for prompt in rest),
    ]


def test_migration_keys_only_the_unedited_english_starters(tmp_path: Path) -> None:
    database_path = str(tmp_path / "before_starter_keys.sqlite3")
    migrations = read_migrations(
        str(Path(src.database.migrations.__file__).with_name("db_migrations"))
    ).filter(lambda migration: migration.id != "0014_tutor_starter_prompts")
    with get_sqlite_backend(database_path) as backend:
        backend.apply_migrations(backend.to_apply(migrations))
    (explain_label, explain_prompt), (image_label, _) = (
        STARTER_PROMPTS["explain"],
        STARTER_PROMPTS["image"],
    )
    with open_database(database_path) as conn:
        conn.executemany(
            "INSERT INTO tutor_prompts (id, profile_name, label, prompt_text, position) VALUES (?, ?, ?, ?, ?)",
            [
                ("a", TEST_PROFILE, explain_label, explain_prompt, 0),
                ("b", TEST_PROFILE, image_label, "Draw this card.", 1),
            ],
        )

    apply_database_migrations(database_path)

    with open_database(database_path) as conn:
        rows = conn.execute(
            "SELECT id, starter FROM tutor_prompts ORDER BY position"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("a", "explain"), ("b", None)]


def test_does_not_reseed_a_profile_whose_prompts_were_all_deleted() -> None:
    service = prompt_service_for_profile()
    service.get_tutor_prompts()

    service.save_tutor_prompts([])

    assert service.get_tutor_prompts() == []


def test_save_replaces_the_list_and_keeps_its_order() -> None:
    service = prompt_service_for_profile()

    service.save_tutor_prompts(
        [
            TutorPrompt(id="b", label="Mnemonic", prompt="Give me a mnemonic."),
            TutorPrompt(id="a", label="Simpler", prompt="Say that more simply."),
        ]
    )

    assert [(prompt.id, prompt.label) for prompt in service.get_tutor_prompts()] == [
        ("b", "Mnemonic"),
        ("a", "Simpler"),
    ]


def test_prompts_are_scoped_to_the_open_profile() -> None:
    prompt_service_for_profile("first").save_tutor_prompts(
        [TutorPrompt(id="a", label="Only mine", prompt="Mine.")]
    )

    other = prompt_service_for_profile("second").get_tutor_prompts()

    assert [prompt.label for prompt in other] == [
        label for label, _ in STARTER_PROMPTS.values()
    ]


def test_adding_a_prompt_appends_it_up_to_the_limit() -> None:
    service = prompt_service_for_profile()

    service.add_tutor_prompt("Quiz me", "Quiz me on this card.")

    prompts = service.get_tutor_prompts()
    assert [prompt.label for prompt in prompts] == [
        *(label for label, _ in STARTER_PROMPTS.values()),
        "Quiz me",
    ]
    assert prompts[-1].prompt == "Quiz me on this card."

    for index in range(MAX_TUTOR_PROMPTS - len(prompts)):
        service.add_tutor_prompt(f"Prompt {index}", "Text")
    with pytest.raises(ValueError):
        service.add_tutor_prompt("One too many", "Text")
    assert len(service.get_tutor_prompts()) == MAX_TUTOR_PROMPTS
