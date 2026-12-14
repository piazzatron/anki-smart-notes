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

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fixtures import FakeAddonManager


def test_bump_usage_counter_shows_rate_dialog_for_paid_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.app_state
    import src.config
    import src.services.usage_service
    import src.ui.rate_dialog

    test_config = SimpleNamespace(did_show_rate_dialog=False)
    dialog = MagicMock()
    monkeypatch.setattr(src.config, "config", test_config)
    monkeypatch.setattr(src.services.usage_service, "bump_times_used", lambda: 21)
    monkeypatch.setattr(
        src.app_state,
        "app_state",
        SimpleNamespace(state={"status": "AUTHENTICATED"}),
    )
    monkeypatch.setattr(
        src.ui.rate_dialog, "RateDialog", MagicMock(return_value=dialog)
    )

    src.config.bump_usage_counter()

    assert test_config.did_show_rate_dialog is True
    dialog.exec.assert_called_once_with()


def test_get_install_id_returns_the_id_it_wrote_when_the_read_back_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.config

    # Another Anki rewriting meta.json mid-read makes Anki fall back to the
    # add-on's defaults, where install_id is null.
    class TornReadAddonManager(FakeAddonManager):
        def getConfig(self, addon_name: str) -> dict[str, Any]:
            return {"install_id": None}

    addon_manager = TornReadAddonManager()
    monkeypatch.setattr(src.config, "mw", SimpleNamespace(addonManager=addon_manager))

    install_id = src.config.get_install_id()

    assert install_id
    assert addon_manager.written_config == {"install_id": install_id}


def test_config_writes_stand_down_once_the_addon_files_start_changing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.config
    from src import addon_files

    # Anki has deleted the add-on's folder, so it finds no config to update.
    addon_manager = MagicMock()
    addon_manager.getConfig.return_value = None
    monkeypatch.setattr(src.config, "mw", SimpleNamespace(addonManager=addon_manager))
    monkeypatch.setattr(addon_files, "changing", True)

    src.config.Config().auth_token = "token"

    addon_manager.writeConfig.assert_not_called()
