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

import base64
import json
import sys
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Optional, Union

import aqt.addcards
import aqt.editcurrent
from anki.cards import Card
from anki.collection import OpChanges
from anki.decks import DeckId
from anki.models import NotetypeId
from anki.notes import Note, NoteId
from anki.utils import ids2str
from aqt import editor, mw
from aqt.addcards import AddCards
from aqt.browser.browser import Browser
from aqt.editcurrent import EditCurrent
from aqt.qt import (
    QApplication,
    QBoxLayout,
    QColor,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QIcon,
    QLabel,
    QPixmap,
    QPushButton,
    QSize,
    QSizePolicy,
    Qt,
    QTimer,
    QVariantAnimation,
    QWidget,
    sip,
)
from aqt.theme import theme_manager

from .. import addon_files
from ..dag import generate_fields_dag
from ..generation_events import (
    editor_surface,
    record_editor_generation,
    track_skipped,
)
from ..logger import logger
from ..models.smart_fields import SmartField, TTSSmartFieldSettings
from ..prompt_fields import get_prompt_fields
from ..prompt_helpers import html_to_text
from ..services.smart_field_service import smart_field_service
from ..telemetry import track_event
from ..utils.notes_utils import note_decks
from .i18n import native_action_text

_BANNER_NAME = "smartNotesGenerateBanner"
# Stable names for the banner's buttons, which `cli/sn qt click` finds them by.
_GENERATE_NAME = "smartNotesGenerate"
_REGENERATE_NAME = "smartNotesRegenerate"

# The pycmd a field's Generate button sends, followed by ":<field index>".
GENERATE_FIELD_COMMAND = "smartNotesGenerateField"
# The pycmd an item Smart Notes adds to the experimental editor's in-page
# right-click menu sends: "<command>:<item>:<field index>".
FIELD_MENU_COMMAND = "smartNotesFieldMenu"

# Free in the Browser and both editors, and it pairs with Anki's Ctrl+Enter (Add).
# Ctrl+Shift+G is Anki's Grade Now in the Browser and Ctrl+Alt+G its Create
# Filtered Deck; Ctrl+Alt combinations are AltGr on many non-English keyboards.
GENERATE_SHORTCUT = "Ctrl+Shift+Return"
# The old shortcut, kept for people used to it. The Browser can't have it: it's
# Anki's own Grade Now there.
LEGACY_GENERATE_SHORTCUT = "Ctrl+Shift+G"

# Notes read per query when sizing up a selection.
_NOTES_PER_QUERY = 1000
# Bounds the notes Open Browser reads to find a card to fill: decks can be huge.
_CARDS_TO_CHECK = 50


def _shortcut_label() -> str:
    # Qt maps Ctrl to Cmd on macOS.
    return "⌘⇧↩" if sys.platform == "darwin" else "Ctrl+Shift+Enter"


def smart_field_inputs(smart_field: SmartField) -> list[str]:
    """The lowercase fields a Smart Field reads."""
    settings = smart_field.settings
    if isinstance(settings, TTSSmartFieldSettings):
        return [settings.source_field_name.lower()]
    return get_prompt_fields(settings.prompt_text)


def fillable_smart_fields(
    values: dict[str, str], smart_fields: Sequence[SmartField], *, include_manual: bool
) -> set[str]:
    """The lowercase names of a note's empty Smart Fields that generation could
    fill. Generation skips a field whose inputs are all empty, so each must read
    a field with text, or one generation fills first. `values` maps lowercase
    field names to values; `include_manual` counts disabled Smart Fields, which
    generate only when targeted or feeding the target."""
    empty = {
        name: smart_field_inputs(smart_field)
        for smart_field in smart_fields
        if (name := smart_field.target_field_name.lower()) in values
        and not values[name]
        and (include_manual or smart_field.enabled)
    }

    if not empty:
        return set()
    has_text = {name for name, value in values.items() if html_to_text(value)}

    # Each pass adds the fields whose inputs the previous passes can fill.
    fillable: set[str] = set()
    while True:
        added = {
            name
            for name, inputs in empty.items()
            if name not in fillable
            and (not inputs or any(i in has_text or i in fillable for i in inputs))
        }
        if not added:
            return fillable
        fillable |= added


def missing_inputs(
    values: dict[str, str], smart_fields: Sequence[SmartField], target: str
) -> list[str]:
    """The lowercase fields that `target`'s Smart Field reads, when none has
    text and no generation fills one first, so it would generate nothing, filled
    or not. Empty when it can generate. `values` maps lowercase field names to
    values."""
    name = target.lower()
    smart_field = next(
        (f for f in smart_fields if f.target_field_name.lower() == name), None
    )
    if smart_field is None or name in fillable_smart_fields(
        {**values, name: ""}, smart_fields, include_manual=True
    ):
        return []
    return smart_field_inputs(smart_field)


def missing_inputs_message(card: Card, target: str) -> Optional[str]:
    """When `target`'s Smart Field can't generate on the card's note because its
    inputs are empty, records the skip and returns the popup naming the fields to
    fill first."""
    note = card.note()
    smart_fields = smart_field_service.get_smart_fields_for_note(
        note.mid, card.did, include_global=True
    )
    values = {name.lower(): value for name, value in note.items()}
    missing = missing_inputs(values, smart_fields, target)
    if not missing:
        return None

    names = {name.lower(): name for name in note.keys()}  # noqa: SIM118
    track_skipped("inputs_empty", editor_surface(note))
    return native_action_text("fill_inputs_first").format(
        field=target, fields=", ".join(names.get(f, f) for f in missing)
    )


@dataclass(frozen=True)
class SelectionActions:
    """What a set of notes offers the generate banner. Only enabled Smart Fields
    count, since batch generation skips disabled ones."""

    note_count: int
    has_smart_fields: bool
    # Some note has an empty Smart Field...
    has_empty: bool
    # ...that generation could fill (`fillable_smart_fields`).
    can_generate: bool
    # Some note has a filled Smart Field.
    can_regenerate: bool
    # For one note, how many fields each button fills (0 shows no count).
    generate_count: int = 0
    regenerate_count: int = 0


def regenerable_smart_fields(
    values: dict[str, str], smart_fields: Sequence[SmartField]
) -> set[str]:
    """The lowercase names of a note's Smart Fields that regenerating would run:
    each one on the note whose inputs aren't all empty. `values` maps lowercase
    field names to values."""
    targets = {f.target_field_name.lower() for f in smart_fields} & set(values)
    return {name for name in targets if not missing_inputs(values, smart_fields, name)}


def note_actions(
    values: dict[str, str], smart_fields: Sequence[SmartField]
) -> SelectionActions:
    """What one note offers the generate banner. `values` maps lowercase field
    names to values; disabled Smart Fields are ignored."""
    enabled = [f for f in smart_fields if f.enabled]
    targets = {f.target_field_name.lower() for f in enabled} & set(values)
    fillable = fillable_smart_fields(values, enabled, include_manual=False)
    regenerable = regenerable_smart_fields(values, enabled)
    return SelectionActions(
        note_count=1,
        has_smart_fields=bool(targets),
        has_empty=any(not values[name] for name in targets),
        can_generate=bool(fillable),
        can_regenerate=any(values[name] for name in regenerable),
        generate_count=len(fillable),
        regenerate_count=len(regenerable),
    )


