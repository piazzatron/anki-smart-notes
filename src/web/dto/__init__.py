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

# The web UI wire format, defined in one place (see specs/web-ui-architecture.md
# in the top-level repo). `models` holds the typed wire shapes, `builders` maps
# domain objects to them, and `parsers` maps command payloads back to domain
# objects. Callers use the package as `dto.<name>`.

from ...constants import GLOBAL_DECK_ID
from .builders import (
    build_generation_defaults,
    build_note_search_result,
    build_note_types_described,
    build_selection_changed,
    build_selection_cleared,
    build_settings,
    build_state,
    build_tutor_active_target,
    build_tutor_excluded_fields,
    build_tutor_instructions,
    build_tutor_prompts,
    build_tutor_settings,
)
from .models import (
    AnkiHistoryDto,
    NoteSearchResultDto,
    NoteTypesDescribeResultDto,
    PromptGenerateRequest,
    SettingsDto,
    SmartFieldDto,
    StateDto,
    TutorHistoryDto,
    TutorPromptDto,
    TutorRecordDto,
    TutorSettingsDto,
    TutorTargetDto,
)
from .parsers import (
    parse_account_refresh,
    parse_auth_exchange_code,
    parse_auth_logout,
    parse_chat_generation_settings,
    parse_custom_prompt,
    parse_feedback_kind,
    parse_feedback_message,
    parse_generation_defaults,
    parse_image_generation_settings,
    parse_image_model_suggest,
    parse_image_prompt_test,
    parse_note_search,
    parse_note_types_describe,
    parse_prompt_generate,
    parse_prompt_suggest,
    parse_random_test_card,
    parse_review_claim_step,
    parse_settings,
    parse_smart_field_create,
    parse_smart_field_id,
    parse_smart_field_update,
    parse_text_prompt_test,
    parse_tts_generation_settings,
    parse_tts_prompt_test,
    parse_tutor_add_note,
    parse_tutor_add_prompt,
    parse_tutor_append,
    parse_tutor_edit_field,
    parse_tutor_excluded_fields,
    parse_tutor_generate_media,
    parse_tutor_get_field,
    parse_tutor_history,
    parse_tutor_instructions,
    parse_tutor_prompts,
    parse_tutor_regenerate_fields,
    parse_tutor_set_docked,
    parse_tutor_set_in_toolbar,
    parse_tutor_set_suspended,
    parse_tutor_settings_update,
    parse_tutor_update_field,
    parse_ui_open_browser,
    parse_ui_window_opened,
)

__all__ = [
    "GLOBAL_DECK_ID",
    "TutorHistoryDto",
    "TutorPromptDto",
    "TutorSettingsDto",
    "TutorRecordDto",
    "TutorTargetDto",
    "AnkiHistoryDto",
    "NoteSearchResultDto",
    "NoteTypesDescribeResultDto",
    "PromptGenerateRequest",
    "SettingsDto",
    "SmartFieldDto",
    "StateDto",
    "build_tutor_active_target",
    "build_tutor_prompts",
    "build_tutor_settings",
    "build_generation_defaults",
    "build_note_search_result",
    "build_note_types_described",
    "build_selection_changed",
    "build_selection_cleared",
    "build_settings",
    "build_state",
    "parse_account_refresh",
    "parse_tutor_add_note",
    "parse_tutor_add_prompt",
    "parse_tutor_append",
    "parse_tutor_generate_media",
    "parse_tutor_set_docked",
    "parse_tutor_set_in_toolbar",
    "parse_tutor_get_field",
    "parse_tutor_history",
    "parse_tutor_prompts",
    "parse_tutor_settings_update",
    "parse_tutor_excluded_fields",
    "parse_tutor_regenerate_fields",
    "parse_tutor_set_suspended",
    "build_tutor_excluded_fields",
    "parse_tutor_instructions",
    "build_tutor_instructions",
    "parse_tutor_update_field",
    "parse_tutor_edit_field",
    "parse_auth_exchange_code",
    "parse_auth_logout",
    "parse_chat_generation_settings",
    "parse_feedback_kind",
    "parse_feedback_message",
    "parse_generation_defaults",
    "parse_image_generation_settings",
    "parse_image_prompt_test",
    "parse_note_search",
    "parse_note_types_describe",
    "parse_prompt_generate",
    "parse_image_model_suggest",
    "parse_prompt_suggest",
    "parse_random_test_card",
    "parse_review_claim_step",
    "parse_settings",
    "parse_smart_field_create",
    "parse_smart_field_id",
    "parse_smart_field_update",
    "parse_text_prompt_test",
    "parse_tts_generation_settings",
    "parse_custom_prompt",
    "parse_tts_prompt_test",
    "parse_ui_open_browser",
    "parse_ui_window_opened",
]
