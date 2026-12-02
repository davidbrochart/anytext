# DiffView

Display two versions of a text document as a unified or side-by-side diff. The view shows line numbers, highlights added and removed lines, and uses a stronger background for changed text within paired lines. Plus and minus markers make changes visible without relying on color.

```python
from anytext.app import App, ComposeResult
from anytext.widgets import DiffView


class ReviewApp(App):
    def compose(self) -> ComposeResult:
        yield DiffView(
            "timeout = 30\nretries = 2\n",
            "timeout = 60\nretries = 2\n",
            split=True,
            language="python",
        )


if __name__ == "__main__":
    ReviewApp().run()
```

Pass strings to the constructor and optionally set `language` to a syntax lexer alias such as `python` or `rust`. Call `set_text(original, modified)` to load a different comparison. By default, every line is available by scrolling. Set `context_lines=3` to show three unchanged lines around each change and collapse longer runs. Click `↑` to reveal lines toward the top of a hidden range or `↓` to reveal lines toward its bottom. Each click reveals up to 10 lines.

In side-by-side mode, drag the divider or focus it and use the arrow keys to resize the columns. Both sides scroll vertically together. The context arrows on the left expand both panes. With wrapping disabled, each side scrolls horizontally on its own and shows a scrollbar when its content exceeds the pane width.

| Reactive attribute | Default | Description |
| --- | --- | --- |
| `split` | `False` | Place the versions side by side. Very narrow views fall back to unified layout. |
| `wrap` | `True` | Fold long lines within their column. Set to `False` for horizontal scrolling. |
| `annotations` | `True` | Show `+` and `-` markers beside changed lines. |

Use `diff-view--added` and `diff-view--removed` to style whole lines. Use `diff-view--addition` and `diff-view--deletion` to style the changed spans within those lines.

Use `diff-view--gutter`, `diff-view--gutter-added`, and `diff-view--gutter-removed` to style line numbers and change markers. Use `diff-view--empty` to style the patterned gap opposite an inserted or deleted line.

Use `diff-view--context` to style the rows with context controls.

## Unified patches

Pass a single-file text patch to `from_unified_diff()`. For example, capture the output of `git diff -- path/to/file.py` and pass it as a string:

```python
yield DiffView.from_unified_diff(patch, split=True)
```

The view uses the original line numbers from the hunk headers and shows the context carried in the patch. For expandable context or syntax coloring, pass the complete old and new texts to the regular constructor.

## Search

Call `diff.search(query)` to highlight case-insensitive literal matches and select the first result. It returns the number of matches. Call `diff.next_match()` and `diff.previous_match()` to navigate. Both wrap around at the ends. Use `match_index` and `match_count` to display the current result, and pass an empty query to clear the highlights. Handle `DiffView.SearchChanged` to refresh a result counter when the active match or count changes.

Search visits every displayed occurrence. In side-by-side mode this includes both copies of a match on an unchanged line. A unified row shows that occurrence once. Navigating to a match in collapsed context reveals it automatically. For unified patches, search covers the lines included in the patch. Customize the highlights with `diff-view--match` and `diff-view--active-match`.

## Editing the source texts

Set `editable=True` to type directly into the diff. Click a line to place the caret, or focus a pane and press F2 to start at its first visible source line. Use the arrow keys to move, Enter to insert a line break, and Escape to leave editing. In unified view, click the old or new line number to edit that version of shared text.

The comparison updates as you type. Handle `DiffView.Edited` and read `original_text` and `modified_text` to use the edited values in your app. You can also assign either property or call `set_text(original, modified)` to update both together.

A patch-backed view needs both complete source texts before it can be edited. Supply them with `set_text()` and enable `editable`.