def selected_notes(
    decks: dict[NoteId, DeckId],
) -> Iterator[tuple[dict[str, str], list[SmartField]]]:
    """Each note's fields (lowercase name to value) with its enabled Smart Fields,
    resolved by the deck `note_decks` gives it, for the notes that have any.
    Reads the notes' raw fields in chunks rather than loading each Note: a
    selection can be the whole collection."""
    if not mw or not mw.col or not mw.col.db:
        return
    db = mw.col.db

    enabled_by_type_and_deck: dict[tuple[int, int], list[SmartField]] = {}
    field_names_by_type: dict[int, list[str]] = {}
    note_ids = list(decks)
    for start in range(0, len(note_ids), _NOTES_PER_QUERY):
        chunk = note_ids[start : start + _NOTES_PER_QUERY]
        rows = db.all(f"select id, mid, flds from notes where id in {ids2str(chunk)}")
        for note_id, note_type_id, fields in rows:
            key = (note_type_id, decks[note_id])
            if key not in enabled_by_type_and_deck:
                enabled_by_type_and_deck[key] = [
                    smart_field
                    for smart_field in smart_field_service.get_smart_fields_for_note(
                        note_type_id, key[1], include_global=True
                    )
                    if smart_field.enabled
                ]
            smart_fields = enabled_by_type_and_deck[key]
            if not smart_fields:
                continue

            if note_type_id not in field_names_by_type:
                note_type = mw.col.models.get(note_type_id)
                field_names_by_type[note_type_id] = (
                    [field["name"].lower() for field in note_type["flds"]]
                    if note_type
                    else []
                )
            values = dict(zip(field_names_by_type[note_type_id], fields.split("\x1f")))
            yield values, smart_fields


def selection_actions(card_ids: Sequence[int]) -> SelectionActions:
    """Sizes up selected cards for the banner. Each note resolves its Smart Fields
    by the same card as batch generation (`note_decks`)."""
    decks = note_decks(card_ids)
    has_smart_fields = has_empty = can_generate = can_regenerate = False

    # This runs on every selection change, so it stops once both buttons apply.
    for values, smart_fields in selected_notes(decks):
        note = note_actions(values, smart_fields)
        has_smart_fields = has_smart_fields or note.has_smart_fields
        has_empty = has_empty or note.has_empty
        can_generate = can_generate or note.can_generate
        can_regenerate = can_regenerate or note.can_regenerate
        if can_generate and can_regenerate:
            return SelectionActions(len(decks), True, True, True, True)

    return SelectionActions(
        len(decks), has_smart_fields, has_empty, can_generate, can_regenerate
    )


def most_common_note_type(card_ids: Sequence[int]) -> Optional[int]:
    """The note type most of the cards' notes have, counting each note once."""
    if not mw or not mw.col or not mw.col.db or not card_ids:
        return None
    return mw.col.db.scalar(
        "select mid from notes where id in "
        f"(select nid from cards where id in {ids2str(card_ids)}) "
        "group by mid order by count(*) desc limit 1"
    )


def fillable_card(card_ids: Sequence[int], field_name: str) -> Optional[int]:
    """The first of the cards (checking at most `_CARDS_TO_CHECK`) on which the
    editor can generate `field_name`, with Smart Fields resolved by the card's
    deck as the editor does. An enabled field must be one the banner's Generate
    fills; a disabled one, one its own field button fills."""
    if not mw or not mw.col or not mw.col.db:
        return None
    col, db = mw.col, mw.col.db
    target = field_name.lower()

    # Read raw fields rather than loading each Note.
    checked = list(card_ids[:_CARDS_TO_CHECK])
    cards = {
        card_id: (note_id, deck_id)
        for card_id, note_id, deck_id in db.all(
            f"select id, nid, did from cards where id in {ids2str(checked)}"
        )
    }
    notes = {
        note_id: (note_type_id, fields)
        for note_id, note_type_id, fields in db.all(
            "select id, mid, flds from notes where id in "
            + ids2str({note_id for note_id, _ in cards.values()})
        )
    }

    smart_fields_by_type_and_deck: dict[tuple[int, int], list[SmartField]] = {}
    for card_id in checked:
        note_id, deck_id = cards[card_id]
        note_type_id, fields = notes[note_id]
        key = (note_type_id, deck_id)
        if key not in smart_fields_by_type_and_deck:
            smart_fields_by_type_and_deck[key] = (
                smart_field_service.get_smart_fields_for_note(
                    note_type_id, deck_id, include_global=True
                )
            )
        smart_fields = smart_fields_by_type_and_deck[key]
        smart_field = next(
            (f for f in smart_fields if f.target_field_name.lower() == target), None
        )
        note_type = col.models.get(note_type_id)
        if not smart_field or not note_type:
            continue
        names = [field["name"].lower() for field in note_type["flds"]]
        values = dict(zip(names, fields.split("\x1f")))
        if target in fillable_smart_fields(
            values, smart_fields, include_manual=not smart_field.enabled
        ):
            return card_id
    return None


# Material Design "creation" (sparkles), the icon set Anki's editor uses.
_SPARKLE_PATH = "M19,1L17.74,3.75L15,5L17.74,6.26L19,9L20.25,6.26L23,5L20.25,3.75M9,4L6.5,9.5L1,12L6.5,14.5L9,20L11.5,14.5L17,12L11.5,9.5M19,15L17.74,17.74L15,19L17.74,20.25L19,23L20.25,20.25L23,19L20.25,17.74"


# Sized from the editor toolbar's buttons (Fields..., Cards..., Preview: 15px
# text, 5px corners), with a little more room.
_BUTTON_PADDING = 12
_BUTTON_HEIGHT = 28


def _sparkle_color() -> str:
    """The sparkle's yellow, like the ✨ emoji: the one touch of colour on the
    plain buttons."""
    return "#fbbf24" if theme_manager.night_mode else "#f59e0b"


def _banner_style() -> str:
    # Both buttons are styled in full rather than left to the platform's native
    # button, which has its own height and padding on macOS and wouldn't match.
    if theme_manager.night_mode:
        # A step lighter than the #363636 card, with a light edge, so the
        # buttons stand off it.
        fg, button, border, hover = "#f4f4f5", "#4a4a4e", "#5e5e63", "#555559"
        pressed = "#3e3e42"
        disabled_bg, disabled_fg = (
            "rgba(255, 255, 255, 0.06)",
            "rgba(255, 255, 255, 0.35)",
        )
    else:
        fg, button, border, hover = "#1d1d1f", "#fcfcfc", "#c4c4c4", "#f2f2f2"
        pressed = "#e4e4e6"
        disabled_bg, disabled_fg = "rgba(0, 0, 0, 0.05)", "rgba(0, 0, 0, 0.35)"
    # Anki's own container look, as on the deck list: its raised canvas colour
    # and subtle border (the drop shadow is set in `make_generate_banner`).
    muted = "#a1a1a6" if theme_manager.night_mode else "#6b6b70"
    card, card_border = (
        ("#363636", "#252525") if theme_manager.night_mode else ("white", "#e4e4e4")
    )
    return f"""
        QFrame#{_BANNER_NAME} {{
            background: {card}; border: 1px solid {card_border}; border-radius: 12px;
        }}
        QFrame#{_BANNER_NAME} QLabel {{
            font-size: 14px; color: {muted};
            /* Mirrors the buttons' inner padding on the left. */
            padding-right: {_BUTTON_PADDING}px;
        }}
        QFrame#{_BANNER_NAME} QPushButton {{
            font-size: 15px; padding: 0 {_BUTTON_PADDING}px; margin: 0; border-radius: 5px;
            color: {fg}; background: {button}; border: 1px solid {border};
        }}
        QFrame#{_BANNER_NAME} QPushButton:hover {{ background: {hover}; }}
        QFrame#{_BANNER_NAME} QPushButton:pressed {{ background: {pressed}; }}
        QFrame#{_BANNER_NAME} QPushButton:disabled,
        QFrame#{_BANNER_NAME} QPushButton#{_GENERATE_NAME}:disabled {{
            color: {disabled_fg}; background: {disabled_bg}; border: 1px solid transparent;
        }}
    """


