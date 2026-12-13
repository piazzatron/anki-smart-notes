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

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from aqt import mw

from ..logger import logger


@dataclass(frozen=True)
class AnkiHistory:
    """How long this Anki install has been studied and synced, across every
    profile: the oldest review (manual reschedules aside), and the oldest
    review that an incremental sync uploaded (revlog `usn` of 1 or more: a
    collection's first upload stamps the reviews it carries 0), which dates
    the AnkiWeb account it syncs to. Times are revlog ids, in milliseconds."""

    profiles: int
    first_review_ms: Optional[int]
    first_synced_review_ms: Optional[int]
    sync_signed_in: bool


# The oldest review (manual reschedules aside) and the oldest a sync uploaded.
_HISTORY_SQL = (
    "select min(case when ease != 0 then id end),"
    " min(case when usn > 0 then id end) from revlog"
)

Reviews = tuple[Optional[int], Optional[int]]


def open_profile_history() -> tuple[Reviews, list[Path]]:
    """The open profile's reviews, read through Anki, which sees what it hasn't
    written to disk yet, and the other profiles' collection files. Call on the
    main thread."""
    assert mw and mw.pm and mw.col and mw.col.db
    first, first_synced = mw.col.db.first(_HISTORY_SQL) or (None, None)
    base = Path(str(mw.pm.base))
    others = [
        path
        for name in mw.pm.profiles()
        if name != mw.pm.name
        and (path := base / str(name) / "collection.anki2").exists()
    ]
    return (first, first_synced), others


def read_history(
    open_reviews: Reviews, other_paths: list[Path], sync_signed_in: bool
) -> AnkiHistory:
    """Adds the closed profiles' collections, read read-only and immutable, so
    none is upgraded, rewritten, or left with -shm and -wal files."""
    reviews = [open_reviews]
    for path in other_paths:
        try:
            with sqlite3.connect(
                f"{path.as_uri()}?mode=ro&immutable=1", uri=True
            ) as db:
                reviews.append(db.execute(_HISTORY_SQL).fetchone())
        except sqlite3.Error:
            logger.warning(f"Couldn't read the review history in {path}", exc_info=True)
    firsts = [first for first, _ in reviews if first is not None]
    synced = [first_synced for _, first_synced in reviews if first_synced is not None]
    return AnkiHistory(
        profiles=len(reviews),
        first_review_ms=min(firsts, default=None),
        first_synced_review_ms=min(synced, default=None),
        sync_signed_in=sync_signed_in,
    )
