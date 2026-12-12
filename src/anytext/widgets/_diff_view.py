from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from itertools import accumulate, groupby, zip_longest

from rich.cells import cell_len, chop_cells, get_character_cell_size
from rich.segment import Segment
from rich.style import Style as RichStyle
from rich.syntax import Syntax

from anytext import events
from anytext.app import ComposeResult
from anytext.content import Content, Span
from anytext.geometry import Size
from anytext.message import Message
from anytext.reactive import var
from anytext.scroll_view import ScrollView
from anytext.selection import Selection
from anytext.strip import Strip
from anytext.style import Style
from anytext.widget import Widget
from anytext.widgets._split_pane import SplitPane, _SplitPaneDivider


@dataclass(frozen=True)
class _Line:
    number: int
    content: Content
    marker: str = " "
    changes: tuple[tuple[int, int], ...] = ()
    missing_newline: bool = False


_Row = tuple[_Line | None, _Line | None]


@dataclass(frozen=True)
class _ContextGap:
    key: int
    count: int
    above: bool
    below: bool


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    original_line: int | None = None


@dataclass(frozen=True)
class _RowStyles:
    body: RichStyle
    gutter: RichStyle
    change: Style = Style.null()


_HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?")
_NO_NEWLINE = r"\ No newline at end of file"
_SOURCE_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+").findall
_SPLIT_LINES = re.compile(r"[^\n]*\n|[^\n]+").findall


@dataclass(frozen=True)
class _RenderedRow:
    strip: Strip
    fill: RichStyle
    pinned: bool = False
    match_column: int | None = None
    source: tuple[int, int] | None = None
    other_source: tuple[int, int] | None = None
    body_offset: int = 0
    gutter_width: int = 0
    body: str = ""
    caret_column: int | None = None
    gap: bool = False