# Material Design "refresh", for Regenerate. Its shape fills less of the 24px
# square than the sparkle's, so it's drawn from a tighter view box to match.
_REFRESH_VIEW_BOX = "2 2 20 20"
_REFRESH_PATH = "M17.65,6.35C16.2,4.9 14.21,4 12,4A8,8 0 0,0 4,12A8,8 0 0,0 12,20C15.73,20 18.84,17.45 19.73,14H17.65C16.83,16.33 14.61,18 12,18A6,6 0 0,1 6,12A6,6 0 0,1 12,6C13.66,6 15.14,6.69 16.22,7.78L13,11H20V4L17.65,6.35Z"


def _action_icon(path: str, view_box: str = "0 0 24 24") -> QIcon:
    """A button's icon: yellow while it's clickable and grey when disabled."""
    yellow = _sparkle_color()
    # macOS doesn't grey a coloured icon on a disabled button itself.
    grey = "#8a8a8e" if theme_manager.night_mode else "#a1a1a6"
    icon = QIcon(_icon_pixmap(path, 14, yellow, view_box))
    icon.addPixmap(_icon_pixmap(path, 14, grey, view_box), QIcon.Mode.Disabled)
    return icon


# Icons are drawn at this many times their size and marked as such, so they stay
# sharp on any screen (macOS Retina is 2x, some Windows displays 3x).
_ICON_SCALE = 4


def _icon_pixmap(
    path: str, size: int, color: str, view_box: str = "0 0 24 24"
) -> QPixmap:
    """A `size`-point icon drawn straight from its vector path at `_ICON_SCALE`
    times that, never scaled up from a smaller bitmap."""
    pixels = size * _ICON_SCALE
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{pixels}" height="{pixels}"'
        f' viewBox="{view_box}"><path fill="{color}" d="{path}"/></svg>'
    )
    pixmap = QPixmap()
    pixmap.loadFromData(svg.encode(), "SVG")
    pixmap.setDevicePixelRatio(_ICON_SCALE)
    return pixmap


class _FittingLabel(QLabel):
    """One line of text, shown whole or not at all, so it never clips and never
    squeezes the buttons beside it. A cut-off count ("1 n…" for 11 notes) would
    misread, so it isn't elided. The full text is its tooltip."""

    def __init__(self) -> None:
        super().__init__()
        self._full_text = ""
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._fit()

    def resizeEvent(self, a0: Any) -> None:  # noqa: N802
        super().resizeEvent(a0)
        self._fit()

    def _fit(self) -> None:
        fits = self.fontMetrics().horizontalAdvance(self._full_text) <= self.width()
        self.setText(self._full_text if fits else "")


class _GenerateBanner(QFrame):
    """The banner's frame. As it narrows, its buttons first take their short
    labels, then sit one above the other, so a narrow pane never clips a label."""

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # One short button wide: `_arrange_banner` handles anything wider.
        hint = super().minimumSizeHint()
        layout = self.layout()
        if (
            not isinstance(layout, QBoxLayout)
            or layout.direction() == QBoxLayout.Direction.TopToBottom
        ):
            return hint
        buttons = _banner_buttons(self)
        return QSize(
            hint.width()
            - sum(button.minimumWidth() for button in buttons)
            - 2 * layout.spacing()
            + max(_label_widths(self, "short")),
            hint.height(),
        )

    def resizeEvent(self, a0: Any) -> None:  # noqa: N802
        super().resizeEvent(a0)
        _arrange_banner(self)


def _label_widths(banner: QFrame, size: str) -> list[int]:
    """The width each banner button needs for its widest "full" or "short"
    label, as `update_generate_banner` measured it."""
    return [button.property(f"{size}_width") or 0 for button in _banner_buttons(banner)]


def _arrange_banner(banner: QFrame) -> None:
    """Fits the banner's buttons to its width: full labels side by side, then
    short labels side by side, then short labels stacked."""
    layout = banner.layout()
    if not isinstance(layout, QBoxLayout):
        return
    # From the frame's own width: the layout's is unset until its next pass.
    margins = layout.contentsMargins()
    room = (
        banner.contentsRect().width()
        - margins.left()
        - margins.right()
        - 2 * layout.spacing()
    )
    size = "full" if room >= sum(_label_widths(banner, "full")) else "short"
    widths = _label_widths(banner, size)
    stacked = room < sum(widths)
    banner.setProperty("label_size", size)

    layout.setDirection(
        QBoxLayout.Direction.TopToBottom
        if stacked
        else QBoxLayout.Direction.LeftToRight
    )
    for button, width in zip(_banner_buttons(banner), widths):
        # Stacked buttons share a width, so their edges line up.
        button.setFixedWidth(max(widths) if stacked else width)
        # A running generation's animated label is left alone.
        text = button.property(f"{size}_text")
        if text and not button.property("working"):
            button.setText(text)
    # The text has no room beside stacked buttons.
    banner.findChild(_FittingLabel, "summary").setVisible(not stacked)
    banner.updateGeometry()


def make_generate_banner(
    on_generate: Callable[[bool], None],
    *,
    generate_label: str,
    generate_short_label: str,
) -> QFrame:
    """A hidden banner with a generate-empty-fields button labelled
    `generate_label` (`generate_short_label` when it's narrow) and Regenerate
    all fields. `on_generate(overwrite_fields)` runs a
    button's generation; fill it in with `update_generate_banner`."""
    banner = _GenerateBanner()
    banner.setObjectName(_BANNER_NAME)
    regenerate_label = native_action_text("regenerate_all_fields")
    banner.setProperty("generate_label", generate_label)
    banner.setProperty("regenerate_label", regenerate_label)
    banner.setProperty("generate_short_label", generate_short_label)
    banner.setProperty("regenerate_short_label", native_action_text("regenerate_all"))
    banner.setStyleSheet(_banner_style())
    # Only as tall as its buttons, stacked or not.
    banner.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    # The soft shadow of Anki's deck list card; stylesheets can't draw one.
    shadow = QGraphicsDropShadowEffect(banner)
    # Faint in dark mode, where a dark shadow on a dark window reads as a halo.
    shadow.setBlurRadius(4 if theme_manager.night_mode else 6)
    shadow.setOffset(0, 1)
    shadow.setColor(QColor(0, 0, 0, 45 if theme_manager.night_mode else 40))
    banner.setGraphicsEffect(shadow)
    banner.hide()

    layout = QHBoxLayout(banner)
    # The same padding on every side.
    layout.setContentsMargins(6, 6, 6, 6)
    layout.setSpacing(8)

    generate = QPushButton(f" {generate_label}")
    generate.setObjectName(_GENERATE_NAME)
    generate.setIcon(_action_icon(_SPARKLE_PATH))
    generate.setIconSize(QSize(14, 14))
    generate.setFixedHeight(_BUTTON_HEIGHT)
    generate.clicked.connect(lambda: on_generate(False))
    layout.addWidget(_cursor_holder(generate), 0, Qt.AlignmentFlag.AlignLeft)

    regenerate = QPushButton(f" {regenerate_label}")
    regenerate.setObjectName(_REGENERATE_NAME)
    regenerate.setIcon(_action_icon(_REFRESH_PATH, _REFRESH_VIEW_BOX))
    regenerate.setIconSize(QSize(14, 14))
    regenerate.setFixedHeight(_BUTTON_HEIGHT)
    regenerate.clicked.connect(lambda: on_generate(True))
    layout.addWidget(_cursor_holder(regenerate), 0, Qt.AlignmentFlag.AlignLeft)

    # The buttons come first; the text, secondary, takes the rest of the row,
    # right-aligned.
    summary = _FittingLabel()
    summary.setObjectName("summary")
    summary.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    layout.addWidget(summary, 1)

    return banner


def _cursor_holder(button: QPushButton) -> QWidget:
    """Wraps a banner button in a widget that shows its cursor while it's
    disabled: Qt never shows a disabled widget's own cursor."""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(button)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return holder


