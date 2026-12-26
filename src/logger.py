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

import contextlib
import logging
import os
import sys
from pathlib import Path

from aqt import mw


def setup_logger(append: bool = False) -> None:
    """Attaches the stdout and smart-notes.log handlers. A fresh start begins a new
    log beside the previous run's; `append` goes on with the current one, for
    reopening after a profile switch closed it."""
    if not mw:
        return

    # With the UTC offset, so a user's log lines up with the server's.
    formatter = logging.Formatter(
        "%(asctime)s %(name)s/%(filename)s: [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S%z",
    )
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    # Can't use config directly here to avoid cyclical import
    config = mw.addonManager.getConfig(__name__)
    if not config:
        return

    cleanup_logger()

    is_debug = bool(config.get("debug"))
    logger.setLevel(logging.DEBUG if is_debug else logging.INFO)
    logger.addHandler(stream_handler)
    # Anki (aqt/log.py) calls logging.basicConfig at startup, which puts its
    # own stdout handler on the root logger. Since "smart_notes" is a child of
    # root, every record we emit would print once via our stream_handler and
    # again via Anki's root handler. Stop propagation while our handlers are
    # attached so each line prints once. This only changes where records are
    # dispatched: our file handler still gets everything, and Sentry's
    # LoggingIntegration hooks Logger.callHandlers directly, so it still sees
    # every record too.
    logger.propagate = False

    if not os.getenv("IS_TEST"):
        try:
            # We've seen occasional reports of unwritable log files,
            # so make sure this doesn't block startup. See Sentry issue
            # 7548235574 - something do with a shared Anki folder.
            log_path = log_file_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if not append:
                _keep_previous_log(log_path)
            file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        except OSError as exc:
            logger.warning(
                "Could not open Smart Notes log file; "
                f"continuing with console logging only: {exc}"
            )
        else:
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

        logger.info(
            "Starting app with debug logging enabled"
            if is_debug
            else "Starting app with info logging enabled"
        )


def log_file_path() -> Path:
    """Where smart-notes.log lives: Anki's own folder for add-on logs, outside
    the add-on folder."""
    # Anki deletes the add-on folder to update the add-on. On Windows a file in
    # it that's open, even briefly by antivirus or another Anki, fails the
    # delete part way and leaves a broken install, so the log lives elsewhere.
    module = __name__.split(".", maxsplit=1)[0]
    return Path(mw.pm.base) / "logs" / "addons" / module / "smart-notes.log"  # type: ignore


def _keep_previous_log(log_path: Path) -> None:
    """Sets the last run's log aside as smart-notes.previous.log: restarting Anki is
    the first thing people try, and it would erase the log of the problem."""
    # Another Anki holding the file open fails this on Windows; the log then goes on
    # in the same file.
    with contextlib.suppress(OSError):
        log_path.replace(log_path.with_suffix(".previous.log"))


def cleanup_logger() -> None:
    # Close the handlers, not just drop them, so the log file isn't left open.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    # setup_logger turns propagation off while our handlers are attached.
    # Turn it back on now that they're gone, so logs emitted after shutdown or
    # an add-on update cleanup still reach Anki's root stdout handler instead
    # of being dropped. (Before setup_logger first runs, propagation is on by
    # default.)
    logger.propagate = True


logger = logging.getLogger("smart_notes")
