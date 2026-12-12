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

from typing import Any, Optional

from anki.cards import CardId
from anki.collection import SearchNode
from anki.decks import DeckId
from anki.models import NotetypeId
from aqt import QFont, QFormLayout, QMessageBox, QPushButton, Qt, dialogs, mw


def redraw_reviewer_if_showing(note_id: int) -> None:
    """Redraws the reviewer's card, on the side it's showing, if it belongs to
    `note_id`, so a newly generated field shows and its new audio is what plays
    and replays. Anki's own redraw reloads the card first, dropping its cached
    render and sound list."""
    if not mw or mw.state != "review":
        return
    card = mw.reviewer.card
    if card and card.nid == note_id:
        mw.reviewer._redraw_current_card()  # pyright: ignore[reportPrivateUsage]


def open_anki_browser() -> None:
    dialogs.open("Browser", mw)


def open_browser_on_field(
    note_type_id: int, deck_id: int, field_name: str
) -> dict[str, Any]:
    """Opens the Browser on a Smart Field's notes and selects one where generation
    can fill the field, so the generate banner is right there and enabled. Falls
    back to a note with the field empty, then to the first note. Returns which
    note it selected and what its generate controls offer, as `ui_view`
    properties."""
    # Imported here: generate_affordances depends on this module.
    from ..services.notes_service import escape_field_name
    from ..services.smart_field_service import smart_field_service
    from .generate_affordances import (
        fillable_card,
        guide_note_controls,
        pulse_editor,
        smart_field_inputs,
    )

    if not mw or not mw.col:
        return {}
    col = mw.col

    note_type = col.models.get(NotetypeId(note_type_id))
    if not note_type:
        return {}
    # Readable searches, since the user sees them. A deck-specific Smart Field only
    # applies to its own deck.
    nodes = [SearchNode(note=note_type["name"])]
    deck = col.decks.get(DeckId(deck_id), default=False) if deck_id != -1 else None
    if deck:
        nodes.append(SearchNode(deck=deck["name"]))
    search = col.build_search_string(*nodes)

    # `Field:` matches an empty field and `Field:_*` a filled one.
    empty_search = f'{search} "{escape_field_name(field_name)}:"'
    smart_field = next(
        (
            f
            for f in smart_field_service.get_smart_fields_for_note(
                note_type_id, DeckId(deck_id)
            )
            if f.target_field_name.lower() == field_name.lower()
        ),
        None,
    )
    inputs = smart_field_inputs(smart_field) if smart_field else []
    empty_cards = col.find_cards(empty_search)

    # Narrow to cards with a filled input, then confirm by the banner's own rule
    # (markup alone is empty to it). Then check empty cards, for an input that
    # another Smart Field fills first.
    filled_inputs = " or ".join(f'"{escape_field_name(name)}:_*"' for name in inputs)
    with_input = col.find_cards(f"{empty_search} ({filled_inputs})") if inputs else []
    card = fillable_card(with_input, field_name) or fillable_card(
        empty_cards, field_name
    )
    if card:
        cards, selected_by = [card], "fillable"
    elif empty_cards:
        cards, selected_by = list(empty_cards), "field_empty"
    else:
        cards = list(col.find_cards(search))
        selected_by = "first_card" if cards else "none_found"

    browser = dialogs.open("Browser", mw)
    if cards:
        # The editor pulses the field's controls once the note loads.
        pulse_editor(browser.editor, field_name)
    browser.search_for(search)
    if cards:
        browser.table.select_single_card(cards[0])

    view: dict[str, Any] = {
        "selected_by": selected_by,
        "matched_notes": len(col.find_notes(search)),
    }
    if cards:
        selected = col.get_card(CardId(cards[0]))
        view = {
            **view,
            "note_id": selected.nid,
            **guide_note_controls(selected, field_name),
        }
    return view


def show_message_box(
    message: str,
    details: Optional[str] = None,
    custom_ok: Optional[str] = None,
    show_cancel: bool = False,
):
    msg = QMessageBox()
    msg.setText(message)

    if details:
        msg.setInformativeText(details)

    # TODO: this custom_ok is getting put in the wrong position (left most), idk why
    ok_button = None
    if custom_ok:
        ok_button = QPushButton(custom_ok)
        msg.addButton(ok_button, QMessageBox.ButtonRole.ActionRole)

    else:
        msg.addButton(QMessageBox.StandardButton.Ok)

    if show_cancel:
        msg.addButton(QMessageBox.StandardButton.Cancel)

    val = msg.exec()
    return msg.clickedButton() == ok_button or val == QMessageBox.StandardButton.Ok


def default_form_layout() -> QFormLayout:
    form = QFormLayout()
    form.setVerticalSpacing(12)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft)
    return form


# UI constants
font_small = QFont()
font_small.setPointSize(10)

font_large = QFont()
font_large.setPointSize(16)
font_large.setBold(True)

font_bold = QFont()
font_bold.setBold(True)
font_bold.setPointSize(12)