def _set_button_enabled(button: QPushButton, enabled: bool) -> None:
    """Enables or disables a banner button, with the cursor saying which, like
    Anki's own buttons: the not-allowed cursor while it's disabled."""
    button.setEnabled(enabled)
    # A disabled button lets the mouse through to its holder, whose cursor and
    # tooltip then show, from the next mouse move even if it's already there.
    button.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not enabled)
    holder = button.parentWidget()
    if holder:
        holder.setCursor(
            Qt.CursorShape.ArrowCursor if enabled else Qt.CursorShape.ForbiddenCursor
        )


def update_generate_banner(
    banner: QFrame, summary: str, actions: SelectionActions, *, one_note: bool
) -> None:
    """Shows the banner with `summary` on the left (none when empty), enabling
    the buttons that apply, or hides it when the notes have no Smart Fields.
    `one_note` words the tooltips for a single note rather than a selection."""
    if not actions.has_smart_fields:
        banner.hide()
        return

    banner.findChild(_FittingLabel, "summary").set_full_text(summary)

    generate = banner.findChild(QPushButton, _GENERATE_NAME)
    _set_button_enabled(generate, actions.can_generate)
    if actions.can_generate:
        tip = native_action_text(
            "fill_note_tip" if one_note else "generate_empty_fields_tip"
        ).format(shortcut=_shortcut_label())
    elif actions.has_empty:
        tip = native_action_text("inputs_empty_tip")
    else:
        tip = native_action_text("all_filled_tip")
    _set_tooltip(generate, tip)

    regenerate = banner.findChild(QPushButton, _REGENERATE_NAME)
    _set_button_enabled(regenerate, actions.can_regenerate)
    if not actions.can_regenerate:
        tip = native_action_text("nothing_to_regenerate_tip")
    else:
        tip = native_action_text(
            "regenerate_note_tip" if one_note else "regenerate_all_tip"
        )
    _set_tooltip(regenerate, tip)

    # For one note the labels count the fields each fills: "(3)", none for 0 or
    # for a disabled button, which fills nothing.
    generating = f" {native_action_text('generating')}..."
    for button, name, count in (
        (generate, "generate", actions.generate_count if actions.can_generate else 0),
        (
            regenerate,
            "regenerate",
            actions.regenerate_count if actions.can_regenerate else 0,
        ),
    ):
        for size, label_key in (("full", "label"), ("short", "short_label")):
            text = f" {banner.property(f'{name}_{label_key}')}"
            counted = f"{text} ({count})"
            button.setProperty(f"{size}_text", counted if count else text)
            button.setProperty(
                f"{size}_width", _widest(button, [text, counted, generating])
            )
    _arrange_banner(banner)
    banner.show()


def _set_tooltip(button: QPushButton, tip: str) -> None:
    """Sets a banner button's tooltip on its holder, so it shows while the
    button lets the mouse through."""
    holder = button.parentWidget()
    (holder or button).setToolTip(tip)


def _widest(button: QPushButton, texts: list[str]) -> int:
    """The width the button needs for its widest label. The banner fixes it at
    that, so clicking it (Generating, then a new count) never moves it."""
    current = button.text()
    widths = []
    for text in texts:
        button.setText(text)
        widths.append(button.sizeHint().width())
    button.setText(current)
    return max(widths)


def add_generate_banner(b: Browser, on_generate: Callable[[bool], None]) -> None:
    """Adds the generate banner above the Browser's table and editor."""
    banner = make_generate_banner(
        on_generate,
        generate_label=native_action_text("generate_empty_fields"),
        generate_short_label=native_action_text("generate_empty"),
    )
    b.form.verticalLayout_3.insertWidget(0, banner)
    refresh_banner(b)


def refresh_banner(b: Browser) -> None:
    """Updates the Browser's banner for its selection."""
    # An edit or generation can finish after the Browser closed: its table is
    # torn down first, then the window itself is deleted.
    if (
        addon_files.changing
        or sip.isdeleted(b)
        or getattr(b, "_closeEventHasCleanedUp", False)
    ):
        return
    banner: Optional[QFrame] = b.findChild(QFrame, _BANNER_NAME)
    if not banner:
        return

    actions = selection_actions(b.selected_cards())
    # One note gets the banner in the editor pane instead.
    if actions.note_count < 2:
        banner.hide()
        return
    summary = native_action_text("notes_selected").format(count=actions.note_count)
    update_generate_banner(banner, summary, actions, one_note=False)
    track_banner_view(b, actions)


def track_banner_view(b: Browser, actions: SelectionActions) -> None:
    """Sends `ui_view` for the Browser's generate banner, above the table or in
    its editor pane, the first time the window shows it, with what it offered."""
    if not actions.has_smart_fields or getattr(b, "_smart_notes_banner_viewed", False):
        return
    b._smart_notes_banner_viewed = True  # type: ignore
    track_event(
        "ui_view",
        {
            "surface": "browser.generate_banner",
            "selected_notes": actions.note_count,
            "generate": _generate_state(actions),
        },
    )


def _generate_state(actions: SelectionActions) -> str:
    """Whether the banner's Generate is enabled, or the reason its tooltip gives
    for being disabled."""
    if actions.can_generate:
        return "enabled"
    return "inputs_empty" if actions.has_empty else "all_filled"


def guide_note_controls(card: Card, field_name: str) -> dict[str, Any]:
    """What the editor's generate controls offer on the card's note, as the
    first-field guide's `ui_view` properties: the banner's two buttons and
    `field_name`'s own button, worked out as `_draw_editor` draws them."""
    note = card.note()
    smart_fields = smart_field_service.get_smart_fields_for_note(
        note.mid, card.did, include_global=True
    )
    values = {name.lower(): value for name, value in note.items()}
    actions = note_actions(values, smart_fields)

    if field_name.lower() not in {f.target_field_name.lower() for f in smart_fields}:
        field_button = "hidden"
    elif missing_inputs(values, smart_fields, field_name):
        field_button = "inputs_empty"
    else:
        field_button = "enabled"
    if not actions.has_smart_fields:
        generate = regenerate = "hidden"
    else:
        generate = _generate_state(actions)
        regenerate = "enabled" if actions.can_regenerate else "nothing_to_regenerate"
    return {
        "generate": generate,
        "regenerate": regenerate,
        "field_button": field_button,
        # The pulse plays on the field's button whenever it's drawn.
        "pulsed": field_button != "hidden",
    }


def generate_from_banner(b: Browser) -> bool:
    """Clicks the Browser banner's Generate empty fields, if it's showing and
    enabled. Returns whether it did."""
    banner: Optional[QFrame] = b.findChild(QFrame, _BANNER_NAME)
    generate = banner.findChild(QPushButton, _GENERATE_NAME) if banner else None
    if not banner or not banner.isVisible() or not generate or not generate.isEnabled():
        return False
    generate.click()
    return True


def on_operation_did_execute(changes: OpChanges, handler: Optional[object]) -> None:
    """Refreshes the banner after an edit made in the Browser: the classic editor
    passes itself as the handler, the experimental one its window."""
    if not changes.note_text:
        return
    window = (
        handler
        if isinstance(handler, Browser)
        else getattr(handler, "parentWindow", None)
    )
    if isinstance(window, Browser):
        refresh_banner(window)


