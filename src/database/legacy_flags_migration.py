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

from __future__ import annotations

import json

from aqt import mw

from .. import config as config_module
from ..logger import logger
from .connection import open_database

# The web app's one-time flags and prompt-mode preference lived in the add-on's
# config file, one typed key each and shared by every profile. Config key ->
# the store key the web app reads now.
LEGACY_FLAG_KEYS = {
    "did_dismiss_review_prompt": "didDismissReviewPrompt",
    "did_dismiss_discord_prompt": "didDismissDiscordPrompt",
    "did_see_generated_prompt_tip": "didSeeGeneratedPromptTip",
    "did_dismiss_tutor_smart_field_tip": "didDismissTutorSmartFieldTip",
    "did_see_tutor_web_search_note": "didSeeTutorWebSearchNote",
    "did_see_one_deck_note": "didSeeOneDeckNote",
    "prefers_writing_prompts": "prefersWritingPrompts",
}


def migrate_legacy_flags_to_store() -> None:
    """Moves the config file's web flags into every profile's store, once: the
    keys leave the config file, so a later start finds nothing to move."""
    if not mw:
        return
    addon_config = mw.addonManager.getConfig(config_module.__name__)
    if not addon_config:
        return
    legacy = {key: addon_config[key] for key in LEGACY_FLAG_KEYS if key in addon_config}
    if not legacy:
        return

    # A one-time flag that was never set is the same as a missing key, so only
    # the ones the user reached are carried over.
    flags = {
        LEGACY_FLAG_KEYS[key]: True
        for key, value in legacy.items()
        if value is True and key != "prefers_writing_prompts"
    }
    prefers_writing = legacy.get("prefers_writing_prompts")
    with open_database() as conn:
        # Before the prompt mode was ever saved, someone who already had text or
        # image fields wrote their prompts by hand (Describe it came later).
        wrote_prompts = {
            row["profile_name"]
            for row in conn.execute(
                "SELECT DISTINCT profile_name FROM smart_fields "
                "WHERE field_type IN ('chat', 'image')"
            )
        }
        conn.executemany(
            "INSERT OR IGNORE INTO store (profile_name, key, value) VALUES (?, ?, ?)",
            [
                (profile_name, key, json.dumps(value))
                for profile_name in map(str, mw.pm.profiles())
                for key, value in {
                    **flags,
                    "prefersWritingPrompts": (
                        profile_name in wrote_prompts
                        if prefers_writing is None
                        else prefers_writing
                    ),
                }.items()
            ],
        )

    for key in legacy:
        addon_config.pop(key)
    mw.addonManager.writeConfig(config_module.__name__, addon_config)
    logger.info(f"Moved {len(flags)} web flag(s) from the config file to the store")
