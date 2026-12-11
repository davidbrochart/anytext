from collections.abc import Callable

import anyio
import pytest

from anytext.app import App, ComposeResult
from anytext.pilot import Pilot
from anytext.scroll_view import ScrollView
from anytext.widget import Widget
from anytext.widgets import DiffView, SplitPane


class DiffApp(App):
    def __init__(self, diff: DiffView) -> None:
        super().__init__()
        self.diff = diff

    def compose(self) -> ComposeResult:
        yield self.diff


async def wait_for_diff_layout(
    pilot: Pilot, diff: DiffView, ready: Callable[[], bool] | None = None
) -> None:
    """Wait for active panes to be laid out and their diff rows to be rendered."""
    split = diff.query_one(SplitPane)
    unified = next(child for child in diff.children if isinstance(child, ScrollView))
    with anyio.fail_after(5):
        while True:
            await pilot.pause()
            if diff.split:
                first, second = split.first, split.second
                laid_out = (
                    split.display
                    and split.content_size == diff.content_size
                    and split.first_size + split.second_size + 1 == split.size.width
                    and first.size.width == split.first_size > 0
                    and second.size.width == split.second_size > 0
                    and first.scrollable_content_region.height
                    == second.scrollable_content_region.height
                )
                viewports = (first, second)
            else:
                laid_out = unified.display and bool(unified.size)
                viewports = (unified,)
            if (
                laid_out
                and not diff._rebuild_pending
                and all(
                    pane.virtual_size.height > 0 or not diff._split_rows
                    for pane in viewports
                )
                and (ready is None or ready())
            ):
                return
            await anyio.sleep(0.01)