_EDITOR_CUES_JS = """
(() => {
  const { fields, command, generate, regenerate, generating } = %s;
  // Material Design icons, the set Anki's editor uses: "creation" (sparkles) and "refresh".
  const SPARKLE_ICON = '<svg viewBox="0 0 24 24"><path d="M19,1L17.74,3.75L15,5L17.74,6.26L19,9L20.25,6.26L23,5L20.25,3.75M9,4L6.5,9.5L1,12L6.5,14.5L9,20L11.5,14.5L17,12L11.5,9.5M19,15L17.74,17.74L15,19L17.74,20.25L19,23L20.25,20.25L23,19L20.25,17.74"/></svg>';
  const REFRESH_ICON = '<svg viewBox="2 2 20 20"><path d="M17.65,6.35C16.2,4.9 14.21,4 12,4A8,8 0 0,0 4,12A8,8 0 0,0 12,20C15.73,20 18.84,17.45 19.73,14H17.65C16.83,16.33 14.61,18 12,18A6,6 0 0,1 6,12A6,6 0 0,1 12,6C13.66,6 15.14,6.69 16.22,7.78L13,11H20V4L17.65,6.35Z"/></svg>';
  if (!document.getElementById("sn-cue-style")) {
    const style = document.createElement("style");
    style.id = "sn-cue-style";
    // Anki styles every editor button, so reset it first.
    style.textContent = `
      /* Anki's own button look, sized to fit the label row; the green icon marks a Smart Field. */
      button.sn-gen {
        all: unset; display: inline-flex; align-items: center; align-self: center;
        gap: 3px; margin-inline-start: 12px; padding: 0 8px; border-radius: 5px;
        font-size: 13px; font-weight: 500; line-height: 18px; cursor: pointer;
        color: var(--fg); background: var(--button-bg);
        border: 1px solid var(--border); border-bottom-color: var(--shadow);
      }
      button.sn-gen:hover:enabled:not(.sn-blocked) { border-color: var(--button-hover-border); }
      /* In dark mode Anki's button colours sit too close to the editor's. */
      .night-mode button.sn-gen { background: #45454a; border-color: #5e5e63; }
      .night-mode button.sn-gen:hover:enabled:not(.sn-blocked) { background: #505055; border-color: #6e6e74; }
      /* Pressed: sinks a little, like Anki's own buttons. */
      button.sn-gen:active:enabled:not(.sn-blocked) {
        transform: translateY(1px); filter: brightness(0.9);
        box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.18);
      }
      button.sn-gen:disabled { opacity: 0.45; cursor: not-allowed; }
      button.sn-gen.sn-blocked { opacity: 0.45; }
      /* In a narrow editor the button wraps below the field's name, rather than
         squeezing the name onto a line apart from its collapse arrow. */
      .label-container:has(> .sn-cue) { flex-wrap: wrap; row-gap: 2px; }
      .label-container:has(> .sn-cue) > .collapse-label { white-space: nowrap; }
      /* Draws the eye when the first-field guide opens the Browser here. */
      button.sn-gen.sn-pulse { animation: sn-pulse 1s ease-in-out 3; }
      @keyframes sn-pulse {
        0%%, 100%% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0); }
        50%% { box-shadow: 0 0 0 4px rgba(245, 158, 11, 0.45); }
      }
      .sn-labels { display: inline-grid; justify-items: center; }
      .sn-labels > .sn-label { grid-area: 1 / 1; display: inline-flex; align-items: center; gap: 3px; }
      .sn-labels > .sn-hidden { visibility: hidden; }
      .sn-dots { display: inline-block; width: 1.1em; text-align: start; margin-inline-start: -3px; }
      .sn-dots::after { content: ""; animation: sn-dots 1.2s steps(1) infinite; }
      @keyframes sn-dots {
        0%% { content: ""; } 25%% { content: "."; } 50%% { content: ".."; } 75%% { content: "..."; }
      }
      /* Action icons are yellow, like the ✨ emoji, while they're clickable. */
      button.sn-gen svg { width: 14px; height: 14px; fill: #f59e0b; }
      .night-mode button.sn-gen svg { fill: #fbbf24; }
      button.sn-gen:disabled svg, button.sn-gen.sn-blocked svg { fill: var(--fg-subtle); }
    `;
    document.head.appendChild(style);
  }

  // Svelte renders the fields after loadNote, so wait for them.
  const apply = (tries) => {
    document.querySelectorAll(".sn-cue").forEach((el) => el.remove());
    let missing = false;
    for (const field of fields) {
      const container = document.querySelector(
        `.field-container[data-index="${field.index}"]`
      );
      // Beside the collapse toggle rather than inside it, so a click doesn't collapse the field.
      const label = container?.querySelector(".collapse-label");
      if (!label) {
        missing = true;
        continue;
      }
      const button = document.createElement("button");
      button.className = "sn-cue sn-gen";
      button.tabIndex = -1;
      button.title = field.title;
      button.disabled = !field.enabled || field.working;
      button.classList.toggle("sn-blocked", field.blocked);
      const icon = field.empty ? SPARKLE_ICON : REFRESH_ICON;
      // Redraws restart the pulse where it was, so it plays through once.
      if (field.pulse !== null) {
        button.classList.add("sn-pulse");
        button.style.animationDelay = `-${field.pulse}ms`;
      }
      // Every label the button can show sits in one grid cell, only the current
      // one visible, so the button is always as wide as the widest and never
      // changes width when clicked. Each carries its icon, so both centre together.
      const labels = document.createElement("span");
      labels.className = "sn-labels";
      const shown = field.working ? generating : field.empty ? generate : regenerate;
      for (const [text, labelIcon] of [
        [generate, SPARKLE_ICON],
        [regenerate, REFRESH_ICON],
        [generating, icon],
      ]) {
        const label = document.createElement("span");
        label.className = "sn-label";
        label.innerHTML = labelIcon;
        label.append(text);
        if (text === generating) {
          const dots = document.createElement("span");
          dots.className = "sn-dots";
          label.append(dots);
        }
        if (text !== shown) label.classList.add("sn-hidden");
        labels.append(label);
      }
      button.append(labels);
      button.addEventListener("click", () => pycmd(`${command}:${field.index}`));
      label.after(button);
    }
    if (missing && tries > 0) setTimeout(() => apply(tries - 1), 50);
  };
  apply(20);
})();
"""


def editor_card(e: editor.Editor) -> Optional[Card]:
    """The editor's card, whose deck resolves its Smart Fields, holding the note
    as the editor last saved it. In the Add dialog it's an unsaved card in the
    deck chooser's deck. None without a note, and in the experimental editor's
    Add dialog, whose note only `with_editor_card` can read."""
    if not hasattr(e, "note"):
        # Anki 26.9's experimental Svelte editor (NewEditor) saves straight to
        # the collection and keeps only the note's id.
        nid = getattr(e, "nid", None)
        if not nid or not e.card or not mw or not mw.col:
            return None
        return mw.col.get_card(e.card.id)

    note = e.note
    if note is None:
        return None
    if e.card:
        return e.card

    card = note.ephemeral_card()
    parent = e.parentWindow
    if isinstance(parent, AddCards) and parent.deck_chooser.selected_deck_id:
        card.did = parent.deck_chooser.selected_deck_id
    return card


def is_new_add(e: editor.Editor) -> bool:
    """Whether e is the experimental editor's Add dialog, whose unsaved note,
    note type and deck exist only in its webview."""
    return not hasattr(e, "note") and bool(getattr(e, "addMode", False))


# Reads the experimental Add dialog's note and chosen deck, and watches its
# note type and deck choosers, which tell Python nothing when they change.
# Unsaved notes all have id 0, so it also numbers them as the page goes through
# them, and keeps Anki's reply (an AddNoteResponse) for each one that's added.
_READ_ADD_PAGE_JS = """
(() => {
  if (!window.smartNotesDrafts && window.loadNote) {
    const drafts = { current: 0, added: {}, adding: false, reopening: false };
    window.smartNotesDrafts = drafts;
    const { fetch, loadNote, reloadNoteIfEmpty } = window;
    window.fetch = async (url, options) => {
      const path = String(url);
      if (drafts.reopening && path.endsWith("/newNote")) drafts.current += 1;
      if (!path.endsWith("/addNote")) return fetch(url, options);
      drafts.adding = true;
      try {
        const response = await fetch(url, options);
        if (response.ok) {
          const reply = new Uint8Array(await response.clone().arrayBuffer());
          drafts.added[drafts.current] = btoa(String.fromCharCode(...reply));
          drafts.current += 1;
        }
        return response;
      } finally {
        drafts.adding = false;
      }
    };
    // How Anki puts another note in the dialog, and a new one when it's opened
    // again on a blank note.
    window.loadNote = (...args) => {
      drafts.current += 1;
      return loadNote(...args);
    };
    window.reloadNoteIfEmpty = async (...args) => {
      drafts.reopening = true;
      try {
        return await reloadNoteIfEmpty(...args);
      } finally {
        drafts.reopening = false;
      }
    };
  }
  const bar = document.querySelector(".top-bar");
  if (bar && !window.smartNotesWatchesChoosers) {
    window.smartNotesWatchesChoosers = true;
    new MutationObserver(() => pycmd("%s")).observe(bar, {
      subtree: true, childList: true, characterData: true,
    });
  }
  try {
    const deck = document.querySelector(".deck-chooser .chooser-button");
    return {
      info: getNoteInfo(),
      deck: deck ? deck.textContent.trim() : null,
      draft: window.smartNotesDrafts?.current,
    };
  } catch {
    return null;
  }
})()
"""

