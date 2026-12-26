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

from typing import cast

from anki.decks import DeckId, DeckTreeNode
from aqt import mw

from .constants import GLOBAL_DECK_ID, GLOBAL_DECK_NAME
from .logger import logger
from .services.smart_field_service import smart_field_service

cached_leaf_decks: dict[DeckId, str] = {}


def rebuild_deck_cache() -> None:
    """Call when decks change (create/rename/delete)."""
    global cached_leaf_decks
    cached_leaf_decks = _build_leaf_deck_map()


def clear_deck_cache() -> None:
    """Call when the profile closes: the next one has its own decks."""
    global cached_leaf_decks
    cached_leaf_decks = {}


# Slow af even with just a handful of decks, so cached and run off the main thread initially in hooks
# Theoretically probably a race condition


def deck_id_to_name_map() -> dict[DeckId, str]:
    global cached_leaf_decks

    if not cached_leaf_decks:
        cached_leaf_decks = _build_leaf_deck_map()

    return cached_leaf_decks


def smart_field_decks() -> dict[DeckId, str]:
    """The decks without subdecks, plus every other deck a Smart Field is saved for, so
    a field stays listed when its deck gets a subdeck."""
    decks = deck_id_to_name_map()
    if not mw or not mw.col:
        return decks

    saved_for = {
        scope.deck_id for scope in smart_field_service.get_every_profiles_scopes()
    }
    names = {
        deck_id: mw.col.decks.name_if_exists(deck_id)
        for deck_id in saved_for - decks.keys()
    }
    return decks | {
        deck_id: mw.col.decks.basename(name) for deck_id, name in names.items() if name
    }


def _build_leaf_deck_map() -> dict[DeckId, str]:
    if not mw or not mw.col:
        return {}

    leaves: list[DeckTreeNode] = []
    nodes = [mw.col.decks.deck_tree()]

    # Find the leaves of the deck tree
    while nodes:
        node = nodes.pop()
        if node.children:
            for child in node.children:
                nodes.append(child)
        else:
            leaves.append(node)

    deck_map = {cast(DeckId, node.deck_id): node.name for node in leaves}
    deck_map[GLOBAL_DECK_ID] = GLOBAL_DECK_NAME
    logger.debug("Cached leaf decks map")
    logger.debug(deck_map)
    return deck_map


def deck_name_to_id_map() -> dict[str, DeckId]:
    return {v: k for k, v in deck_id_to_name_map().items()}