@pytest.mark.parametrize("annotations", [True, False])
async def test_split_wrap_exact_fit_and_alignment(annotations: bool) -> None:
    diff = DiffView("short\nanchor\n", split=True, annotations=annotations)
    async with DiffApp(diff).run_test(size=(35, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        panes = diff.query_one(SplitPane)
        left, right_pane = panes.first, panes.second
        right_width = right_pane.scrollable_content_region.width
        available = right_width - 2 - 2 * annotations
        right = "a" * available + "b" * available
        diff.set_text("short\nanchor\n", f"{right}\nanchor\n")
        await pilot.pause()

        first_left, second_left, third_left = [
            left.render_line(y).text for y in range(3)
        ]
        first_right, second_right, third_right = [
            right_pane.render_line(y).text for y in range(3)
        ]
        assert "short" in first_left
        assert first_right.endswith("a" * available)
        assert not second_left.strip()
        assert second_right.endswith("b" * available)
        assert "anchor" in third_left and "anchor" in third_right
        assert left.virtual_size.height == right_pane.virtual_size.height == 3


async def test_intraline_highlight_is_based_on_source_text() -> None:
    before = "#tree-view {\n    width: 20%;\n    height: 100%;\n}\n"
    after = before.replace("20%", "auto")
    diff = DiffView(before, after, language="css")
    async with DiffApp(diff).run_test() as pilot:
        await wait_for_diff_layout(pilot, diff)
        unified = next(
            child for child in diff.children if isinstance(child, ScrollView)
        )
        assert "20%" in unified.render_line(1).text
        assert "auto" in unified.render_line(2).text
        changed = []
        for row in (1, 2, 3):
            _, *body, padding = unified.render_line(row)
            assert padding.style is not None
            changed.append(
                "".join(
                    segment.text
                    for segment in body
                    if segment.style is not None
                    and segment.style.bgcolor != padding.style.bgcolor
                )
            )
        assert changed == ["20%", "auto", ""]


async def test_layout_and_wrap_can_change_after_mount() -> None:
    original = "a\u0301" * 24 + "\nanchor\n"
    modified = original.upper() + "long " * 20 + "\n"
    diff = DiffView(original, modified)
    async with DiffApp(diff).run_test(size=(34, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        unified = next(
            child for child in diff.children if isinstance(child, ScrollView)
        )
        assert sum(unified.render_line(y).text.count("a\u0301") for y in range(3)) == 24
        assert unified.max_scroll_x == 0
        diff.split = True
        diff.wrap = False
        right = diff.query_one(SplitPane).second
        await wait_for_diff_layout(pilot, diff, lambda: right.max_scroll_x > 0)
        assert right.max_scroll_x > 0
        right.scroll_to(x=right.max_scroll_x, animate=False)
        await pilot.pause()
        assert right.scroll_x > 0
        diff.wrap = True
        await wait_for_diff_layout(
            pilot, diff, lambda: not right.show_horizontal_scrollbar
        )
        assert right.max_scroll_x == 0
        assert right.scroll_x == 0


async def test_missing_final_newline_is_visible() -> None:
    diff = DiffView("line\n", "line")
    async with DiffApp(diff).run_test() as pilot:
        await wait_for_diff_layout(pilot, diff)
        unified = next(
            child for child in diff.children if isinstance(child, ScrollView)
        )
        assert "⟨no newline⟩" in unified.render_line(1).text


@pytest.mark.parametrize("wrap", [False, True])
async def test_outer_divider_resizes_diff_without_rebuilding_during_drag(wrap):
    diff = DiffView("same\n", "x" * 21 + "\nsame\n", split=True, wrap=wrap)
    outer = SplitPane(diff, Widget())

    class SplitApp(App):
        def compose(self) -> ComposeResult:
            yield outer

    async with SplitApp().run_test(size=(120, 20)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        left, right = diff._panes.first, diff._panes.second
        width = left.size.width
        divider = outer.divider
        x, y = divider.region.offset
        assert right.virtual_size.height == 2
        assert not right.show_horizontal_scrollbar

        assert await pilot.mouse_down(divider)
        # Mouse-down delivery is queued. Take the baseline once the drag owns capture.
        await wait_for_diff_layout(
            pilot, diff, lambda: pilot.app.mouse_captured is divider
        )
        rows = left._lines, right._lines
        if wrap:
            diff.notify_style_update()
        await pilot.hover(offset=(x - 24, y))
        await wait_for_diff_layout(pilot, diff, lambda: left.size.width < width)
        assert pilot.app.mouse_captured is divider
        assert left._lines is rows[0] and right._lines is rows[1]
        assert left.render_line(0).text == "╱" * left.scrollable_content_region.width

        await pilot.mouse_up(offset=(x - 24, y))
        if wrap:
            await wait_for_diff_layout(
                pilot, diff, lambda: right.virtual_size.height == 3
            )
            assert not right.show_horizontal_scrollbar
        else:
            await wait_for_diff_layout(
                pilot, diff, lambda: right.show_horizontal_scrollbar
            )
            assert left._lines is rows[0] and right._lines is rows[1]
            assert right.virtual_size.height == 2


async def test_unwrapped_diff_uses_scrollbar_column_when_content_fits() -> None:
    diff = DiffView("short\n", split=True, wrap=False, annotations=False)
    async with DiffApp(diff).run_test(size=(45, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        right = diff._panes.second
        width = right.content_size.width
        line = "x" * (width - 2)
        diff.set_text(line + "\n", line + "\n")
        await wait_for_diff_layout(
            pilot, diff, lambda: line in right.render_line(0).text
        )
        assert right.scrollable_content_region.width == width
        assert not right.show_horizontal_scrollbar

        diff.set_text((line + "\n") * 20, (line + "\n") * 20)
        await wait_for_diff_layout(pilot, diff, lambda: right.show_vertical_scrollbar)
        assert right.scrollable_content_region.width == width - 2
        assert right.show_horizontal_scrollbar


async def test_divider_resize_rewraps_and_keeps_split_scroll_in_sync() -> None:
    context = "".join(f"context {number}\n" for number in range(30))
    diff = DiffView("short\n" + context, "x" * 21 + "\n" + context, split=True)
    async with DiffApp(diff).run_test(size=(45, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        panes = diff.query_one(SplitPane)
        left, right = panes.first, panes.second
        starting_width = panes.first_size
        assert left.virtual_size.height == right.virtual_size.height == 32

        divider = panes.divider
        x, y = divider.region.offset
        await pilot.mouse_down(divider)
        await pilot.mouse_up(offset=(x - 6, y))
        await wait_for_diff_layout(
            pilot,
            diff,
            lambda: (
                panes.first_size == starting_width - 6
                and right.virtual_size.height == 31
            ),
        )
        assert panes.first_size == starting_width - 6
        assert left.virtual_size.height == right.virtual_size.height == 31
        assert "context 0" in left.render_line(1).text
        assert "context 0" in right.render_line(1).text

        divider.focus()
        await pilot.press("right")
        assert panes.first_size == starting_width - 5
        await pilot.press("left")
        await wait_for_diff_layout(
            pilot,
            diff,
            lambda: (
                panes.first_size == starting_width - 6
                and right.virtual_size.height == 31
            ),
        )

        left.scroll_to(y=6, animate=False)
        await pilot.pause()
        assert left.scroll_offset.y == right.scroll_offset.y == 6
        assert "context 5" in left.render_line(0).text
        assert "context 5" in right.render_line(0).text
        right.scroll_to(y=9, animate=False)
        await pilot.pause()
        assert left.scroll_offset.y == right.scroll_offset.y == 9

        diff.wrap = False
        diff.set_text("short\n" + context, "x" * 60 + "\n" + context)
        await wait_for_diff_layout(pilot, diff, lambda: right.show_horizontal_scrollbar)
        assert left.max_scroll_x == 0 < right.max_scroll_x
        assert not left.show_horizontal_scrollbar
        assert right.show_horizontal_scrollbar
        assert (
            left.scrollable_content_region.height
            == right.scrollable_content_region.height
        )
        assert left.max_scroll_y == right.max_scroll_y
        right.scroll_to(x=right.max_scroll_x, y=right.max_scroll_y, animate=False)
        await pilot.pause()
        assert left.scroll_offset.x == 0 < right.scroll_offset.x
        assert left.scroll_offset.y == right.scroll_offset.y == right.max_scroll_y

        await pilot.resize_terminal(160, 8)
        await wait_for_diff_layout(
            pilot,
            diff,
            lambda: panes.size.width == 160 and not right.show_horizontal_scrollbar,
        )
        assert not left.show_horizontal_scrollbar
        assert not right.show_horizontal_scrollbar
        assert left.scroll_offset.x == right.scroll_offset.x == 0
        assert (
            left.scrollable_content_region.height
            == right.scrollable_content_region.height
        )


async def test_syntax_colors_and_diff_backgrounds_compose() -> None:
    diff = DiffView(
        'def run():\n    return "old"\n',
        'def run():\n    return "new"\n\nrun()\n',
        split=True,
        language="python",
    )
    async with DiffApp(diff).run_test(size=(80, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        panes = diff.query_one(SplitPane)
        segments = list(panes.second.render_line(1))
        keyword = next(segment for segment in segments if segment.text == "return")
        changed = next(segment for segment in segments if segment.text == "new")
        assert keyword.style and changed.style
        assert keyword.style.color != changed.style.color
        assert keyword.style.bgcolor == segments[-1].style.bgcolor
        assert keyword.style.bgcolor != changed.style.bgcolor
        assert not changed.style.underline

        gutter = next(iter(panes.second.render_line(0)))
        assert gutter.text.strip() == "1"
        assert gutter.style and gutter.style.color != gutter.style.bgcolor

        gap = next(iter(panes.first.render_line(3)))
        assert "╱" in gap.text
        assert gap.style and gap.style.color != gap.style.bgcolor


@pytest.mark.parametrize("split", [False, True])
async def test_horizontal_scroll_preserves_changed_row_background(split: bool) -> None:
    diff = DiffView(
        "before\nanchor\n" + "a" * 100 + "\n",
        "after\nanchor\n" + "b" * 100 + "\n",
        split=split,
        wrap=False,
    )
    async with DiffApp(diff).run_test(size=(40, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        if split:
            panes = diff.query_one(SplitPane)
            changes = [(panes.first, 0), (panes.second, 0)]
        else:
            unified = next(
                child for child in diff.children if isinstance(child, ScrollView)
            )
            changes = [(unified, 0), (unified, 1)]

        for viewport, row in changes:
            viewport.scroll_to(x=0, animate=False)
            initial = list(viewport.render_line(row))
            assert initial[-1].style is not None
            expected_background = initial[-1].style.bgcolor
            assert expected_background is not None

            viewport.scroll_to(x=2, animate=False)
            partially_scrolled = list(viewport.render_line(row))
            assert partially_scrolled[-1].style is not None
            assert partially_scrolled[-1].style.bgcolor == expected_background

            viewport.scroll_to(x=viewport.max_scroll_x, animate=False)
            assert viewport.scroll_x > 0
            rendered = viewport.render_line(row)
            assert not rendered.text.strip()
            assert rendered.cell_length == viewport.scrollable_content_region.width
            assert all(
                segment.style is not None
                and segment.style.bgcolor == expected_background
                for segment in rendered
            )


async def test_horizontal_scrollbar_drags_with_small_overflow_and_stable_gutter() -> (
    None
):
    diff = DiffView("short\n", split=True, wrap=False)
    async with DiffApp(diff).run_test(size=(80, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        right = diff.query_one(SplitPane).second
        width = right.scrollable_content_region.width
        # The line fits in the full pane but overflows the viewport by one cell.
        diff.set_text("short\n", "x" * (width - 3) + "\n")
        bar = right.horizontal_scrollbar
        await wait_for_diff_layout(pilot, diff, lambda: bar.region.width > 0)
        assert not right.show_vertical_scrollbar
        assert right.max_scroll_x == 1
        assert bar.region.width == bar.window_size == width

        x, y = bar.region.offset
        assert await pilot.mouse_down(bar, offset=(2, 0))
        await wait_for_diff_layout(pilot, diff, lambda: bar.grabbed is not None)
        await pilot.hover(offset=(x + 4, y))
        await pilot.wait_for_scheduled_animations()
        await wait_for_diff_layout(pilot, diff, lambda: right.scroll_offset.x == 1)
        await pilot.mouse_up(offset=(x + 4, y))
        assert right.scroll_offset.x == 1

        diff.set_text("short\n", "x" * (width - 4) + "\n")
        await pilot.pause()
        assert right.max_scroll_x == 0
        assert not right.show_horizontal_scrollbar


@pytest.mark.parametrize("split", [False, True])
async def test_expand_context_from_either_end(split: bool) -> None:
    prefix = "".join(f"prefix {line}\n" for line in range(15))
    middle_lines = "".join(f"middle {line}\n" for line in range(26))
    suffix = "".join(f"suffix {line}\n" for line in range(6))
    original = prefix + "old\n" + middle_lines + "old again\n" + suffix
    modified = original.replace("old", "new")
    diff = DiffView(original, modified, split=split, context_lines=1)
    async with DiffApp(diff).run_test(size=(80, 50)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        if split:
            panes = diff.query_one(SplitPane)
            first, second = panes.first, panes.second
        else:
            first = second = next(
                child for child in diff.children if isinstance(child, ScrollView)
            )

        def find_gap(view: ScrollView, label: str) -> int:
            return next(
                y
                for y in range(view.virtual_size.height)
                if view.render_line(y).text.strip() == label
            )

        middle = find_gap(first, "↑ ↓ 24 hidden")
        if split:
            assert not second.render_line(middle).text.strip()
            await pilot.click(second, offset=(2, middle))
            assert find_gap(first, "↑ ↓ 24 hidden") == middle
        await pilot.click(first, offset=(2, middle))
        middle = find_gap(first, "↑ ↓ 14 hidden")
        assert first.render_line(middle - 1).text.rstrip().endswith("middle 10")
        await pilot.click(first, offset=(0, middle))
        middle = find_gap(first, "↑ ↓ 4 hidden")
        assert second.render_line(middle + 1).text.rstrip().endswith("middle 15")

        top = find_gap(first, "↑ 14 hidden")
        await pilot.click(first, offset=(0, top))
        assert find_gap(first, "↑ 4 hidden") == 0
        bottom = find_gap(first, "↓ 5 hidden")
        await pilot.click(first, offset=(0, bottom))
        assert first.render_line(bottom).text.rstrip().endswith("suffix 1")
        assert second.render_line(bottom + 4).text.rstrip().endswith("suffix 5")

        diff.split = not split
        if split:
            active = next(
                child for child in diff.children if isinstance(child, ScrollView)
            )
        else:
            active = diff.query_one(SplitPane).first
        await wait_for_diff_layout(
            pilot, diff, lambda: active.render_line(0).text.strip() == "↑ 4 hidden"
        )
        assert find_gap(active, "↑ 4 hidden") == 0

        diff.set_text(original, modified)
        assert find_gap(active, "↑ 14 hidden") == 0


@pytest.mark.parametrize("split", [False, True])
async def test_unified_patch_preserves_hunk_numbers_without_gap_rows(
    split: bool,
) -> None:
    patch = (
        "diff --git a/example.txt b/example.txt\n"
        "--- a/example.txt\n"
        "+++ b/example.txt\n"
        "@@ -8,2 +8,3 @@\n"
        " same\n"
        "-old\n"
        "+new\n"
        "+extra\n"
        "@@ -20 +21 @@ section\n"
        "-end old\n"
        "\\ No newline at end of file\n"
        "+end new\n"
        "\\ No newline at end of file\n"
    )
    diff = DiffView.from_unified_diff(patch, split=split)
    async with DiffApp(diff).run_test(size=(90, 12)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        if split:
            panes = diff.query_one(SplitPane)
            old, new = panes.first, panes.second
        else:
            old = new = next(
                child for child in diff.children if isinstance(child, ScrollView)
            )
        old_lines = [
            old.render_line(y).text.strip() for y in range(old.virtual_size.height)
        ]
        new_lines = [
            new.render_line(y).text.strip() for y in range(new.virtual_size.height)
        ]
        assert old_lines[0].split()[-2:] == ["8", "same"]
        assert len(old_lines) == (4 if split else 6)
        assert len(new_lines) == len(old_lines)
        old_end = next(line for line in old_lines if "end old" in line)
        assert old_end.endswith("- end old ⟨no newline⟩") and "20" in old_end
        new_end = next(line for line in new_lines if "end new" in line)
        assert new_end.endswith("+ end new ⟨no newline⟩") and "21" in new_end
        assert any("10" in line and "extra" in line for line in new_lines)
        diff.set_text("a\n", "b\n")
        assert old.render_line(0).text.strip().endswith("a")


@pytest.mark.parametrize(
    ("header", "body"), [("@@ -0,0 +1 @@", "+new"), ("@@ -1 +0,0 @@", "-old")]
)
async def test_unified_patch_handles_whole_file_insertion_and_deletion(
    header: str, body: str
) -> None:
    diff = DiffView.from_unified_diff(f"{header}\n{body}\n")
    async with DiffApp(diff).run_test() as pilot:
        await wait_for_diff_layout(pilot, diff)
        view = next(child for child in diff.children if isinstance(child, ScrollView))
        assert view.virtual_size.height == 1
        rendered = view.render_line(0).text
        assert rendered.split() == ["1", body[0], body[1:]]


@pytest.mark.parametrize(
    "patch",
    [
        "Binary files a/test and b/test differ\n",
        "@@ -1,2 +1 @@\n-old\n+new\n",
        "@@ -1 +1 @@\n-a\n+b\n--- a/second\n+++ b/second\n@@ -1 +1 @@\n-c\n+d\n",
    ],
)
def test_unified_patch_rejects_unsupported_or_malformed_input(patch: str) -> None:
    with pytest.raises(ValueError):
        DiffView.from_unified_diff(patch)


@pytest.mark.parametrize("split", [False, True])
async def test_search_navigates_every_displayed_occurrence(
    split: bool,
) -> None:
    prefix = "Needle.\n" + "".join(f"context {n}\n" for n in range(20))
    diff = DiffView(
        prefix + "old needle.\n",
        prefix + "new NEEDLE.\n",
        split=split,
        context_lines=1,
    )
    async with DiffApp(diff).run_test(size=(80, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        if split:
            panes = diff.query_one(SplitPane)
            old, new = panes.first, panes.second
        else:
            old = new = next(
                child for child in diff.children if isinstance(child, ScrollView)
            )

        def visible(view: ScrollView) -> str:
            return "\n".join(
                view.render_line(y).text
                for y in range(view.scrollable_content_region.height)
            )

        assert "Needle." not in visible(old)
        total = 4 if split else 3
        assert diff.search("needle.") == total
        assert diff.match_index == 1
        await pilot.pause()
        assert "Needle." in visible(old)
        active = diff.get_component_rich_style("diff-view--active-match").bgcolor
        if split:
            old_match = next(
                segment for segment in old.render_line(0) if segment.text == "Needle."
            )
            new_match = next(
                segment for segment in new.render_line(0) if segment.text == "Needle."
            )
            assert old_match.style is not None and old_match.style.bgcolor == active
            assert new_match.style is not None and new_match.style.bgcolor != active
            assert diff.next_match() and diff.match_index == 2
            old_match = next(
                segment for segment in old.render_line(0) if segment.text == "Needle."
            )
            new_match = next(
                segment for segment in new.render_line(0) if segment.text == "Needle."
            )
            assert old_match.style is not None and old_match.style.bgcolor != active
            assert new_match.style is not None and new_match.style.bgcolor == active
        assert diff.next_match() and diff.match_index == total - 1
        await pilot.pause()
        assert "old needle." in visible(old)
        assert diff.next_match() and diff.match_index == total
        await pilot.pause()
        assert "new NEEDLE." in visible(new)
        assert (
            "".join(
                segment.text
                for y in range(new.scrollable_content_region.height)
                for segment in new.render_line(y)
                if segment.style is not None and segment.style.bgcolor == active
            )
            == "NEEDLE."
        )

        assert diff.next_match() and diff.match_index == 1
        assert diff.previous_match() and diff.match_index == total
        assert diff.search("") == 0
        assert diff.match_index == 0
        assert not diff.next_match()


@pytest.mark.parametrize("wrap", [False, True])
async def test_patch_search_scrolls_to_match_at_end_of_long_line(wrap: bool) -> None:
    prefix = "\t" + "界" * 60
    diff = DiffView.from_unified_diff(
        f"@@ -10 +10 @@\n-removed\n+{prefix}query\n", split=True, wrap=wrap
    )
    async with DiffApp(diff).run_test(size=(45, 6)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        assert diff.search("query") == 1
        await pilot.pause()
        panes = diff.query_one(SplitPane)
        right = panes.second
        active = diff.get_component_rich_style("diff-view--active-match").bgcolor
        assert (
            "".join(
                segment.text
                for y in range(right.scrollable_content_region.height)
                for segment in right.render_line(y)
                if segment.style is not None and segment.style.bgcolor == active
            )
            == "query"
        )
        if wrap:
            assert right.scroll_offset.y > 0
        else:
            assert right.scroll_offset.x > 0
            assert panes.first.scroll_offset.x == 0


async def test_search_navigation_follows_display_order_and_updates_with_text() -> None:
    diff = DiffView("old 1 query\nold 2 query\n", "new 1 query\nnew 2 query\n")
    async with DiffApp(diff).run_test(size=(80, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        assert diff.search("query") == 4
        assert diff.next_match() and diff.match_index == 2

        # The second removal is the third result in split view.
        diff.split = True
        await wait_for_diff_layout(pilot, diff)
        assert diff.match_index == 3

        diff.set_text("unrelated\n", "another query\n")
        assert diff.match_count == diff.match_index == 1
        assert diff.search("absent") == diff.match_index == 0


async def test_editing_one_source_preserves_the_other_and_refreshes_search() -> None:
    diff = DiffView("old\r\n", "new\n")
    async with DiffApp(diff).run_test() as pilot:
        await wait_for_diff_layout(pilot, diff)
        assert diff.search("needle") == 0
        diff.modified_text = "needle\n"
        assert diff.original_text == "old\r\n"
        assert diff.modified_text == "needle\n"
        assert diff.match_count == diff.match_index == 1

        diff.original_text = "another needle\n"
        assert diff.modified_text == "needle\n"
        assert diff.match_count == 2


def test_patch_requires_both_sources_before_a_side_can_be_edited() -> None:
    diff = DiffView.from_unified_diff("@@ -1 +1 @@\n-old\n+new\n")
    assert diff.original_text is None and diff.modified_text is None
    with pytest.raises(ValueError, match="both complete texts"):
        diff.modified_text = "edited\n"

    diff.set_text("old\n", "new\n")
    diff.modified_text = ""
    assert diff.original_text == "old\n"
    assert diff.modified_text == ""


async def test_typing_in_split_view_updates_the_diff_without_opening_an_editor() -> (
    None
):
    diff = DiffView("old\r\nanchor\r\n", "new\nanchor\n", split=True, editable=True)
    async with DiffApp(diff).run_test(size=(80, 12)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        panes = diff.query_one(SplitPane)
        old, new = panes.first, panes.second
        assert diff.search("needle") == 0
        await pilot.click(new, offset=(5, 0))
        assert pilot.app.focused is new
        await pilot.press("X", "end", "backspace", "enter", "Y")
        assert diff.modified_text == "nXe\nY\nanchor\n"
        assert diff.original_text == "old\r\nanchor\r\n"
        assert not diff.query("TextArea")

        await pilot.click(old, offset=(4, 0))
        await pilot.press("end", "delete")
        assert diff.original_text == "oldanchor\r\n"
        await pilot.press("escape", "Z")
        assert diff.original_text == "oldanchor\r\n"

        new.focus()
        await pilot.press("f2")
        from anytext.events import Paste

        new.post_message(Paste("needle "))
        await pilot.pause()
        assert diff.modified_text == "needle nXe\nY\nanchor\n"
        assert diff.match_count == 1


async def test_unified_view_edits_either_source_on_a_shared_line() -> None:
    diff = DiffView("same\n", "same\n", editable=True)
    async with DiffApp(diff).run_test(size=(50, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        view = next(child for child in diff.children if isinstance(child, ScrollView))
        await pilot.click(view, offset=(1, 0))
        await pilot.press("X", "backspace", "Y")
        assert diff.original_text == "Ysame\n"
        assert diff.modified_text == "same\n"


async def test_empty_source_can_be_edited_and_accepts_a_trailing_newline() -> None:
    diff = DiffView("", "", split=True, editable=True)
    async with DiffApp(diff).run_test(size=(50, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        right = diff.query_one(SplitPane).second
        await pilot.click(right, offset=(0, 0))
        await pilot.press("a", "enter", "b")
        assert diff.original_text == ""
        assert diff.modified_text == "a\nb"
        assert any("b" in right.render_line(y).text for y in range(3))


async def test_missing_line_pattern_fills_each_pane_when_scrolled() -> None:
    diff = DiffView(
        "removed\nfirst anchor\nsecond anchor\n" + "a" * 100 + "\n",
        "first anchor\ninserted\nsecond anchor\n" + "b" * 100 + "\n",
        split=True,
        wrap=False,
    )
    async with DiffApp(diff).run_test(size=(50, 8)) as pilot:
        await wait_for_diff_layout(pilot, diff)
        panes = diff.query_one(SplitPane)
        for viewport, y in ((panes.first, 2), (panes.second, 0)):
            width = viewport.scrollable_content_region.width
            assert viewport.max_scroll_x > width
            for offset in (0, 3, viewport.max_scroll_x):
                viewport.scroll_to(x=offset, animate=False)
                assert viewport.render_line(y).text == "╱" * width