# The page's number for each unsaved note read from an experimental Add dialog.
_drafts: "weakref.WeakKeyDictionary[Note, int]" = weakref.WeakKeyDictionary()

# The pycmd the experimental Add dialog sends when its note type or deck changes.
EDITOR_CHANGED_COMMAND = "smartNotesEditorChanged"


def with_editor_card(e: editor.Editor, on_card: Callable[[Card], None]) -> None:
    """Calls `on_card` with `editor_card`, or in the experimental Add dialog
    with an unsaved card built from its page, once the page answers."""
    if not is_new_add(e):
        card = editor_card(e)
        if card:
            on_card(card)
        return
    if not e.web:
        return

    def on_page(page: Optional[dict[str, Any]]) -> None:
        if not page or not page.get("info") or not mw or not mw.col:
            return
        col = mw.col
        info = page["info"]
        note_type = col.models.get(NotetypeId(int(info["mid"])))
        if not note_type:
            return
        note = Note(col, note_type)
        note.fields = list(info["fields"])
        _drafts[note] = page["draft"]
        card = note.ephemeral_card()

        # Deck names are unique, so the chooser's label names exactly one deck.
        deck_id = col.decks.id_for_name(page["deck"]) if page["deck"] else None
        if not deck_id:
            logger.debug(f"Add dialog deck {page['deck']!r} not found; using default")
            deck_id = col.default_deck_for_notetype(note_type["id"])
        if deck_id:
            card.did = deck_id
        on_card(card)

    e.web.evalWithCallback(_READ_ADD_PAGE_JS % EDITOR_CHANGED_COMMAND, on_page)


# Sets the experimental editor's fields. The page doesn't redraw the field the
# cursor is in, and saves what that field shows when the cursor leaves it. So
# when that field gets a new value, take the cursor out first and put it back
# after. Any other field the cursor is in keeps what the user is typing, which
# the page's copy of the note may not have caught up with yet. Then it asks for
# the buttons to be redrawn, once the page holds the new values.
_SET_PAGE_FIELDS_JS = """
(() => {
  const [names, values, changed, command] = %s;
  const field = document.activeElement?.closest?.(".field-container");
  const refocus = field && changed.includes(Number(field.dataset.index));
  if (refocus) document.activeElement.blur();
  setFields(names, values);
  if (refocus) focusField(Number(field.dataset.index));
  pycmd(command);
})();
"""


def _set_fields_js(names: list[str], values: list[str], changed: list[int]) -> str:
    # The page takes media references escaped, as Anki's own loadNote does.
    escaped = [mw.col.media.escape_media_filenames(v) for v in values]  # type: ignore
    return _SET_PAGE_FIELDS_JS % json.dumps(
        [names, escaped, changed, EDITOR_CHANGED_COMMAND]
    )


def _write_back_to_page(
    e: editor.Editor, note: Note, original_fields: list[str]
) -> None:
    """Puts generated values into the experimental editor's page, if it's still
    on that note, keeping whatever the user typed meanwhile in the fields
    generation didn't touch. The page saves what it shows to the collection,
    and would otherwise write its old values back over the results."""
    generated: dict[int, str] = {
        index: value
        for index, (value, original) in enumerate(
            zip([note[name] for name in note.keys()], original_fields)  # noqa: SIM118
        )
        if value != original
    }

    def on_info(info: Optional[dict[str, Any]]) -> None:
        if not info or not e.web or not mw or not mw.col:
            return
        # The Add dialog's unsaved note has no id yet.
        if int(info["mid"]) != note.mid or int(info["id"] or 0) != note.id:
            return
        current: list[str] = info["fields"]
        # A filled field that generation didn't write has changed: the user
        # edited what the results came from, or added the note and the page moved
        # on to the next one. Either way the results don't belong here.
        if any(
            original and i not in generated and current[i] != original
            for i, original in enumerate(original_fields)
        ):
            return
        # Only fill fields the user hasn't touched since generation started.
        values = [
            generated[i] if i in generated and value == original_fields[i] else value
            for i, value in enumerate(current)
        ]
        changed = [i for i, value in enumerate(values) if value != current[i]]
        e.web.eval(_set_fields_js(note.keys(), values, changed))

    if generated and e.web:
        e.web.evalWithCallback(
            "(() => { try { return getNoteInfo(); } catch { return null; } })()",
            on_info,
        )


# What became of a draft, by its number, and the note the page shows now.
_READ_DRAFT_JS = """
(() => {
  try {
    const { current, added, adding } = window.smartNotesDrafts;
    const draft = %s;
    return {
      added: added[draft],
      adding,
      shown: current === draft,
      info: getNoteInfo(),
    };
  } catch {
    return null;
  }
})()
"""

# Writes to a draft if the page is still as it was read, and says whether it was.
_WRITE_DRAFT_JS = """
(() => {
  const [draft, fields] = %s;
  const { adding, current } = window.smartNotesDrafts;
  const shown = JSON.stringify(getNoteInfo().fields);
  if (adding || current !== draft || shown !== JSON.stringify(fields)) return false;
  %s
  return true;
})()
"""

# How long to wait before looking again at a page that's adding its note.
_ADDING_RETRY_MS = 100


def write_to_draft(
    e: editor.Editor,
    note: Note,
    field: str,
    value: str,
    on_done: Callable[[Optional[NoteId], Optional[str]], None],
) -> None:
    """Puts `value` in one field of an unsaved note in the experimental Add
    dialog, keeping whatever else the user has changed on it. Calls `on_done`
    once it's there. If the note has been added meanwhile, it's a saved note for
    the caller to write to, so `on_done` gets its id instead; if it's gone, it
    gets the reason, for the log."""
    draft = _drafts[note]

    def read() -> None:
        if e.web:
            e.web.evalWithCallback(_READ_DRAFT_JS % draft, on_page)
        else:
            on_done(None, "the Add dialog is closed")

    def on_page(page: Optional[dict[str, Any]]) -> None:
        if not page or not e.web or not mw or not mw.col:
            on_done(None, "the Add dialog's page is gone")
            return
        if page["adding"]:
            QTimer.singleShot(_ADDING_RETRY_MS, read)
            return
        if page.get("added"):
            from anki.notes_pb2 import AddNoteResponse

            reply = AddNoteResponse.FromString(base64.b64decode(page["added"]))
            on_done(NoteId(reply.note_id), None)
            return
        if not page["shown"]:
            on_done(None, "the Add dialog is on another note")
            return
        info = page["info"]
        note_type = mw.col.models.get(note.mid)
        names = mw.col.models.field_names(note_type) if note_type else []
        if int(info["mid"]) != note.mid or field not in names:
            on_done(None, "its note type changed")
            return

        index = names.index(field)
        fields: list[str] = info["fields"]
        values = [value if i == index else old for i, old in enumerate(fields)]
        e.web.evalWithCallback(
            _WRITE_DRAFT_JS
            % (json.dumps([draft, fields]), _set_fields_js(names, values, [index])),
            # Typed in, or added, since it was read: look again.
            lambda written: on_done(None, None) if written else read(),
        )

    read()


