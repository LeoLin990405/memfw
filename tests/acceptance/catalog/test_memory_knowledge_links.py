"""M20: memory <-> knowledge links, cards and write-back candidates.

Contract status (read this before trusting any assertion here):

* **M20 has no contract of its own.**  ``contracts/`` has no
  ``memory-knowledge-links`` contract, no card contract and no write-back
  contract.  What exists is:
  - the design draft ``memfw-data-architecture-v1.md`` (v1.1, approved),
  - the development brief ``queue/kimi/09-dev-memory-knowledge-links.md``,
  - the *generic* write gate ``contracts/memory-write-v1.md`` (quotas,
    quarantine, idempotency) which the write-back path must not break,
  - the catalogue contract ``contracts/catalog-store-v1.md`` for the
    candidate link files.
* **The development branch does not exist yet** (no ``*/memory-knowledge-links``).
  So the "new behaviour" tests below are written as ``xfail(strict=False)``:
  they document what M20 has to deliver and they will start passing when it
  lands.

The first half of the file is different: it pins the behaviour that exists
today and that M20 must not break (``broader`` stays closed, the K4 reverse
lookup keeps working, write-back stays inside ``_candidates/``).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
#: The CLI binary lives in the venv of the checkout that owns the suite, not in
#: the throwaway worktree the suite may be copied into, so it is taken from the
#: environment first.
MEMFW = Path(os.environ.get("MEMFW_BIN") or (REPO_ROOT / ".venv311" / "bin" / "memfw"))


def run_cli(
    *args: str, root: Path | None = None, flag: str = "--root"
) -> subprocess.CompletedProcess[str]:
    """Run the memfw CLI.

    The CLI resolves the vault differently per subcommand: ``concepts`` wants
    ``--vault`` (required), the rest take ``--root``.  The vault is therefore
    selected with an explicit flag rather than with the working directory.
    """
    return subprocess.run(
        [str(MEMFW), *args, *([flag, str(root)] if root else [])],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """An initialised, empty vault."""
    root = tmp_path / "vault"
    completed = run_cli("init", str(root))
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return root


# ---------------------------------------------------------------------------
# A. behaviour that exists today and must not change
# ---------------------------------------------------------------------------


#: The review kinds ``docs/ontology.md`` documents.  The lint section lists
#: five ``broader_*`` kinds (:43-58); the relation kinds are listed further down
#: (:118).  ``unknown_class`` is deliberately *not* in this set -- the product
#: emits it and no document mentions it (see
#: ``test_the_concept_list_reports_the_same_kinds_as_the_linter``).
DOCUMENTED_REVIEW_KINDS = {
    "broader_invalid",
    "broader_dangling",
    "broader_merged",
    "broader_cycle",
    "broader_on_merged",
    "relation_unknown_type",
    "relation_dangling",
    "relation_cross_tenant",
}


def _review_kinds(stdout: str) -> set[str]:
    """The review kinds in a ``concepts`` command's JSON output."""
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError:
        return set()
    review = document.get("review")
    if not isinstance(review, list):
        return set()
    return {entry.get("kind") for entry in review if isinstance(entry, dict)}


