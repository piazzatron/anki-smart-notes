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

from collections.abc import Callable
from typing import Any, Optional
from urllib.parse import quote

from aqt import gui_hooks, mw
from aqt.toolbar import Toolbar, TopToolbar
from aqt.webview import WebContent

from ..addon_files import unless_changing
from ..config import config

LINK_ID = "smartnotes-tutor"


def install_tutor_toolbar_link(on_click: Callable[[], None]) -> None:
    """Puts a "Tutor" link just before Sync in Anki's top bar, which shows on
    every screen, review included."""

    @unless_changing
    def add_link(links: list[str], toolbar: Toolbar) -> None:
        # Tutor Settings can take it out of the bar.
        if not config.tutor_in_toolbar:
            return
        # Sync stays at the far right.
        sync = next((i for i, link in enumerate(links) if 'id="sync"' in link), None)
        links.insert(
            len(links) if sync is None else sync,
            toolbar.create_link(
                "smartNotesTutor",
                "Tutor",
                on_click,
                tip="Open the Smart Notes Tutor",
                id=LINK_ID,
            ),
        )

    def add_style(web_content: WebContent, context: Optional[Any]) -> None:
        if isinstance(context, TopToolbar):
            web_content.head += _style()

    gui_hooks.top_toolbar_did_init_links.append(add_link)
    gui_hooks.webview_will_set_content.append(add_style)
    # The bar was drawn before add-ons got here.
    if mw and mw.toolbar:
        mw.toolbar.draw()


def _style() -> str:
    # A link like the others, its star after the text as Sync's icon is, in
    # the bar's own text color so it follows Anki's light or dark theme.
    star = quote(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path d="M12 2l2.4 7.6L22 12l-7.6 2.4L12 22l-2.4-7.6L2 12l7.6-2.4z"/></svg>'
    )
    return f"""<style>
#{LINK_ID} {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
}}
#{LINK_ID}::after {{
  content: "";
  width: 12px;
  height: 12px;
  background: currentColor;
  -webkit-mask: url("data:image/svg+xml,{star}") center / contain no-repeat;
  mask: url("data:image/svg+xml,{star}") center / contain no-repeat;
}}
</style>"""