def show_generated_note(
    e: editor.Editor, note: Note, original_fields: list[str]
) -> None:
    """Shows a generated note in the editor if it's still on that note, and
    redraws the Browser's preview and banner. `original_fields` are the note's
    values before generation."""
    if not hasattr(e, "note"):
        _write_back_to_page(e, note, original_fields)
    else:
        shown = e.note
        if shown is None or not (shown is note or (note.id and shown.id == note.id)):
            return
        # Don't note.load() it: that runs before the queued save and would wipe
        # values not yet written. The card's note is usually editor.note, but the
        # browser's previewer swaps the card's cached note for a fresh copy.
        e.note = note
        e.loadNote()
        record_editor_generation(e, note, original_fields)

    parent = e.parentWindow
    if isinstance(parent, Browser):
        if getattr(parent, "_previewer", None):
            parent._previewer.render_card()  # type: ignore
        refresh_banner(parent)


def _add_dialogs() -> tuple[type, ...]:
    new_add_cards = getattr(aqt.addcards, "NewAddCards", None)
    return (AddCards, new_add_cards) if new_add_cards else (AddCards,)


def is_editor(obj: Any) -> bool:
    """Whether obj is one of Anki's editors, classic or experimental."""
    return isinstance(obj, editor.Editor) or type(obj).__name__ == "NewEditor"


def _dialog_banner(e: editor.Editor) -> Optional[QFrame]:
    """The banner `add_dialog_banner` gave the editor, if any. None once its
    window has closed, which a generation can outlive."""
    banner = getattr(e, _BANNER_NAME, None)
    return None if banner is None or sip.isdeleted(banner) else banner


def editor_busy(e: editor.Editor) -> bool:
    """Whether a generation started from this editor is still running."""
    return getattr(e, "_smart_notes_busy", False)


# What a running generation fills: "empty" Smart Fields, "all" of them, or the
# indices of the fields a field button regenerates.
Working = Union[str, frozenset[int], None]


def fields_regenerated_with(card: Card, target_field: str) -> frozenset[int]:
    """The indices of the fields a field button's generation of `target_field`
    regenerates: the field itself and, when it's filled, the Smart Fields that
    depend on it (as the processor's graph cascades), short of manual ones and
    anything only reachable through them, which keep their values."""
    note = card.note()
    smart_fields = smart_field_service.get_smart_fields_for_note(
        note.mid, card.did, include_global=True
    )
    dag = generate_fields_dag(
        note, smart_fields, overwrite_fields=False, target_field=target_field
    )
    reached = {target_field.lower()}
    explore = [dag[target_field.lower()]] if target_field.lower() in dag else []
    while explore:
        for node in explore.pop().out_nodes:
            if node.field in dag and node.field not in reached and not node.manual:
                reached.add(node.field)
                explore.append(node)
    names = [name.lower() for name in note.keys()]  # noqa: SIM118
    return frozenset(names.index(field) for field in reached if field in names)


def set_editor_busy(e: editor.Editor, busy: bool, working: Working = None) -> None:
    """Marks a generation from this editor as running or done, filling `working`.
    While it runs,
    those fields' buttons and the banner's button show Generating with moving
    dots, the other buttons are disabled, and further clicks and shortcuts are
    ignored, so a double-click can't pay for the same generation twice."""
    e._smart_notes_busy = busy  # type: ignore
    e._smart_notes_working = working if busy else None  # type: ignore
    banner = _dialog_banner(e)
    if banner:
        _animate_banner(banner, e._smart_notes_working)  # type: ignore
    refresh_editor(e)


def pulse_editor(e: editor.Editor, field_name: str) -> None:
    """Pulses the banner and `field_name`'s button the next time the editor
    shows a note with that Smart Field, to show where generating happens."""
    e._smart_notes_pulse = field_name.lower()  # type: ignore


def _pulse_banner(banner: QFrame) -> None:
    """Turns the banner's shadow into an amber glow that pulses three times,
    then puts the shadow back."""
    shadow = banner.graphicsEffect()
    if not isinstance(shadow, QGraphicsDropShadowEffect):
        return
    blur, offset, color = shadow.blurRadius(), shadow.offset(), shadow.color()
    amber = QColor(_sparkle_color())

    def step(value: Any) -> None:
        # 0 → 1 → 0 each loop.
        strength = 1 - abs(1 - 2 * float(value))
        amber.setAlphaF(0.8 * strength)
        shadow.setColor(amber)
        shadow.setBlurRadius(6 + 18 * strength)
        shadow.setOffset(0, 0)

    def restore() -> None:
        shadow.setBlurRadius(blur)
        shadow.setOffset(offset)
        shadow.setColor(color)

    animation = QVariantAnimation(banner)
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.setDuration(1000)
    animation.setLoopCount(3)
    animation.valueChanged.connect(step)
    animation.finished.connect(restore)
    animation.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)


def _banner_buttons(banner: QFrame) -> tuple[QPushButton, QPushButton]:
    return (
        banner.findChild(QPushButton, _GENERATE_NAME),
        banner.findChild(QPushButton, _REGENERATE_NAME),
    )


def _show_banner_working(banner: QFrame, working: Working) -> None:
    """While a generation runs, disables both buttons, after the banner's usual
    update. The working one's `working` property keeps its Generating label."""
    generate, regenerate = _banner_buttons(banner)
    for button, is_working in (
        (generate, working == "empty"),
        (regenerate, working == "all"),
    ):
        if working is not None:
            _set_button_enabled(button, False)
        button.setProperty("working", is_working)


def _animate_banner(banner: QFrame, working: Working) -> None:
    """Counts dots on the working button's Generating label, or puts the labels
    back when nothing runs."""
    timer: Optional[QTimer] = getattr(banner, "_smart_notes_timer", None)
    if timer:
        timer.stop()
    generate, regenerate = _banner_buttons(banner)
    for button in (generate, regenerate):
        button.setText(button.property(f"{banner.property('label_size')}_text"))
        button.setStyleSheet("")
    _show_banner_working(banner, working)
    if working not in ("empty", "all"):
        return

    # The label is left-aligned where "Generating..." would sit centred, so the
    # counting dots move neither the text nor the icon.
    button = generate if working == "empty" else regenerate
    base = f" {native_action_text('generating')}"
    button.setText(base + "...")
    left = (button.width() - button.sizeHint().width()) // 2 + _BUTTON_PADDING
    button.setStyleSheet(f"text-align: left; padding-left: {left}px;")
    count = [0]

    def tick() -> None:
        count[0] = (count[0] + 1) % 4
        button.setText(base + "." * count[0])

    timer = QTimer(banner)
    timer.timeout.connect(tick)
    timer.start(300)
    tick()
    banner._smart_notes_timer = timer  # type: ignore


def add_dialog_banner(e: editor.Editor, on_generate: Callable[[bool], None]) -> None:
    """Adds the one-note generate banner above the editor: in the Add and Edit
    dialogs, and in the Browser's editor pane (the Browser's own banner is for
    several notes). The experimental editor's Add dialog has its Type/Deck row
    inside the webview, so there the banner sits above that row."""
    parent = e.parentWindow
    edit_dialogs = tuple(
        cls
        for cls in (EditCurrent, getattr(aqt.editcurrent, "NewEditCurrent", None))
        if cls
    )
    if isinstance(parent, _add_dialogs()):
        label = short_label = native_action_text("generate_now")
    elif isinstance(parent, (*edit_dialogs, Browser)):
        label = native_action_text("generate_empty_fields")
        short_label = native_action_text("generate_empty")
    else:
        return

    banner = make_generate_banner(
        on_generate,
        generate_label=label,
        generate_short_label=short_label,
    )
    if isinstance(parent, Browser):
        # The editor sits in a nested row of the pane, so go to the pane's top.
        layout = parent.form.verticalLayout
        index = 0
        banner.setStyleSheet(
            banner.styleSheet() + f"QFrame#{_BANNER_NAME} {{ margin: 6px 4px; }}"
        )
    else:
        parent_widget = e.widget.parentWidget()
        layout = parent_widget.layout() if parent_widget else None
        if not isinstance(layout, QBoxLayout):
            return
        index = layout.indexOf(e.widget)
    layout.insertWidget(index, banner)
    setattr(e, _BANNER_NAME, banner)


