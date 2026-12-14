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

import threading
import uuid
from typing import Any, Optional

from aqt import addons, mw

from . import addon_files
from .logger import logger
from .utils import USES_BEFORE_RATE_DIALOG

# Anki rewrites the whole config file on each write, and a read that lands mid-write
# gets the add-on's defaults (signed out, no install ID). Holding this around every
# read and write keeps them from overlapping.
_config_file_lock = threading.Lock()


class Config:
    """Fancy config class that uses the Anki addon manager to store config values.
    Writes happen on Anki's main thread: one made from background work is queued there."""

    openai_api_key: Optional[str]
    generate_at_review: bool
    generate_on_add: bool
    # Superseded by the usage_counts table; read once per profile to carry it over.
    times_used: Optional[int]
    last_seen_version: Optional[str]
    openai_endpoint: Optional[str]
    allow_empty_fields: bool
    last_message_id: int
    debug: bool
    language: str
    # The tutor opens docked on the main window's right, or in its own window.
    tutor_docked: bool
    # The tutor was open when Anki last closed, so it opens again on start.
    tutor_was_open: bool
    # The Tutor link shows in Anki's top bar.
    tutor_in_toolbar: bool
    did_see_tutor_intro: bool
    # The version the user updated from, which What's New lists changes since.
    changelog_since: Optional[str]
    auth_token: Optional[str]
    install_id: Optional[str]
    legacy_support: Optional[bool]
    did_dismiss_review_prompt: bool
    did_dismiss_discord_prompt: bool
    did_see_free_plan_welcome: bool
    did_see_generated_prompt_tip: bool
    # The tutor's one-time tip that a Smart Field could fill this in automatically.
    did_dismiss_tutor_smart_field_tip: bool
    # The tutor's one-time note, on its first web search card, that searches cost much more.
    did_see_tutor_web_search_note: bool
    # The field editor's one-time note on what a Smart Field for one deck does.
    did_see_one_deck_note: bool
    # The prompt mode new text and image fields open in: the one last saved with.
    # None until set (see build_settings).
    prefers_writing_prompts: Optional[bool]

    # Dialogs / Migrations
    did_show_chained_error_dialog: bool
    did_show_rate_dialog: bool
    did_show_premium_tts_dialog: bool
    did_click_rate_link: bool
    did_migrate_smart_fields_to_sqlite: bool

    # Deprecated fields:
    legacy_openai_model: str

    def __getattr__(self, key: str) -> object:
        if not mw:
            raise Exception("Error: mw not found")

        with _config_file_lock:
            config = mw.addonManager.getConfig(__name__)
        if not config:
            return None
        return config.get(key)

    def __setattr__(self, name: str, value: object) -> None:
        if not mw:
            raise Exception("Error: mw not found")

        # Anki is replacing or deleting the add-on's folder, config included.
        # The add-on restarts with Anki, so the write has nothing to land in.
        if addon_files.changing:
            logger.info(f"Skipping config write of {name}: add-on files are changing")
            return

        if threading.current_thread() is not threading.main_thread():
            mw.taskman.run_on_main(lambda: setattr(self, name, value))
            return

        with _config_file_lock:
            old_config = mw.addonManager.getConfig(__name__)
            if not old_config:
                raise Exception("Error: no config found")

            old_config[name] = value
            mw.addonManager.writeConfig(__name__, old_config)

    def restore_defaults(self) -> None:
        defaults = self._defaults()
        if not defaults:
            return

        for key, value in defaults.items():
            setattr(self, key, value)

    def _defaults(self) -> Optional[dict[str, Any]]:
        if not mw:
            return {}

        mgr = addons.AddonManager(mw)
        defaults = mgr.addonConfigDefaults("smart-notes")
        return defaults


config = Config()


def get_install_id() -> str:
    """A random ID for this Anki install, created on first use and kept for the
    install's lifetime. The server sends it to Amplitude as the device ID, which
    ties a signed-out install's events to the account it later signs in to."""
    # Return what was written rather than reading it back: another Anki process
    # rewriting the add-on's meta.json at the same moment can make the read
    # come back empty.
    install_id = config.install_id
    if not install_id:
        install_id = str(uuid.uuid4())
        config.install_id = install_id
    return install_id


def bump_usage_counter() -> None:
    from .app_state import app_state
    from .services.usage_service import bump_times_used

    if (
        bump_times_used() > USES_BEFORE_RATE_DIALOG
        and not config.did_show_rate_dialog
        and app_state.state["status"] == "AUTHENTICATED"
    ):
        from aqt import mw
        from aqt.qt import QApplication

        from .ui.rate_dialog import RateDialog

        config.did_show_rate_dialog = True
        # Over the window the generation ran from (the Browser, the editor), not the
        # main window behind it.
        dialog = RateDialog(QApplication.activeWindow() or mw)
        dialog.exec()