class _DiffViewport(ScrollView, can_focus=True):
    DEFAULT_CSS = """
    _DiffViewport {
        width: 1fr;
        height: 1fr;
        scrollbar-gutter: stable;

        &.-diff-original { scrollbar-size-vertical: 0; }
    }
    """

    def __init__(self, view: DiffView, *, classes: str | None = None) -> None:
        super().__init__(classes=classes)
        self._view = view
        self._lines: list[_RenderedRow] = []
        self._has_lines = False

    def set_lines(self, lines: list[_RenderedRow], wrap: bool) -> None:
        self._lines = lines
        self._has_lines = True
        width = (
            0
            if wrap
            else max(
                (line.strip.cell_length for line in lines if not line.pinned), default=0
            )
        )
        self.styles.scrollbar_gutter = "stable" if wrap else "auto"
        self.styles.overflow_x = "hidden" if wrap else "auto"
        self.virtual_size = Size(width, len(lines))
        self._scroll_update(self.virtual_size)
        self.refresh()

    def _on_resize(self) -> None:
        if self._view.wrap:
            self._view._resize_wrapped()
        elif not self._has_lines:
            self._view._queue_rebuild()
        else:
            self._view._align_split_scrollbars()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._view._sync_scroll(self, new_value)

    def scroll_to_match(self) -> bool:
        for y, row in enumerate(self._lines):
            if row.match_column is None:
                continue
            self._scroll_to_cell(row.match_column, y)
            return True
        return False

    def _scroll_to_cell(self, column: int, y: int) -> None:
        x, top = self.scroll_offset
        width, height = self.scrollable_content_region.size
        if column < x or column >= x + width:
            x = max(0, column - width // 2)
        if y < top or y >= top + height:
            top = max(0, y - height // 2)
        self.scroll_to(x=x, y=top, animate=False)

    def action_expand_context(self, key: int, direction: str) -> None:
        self._view._expand_context(key, direction)

    def scroll_to_caret(self) -> None:
        for y, row in enumerate(self._lines):
            if row.caret_column is not None:
                self._scroll_to_cell(row.caret_column, y)
                break

    def on_click(self, event: events.Click) -> None:
        if not self._view.editable or event.button != 1:
            return
        offset = event.get_content_offset(self)
        if offset is None:
            return
        y = self.scroll_offset.y + offset.y
        row = self._lines[y] if 0 <= y < len(self._lines) else None
        if self._view._place_caret(self, row, self.scroll_offset.x + offset.x):
            event.stop()

    def on_key(self, event: events.Key) -> None:
        if self._view._editing_viewport is self:
            handled = self._view._edit_key(event)
        elif event.key == "f2" and self._view.editable:
            top = self.scroll_offset.y
            height = self.scrollable_content_region.height
            row = next(
                (
                    line
                    for line in self._lines[top : top + height]
                    if line.source is not None
                ),
                None,
            )
            handled = self._view._place_caret(self, row, 0)
        else:
            handled = False
        if handled:
            event.prevent_default()
            event.stop()

    def on_paste(self, event: events.Paste) -> None:
        if self._view._editing_viewport is self and not self._view.is_disabled:
            self._view._insert_text(event.text)
            event.stop()

    def on_blur(self) -> None:
        if self._view._editing_viewport is self:
            self._view._leave_editing()

    @property
    def allow_select(self) -> bool:
        return not self._view.editable

    def _selected_rows(
        self, selection: Selection
    ) -> Iterator[tuple[_RenderedRow, str]]:
        first = selection.start.y if selection.start is not None else 0
        last = selection.end.y + 1 if selection.end is not None else len(self._lines)
        for y in range(max(0, first), min(last, len(self._lines))):
            row = self._lines[y]
            span = selection.get_span(y)
            if row.source is None or span is None:
                continue
            start, end = span
            if end != -1 and end <= row.gutter_width:
                continue
            text = row.strip.text
            yield row, text[max(start, row.gutter_width) : None if end == -1 else end]

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        lines: list[str] = []
        previous = None
        for row, text in self._selected_rows(selection):
            if previous == row.source:
                lines[-1] += text
            else:
                lines.append(text)
                previous = row.source
        return ("\n".join(lines), "\n") if lines else None

    def render_line(self, y: int) -> Strip:
        x, top = self.scroll_offset
        width = self.scrollable_content_region.width
        if 0 <= top + y < len(self._lines):
            row = self._lines[top + y]
            if row.gap:
                return Strip([Segment("╱" * width, row.fill)], width)
            if row.pinned:
                x = 0
            line = row.strip
            if x >= line.cell_length:
                return Strip.blank(width, row.fill)
            selection = self.text_selection
            span = selection.get_span(top + y) if selection is not None else None
            if span is not None and row.source is not None:
                start, end = span
                text = line.text
                first = cell_len(text[: max(start, row.gutter_width)])
                last = line.cell_length if end == -1 else cell_len(text[:end])
                if first < last:
                    highlight = self.screen.get_component_rich_style(
                        "screen--selection"
                    )
                    line = Strip.join(
                        [
                            line.crop(0, first),
                            Strip(
                                Segment.apply_style(
                                    line.crop(first, last),
                                    post_style=RichStyle(bgcolor=highlight.bgcolor),
                                ),
                                last - first,
                            ),
                            line.crop(last),
                        ]
                    )
            start_offset = len(line.crop(0, x).text)
            return line.crop_extend(x, x + width, row.fill).apply_offsets(
                start_offset, top + y
            )
        return Strip.blank(width, self.rich_style)


class DiffView(Widget):
    """Display changes between two versions of a text document.

    Args:
        original: The old text.
        modified: The new text.
        split: Show the versions side by side.
        wrap: Fold long lines. Disable to enable horizontal scrolling.
        language: Optional syntax lexer alias, such as "python" or "rust".
        annotations: Show plus and minus markers.
        context_lines: Unchanged lines to keep beside each change, or None for all.
        editable: Allow editing source text directly in the diff.
        name: The name of the widget.
        id: The ID of the widget in the DOM.
        classes: The CSS classes of the widget.
        disabled: Whether the widget is disabled.
    """

    class Edited(Message):
        """A source document changed via direct editing."""

    class SearchChanged(Message):
        """The search query, result count, or active match changed."""

    ALLOW_MAXIMIZE = True

    COMPONENT_CLASSES = {
        "diff-view--added",
        "diff-view--removed",
        "diff-view--addition",
        "diff-view--deletion",
        "diff-view--gutter",
        "diff-view--gutter-added",
        "diff-view--gutter-removed",
        "diff-view--empty",
        "diff-view--context",
        "diff-view--match",
        "diff-view--active-match",
    }

    DEFAULT_CSS = """
    DiffView {
        height: 1fr;
        background: $surface;
        color: $text;
        & > .diff-view--added { background: $success-muted; }
        & > .diff-view--removed { background: $error-muted; }
        & > .diff-view--addition { background: $success 55%; }
        & > .diff-view--deletion { background: $error 55%; }
        & > .diff-view--gutter { background: $boost; color: $text-muted; }
        & > .diff-view--gutter-added { background: $success-muted; color: $success; }
        & > .diff-view--gutter-removed { background: $error-muted; color: $error; }
        & > .diff-view--empty { background: $boost; color: $text-disabled; }
        & > .diff-view--context { background: $boost; color: $accent; }
        & > .diff-view--match { background: $warning 35%; text-style: bold; }
        & > .diff-view--active-match { background: $warning; color: $background; text-style: bold; }
    }
    """

    split: var[bool] = var(False, init=False)
    """Display the old and new versions side by side."""

    wrap: var[bool] = var(True, init=False)
    """Fold long lines within their column."""

    annotations: var[bool] = var(True, init=False)
    """Show plus and minus markers beside changed lines."""

    def __init__(
        self,
        original: str = "",
        modified: str = "",
        *,
        split: bool = False,
        wrap: bool = True,
        annotations: bool = True,
        language: str | None = None,
        context_lines: int | None = None,
        editable: bool = False,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(name=name, id=id, classes=classes, disabled=disabled)
        self.set_reactive(DiffView.split, split)
        self.set_reactive(DiffView.wrap, wrap)
        self.set_reactive(DiffView.annotations, annotations)
        if context_lines is not None and context_lines < 0:
            raise ValueError("context_lines must be non-negative")
        self.editable = editable
        self._editing_viewport: _DiffViewport | None = None
        self._caret: tuple[int, int, int] | None = None
        self._pending_caret_scroll = False
        self._context_lines = context_lines
        self._expanded_context: dict[int, tuple[int, int]] = {}
        self._query = ""
        self._matches: list[_Match] = []
        self._matches_by_line: dict[tuple[int, int], list[_Match]] = {}
        self._match_index = 0
        self._active_match: _Match | None = None
        self._pending_match_scroll = False
        self._has_changes = False
        self._language = language
        self._source: tuple[list[str], list[str]] = ([], [])
        self._texts: tuple[str, str] | None = None
        self._syntax: tuple[list[Content], list[Content]] | None = None
        self._syntax_dark: bool | None = None
        self._split_rows: list[_Row] = []
        self._unified_rows: list[_Row] = []
        self._digits = 1
        self._rebuild_pending = False
        self._syncing_scroll = False
        self._pending_scroll_y: float | None = None
        self._unified = _DiffViewport(self)
        self._original = _DiffViewport(self, classes="-diff-original")
        self._modified = _DiffViewport(self)
        self._panes = SplitPane(
            self._original, self._modified, min_first=5, min_second=7, swappable=False
        )
        self._panes.display = False
        self.set_text(original, modified)

    @classmethod
    def from_unified_diff(
        cls,
        patch: str,
        *,
        split: bool = False,
        wrap: bool = True,
        annotations: bool = True,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
    ) -> DiffView:
        """Display a single-file unified patch, such as output from Git.

        Raises:
            ValueError: If the input contains no text hunks, is malformed,
                or contains changes to multiple files.
        """
        view = cls(
            split=split,
            wrap=wrap,
            annotations=annotations,
            name=name,
            id=id,
            classes=classes,
            disabled=disabled,
        )
        view._load_patch(patch)
        return view

    def _load_patch(self, patch: str) -> None:
        lines = iter(patch.replace("\r\n", "\n").split("\n"))
        old_end = new_end = 0
        saw_hunk = False
        saw_file = False
        pending = next(lines, None)
        while pending is not None:
            line = pending
            pending = next(lines, None)
            if not line:
                continue
            if line.startswith("diff --git "):
                if saw_file or saw_hunk:
                    raise ValueError("Expected a patch for one file")
                saw_file = True
                continue
            if line.startswith(("Binary files ", "GIT binary patch", "@@@")):
                raise ValueError("Expected a single-file text patch")
            if not line.startswith("@@"):
                if saw_hunk:
                    raise ValueError("Unexpected content after a unified diff hunk")
                continue

            header = _HUNK_HEADER.fullmatch(line)
            if header is None:
                raise ValueError(f"Invalid unified diff hunk header: {line!r}")
            old_start, old_count, new_start, new_count = header.groups()
            old_size = 1 if old_count is None else int(old_count)
            new_size = 1 if new_count is None else int(new_count)
            # Zero-length Git ranges name the line before the insertion or deletion.
            old_offset = int(old_start) - bool(old_size)
            new_offset = int(new_start) - bool(new_size)
            omitted = old_offset - old_end
            if (
                omitted < 0
                or omitted != new_offset - new_end
                or not (old_size or new_size)
            ):
                raise ValueError(f"Inconsistent unified diff hunk range: {line!r}")
            old_end, new_end = old_offset + old_size, new_offset + new_size
            rows, pending = self._read_patch_hunk(
                lines, pending, old_offset, new_offset, old_end, new_end
            )
            for unchanged, group in groupby(rows, self._is_context):
                if unchanged:
                    for row in group:
                        self._split_rows.append(row)
                        self._unified_rows.append(row)
                else:
                    changed = list(group)
                    self._append_changes(
                        (left for left, _ in changed if left is not None),
                        (right for _, right in changed if right is not None),
                    )
            saw_hunk = True

        if not saw_hunk:
            raise ValueError("Expected at least one unified diff text hunk")
        self._digits = len(str(max(old_end, new_end)))
        self._texts = None

    @staticmethod
    def _read_patch_hunk(
        lines: Iterator[str],
        pending: str | None,
        old: int,
        new: int,
        old_end: int,
        new_end: int,
    ) -> tuple[list[_Row], str | None]:
        rows: list[_Row] = []
        while old < old_end or new < new_end:
            line = pending or ""
            pending = next(lines, None)
            marker = line[:1]
            if marker not in (" ", "-", "+"):
                raise ValueError("Incomplete or invalid unified diff hunk")
            content = Content(line[1:])
            left = right = None
            if marker != "+":
                old += 1
                left = _Line(old, content, marker)
            if marker != "-":
                new += 1
                right = _Line(new, content, marker)
            if old > old_end or new > new_end:
                raise ValueError("Unified diff hunk exceeds its stated range")
            rows.append((left, right))
            if pending == _NO_NEWLINE:
                DiffView._mark_missing_newline(rows)
                pending = next(lines, None)
        return rows, pending

    @staticmethod
    def _mark_missing_newline(rows: list[_Row]) -> None:
        left, right = rows[-1]
        rows[-1] = (
            replace(left, missing_newline=True) if left is not None else None,
            replace(right, missing_newline=True) if right is not None else None,
        )

    def compose(self) -> ComposeResult:
        yield self._unified
        yield self._panes

    def _place_caret(
        self, viewport: _DiffViewport, row: _RenderedRow | None, x: int
    ) -> bool:
        if self._texts is None or self.is_disabled:
            return False
        if row is None or row.source is None:
            side = int(viewport is not self._original)
            if self._texts[side]:
                return False
            number, column = 1, 0
        else:
            side, number = row.source
            if row.other_source is not None and x < row.gutter_width:
                number_side = int(x > self._digits)
                if number_side != side:
                    side, number = row.other_source
            cell = max(0, x - row.gutter_width)
            expanded_column = row.body_offset
            for character in row.body:
                width = get_character_cell_size(character)
                if width > cell:
                    break
                cell -= width
                expanded_column += 1
            lines = self._edit_lines(side)
            line = lines[number - 1].rstrip("\r\n")
            column = 0
            length = 0
            for character in line:
                width = 4 - length % 4 if character == "\t" else 1
                if length + width > expanded_column:
                    break
                length += width
                column += 1
        self._editing_viewport = viewport
        self._caret = side, number, column
        self._pending_caret_scroll = True
        viewport.focus(scroll_visible=False)
        self._rebuild()
        return True

    def _edit_lines(self, side: int) -> list[str]:
        assert self._texts is not None
        lines = _SOURCE_LINES(self._texts[side])
        if not lines or lines[-1].endswith(("\r", "\n")):
            lines.append("")
        return lines

    def _edit_key(self, event: events.Key) -> bool:
        if not self.editable or self.is_disabled or self._caret is None:
            return False
        side, number, column = self._caret
        lines = self._edit_lines(side)
        length = len(lines[number - 1].rstrip("\r\n"))
        key = event.key
        match key:
            case "escape":
                self._leave_editing()
                return True
            case "left" | "right":
                direction = -1 if key == "left" else 1
                column += direction
                if column < 0 and number > 1:
                    number -= 1
                    column = len(lines[number - 1].rstrip("\r\n"))
                elif column > length and number < len(lines):
                    number += 1
                    column = 0
                else:
                    column = max(0, min(column, length))
            case "up" | "down":
                number = max(1, min(len(lines), number + (-1 if key == "up" else 1)))
                column = min(column, len(lines[number - 1].rstrip("\r\n")))
            case "home":
                column = 0
            case "end":
                column = length
            case "backspace" | "delete" | "enter":
                self._insert_text("", key=key)
                return True
            case _:
                if not event.is_printable or event.character is None:
                    return False
                self._insert_text(event.character)
                return True
        self._caret = side, number, column
        self._pending_caret_scroll = True
        self._rebuild()
        return True

    def _insert_text(self, insertion: str, *, key: str = "") -> None:
        if self._caret is None or self._texts is None or not self.editable:
            return
        texts = self._texts
        side, number, column = self._caret
        source = texts[side]
        lines = self._edit_lines(side)
        start = end = sum(map(len, lines[: number - 1])) + column
        if key == "backspace":
            start = max(0, start - (2 if source[:end].endswith("\r\n") else 1))
        elif key == "delete":
            end = min(len(source), end + (2 if source.startswith("\r\n", end) else 1))
        elif key == "enter":
            insertion = next(
                (
                    line[len(line.rstrip("\r\n")) :]
                    for line in lines
                    if line.endswith(("\r", "\n"))
                ),
                "\n",
            )
        if start == end and not insertion:
            return

        prefix = source[:start] + insertion
        result = prefix + source[end:]
        prefix_lines = _SOURCE_LINES(prefix)
        number = len(prefix_lines)
        column = len(prefix_lines[-1].rstrip("\r\n")) if prefix_lines else 0
        if not prefix or prefix.endswith(("\r", "\n")):
            number += 1
            column = 0
        self._caret = side, number, column
        self._pending_caret_scroll = True
        if side == 0:
            self._replace_text(result, texts[1], editing=True)
        else:
            self._replace_text(texts[0], result, editing=True)
        self.post_message(self.Edited())

    def _leave_editing(self, *, refresh: bool = True) -> None:
        self._editing_viewport = None
        self._caret = None
        self._pending_caret_scroll = False
        if refresh and self.is_mounted:
            self._rebuild()

    def _sync_scroll(self, source: _DiffViewport, y: float) -> None:
        if (
            self._syncing_scroll
            or not self.is_mounted
            or not self._panes.display
            or source is self._unified
        ):
            return
        other = self._modified if source is self._original else self._original
        self._syncing_scroll = True
        try:
            self.app.animator.force_stop_animation(other, "scroll_y")
            other.scroll_y = other.scroll_target_y = y
        finally:
            self._syncing_scroll = False

    @property
    def match_count(self) -> int:
        """Number of matches for the current search."""
        return len(self._matches)

    @property
    def match_index(self) -> int:
        """The one-based active match number, or zero when there is no match."""
        return self._match_index + 1 if self._active_match is not None else 0

    def search(self, query: str) -> int:
        """Highlight a case-insensitive literal query and select its first match.

        An empty query clears the search. Return the number of matches.
        """
        self._query = query
        self._index_matches()
        if self.is_mounted:
            self._rebuild()
            self.post_message(self.SearchChanged())
        return self.match_count

    def next_match(self) -> bool:
        """Select the next match, wrapping around at the end."""
        return self._move_match(1)

    def previous_match(self) -> bool:
        """Select the previous match, wrapping around at the start."""
        return self._move_match(-1)

    def _move_match(self, direction: int) -> bool:
        if not self._matches:
            return False
        self._match_index = (self._match_index + direction) % len(self._matches)
        self._active_match = self._matches[self._match_index]
        self._pending_match_scroll = True
        if self.is_mounted:
            self._rebuild()
            self.post_message(self.SearchChanged())
        return True

    def _index_matches(self) -> None:
        self._matches_by_line.clear()
        if self._query:
            pattern = re.compile(re.escape(self._query), re.IGNORECASE)
            for left, right in self._split_rows:
                original_line = (
                    left.number if left is not None and left.marker == " " else None
                )
                for side, line in enumerate((left, right)):
                    if line is None:
                        continue
                    matches = [
                        _Match(match.start(), match.end(), original_line)
                        for match in pattern.finditer(line.content.plain)
                    ]
                    if matches:
                        self._matches_by_line[side, line.number] = matches

        self._active_match = None
        self._order_matches(self._panes.display if self.is_mounted else self.split)
        self._pending_match_scroll = self._active_match is not None

    def _order_matches(self, split: bool) -> None:
        self._matches.clear()
        if self._matches_by_line:
            rows = self._split_rows if split else self._unified_rows
            for left, right in rows:
                if left is not None and (split or right is None):
                    self._matches.extend(
                        self._matches_by_line.get((0, left.number), ())
                    )
                if right is not None:
                    self._matches.extend(
                        self._matches_by_line.get((1, right.number), ())
                    )

        active = self._active_match
        index = next(
            (index for index, match in enumerate(self._matches) if match is active),
            None,
        )
        if index is None and active is not None and active.original_line is not None:
            # A unified row has just one copy of a match on an unchanged line.
            index = next(
                (index for index, match in enumerate(self._matches) if match == active),
                None,
            )
        self._match_index = index if index is not None else 0
        self._active_match = self._matches[self._match_index] if self._matches else None

    @property
    def original_text(self) -> str | None:
        """The complete original text, or None for a patch."""
        return self._texts[0] if self._texts is not None else None

    @original_text.setter
    def original_text(self, text: str) -> None:
        modified = self.modified_text
        if modified is None:
            raise ValueError("Use set_text() to supply both complete texts for a patch")
        self.set_text(text, modified)

    @property
    def modified_text(self) -> str | None:
        """The complete modified text, or None for a patch."""
        return self._texts[1] if self._texts is not None else None

    @modified_text.setter
    def modified_text(self, text: str) -> None:
        original = self.original_text
        if original is None:
            raise ValueError("Use set_text() to supply both complete texts for a patch")
        self.set_text(original, text)

    def set_text(self, original: str, modified: str) -> None:
        """Replace both versions and return to the start of the diff."""
        self._leave_editing(refresh=False)
        self._replace_text(original, modified)

    def _replace_text(
        self, original: str, modified: str, *, editing: bool = False
    ) -> None:
        old = _SPLIT_LINES(original.replace("\r\n", "\n").replace("\r", "\n"))
        new = _SPLIT_LINES(modified.replace("\r\n", "\n").replace("\r", "\n"))
        self._texts = original, modified
        self._source = old, new
        self._syntax = None
        if not editing:
            self._expanded_context.clear()
        self._has_changes = old != new
        self._digits = len(str(max(len(old), len(new))))
        self._split_rows.clear()
        self._unified_rows.clear()
        matcher = SequenceMatcher(None, old, new, autojunk=False)
        for tag, i, j, k, end in matcher.get_opcodes():
            if tag == "equal":
                for left, right in zip(range(i, j), range(k, end)):
                    content = Content(old[left].removesuffix("\n"))
                    row = (_Line(left + 1, content), _Line(right + 1, content))
                    self._split_rows.append(row)
                    self._unified_rows.append(row)
                continue

            self._append_changes(
                (self._changed_line(old, index, "-") for index in range(i, j)),
                (self._changed_line(new, index, "+") for index in range(k, end)),
            )

        self._index_matches()
        if self.is_mounted:
            if editing:
                self._pending_match_scroll = False
            else:
                self._pending_scroll_y = 0
                for viewport in (self._unified, self._original, self._modified):
                    viewport.scroll_to(0, 0, animate=False)
            self._rebuild()
            if self._query:
                self.post_message(self.SearchChanged())

    def _append_changes(self, old: Iterable[_Line], new: Iterable[_Line]) -> None:
        removed: list[_Row] = []
        added: list[_Row] = []
        for left, right in zip_longest(old, new):
            if left is not None and right is not None:
                left, right = self._compare_lines(left, right)
            self._split_rows.append((left, right))
            if left is not None:
                removed.append((left, None))
            if right is not None:
                added.append((None, right))
        self._unified_rows.extend(removed)
        self._unified_rows.extend(added)

    @staticmethod
    def _is_context(row: _Row) -> bool:
        left, right = row
        return left is not None and right is not None and left.marker == " "

    def _visible_rows(self, rows: list[_Row]) -> Iterator[_Row | _ContextGap]:
        context = self._context_lines
        if context is None or not self._has_changes:
            yield from rows
            return

        index = 0
        for unchanged, group in groupby(rows, self._is_context):
            if not unchanged:
                for row in group:
                    yield row
                    index += 1
                continue

            run = list(group)
            first, _ = run[0]
            assert first is not None
            before = index > 0
            index += len(run)
            after = index < len(rows)
            from_start, from_end = self._expanded_context.get(first.number, (0, 0))
            head = (context if before else 0) + from_start
            tail = (context if after else 0) + from_end
            targets = []
            active = self._active_match
            if active is not None and active.original_line is not None:
                targets.append(active.original_line - first.number)
            if self._caret is not None:
                side, number, _ = self._caret
                source = run[0][side]
                if source is not None:
                    targets.append(number - source.number)
            for offset in targets:
                if head <= offset < len(run) - tail:
                    to_start = offset - head + 1
                    to_end = len(run) - tail - offset
                    if before and (not after or to_start <= to_end):
                        head += to_start
                        from_start += to_start
                    else:
                        tail += to_end
                        from_end += to_end
                    self._expanded_context[first.number] = from_start, from_end
            hidden = len(run) - head - tail
            if hidden <= 0:
                yield from run
            else:
                yield from run[:head]
                yield _ContextGap(first.number, hidden, above=after, below=before)
                yield from run[len(run) - tail :]

    def _expand_context(self, key: int, direction: str) -> None:
        if self._context_lines is None or self.is_disabled:
            return
        step = 10
        start, end = self._expanded_context.get(key, (0, 0))
        if direction == "down":
            start += step
        elif direction == "up":
            end += step
        else:
            return
        self._expanded_context[key] = start, end
        self._rebuild()

    def _context_row(self, gap: _ContextGap) -> _RenderedRow:
        style = self.get_component_rich_style("diff-view--context")
        segments = []
        for enabled, arrow, direction in (
            (gap.above, "↑", "up"),
            (gap.below, "↓", "down"),
        ):
            if enabled:
                action = f"expand_context({gap.key}, {direction!r})"
                segments.append(
                    Segment(f"{arrow} ", style + RichStyle(meta={"@click": action}))
                )
        segments.append(Segment(f"{gap.count} hidden", style))
        return _RenderedRow(Strip(segments), style, pinned=True)

    @staticmethod
    def _changed_line(lines: list[str], index: int, marker: str) -> _Line:
        text = lines[index]
        content = Content(text.removesuffix("\n"))
        return _Line(
            index + 1,
            content,
            marker,
            missing_newline=index == len(lines) - 1 and not text.endswith("\n"),
        )

    @staticmethod
    def _compare_lines(left: _Line, right: _Line) -> tuple[_Line, _Line]:
        matcher = SequenceMatcher(
            None, left.content.plain, right.content.plain, autojunk=False
        )
        left_changes = []
        right_changes = []
        for tag, i, j, k, end in matcher.get_opcodes():
            if tag != "equal":
                if i < j:
                    left_changes.append((i, j))
                if k < end:
                    right_changes.append((k, end))
        return (
            replace(left, changes=tuple(left_changes)),
            replace(right, changes=tuple(right_changes)),
        )

    def _on_mount(self) -> None:
        self._update_layout()

    def _on_resize(self) -> None:
        if self.wrap:
            self._resize_wrapped()
        else:
            self._update_layout()

    def _resize_wrapped(self) -> None:
        if not self.is_mounted:
            return
        if self._defer_wrapped_rebuild():
            return
        self._update_layout()
        self._queue_rebuild()

    def _defer_wrapped_rebuild(self) -> bool:
        captured = self.app.mouse_captured
        return (
            self.wrap
            and isinstance(captured, _SplitPaneDivider)
            and captured.defer_until_drag_ends(self._resize_wrapped)
        )

    def _update_layout(self) -> None:
        minimum_width = self._panes.min_first + self._panes.min_second + 1
        show_split = self.split and self.content_size.width >= minimum_width
        if show_split == self._panes.display:
            return

        self._leave_editing(refresh=False)
        outgoing = self._unified if show_split else self._modified
        incoming = self._modified if show_split else self._unified
        if self._pending_scroll_y is None:
            self._pending_scroll_y = outgoing.scroll_y
        hidden = self._unified if show_split else self._panes
        if hidden.has_focus_within or hidden.has_focus:
            self.call_after_refresh(incoming.focus)
        self._unified.display = not show_split
        self._panes.display = show_split
        self._order_matches(show_split)
        if self._query:
            self.post_message(self.SearchChanged())
        self._pending_match_scroll = self._active_match is not None
        self._queue_rebuild()

    def notify_style_update(self) -> None:
        super().notify_style_update()
        if self.is_mounted:
            self._queue_rebuild()

    def _watch_split(self) -> None:
        if self.is_mounted:
            self._update_layout()

    def _watch_wrap(self) -> None:
        if self.is_mounted:
            self._queue_rebuild()

    _watch_annotations = _watch_wrap

    def _queue_rebuild(self) -> None:
        if self.is_mounted and not self._rebuild_pending:
            self._rebuild_pending = True
            self.call_next(self._rebuild)

    def _rebuild(self) -> None:
        self._rebuild_pending = False
        # A queued rebuild can arrive after the divider has captured the mouse.
        if self._defer_wrapped_rebuild():
            return
        self._highlight_source()
        base = self.rich_style
        component = self.get_component_rich_style
        styles = {" ": _RowStyles(base, component("diff-view--gutter"))}
        for marker, row_class, change_class in (
            ("+", "added", "addition"),
            ("-", "removed", "deletion"),
        ):
            body = base + component(f"diff-view--{row_class}", partial=True)
            change_name = f"diff-view--{change_class}"
            change = component(change_name, partial=True)
            if change.bgcolor is not None:
                change += RichStyle(bgcolor=component(change_name).bgcolor)
            styles[marker] = _RowStyles(
                body,
                component(f"diff-view--gutter-{row_class}"),
                Style.from_rich_style(change),
            )

        if self._panes.display:
            self._rebuild_split(styles)
        else:
            width = self._unified.scrollable_content_region.width
            if width <= 0:
                return
            lines: list[_RenderedRow] = []
            for row in self._visible_rows(self._unified_rows):
                if isinstance(row, _ContextGap):
                    lines.append(self._context_row(row))
                    continue
                left, right = row
                line = right if right is not None else left
                assert line is not None
                side = int(right is not None)
                other_source = None
                search_source = None
                if left is not None and right is not None:
                    if self._caret is not None and self._caret[:2] == (0, left.number):
                        side, line = 0, left
                        search_source = (1, right.number)
                        other_source = (1, right.number)
                    else:
                        other_source = (0, left.number)
                old_number = str(left.number) if left is not None else ""
                new_number = str(right.number) if right is not None else ""
                prefix = f"{old_number:>{self._digits}} {new_number:>{self._digits}} "
                lines.extend(
                    self._column(
                        line,
                        styles[line.marker],
                        width,
                        prefix,
                        side=side,
                        other_source=other_source,
                        search_source=search_source,
                    )
                )
            extra = self._trailing_caret_row(width, styles[" "])
            if extra:
                lines.extend(extra)
            self._unified.set_lines(lines, self.wrap)
            if self._pending_scroll_y is not None:
                self._unified.scroll_to(y=self._pending_scroll_y, animate=False)
                self._pending_scroll_y = None
        if self._pending_match_scroll:
            if self._panes.display:
                found = (
                    self._original.scroll_to_match() or self._modified.scroll_to_match()
                )
            else:
                found = self._unified.scroll_to_match()
            if found:
                self._pending_match_scroll = False
        if self._pending_caret_scroll and self._editing_viewport is not None:
            self._editing_viewport.scroll_to_caret()
            self._pending_caret_scroll = False

    def _trailing_caret_row(self, width: int, style: _RowStyles) -> list[_RenderedRow]:
        if self._caret is None:
            return []
        side, number, _ = self._caret
        lines = self._edit_lines(side)
        if number != len(lines) or lines[-1]:
            return []
        prefix = f"{number:>{self._digits}} "
        return self._column(_Line(number, Content("")), style, width, prefix, side=side)

    def _rebuild_split(self, styles: dict[str, _RowStyles]) -> None:
        left_width = self._original.scrollable_content_region.width
        right_width = self._modified.scrollable_content_region.width
        if left_width <= 0 or right_width <= 0:
            return

        left_lines: list[_RenderedRow] = []
        right_lines: list[_RenderedRow] = []
        empty_style = self.get_component_rich_style("diff-view--empty")
        gap = _RenderedRow(Strip([]), empty_style, pinned=True, gap=True)
        base = styles[" "].body
        blank = _RenderedRow(Strip([]), base)
        for row in self._visible_rows(self._split_rows):
            if isinstance(row, _ContextGap):
                control = self._context_row(row)
                left_lines.append(control)
                right_lines.append(
                    _RenderedRow(
                        Strip([]),
                        control.fill,
                        pinned=True,
                    )
                )
                continue
            left, right = row
            left_prefix = f"{left.number:>{self._digits}} " if left else ""
            right_prefix = f"{right.number:>{self._digits}} " if right else ""
            lhs = (
                self._column(left, styles[left.marker], left_width, left_prefix, side=0)
                if left is not None
                else []
            )
            rhs = (
                self._column(
                    right, styles[right.marker], right_width, right_prefix, side=1
                )
                if right is not None
                else []
            )
            for a, b in zip_longest(lhs, rhs):
                left_lines.append(
                    a if a is not None else (gap if left is None else blank)
                )
                right_lines.append(
                    b if b is not None else (gap if right is None else blank)
                )

        if self._caret is not None:
            side = self._caret[0]
            extra = self._trailing_caret_row(
                left_width if side == 0 else right_width, styles[" "]
            )
            if side == 0:
                left_lines.extend(extra)
                right_lines.extend([blank] * len(extra))
            else:
                left_lines.extend([blank] * len(extra))
                right_lines.extend(extra)

        y = self._pending_scroll_y
        if y is None:
            y = self._modified.scroll_y
        self._pending_scroll_y = None
        self._syncing_scroll = True
        try:
            self._original.set_lines(left_lines, self.wrap)
            self._modified.set_lines(right_lines, self.wrap)
            self._align_split_scrollbars()
            self._modified.scroll_to(y=y, animate=False)
            self._original.scroll_to(y=self._modified.scroll_y, animate=False)
        finally:
            self._syncing_scroll = False

    def _align_split_scrollbars(self) -> None:
        if self._panes.display:
            # Keep both panes the same height when only one needs a scrollbar.
            left_bar = self._original.scrollbar_size_horizontal
            right_bar = self._modified.scrollbar_size_horizontal
            self._original.styles.margin = (0, 0, max(0, right_bar - left_bar), 0)
            self._modified.styles.margin = (0, 0, max(0, left_bar - right_bar), 0)

    def _highlight_source(self) -> None:
        if self._language is None:
            return
        dark = self.app.current_theme.dark
        if self._syntax is not None and self._syntax_dark == dark:
            return

        syntax = Syntax("", self._language, theme="monokai" if dark else "friendly")

        def highlight(lines: list[str]) -> list[Content]:
            # Work with the same sanitized text as the intraline diff and preserve
            # lexer state across lines. The diff supplies the background and base color.
            source = Content("".join(lines)).plain
            highlighted = syntax.highlight(source)
            if highlighted.plain.removesuffix("\n") != source.removesuffix("\n"):
                return []
            highlighted.style = ""
            content = Content.from_rich_text(highlighted)
            foreground_only = Content(
                content.plain,
                [
                    Span(start, end, replace(style, background=None))
                    for start, end, style in content.spans
                ],
            )
            return foreground_only.split("\n", allow_blank=True)

        old, new = self._source
        self._syntax = highlight(old), highlight(new)
        self._syntax_dark = dark

    def _column(
        self,
        line: _Line,
        styles: _RowStyles,
        width: int,
        prefix: str,
        *,
        side: int,
        other_source: tuple[int, int] | None = None,
        search_source: tuple[int, int] | None = None,
    ) -> list[_RenderedRow]:
        content = line.content
        if self._syntax is not None:
            highlighted = self._syntax[side]
            if line.number <= len(highlighted):
                content = highlighted[line.number - 1]
        for start, end in line.changes:
            content = content.stylize(styles.change, start, end)
        match_offset: int | None = None
        for match in self._matches_by_line.get(
            search_source or (side, line.number), ()
        ):
            active = match is self._active_match
            component = "diff-view--active-match" if active else "diff-view--match"
            partial = self.get_component_rich_style(component, partial=True)
            resolved = self.get_component_rich_style(component)
            match_style = Style.from_rich_style(
                partial
                + RichStyle(
                    color=resolved.color if partial.color is not None else None,
                    bgcolor=resolved.bgcolor if partial.bgcolor is not None else None,
                )
            )
            content = content.stylize(match_style, match.start, match.end)
            if active:
                match_offset = len(content[: match.start].expand_tabs(4))
        caret_offset: int | None = None
        if self._caret is not None and self._caret[:2] == (side, line.number):
            caret_offset = len(content[: self._caret[2]].expand_tabs(4))
        if line.missing_newline:
            content += Content(" ⟨no newline⟩")
        content = content.expand_tabs(4)
        if self.annotations:
            prefix += line.marker + " "
        if self.wrap:
            # Leave room for a wide character on narrow terminals.
            prefix = prefix[: max(0, width - 2)]
            chunks = chop_cells(content.plain, width - len(prefix))
            parts = content.divide(
                list(accumulate(len(chunk) for chunk in chunks[:-1] if chunk))
            )
        else:
            parts = [content]
        if caret_offset == len(content):
            if self.wrap and parts[-1].cell_length + len(prefix) >= width:
                parts.append(Content(""))
            parts[-1] += Content(" ")
        style = Style.from_rich_style(styles.body)
        strips = []
        body_offset = 0
        for part in parts:
            body = part.plain
            caret_column = None
            if (
                caret_offset is not None
                and body_offset <= caret_offset < body_offset + len(part)
            ):
                column = caret_offset - body_offset
                caret_column = len(prefix) + part[:column].cell_length
                part = part.stylize(Style(reverse=True), column, column + 1)
            gutter = Segment(prefix, styles.gutter)
            strip = Strip([gutter, *part.render_segments(style)])
            match_column = None
            if match_offset is not None:
                if match_offset < len(part):
                    match_column = len(prefix) + part[:match_offset].cell_length
                    match_offset = None
                else:
                    match_offset -= len(part)
            strips.append(
                _RenderedRow(
                    strip.crop(0, width) if self.wrap else strip,
                    styles.body,
                    match_column=match_column,
                    source=(side, line.number),
                    other_source=other_source,
                    body_offset=body_offset,
                    gutter_width=len(prefix),
                    body=body if self.editable else "",
                    caret_column=caret_column,
                )
            )
            body_offset += len(part)
            prefix = " " * len(prefix)
        return strips
