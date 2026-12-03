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
        label for label, _ in STARTER_PROMPTS
    ]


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

    assert [prompt.label for prompt in other] == [label for label, _ in STARTER_PROMPTS]


def test_adding_a_prompt_appends_it_up_to_the_limit() -> None:
    service = prompt_service_for_profile()

    service.add_tutor_prompt("Quiz me", "Quiz me on this card.")

    prompts = service.get_tutor_prompts()
    assert [prompt.label for prompt in prompts] == [
        *(label for label, _ in STARTER_PROMPTS),
        "Quiz me",
    ]
    assert prompts[-1].prompt == "Quiz me on this card."

    for index in range(MAX_TUTOR_PROMPTS - len(prompts)):
        service.add_tutor_prompt(f"Prompt {index}", "Text")
    with pytest.raises(ValueError):
        service.add_tutor_prompt("One too many", "Text")
    assert len(service.get_tutor_prompts()) == MAX_TUTOR_PROMPTS
