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

from anki.collection import Collection

from src.services.anki_history_service import read_history

DAY_MS = 86_400_000


def _collection(path: Path, reviews: list[tuple[int, int, int]]) -> Path:
    """A real collection whose revlog holds (id, usn, ease) reviews."""
    path.parent.mkdir(parents=True)
    col = Collection(str(path))
    assert col.db
    for review_id, usn, ease in reviews:
        col.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)"
            " values (?, 1, ?, ?, 1, 0, 2500, 6000, 1)",
            review_id,
            usn,
            ease,
        )
    col.close()
    return path


def test_finds_the_oldest_review_and_the_oldest_synced_one_across_profiles(
    tmp_path: Path,
) -> None:
    now = 1_800_000_000_000
    # An older profile, never synced, whose first entry is a manual reschedule.
    older = _collection(
        tmp_path / "Old" / "collection.anki2",
        [(now - 900 * DAY_MS, -1, 0), (now - 800 * DAY_MS, -1, 2)],
    )
    empty = _collection(tmp_path / "New" / "collection.anki2", [])

    # The open profile, as Anki reads it: synced since 300 days ago.
    open_reviews = (now - 500 * DAY_MS, now - 300 * DAY_MS)

    history = read_history(open_reviews, [older, empty], sync_signed_in=True)

    assert history.profiles == 3
    assert history.first_review_ms == now - 800 * DAY_MS
    assert history.first_synced_review_ms == now - 300 * DAY_MS
    assert history.sync_signed_in


def test_a_closed_profile_synced_only_by_its_first_upload_has_no_sync_history(
    tmp_path: Path,
) -> None:
    # Reviews its first upload carried (usn 0), and one not yet synced (-1).
    col = _collection(
        tmp_path / "Old" / "collection.anki2", [(1_000, -1, 3), (2_000, 0, 3)]
    )

    history = read_history((None, None), [col], sync_signed_in=False)

    assert history.first_review_ms == 1_000
    assert history.first_synced_review_ms is None


def test_skips_a_collection_it_cant_read(tmp_path: Path) -> None:
    col = _collection(tmp_path / "Main" / "collection.anki2", [(1_000, 2, 3)])
    broken = tmp_path / "Broken" / "collection.anki2"
    broken.parent.mkdir()
    broken.write_text("not a database")

    history = read_history((None, None), [col, broken], sync_signed_in=True)

    assert history.profiles == 2
    assert history.first_synced_review_ms == 1_000


def test_reading_a_closed_profile_leaves_no_files_behind(tmp_path: Path) -> None:
    closed = _collection(tmp_path / "Old" / "collection.anki2", [(1_000, 1, 3)])
    before = sorted(p.name for p in closed.parent.iterdir())

    read_history((None, None), [closed], sync_signed_in=False)

    assert sorted(p.name for p in closed.parent.iterdir()) == before