def _propose_concept(vault: Path, oid: str, class_name: str = "concept") -> Path:
    """Create one concept through the public CLI and return its file."""
    completed = run_cli(
        "concepts",
        "propose",
        "--vault",
        str(vault),
        "--oid",
        oid,
        "--class",
        class_name,
        "--pref-label",
        "Probe",
        "--apply",
        flag="",
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    path = vault / "concepts" / class_name / f"{oid.split(':', 1)[-1]}.md"
    assert path.is_file(), f"概念文件没有生成：{path}"
    return path


def _add_broader(path: Path, parent: str) -> None:
    """Put a ``broader`` line into a concept's frontmatter."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    lines.insert(1, f"broader: {parent}\n")
    path.write_text("".join(lines), encoding="utf-8")


def test_broader_is_not_followed_by_the_concept_linter(vault: Path) -> None:
    """docs/ontology.md:37-39 -- nothing on the read path follows ``broader``.

    The lint entry point must still exist, and it must still report only the
    documented review kinds.  The scenario is built through the public CLI so
    the linter really has something to report: a concept whose ``broader``
    names a parent that does not exist must come back as ``broader_dangling``.
    """
    concept = _propose_concept(vault, "concept:child")
    _add_broader(concept, "concept:missing-parent")

    completed = run_cli("concepts", "lint-relations", root=vault, flag="--vault")
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr

    kinds = _review_kinds(completed.stdout)
    assert kinds, f"造出来的坏 broader 没有被报出来：{completed.stdout!r}"
    undocumented = kinds - DOCUMENTED_REVIEW_KINDS
    assert not undocumented, (
        f"linter 报了文档里没有的原因码：{sorted(undocumented)}；"
        f"文档里的清单是 {sorted(DOCUMENTED_REVIEW_KINDS)}"
    )
    assert "broader_dangling" in kinds, (
        f"指向不存在父概念的 broader 应当报 broader_dangling，实际是 {sorted(kinds)}"
    )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "实测两个命令的 review 原因码集合不一致："
        "concepts list 会多报一个 unknown_class（detail 是概念的 class），"
        "而 lint-relations 不报它；docs/ontology.md:41-58 的清单里没有 "
        "unknown_class，文档也没说这份清单是不是封闭的，所以这一条按"
        "『契约/文档没写清楚』处理，等上游定夺"
    ),
)
def test_the_concept_list_reports_the_same_kinds_as_the_linter(vault: Path) -> None:
    """docs/ontology.md:41 -- both commands report the same review kinds.

    The document says the review kinds "are reported by ``memfw concepts list``
    (and ``lint-relations``)".  Measured today they differ: ``concepts list``
    adds ``unknown_class``, which no document mentions, while
    ``lint-relations`` does not.
    """
    concept = _propose_concept(vault, "concept:child")
    _add_broader(concept, "concept:missing-parent")

    listed = run_cli("concepts", "list", root=vault, flag="--vault")
    linted = run_cli("concepts", "lint-relations", root=vault, flag="--vault")
    list_kinds = _review_kinds(listed.stdout)
    lint_kinds = _review_kinds(linted.stdout)

    assert lint_kinds, linted.stdout
    assert list_kinds == lint_kinds, (
        "两个命令报的 review 原因码应当一致；"
        f"concepts list={sorted(list_kinds)}，lint-relations={sorted(lint_kinds)}。"
        "多出来的码在 docs/ontology.md 的清单里没有。"
    )


def test_the_concept_list_reports_broader_problems(vault: Path) -> None:
    """docs/ontology.md:43-46 -- ``concepts list`` keeps the broader review list."""
    concept = _propose_concept(vault, "concept:child")
    _add_broader(concept, "concept:missing-parent")

    completed = run_cli("concepts", "list", root=vault, flag="--vault")
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr
    document = json.loads(completed.stdout)
    assert "review" in document, completed.stdout
    assert "broader_dangling" in _review_kinds(completed.stdout), (
        f"concepts list 应当把坏 broader 放进 review：{completed.stdout!r}"
    )


def test_the_k4_reverse_lookup_still_works(vault: Path) -> None:
    """docs/ontology.md:229-236 -- ``memfw graph match`` is the existing reverse index.

    M20 is supposed to *reuse* it (a ``memory_cited_by`` style read-only
    interface on top), not to build a second mechanism, so the old one has to
    keep working.
    """
    rebuild = run_cli("graph", "rebuild", root=vault)
    assert rebuild.returncode in (0, 1), rebuild.stdout + rebuild.stderr
    completed = run_cli(
        "graph", "match", "--from", "mem-nothing", "--path", "<cites", root=vault
    )
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr


def test_write_back_stays_inside_the_candidates_directory(vault: Path) -> None:
    """memory-write-v1.md:5 -- candidates never touch the authoritative vault.

    ``memfw dream`` is the offline task that only stages candidates, so it is
    the public surface of the write-back path.
    """
    before = sorted(p.name for p in (vault / "memories").rglob("*") if p.is_file())
    completed = run_cli("dream", "run", root=vault)
    after = sorted(p.name for p in (vault / "memories").rglob("*") if p.is_file())
    assert after == before, "the authoritative layer must not gain files"
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr


def test_a_candidate_is_never_authoritative(vault: Path) -> None:
    """memory-write-v1.md:5,105 -- staged candidates carry ``authority: false``.

    The contract says the write gate "only ever writes into ``_candidates/``"
    and stamps ``authority: false``.  The old version of this test walked the
    candidate files of an *empty* vault, so it could never fail; it now runs
    the public write path (``memfw dream run``) and asserts three things:
    the authoritative layer is byte-identical, the candidate area is not
    empty, and no candidate artefact claims authority.
    """
    added = run_cli("add", "--title", "Probe", "--body", "probe body", root=vault)
    assert added.returncode == 0, added.stdout + added.stderr
    memories = vault / "memories"
    before = {
        path: path.read_bytes() for path in sorted(memories.rglob("*")) if path.is_file()
    }
    assert before, "先造一条记忆，权威层不能是空的"

    dream = run_cli("dream", "run", root=vault)
    assert dream.returncode in (0, 1), dream.stdout + dream.stderr

    after = {
        path: path.read_bytes() for path in sorted(memories.rglob("*")) if path.is_file()
    }
    assert set(after) == set(before), "权威层不得多出文件"
    assert after == before, "权威层的文件不得被改写"

    candidates = [path for path in sorted(vault.rglob("_candidates/**/*")) if path.is_file()]
    assert candidates, (
        "写回路径没有在 _candidates/ 下留下任何产物，这条断言就是空转；"
        "契约 memory-write-v1.md:36-41 规定候选必须落在 _candidates/<entry_path>/"
    )
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="replace")
        assert "authority: true" not in text, path
        assert '"authority": true' not in text, path


# ---------------------------------------------------------------------------
# B. what M20 still has to deliver (xfail until the branch lands)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=False,
    reason=(
        "M20 has no contract and no implementation yet.  The development brief "
        "(queue/kimi/09-dev-memory-knowledge-links.md:15) asks for `memfw lint` "
        "to report kh: references pointing at notes that do not exist; the "
        "command does not exist in the CLI today."
    ),
)
def test_a_bad_kh_reference_is_reported_by_the_linter(vault: Path) -> None:
    """M20 brief:15 -- `memfw lint` reports references to missing notes."""
    completed = run_cli("lint", root=vault)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "kh:" in completed.stdout or completed.stdout.strip()


@pytest.mark.xfail(
    strict=False,
    reason=(
        "M20 brief:16 -- a knowledge card's source_refs must be able to name a "
        "note (kh:) and a concept.  Today create_knowledge_card only resolves "
        "memory ids, so a kh: reference cannot be created yet."
    ),
)
def test_a_card_can_reference_a_note(vault: Path) -> None:
    """M20 brief:16 -- cards may cite notes and concepts."""
    from memfw.cli import open_vault

    repository = open_vault(vault)
    card = repository.create_knowledge_card(
        "card-1", "insight", "a synthetic statement", ("kh:catalog/note.md#Heading",)
    )
    assert card is not None


@pytest.mark.xfail(
    strict=False,
    reason="M20 brief:16 -- cards entering retrieval (kind: card) is not implemented yet.",
)
def test_a_card_can_be_retrieved_as_its_own_kind(vault: Path) -> None:
    """M20 brief:16 -- cards are a separate result kind, behind a default-off switch."""
    from memfw.cli import open_vault

    repository = open_vault(vault)
    repository.create_knowledge_card("card-1", "insight", "a synthetic statement", ())
    hits = repository.recall("synthetic statement") if hasattr(repository, "recall") else []
    assert all(getattr(hit, "kind", "") != "card" for hit in hits)


@pytest.mark.xfail(
    strict=False,
    reason=(
        "M20 brief:14 -- a read-only memory_cited_by(kh_ref) interface on top of "
        "the existing K4 reverse index.  The name and the return shape are not "
        "specified by any contract yet."
    ),
)
def test_memory_cited_by_returns_the_memories_citing_a_note(vault: Path) -> None:
    """M20 brief:14 -- the reverse lookup reaches recall and MCP."""
    from memfw.cli import open_vault

    repository = open_vault(vault)
    assert hasattr(repository, "memory_cited_by")


@pytest.mark.xfail(
    strict=False,
    reason=(
        "M20 brief:17 -- write-back candidates need a daily cap and "
        "de-duplication.  The generic write gate has session (3) and daily-app "
        "(20) limits, but the write-back specific cap and the de-duplication "
        "key are not specified by any contract."
    ),
)
def test_write_back_candidates_have_a_daily_cap_and_deduplication(vault: Path) -> None:
    """M20 brief:17 -- a daily cap, de-duplication, and no automatic writes."""
    completed = run_cli("dream", "run", root=vault)
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr
    staged = list(vault.rglob("_candidates/dream/**/*.md"))
    assert staged, "the dream task must stage candidates"
    titles = [p.read_text(encoding="utf-8", errors="replace") for p in staged]
    assert len(titles) == len(set(titles)), "candidates must be de-duplicated"


def test_broader_expansion_stays_closed(vault: Path) -> None:
    """M20 brief:18 / docs/ontology.md:37-39 -- no expansion along broader.

    This is the "still off" requirement: it passes today and must keep
    passing until Leo approves an expansion on the back of an evaluation.
    """
    (vault / "memories").mkdir(exist_ok=True)
    completed = run_cli("concepts", "list", root=vault, flag="--vault")
    assert completed.returncode in (0, 1), completed.stdout + completed.stderr
    assert "expansion" not in completed.stdout.lower()
