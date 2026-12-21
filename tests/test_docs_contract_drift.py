"""Drift guard: the documents must name what the code has.

Two contracts a reader can act on are checked against the code that implements
them, with no network and no vault:

1. **Recall tiers.** ``docs/recall-kernel.md`` states the tier set where it
   cites ``recall.boundary.TIERS``; the names it lists there must equal
   ``memfw.recall.boundary.TIERS``, in order. Any ``tier=<name>`` a guarded
   document mentions must be one of them.
2. **``memfw wiki`` subcommands.** A ``memfw wiki <name>`` or ``wiki <name>``
   inside backticks is a command a reader may type. Each name it contains
   (``review/apply`` is two) must be registered on the ``wiki`` sub-app of the
   real CLI.

The guarded documents are every Markdown file under ``docs/`` and the two
READMEs, minus ``docs/ROADMAP.md``, which names commands that are planned. Not
checked: a command written outside backticks, and ``CHANGELOG.md``, which names
commands as they were.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from memfw.recall.boundary import TIERS

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
RECALL_KERNEL = DOCS / "recall-kernel.md"
READMES = ("README.md", "README.zh-CN.md")
#: Names commands that do not exist yet; they are checked when they ship.
PLANNED_COMMAND_DOCS = frozenset({"docs/ROADMAP.md"})

_NAME = r"[a-z][a-z0-9_-]*"
#: The constant, then the names it holds: ``…TIERS`）：`a`、`b`、`c`。``
TIER_DECLARATION = re.compile(
    rf"`recall\.boundary\.TIERS`[）)\]]*[：:]\s*((?:`{_NAME}`、?)+)"
)
BACKTICKED_NAME = re.compile(rf"`({_NAME})`")
TIER_ASSIGNMENT = re.compile(r"\btier=([A-Za-z][A-Za-z0-9_-]*)")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
#: At the start of a span or after a space, so ``wiki/`` and ``knowledge/wiki/a.md``
#: are paths, and the bare group name ``memfw wiki`` names no command.
WIKI_COMMAND = re.compile(rf"(?:^|(?<=\s))(?:memfw )?wiki ({_NAME}(?:/{_NAME})*)")

#: ``(relative path, line number, command, name)``.
WikiMention = tuple[str, int, str, str]


def guarded_documents() -> list[tuple[str, str]]:
    """``(relative path, text)`` of every guarded document, sorted by path."""

    paths = sorted(DOCS.rglob("*.md")) + [ROOT / name for name in READMES]
    documents: list[tuple[str, str]] = []
    for path in paths:
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative not in PLANNED_COMMAND_DOCS:
            documents.append((relative, path.read_text(encoding="utf-8")))
    return documents


def documented_tiers(text: str) -> list[tuple[str, ...]]:
    """Every tier list the text gives right after citing ``recall.boundary.TIERS``."""

    return [
        tuple(BACKTICKED_NAME.findall(match.group(1)))
        for match in TIER_DECLARATION.finditer(text)
    ]


def documented_wiki_commands(line: str) -> list[tuple[str, str]]:
    """``(command, name)`` for every ``wiki`` subcommand a line names in backticks."""

    found: list[tuple[str, str]] = []
    for span in CODE_SPAN.findall(line):
        for match in WIKI_COMMAND.finditer(span):
            for name in match.group(1).split("/"):
                found.append((match.group(0), name))
    return found


def wiki_mentions(documents: Iterable[tuple[str, str]]) -> list[WikiMention]:
    """Every ``wiki`` subcommand the documents name, with where they name it."""

    return [
        (relative, number, command, name)
        for relative, text in documents
        for number, line in enumerate(text.split("\n"), start=1)
        for command, name in documented_wiki_commands(line)
    ]


def unknown_wiki_commands(
    mentions: Iterable[WikiMention], registered: Iterable[str]
) -> list[str]:
    """One line per mention whose name is not in ``registered``."""

    known = set(registered)
    return [
        f"{relative}:{number}: `{command}` names `{name}`, which the CLI does not register"
        for relative, number, command, name in mentions
        if name not in known
    ]


def wiki_subcommands() -> set[str]:
    """The commands registered on the ``wiki`` sub-app of the real CLI."""

    from memfw.cli import app

    groups = {group.name: group for group in app.registered_groups}
    assert "wiki" in groups, "the CLI no longer has a `memfw wiki` command group"
    wiki = groups["wiki"].typer_instance
    assert wiki is not None
    return {command.name for command in wiki.registered_commands}


# --- repository checks -------------------------------------------------------


def test_recall_kernel_doc_lists_exactly_the_boundary_tiers() -> None:
    declarations = documented_tiers(RECALL_KERNEL.read_text(encoding="utf-8"))
    assert len(declarations) == 1, (
        "docs/recall-kernel.md must state the tier set once, right where it cites "
        f"`recall.boundary.TIERS`; found {len(declarations)} such list(s)"
    )
    assert declarations[0] == TIERS


def test_documented_tier_values_are_real_tiers() -> None:
    unknown = [
        f"{relative}:{number}: tier={match.group(1)} is not one of {TIERS}"
        for relative, text in guarded_documents()
        for number, line in enumerate(text.split("\n"), start=1)
        for match in TIER_ASSIGNMENT.finditer(line)
        if match.group(1) not in TIERS
    ]
    assert not unknown, "\n".join(unknown)


def test_documented_wiki_commands_exist_in_the_cli() -> None:
    mentions = wiki_mentions(guarded_documents())
    assert mentions, (
        "no guarded document names a `memfw wiki` command, so this guard checks nothing"
    )
    unknown = unknown_wiki_commands(mentions, wiki_subcommands())
    assert not unknown, "\n".join(unknown)


# --- synthetic unit tests ----------------------------------------------------


def test_tier_declaration_is_read_only_after_the_constant() -> None:
    text = (
        "| `tier` | 必填 | 三档（`recall.boundary.TIERS`）：`a`、`b`、`c`。其余拒绝。 |\n"
        "另见 `recall.boundary.TIERS`。`recall.boundary.TIERS` alone names no tier.\n"
    )
    assert documented_tiers(text) == [("a", "b", "c")]


def test_wiki_command_reading_splits_pairs_and_skips_paths() -> None:
    line = (
        "Run `memfw wiki review/apply`, then `wiki approve --clearance public A1`; "
        "files live under `wiki/` and `knowledge/wiki/a.md`; `memfw wiki` alone is the group."
    )
    assert documented_wiki_commands(line) == [
        ("memfw wiki review/apply", "review"),
        ("memfw wiki review/apply", "apply"),
        ("wiki approve", "approve"),
    ]


def test_unknown_wiki_command_is_reported_with_its_line() -> None:
    documents = [
        ("docs/x.md", "Before `memfw wiki stage`.\nAfter `memfw wiki review/apply`.\n")
    ]
    assert unknown_wiki_commands(wiki_mentions(documents), {"stage"}) == [
        "docs/x.md:2: `memfw wiki review/apply` names `review`, which the CLI does not register",
        "docs/x.md:2: `memfw wiki review/apply` names `apply`, which the CLI does not register",
    ]