def schedule_editor_refresh(e: editor.Editor) -> None:
    """Refreshes the editor's buttons once typing pauses. Runs after the editor
    has taken in the edit that triggered it."""
    timer: Optional[QTimer] = getattr(e, "_smart_notes_refresh_timer", None)
    if timer is None:
        timer = QTimer(e.widget)
        timer.setSingleShot(True)
        timer.setInterval(300)
        timer.timeout.connect(lambda: refresh_editor(e))
        e._smart_notes_refresh_timer = timer  # type: ignore
    timer.start()


# Adds Smart Notes' items to the experimental editor's right-click menu, which
# Anki draws in the page rather than as a Qt menu, so no menu hook reaches it.
# A field with a Smart Notes button is a Smart Field and also gets Generate.
_FIELD_MENU_JS = """
(() => {
  if (window.smartNotesFieldMenu) return;
  window.smartNotesFieldMenu = true;
  const { command, generate, custom } = %s;
  let field = null;
  // Capture runs before Anki's own handler opens its menu.
  document.addEventListener("contextmenu", (event) => {
    field = event.composedPath().find((n) => n.classList?.contains("field-container")) ?? null;
  }, true);
  new MutationObserver(() => {
    const menu = document.querySelector(".context-menu");
    const template = menu?.querySelector(".context-menu-item");
    if (!field || !template) return;
    const index = field.dataset.index;
    const items = [...(field.querySelector("button.sn-gen") ? [["generate", generate]] : []), ...custom];
    field = null;
    items.forEach(([item, label], i) => {
      const row = template.cloneNode(false);
      row.textContent = label;
      if (i === 0) row.style.borderTop = "1px solid var(--border)";
      row.addEventListener("click", () => {
        pycmd(`${command}:${item}:${index}`);
        // Anki closes its menu on a click outside it.
        document.body.click();
      });
      menu.appendChild(row);
    });
  }).observe(document.body, { childList: true, subtree: true });
})();
"""


def refresh_editor(e: editor.Editor) -> None:
    """Redraws the editor's field buttons and its dialog's banner for the note
    as the editor shows it, unsaved edits included."""
    if not e.web or not mw or not mw.col or addon_files.changing:
        return

    if not hasattr(e, "note"):
        menu = {
            "command": FIELD_MENU_COMMAND,
            "generate": f"✨ {native_action_text('generate_smart_field')}",
            "custom": [
                ["custom_text", f"💬 {native_action_text('custom_text')}"],
                ["custom_tts", f"📣 {native_action_text('custom_tts')}"],
                ["custom_image", f"🖼️ {native_action_text('custom_image')}"],
            ],
        }
        e.web.eval(_FIELD_MENU_JS % json.dumps(menu))

    if is_new_add(e):
        with_editor_card(
            e,
            lambda card: _draw_editor(
                e, card, card.note().mid, card.note().keys(), card.note().fields
            ),
        )
        return

    card = editor_card(e)
    if not card:
        return

    if hasattr(e, "note") and e.note is not None:
        _draw_editor(e, card, e.note.mid, e.note.keys(), e.note.fields)
        return

    # The experimental editor holds unsaved edits in its webview. Call its
    # getNoteInfo() directly: Anki's get_note_info() wrapper throws when the
    # page has no note loaded yet, which happens while it's still loading.
    def on_note_info(info: Optional[dict[str, Any]]) -> None:
        if not info or not mw or not mw.col or not e.web:
            return
        # The page sends ids as strings.
        mid = NotetypeId(int(info["mid"]))
        note_type = mw.col.models.get(mid)
        if note_type and info["id"] is not None and int(info["id"]) == card.nid:
            names = [field["name"] for field in note_type["flds"]]
            _draw_editor(e, card, mid, names, info["fields"])

    e.web.evalWithCallback(
        "(() => { try { return getNoteInfo(); } catch { return null; } })()",
        on_note_info,
    )


def _draw_editor(
    e: editor.Editor,
    card: Card,
    note_type_id: int,
    names: list[str],
    values: list[str],
) -> None:
    if not e.web:
        return
    smart_fields = smart_field_service.get_smart_fields_for_note(
        note_type_id, card.did, include_global=True
    )
    smart_field_names = {f.target_field_name.lower() for f in smart_fields}
    values_by_name = {name.lower(): value for name, value in zip(names, values)}

    # Field buttons. A clicked field also fills its empty inputs, disabled or not.
    fillable = fillable_smart_fields(values_by_name, smart_fields, include_manual=True)
    # While a generation runs, its fields show Generating and the rest wait.
    working = getattr(e, "_smart_notes_working", None)
    # A pulse plays for its 3 seconds from the first draw of a note with the field.
    pulse_field = getattr(e, "_smart_notes_pulse", None)
    pulse_start: Optional[float] = getattr(e, "_smart_notes_pulse_start", None)
    names_lower = [name.lower() for name in names]
    if pulse_field in names_lower and pulse_start is None:
        pulse_start = time.monotonic()
        e._smart_notes_pulse_start = pulse_start  # type: ignore
        banner_pulse = True
    else:
        banner_pulse = False
    pulse_ms = (
        int((time.monotonic() - pulse_start) * 1000)
        if pulse_start is not None
        else None
    )
    if pulse_ms is not None and pulse_ms > 3000:
        e._smart_notes_pulse = e._smart_notes_pulse_start = None  # type: ignore
        pulse_ms = None
    fields: list[dict[str, Any]] = []
    for index, (name, value) in enumerate(zip(names, values)):
        if name.lower() not in smart_field_names:
            continue
        # A field whose inputs are empty looks disabled, but a click explains why.
        blocked = bool(missing_inputs(values_by_name, smart_fields, name))
        if blocked:
            title = native_action_text("field_inputs_empty_tip")
        elif value:
            title = native_action_text("regenerate_field_tip").format(field=name)
        else:
            title = native_action_text("generate_field_tip").format(field=name)
        is_working = (
            (isinstance(working, frozenset) and index in working)
            or working == "all"
            or (working == "empty" and not value and name.lower() in fillable)
        )
        fields.append(
            {
                "index": index,
                "empty": not value,
                "enabled": working is None,
                "blocked": blocked,
                "working": is_working,
                "pulse": pulse_ms if name.lower() == pulse_field else None,
                "title": title,
            }
        )
    payload: dict[str, Any] = {
        "fields": fields,
        "command": GENERATE_FIELD_COMMAND,
        "generate": native_action_text("generate"),
        "regenerate": native_action_text("regenerate"),
        "generating": native_action_text("generating"),
    }
    e.web.eval(_EDITOR_CUES_JS % json.dumps(payload))

    # The Add or Edit dialog's banner.
    banner = _dialog_banner(e)
    if banner and banner_pulse:
        _pulse_banner(banner)
    if banner:
        actions = note_actions(values_by_name, smart_fields)
        update_generate_banner(banner, "", actions, one_note=True)
        _show_banner_working(banner, working)
        if isinstance(e.parentWindow, Browser):
            track_banner_view(e.parentWindow, actions)


def on_add_cards_did_change_deck(_: int) -> None:
    """Refreshes the Add dialog, whose Smart Fields resolve by its deck."""
    for window in QApplication.topLevelWidgets():
        if isinstance(window, AddCards):
            refresh_editor(window.editor)
