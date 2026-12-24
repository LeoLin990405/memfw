"""The fence edges the first fence tests left unpinned (mutations M4, M7, M8, M11).

``tests/test_notes_fence_headings.py`` kills the mutations that drop a fence rule
outright. Four subtler ones survived it, because no fixture there tells them
apart from the real rule; each test below is the smallest note that does:

* M4: a fence closes on any character. The existing fixture's ``~~~`` is shorter
  than its opener, so the length rule hid the character rule.
* M7: a backtick fence's info string may hold a backtick. No one-line span.
* M8: four spaces of indent open a fence. No indented opener.
* M11: a closing line does not tolerate a carriage return. No CRLF note, and an
  unclosed fence and a closed one read the same unless a real heading follows.
"""

from __future__ import annotations

from pathlib import Path

from memfw.notes.index import _heading_lines, parse_markdown


def _headings(tmp_path: Path, text: str) -> list[str]:
    root = tmp_path / "notes"
    root.mkdir(exist_ok=True)
    (root / "fence.md").write_text(text, encoding="utf-8")
    return [section.heading for section in parse_markdown(root / "fence.md", root).sections]


def _scanned(text: str) -> list[str]:
    """The headings of ``text``'s lines by the scan itself, as it is given them."""

    return [match.group(2).strip() for _, match in _heading_lines(text.splitlines(keepends=True))]


def test_a_fence_does_not_close_on_the_other_character_at_the_same_length(
    tmp_path: Path,
) -> None:
    """M4: only the opening character closes, even when the run is long enough."""

    assert _headings(tmp_path, "# Outer\n````\n~~~~\n# fake\n````\nafter\n## Next\nend\n") == [
        "Outer",
        "Next",
    ]


def test_a_backtick_fence_info_string_may_not_hold_a_backtick(tmp_path: Path) -> None:
    """M7: a one-line ```code``` span opens no block, so the next ``#`` is real."""

    assert _headings(tmp_path, "# Outer\n```code```\n# real\nbody\n") == ["Outer", "real"]


def test_a_fence_does_not_open_on_four_spaces_of_indent(tmp_path: Path) -> None:
    """M8: four spaces is an indented code block, not a fence."""

    assert _headings(tmp_path, "# Outer\n    ```\n# real\nbody\n") == ["Outer", "real"]


def test_a_closing_fence_tolerates_a_carriage_return(tmp_path: Path) -> None:
    """M11: a fence still closes on a line that ends in ``"\\r\\n"``.

    A note is read with universal newlines, so a CRLF file never delivers a
    carriage return to the scan: indexing such a file cannot tell M11 from the
    real rule. That first assertion pins that it indexes like an LF one; the
    second hands the carriage return to the scan itself, on the ``keepends``
    lines the QMD adapter's ``heading_at`` mirrors, and is the one M11 fails
    (the fence never closes and ``Next`` is swallowed).
    """

    crlf = "# Outer\r\n```\r\n# fake\r\n```\r\nafter\r\n## Next\r\nend\r\n"
    assert _headings(tmp_path, crlf) == ["Outer", "Next"]
    assert _scanned(crlf) == ["Outer", "Next"]
