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

# Persists the web settings form into config and republishes state to connected
# webviews.

from __future__ import annotations

from dataclasses import dataclass

from ..config import config
from ..event_bus import republish_state


@republish_state
def save_settings(settings: Settings) -> None:
    """Persist the complete web settings form and refresh connected webviews."""
    config.generate_at_review = settings.generate_at_review
    config.generate_on_add = settings.generate_on_add
    config.debug = settings.debug
    config.language = settings.language
    config.openai_api_key = settings.legacy_openai_key
    config.legacy_openai_model = settings.legacy_openai_model
    config.openai_endpoint = settings.legacy_openai_host
    config.did_dismiss_review_prompt = settings.did_dismiss_review_prompt
    config.did_dismiss_discord_prompt = settings.did_dismiss_discord_prompt
    config.did_see_free_plan_welcome = settings.did_see_free_plan_welcome
    config.did_see_generated_prompt_tip = settings.did_see_generated_prompt_tip
    config.did_dismiss_tutor_smart_field_tip = (
        settings.did_dismiss_tutor_smart_field_tip
    )
    config.did_see_tutor_web_search_note = settings.did_see_tutor_web_search_note
    config.did_see_one_deck_note = settings.did_see_one_deck_note
    config.prefers_writing_prompts = settings.prefers_writing_prompts


@republish_state
def set_tutor_docked(docked: bool) -> None:
    config.tutor_docked = docked


@republish_state
def set_tutor_in_toolbar(in_toolbar: bool) -> None:
    config.tutor_in_toolbar = in_toolbar


@republish_state
def mark_tutor_web_search_note_seen() -> None:
    config.did_see_tutor_web_search_note = True


@dataclass(frozen=True)
class Settings:
    generate_at_review: bool
    generate_on_add: bool
    debug: bool
    language: str
    legacy_openai_key: str | None
    legacy_openai_model: str
    legacy_openai_host: str | None
    did_dismiss_review_prompt: bool
    did_dismiss_discord_prompt: bool
    did_see_free_plan_welcome: bool
    did_see_generated_prompt_tip: bool
    did_dismiss_tutor_smart_field_tip: bool
    did_see_tutor_web_search_note: bool
    did_see_one_deck_note: bool
    prefers_writing_prompts: bool
