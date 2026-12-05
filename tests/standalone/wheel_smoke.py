"""Smoke test for the standalone ``memfw-ports`` / ``memfw-recall`` wheels.

Run it with the interpreter of a venv that has the wheels and NOT memfw:

    python -I tests/standalone/wheel_smoke.py [--recall] [--deepseek] [--bm25s] [--qdrant]
        [--qmd] [--ocr] [--pageindex] [--langextract] [--lightrag] [--graphrag]
        [--pipeline] [--tailnet] [--wikigen] [--wiki-gate]

It refuses to run when ``memfw`` is importable, imports the wheels, and runs
the contract kit (``memfw_ports.testing``) against the reference
implementations on a throwaway vault. With ``--recall`` it also runs
``memfw_recall.Coordinator`` over the reference recall provider; with
``--deepseek`` the ``memfw-adapter-deepseek`` wheel's backend passes
``check_model_backend`` against its loopback fake (no network); with ``--bm25s``
the ``memfw-adapter-bm25s`` wheel's provider passes ``check_recall_provider``
on a throwaway vault (index outside it, under the temporary root); with
``--qdrant`` the ``memfw-adapter-qdrant`` wheel's provider syncs a throwaway
vault into its loopback ``FakeQdrant`` and passes ``check_recall_provider``;
with ``--qmd``
the ``memfw-adapter-qmd`` wheel's two recall providers pass
``check_recall_provider`` against its loopback fake; with ``--ocr`` the
``memfw-adapter-ocr`` wheel's deriver passes ``check_deriver`` with an
in-process fake engine (no OCR tool); with ``--pageindex`` the
``memfw-adapter-pageindex`` wheel's provider passes ``check_recall_provider``
over a tree it builds (titles mode, no model); with ``--langextract`` the
``memfw-adapter-langextract`` wheel's deriver passes ``check_deriver`` over a
replayed LangExtract output (LangExtract itself is not installed, no model
runs); with ``--lightrag`` the
``memfw-adapter-lightrag`` wheel's deriver passes ``check_deriver`` against an
in-process fake server; with ``--graphrag`` the
``memfw-adapter-graphrag`` wheel's deriver passes ``check_deriver`` over a
small CSV output (GraphRAG is not installed or run); with ``--pipeline`` the
``memfw-pipeline`` wheel runs its example stage twice (built, then unchanged)
in a throwaway tree, taking its ``Clock`` from ``memfw_ports``; with ``--tailnet`` the
``memfw-adapter-tailnet`` wheel's ingestor passes ``check_ingestor`` on host-fact
candidates from a synthetic status document; with ``--wikigen`` the
``memfw-adapter-wikigen`` wheel's deriver passes ``check_deriver`` and
``check_wiki_page`` on a synthetic job with its stub backend (no model).; with ``--wiki-gate`` the
``memfw-wiki-gate`` wheel checks a synthetic page against its job (built with
``memfw_ports.wiki``): it publishes, an attack claim is dropped and the
surviving page passes ``check_wiki_page``. Prints one
``ok`` line per check and exits non-zero on the first failure. Standard
library only; not collected by pytest (``tests/test_standalone_ports_wheel.py``
drives it).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from memfw_ports import RecallProvider

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

MEMORIES = {
    "m-backup": ("Homelab backup", "nightly homelab backup to the NAS", ""),
    "m-hal": ("HAL9000 rack", "HAL9000 rack in the homelab, backup power", ""),
    "m-nas1": ("Disk migration", "pause cron before the disk migration", ""),
    "m-zh": ("迁移计划", "迁移之前先暂停定时任务，再做备份", ""),
    "m-priv": ("Private backup", "private backup keys", "sensitivity:private"),
    "m-alpha": ("Alpha backup", "tenant alpha homelab backup notes", ""),
}
TENANTS = {"m-alpha": "alpha"}


def _write_vault(root: Path) -> Path:
    vault = root / "vault"
    (vault / "memories").mkdir(parents=True)
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    for index, (memory_id, (title, body, tag)) in enumerate(sorted(MEMORIES.items())):
        tags = f"tags:\n- {tag}\n" if tag else "tags: []\n"
        text = (
            "---\n"
            f"id: {memory_id}\n"
            f"title: {title}\n"
            f"tenant: '{TENANTS.get(memory_id, '')}'\n"
            f"created_at: '2026-01-0{index + 1}T00:00:00+00:00'\n"
            "version: 1\n"
            f"{tags}"
            "---\n"
            f"{body}\n"
        )
        (vault / "memories" / f"{memory_id}.md").write_text(text, encoding="utf-8")
    return vault


def _ok(what: str) -> None:
    print(f"ok {what}")


def _ports(root: Path) -> None:
    import memfw_ports
    from memfw_ports import (
        ClaimEvidence,
        DeriveRequest,
        FixedClock,
        IngestItem,
        ProjectionPolicy,
        SeededIdGen,
        StagedClaim,
        SystemClock,
        UsageSignal,
        UuidIdGen,
    )
    from memfw_ports.reference import (
        ConcatDeriver,
        FileClaimStager,
        InMemoryRecallProvider,
        JsonIngestor,
        JsonlProjector,
        KeywordClaimVerifier,
        MarkdownIngestor,
        MemoryProjectionStore,
        MemoryUsageSink,
        MirrorProjector,
        NullUsageSink,
        TimelineDeriver,
    )
    from memfw_ports.testing import (
        check_claim_stager,
        check_claim_verifier,
        check_clock,
        check_deriver,
        check_id_gen,
        check_ingestor,
        check_projection_store,
        check_projector,
        check_recall_provider,
        check_usage_sink,
    )

    leaked = sorted(m for m in sys.modules if m == "memfw" or m.startswith("memfw."))
    assert not leaked, leaked
    _ok(f"import memfw_ports from {Path(memfw_ports.__file__).parent.parent.name}")

    vault = _write_vault(root)
    provider = InMemoryRecallProvider.from_vault(vault)
    seen = check_recall_provider(
        provider,
        queries=["homelab backup", "HAL9000", "迁移 备份", ""],
        vault=vault,
        tenant_of=lambda candidate: TENANTS.get(candidate.ref, ""),
    )
    assert seen["HAL9000"][0].ref == "m-hal", seen["HAL9000"]
    alpha = check_recall_provider(provider, queries=["homelab backup"], tenant="alpha")
    assert [c.ref for c in alpha["homelab backup"]] == ["m-alpha"], alpha
    _ok("check_recall_provider InMemoryRecallProvider")

    for projector in (JsonlProjector(clock=FixedClock(T0)), MirrorProjector()):
        out = root / f"out-{projector.name}"
        manifest = check_projector(projector, vault=vault, out=out, policy=ProjectionPolicy("v1"))
        assert manifest.projected == len(MEMORIES) - 1, manifest
        assert manifest.skipped == {"private": 1}, manifest
        _ok(f"check_projector {type(projector).__name__}")

    items = [
        IngestItem(title="Note one", body="first body", external_ref="ext-1"),
        IngestItem(title="Note two", body="second body", external_ref="ext-2"),
        IngestItem(title="Note one", body="first body", external_ref="ext-1"),
    ]
    for ingestor in (JsonIngestor(), MarkdownIngestor()):
        result = check_ingestor(ingestor, vault=vault, items=items)
        assert len(result.staged) == 2 and len(result.duplicates) == 1, result
        _ok(f"check_ingestor {type(ingestor).__name__}")

    request = DeriveRequest(kind="digest", memory_ids=("m-nas1", "m-backup", "missing"))
    for deriver in (ConcatDeriver(), TimelineDeriver()):
        view = check_deriver(deriver, vault=vault, request=request)
        assert set(view.cited_ids()) == {"m-nas1", "m-backup"}, view
        _ok(f"check_deriver {type(deriver).__name__}")

    for clock in (SystemClock(), FixedClock(T0)):
        check_clock(clock)
        _ok(f"check_clock {type(clock).__name__}")
    for id_gen in (UuidIdGen(), SeededIdGen("smoke")):
        check_id_gen(id_gen)
        _ok(f"check_id_gen {type(id_gen).__name__}")

    answers = check_claim_verifier(
        KeywordClaimVerifier(),
        pairs=[
            ("Uploader retry uses exponential backoff.", "The uploader retry uses backoff."),
            ("Port is 8080.", "Unrelated text about lunch."),
        ],
    )
    assert answers == ["support", "neutral"], answers
    _ok("check_claim_verifier KeywordClaimVerifier")
    claim = StagedClaim(
        claim="Uploader retry uses exponential backoff.",
        oid="conversation-smoke",
        evidence=(ClaimEvidence(ref="conv:smoke:s1@0", session_id="s1"),),
    )
    assert check_claim_stager(FileClaimStager(), vault=vault, claims=[claim])
    _ok("check_claim_stager FileClaimStager")
    signals = [UsageSignal(memory_ids=("m-backup",), session_ref="s1", app="smoke", at=T0)]
    memory = MemoryUsageSink()
    check_usage_sink(memory, signals=signals, vault=vault, stored=memory.rows)
    check_usage_sink(NullUsageSink(), signals=signals, vault=vault)
    _ok("check_usage_sink MemoryUsageSink NullUsageSink")

    check_projection_store(MemoryProjectionStore(), vault=vault)
    _ok("check_projection_store MemoryProjectionStore")
    _wiki()


def _wiki() -> None:
    """Ports 0.4.0: a synthetic wiki page and an entailment checker through the kit."""

    import hashlib

    from memfw_ports import Availability, Citation
    from memfw_ports.testing import check_entailment_checker, check_wiki_page
    from memfw_ports.wiki import WikiSource, wiki_page_key, wiki_sources_digest

    assert repr(Citation("m-backup")) == "Citation(memory_id='m-backup', version=None, note='')"
    assert Citation.from_ref("mem:m-backup@v2").version == 2
    concept = "concept:example:backup-plan"
    source = {
        "ref": "mem:m-backup@v2",
        "kind": "memory",
        "sha256": hashlib.sha256(b"nightly homelab backup").hexdigest(),
        "privacy": "shared",
        "causal": "none",
        "status": "current",
    }
    page = {
        "format": "memfw-wiki-page/1",
        "page_key": wiki_page_key("", concept),
        "concept": concept,
        "tenant": "",
        "privacy": "shared",
        "build": {
            "generator": "smoke",
            "generator_version": "0.0.0",
            "model": "none",
            "model_digest": "sha256:" + "0" * 64,
            "prompt_version": "wiki-v1",
            "checker_version": "smoke-0",
            "nli_model": "none",
            "view_version": "smoke",
            "job_digest": "sha256:" + "1" * 64,
        },
        "sources": [source],
        "sections": [
            {
                "id": "summary",
                "claims": [
                    {
                        "cid": "c1",
                        "text": "The homelab backup runs nightly.",
                        "cites": ["mem:m-backup@v2"],
                        "causal": "none",
                        "kind": "statement",
                        "epistemic": "inference",
                        "checks": {"tokens": "pass"},
                    }
                ],
            }
        ],
        "open_questions": [],
        "built_from_digest": wiki_sources_digest([WikiSource(**source)]),  # type: ignore[arg-type]
    }
    assert check_wiki_page(page).privacy == "shared"
    _ok("check_wiki_page memfw-wiki-page/1")

    class Exact:
        name = "exact"
        version = "exact-1"

        def available(self) -> Availability:
            return Availability.ok()

        def score(self, premise: str, hypothesis: str) -> float:
            if not premise.strip() or not hypothesis.strip():
                raise ValueError("empty")
            return 1.0 if hypothesis.strip(". ").lower() in premise.lower() else 0.0

    check_entailment_checker(Exact())
    _ok("check_entailment_checker (synthetic)")


def _recall(root: Path) -> None:
    import memfw_ports.types
    from memfw_ports.reference import InMemoryRecallProvider
    from memfw_recall import Coordinator, FilterPolicy, MemoryMeta, Resolution
    from memfw_recall import _ports as seam

    leaked = sorted(m for m in sys.modules if m == "memfw" or m.startswith("memfw."))
    assert not leaked, leaked
    assert seam.Candidate is memfw_ports.types.Candidate  # the wheel's ports, not a copy
    _ok("import memfw_recall (ports from memfw_ports)")

    vault = _write_vault(root / "recall")

    class Ids:
        """Resolves the fixture ids to the metadata the filter policy reads."""

        def resolve(self, refs: Sequence[str]) -> dict[str, Resolution]:
            return {
                ref: Resolution(
                    ref,
                    MemoryMeta(
                        memory_id=ref,
                        tenant=TENANTS.get(ref, ""),
                        sensitivity_private=MEMORIES[ref][2] == "sensitivity:private",
                        status="confirmed",
                    ),
                )
                for ref in refs
                if ref in MEMORIES
            }

    provider = InMemoryRecallProvider.from_vault(vault)
    coordinator = Coordinator([provider], resolvers={"memory_id": Ids()})
    result = coordinator.search("homelab backup", limit=5, policy=FilterPolicy())
    assert result.ids, result
    assert "m-priv" not in result.ids and "m-alpha" not in result.ids, result.ids
    assert result.ids[0] == "m-backup", result.ids
    alpha = coordinator.search("homelab backup", limit=5, policy=FilterPolicy(tenant="alpha"))
    assert alpha.ids == ["m-alpha"], alpha.ids
    _ok(f"Coordinator.search over InMemoryRecallProvider -> {result.ids}")


def _deepseek() -> None:
    """The adapter wheel over the memfw-ports wheel, against its loopback fake only."""

    from memfw_adapter_deepseek import DeepSeekBackend, Settings
    from memfw_adapter_deepseek import _ports as seam
    from memfw_adapter_deepseek.fake import FakeDeepSeek
    from memfw_ports.models import ModelReply
    from memfw_ports.testing import check_model_backend

    assert seam.ModelReply is ModelReply, seam.ModelReply
    _ok("import memfw_adapter_deepseek (ports from memfw_ports)")
    with FakeDeepSeek() as fake:
        backend = DeepSeekBackend(Settings(base_url=fake.url), key="smoke-test-key")
        replies = check_model_backend(backend)
        assert len(replies) == 2 and len(fake.requests) == 2, fake.requests
        assert fake.requests[0]["path"] == "/chat/completions", fake.requests[0]
    _ok("check_model_backend DeepSeekBackend (fake server)")


def _bad_vault_tag(
    vault: Path, provider: RecallProvider, program: str, command: str, error: str, code: int,
) -> None:
    """Both the installed console script and an already-warmed provider fail safely."""
    from memfw_ports import ProviderUnavailable, RecallBudget

    (vault / "vault.yaml").write_bytes(b"extra: !!bool synthetic_bad_value\n")
    result = subprocess.run(
        [str(Path(sys.executable).with_name(program)), command, "--vault", str(vault)],
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert (result.returncode, result.stdout, result.stderr) == (code, "", error), result
    try:
        provider.search("homelab backup", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    except ProviderUnavailable as exc:
        assert str(exc) == exc.code == "config_error", exc
    else:
        raise AssertionError("warmed provider accepted the malformed config")
    _ok(f"{program} fixed config_error at startup and after refresh")


def _bm25s(root: Path) -> None:
    """The bm25s adapter wheel over the memfw-ports wheel, on a throwaway vault."""

    import memfw_ports.types
    from memfw_adapter_bm25s import _ports as seam
    from memfw_adapter_bm25s import factory
    from memfw_ports.testing import check_recall_provider, tree_digest

    leaked = sorted(m for m in sys.modules if m == "memfw" or m.startswith("memfw."))
    assert not leaked, leaked
    assert seam.Candidate is memfw_ports.types.Candidate, seam.Candidate
    _ok("import memfw_adapter_bm25s (ports from memfw_ports)")
    vault = _write_vault(root / "bm25s")
    with (vault / "vault.yaml").open("a", encoding="utf-8") as handle:
        handle.write("legacy_privacy_default: public\n")
    before = tree_digest(vault)
    provider = factory({"vault": str(vault), "data_dir": str(root / "bm25s-data")})
    seen = check_recall_provider(
        provider,
        queries=["homelab backup", "HAL9000", "迁移 备份", ""],
        vault=vault,
        tenant_of=lambda candidate: TENANTS.get(candidate.ref, ""),
    )
    assert seen["HAL9000"][0].ref == "m-hal", seen["HAL9000"]
    assert [c.ref for c in seen["迁移 备份"]] == ["m-zh"], seen["迁移 备份"]
    assert "m-priv" not in [c.ref for hits in seen.values() for c in hits]
    alpha = check_recall_provider(provider, queries=["homelab backup"], tenant="alpha")
    assert [c.ref for c in alpha["homelab backup"]] == ["m-alpha"], alpha
    assert tree_digest(vault) == before
    _ok("check_recall_provider Bm25sProvider")
    _bad_vault_tag(
        vault, provider, "memfw-adapter-bm25s", "status",
        "memfw-adapter-bm25s: unavailable: config_error\n", 1,
    )
    if importlib.util.find_spec("memfw_recall") is not None:
        from memfw_recall import Coordinator, FilterPolicy

        (vault / "vault.yaml").write_bytes(b"\xff")
        coordinator = Coordinator([provider], resolvers={})
        result = coordinator.search("homelab backup", policy=FilterPolicy())
        report = result.metrics.as_dict()["providers"][0]
        assert (report["status"], report["reason"]) == ("unavailable", "config_error"), report
        _ok("warmed BM25S coordinator reports unavailable/config_error")


def _qdrant(root: Path) -> None:
    """The Qdrant adapter wheel over the memfw-ports wheel, against its loopback fake only."""

    import memfw_ports.types
    from memfw_adapter_qdrant import _ports as seam
    from memfw_adapter_qdrant import factory
    from memfw_adapter_qdrant.fake import FakeQdrant
    from memfw_adapter_qdrant.sync import sync
    from memfw_ports.testing import check_recall_provider, tree_digest

    leaked = sorted(m for m in sys.modules if m == "memfw" or m.startswith("memfw."))
    assert not leaked, leaked
    assert seam.Candidate is memfw_ports.types.Candidate, seam.Candidate
    _ok("import memfw_adapter_qdrant (ports from memfw_ports)")

    class Letters:
        """26 buckets, one per letter: enough to rank the fixture memories."""

        dimension = 26
        fingerprint = "smoke-letters"

        def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
            out = []
            for text in texts:
                vector = [float(text.lower().count(chr(97 + i))) for i in range(26)]
                out.append(vector if any(vector) else [1.0] * 26)
            return out

    vault = _write_vault(root / "qdrant")
    with (vault / "vault.yaml").open("a", encoding="utf-8") as handle:
        handle.write("legacy_privacy_default: public\n")
    before = tree_digest(vault)
    with FakeQdrant() as fake:
        provider = factory({"vault": str(vault), "url": fake.url, "embedder": Letters()})
        report = sync(provider)
        assert report.upserted == len(MEMORIES) - 1, report  # m-priv never sent
        sent = {p["payload"]["memory_id"] for p in fake.collections["memfw"]["points"].values()}
        assert "m-priv" not in sent, sent
        seen = check_recall_provider(
            provider,
            queries=["homelab backup", "HAL9000 rack"],
            vault=vault,
            tenant_of=lambda candidate: TENANTS.get(candidate.ref, ""),
        )
        assert seen["homelab backup"], seen
        alpha = check_recall_provider(provider, queries=["homelab backup"], tenant="alpha")
        assert [c.ref for c in alpha["homelab backup"]] == ["m-alpha"], alpha
        assert tree_digest(vault) == before
        _bad_vault_tag(
            vault, provider, "memfw-adapter-qdrant", "sync",
            "memfw-adapter-qdrant: config_error\n", 2,
        )
    _ok("check_recall_provider QdrantProvider (fake server)")


def _qmd(root: Path) -> None:
    """The QMD adapter wheel over the memfw-ports wheel, against its loopback fake only."""

    import json

    from memfw_adapter_qmd import _ports as seam
    from memfw_adapter_qmd import memory_factory, notes_factory
    from memfw_adapter_qmd.fake import FakeQmd
    from memfw_ports.testing import check_recall_provider
    from memfw_ports.types import Candidate

    assert seam.Candidate is Candidate, seam.Candidate
    from importlib.resources import files

    notice = files("memfw_adapter_qmd").joinpath("THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "MIT License" in notice and "github.com/tobi/qmd" in notice, notice[:200]
    _ok("import memfw_adapter_qmd (ports from memfw_ports, QMD notice shipped)")
    manifest = root / "qmd-manifest.json"
    documents = [
        {"id": "m-a", "path": "memories/m-a.md", "meta": {"privacy_class": "none", "tenant": ""}},
        {
            "id": "m-p",
            "path": "memories/m-p.md",
            "meta": {"privacy_class": "local-private", "tenant": ""},
        },
    ]
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tree": "tree-smoke",
                "documents": documents,
                "lifecycle_source_status": "ok",
            }
        ),
        encoding="utf-8",
    )
    notes = root / "kh"
    (notes / "Course A").mkdir(parents=True)
    (notes / "Course A" / "Week 1.md").write_text(
        "---\nprivacy: shared\n---\n# Week 1\n\nbackup notes\n", encoding="utf-8"
    )

    def results(arguments: object) -> list[dict[str, object]]:
        collection = arguments["collections"][0]  # type: ignore[index]
        if collection == "memfw-memory":
            return [
                {"file": "memfw-memory/memories/m-p.md", "score": 0.9, "line": 1},
                {"file": "memfw-memory/memories/m-a.md", "score": 0.8, "line": 1},
            ]
        return [{"file": "knowledge-hub/Course-A/Week-1.md", "score": 0.7, "line": 6}]

    with FakeQmd(results=results) as fake:
        memory = memory_factory({"endpoint": fake.url, "manifest": str(manifest)})
        found = check_recall_provider(memory, queries=["backup"], limit=5)["backup"]
        assert [c.ref for c in found] == ["m-a"], found
        note = notes_factory({"endpoint": fake.url, "notes_root": str(notes)})
        found = check_recall_provider(note, queries=["backup"], limit=5)["backup"]
        assert [c.ref for c in found] == ["kh:Course%20A/Week%201.md#Week%201"], found
    _ok("check_recall_provider QmdMemoryProvider + QmdNotesProvider (fake server)")


def _ocr(root: Path) -> None:
    """The OCR adapter wheel over the memfw-ports wheel, with a fake engine."""

    import hashlib
    import json

    from memfw_adapter_ocr import OcrDeriver, OcrLine, OcrPage, OcrResult, Settings
    from memfw_adapter_ocr import _ports as seam
    from memfw_ports.testing import check_deriver
    from memfw_ports.types import Availability, DeriveRequest

    assert seam.DeriveRequest is DeriveRequest, seam.DeriveRequest
    _ok("import memfw_adapter_ocr (ports from memfw_ports)")

    class Engine:
        name = "fake"

        def available(self) -> Availability:
            return Availability.ok()

        def extract(self, path: Path, *, media: str, budget: object, workdir: Path) -> OcrResult:
            return OcrResult("fake", "1", "pdf", 1, (OcrPage(1, (OcrLine("hello"),)),))

    originals = root / "originals"
    originals.mkdir()
    (originals / "a.pdf").write_bytes(b"%PDF-1.4 smoke")
    sha = hashlib.sha256(b"%PDF-1.4 smoke").hexdigest()
    deriver = OcrDeriver(Settings(source_roots=(str(originals),)), backend=Engine())
    att = "att-01a1e931-1818-772b-8713-76e6bea4a716"
    request = DeriveRequest(
        kind="ocr_proxy",
        memory_ids=(att,),
        options={
            "source": "a.pdf",
            "sha256": sha,
            "media_type": "application/pdf",
            "privacy": "shared",
        },
    )
    vault = root / "ocr-vault"
    vault.mkdir()
    view = check_deriver(deriver, vault=vault, request=request)
    assert json.loads(view.content)["segments"][0]["locator"] == {"page": 1}, view.content
    _ok("check_deriver OcrDeriver (fake engine)")


def _pageindex(root: Path) -> None:
    """The PageIndex adapter wheel over the memfw-ports wheel (titles mode, no model)."""

    from memfw_adapter_pageindex import PageIndexProvider, Settings, build_markdown_tree, write_tree
    from memfw_adapter_pageindex import _ports as seam
    from memfw_ports.testing import check_recall_provider
    from memfw_ports.types import Candidate

    assert seam.Candidate is Candidate, seam.Candidate
    _ok("import memfw_adapter_pageindex (ports from memfw_ports)")
    kh = root / "pageindex-kh"
    kh.mkdir()
    (kh / "a.md").write_text("# Backups\n\n## Nightly backup check\n", encoding="utf-8")
    index = root / "pageindex-index"
    write_tree(index, build_markdown_tree(kh, "kh:a.md", privacy="shared"))
    provider = PageIndexProvider(Settings(index_dir=str(index), mode="titles"))
    seen = check_recall_provider(provider, queries=["nightly backup"], limit=3)
    assert seen["nightly backup"][0].ref == "kh:a.md#Nightly%20backup%20check", seen
    _ok("check_recall_provider PageIndexProvider (titles mode)")
    (kh / "p.md").write_text("---\ntags:\n- privacy:local-private\n---\n# P\n", encoding="utf-8")
    assert build_markdown_tree(kh, "kh:p.md", privacy="shared")["privacy"] == "local-private"
    _ok("PageIndex note privacy via PyYAML + metadata_level")


def _langextract(root: Path) -> None:
    """The deriver wheel over the memfw-ports wheel, LangExtract replaced by a replay."""

    from memfw_adapter_langextract import TASK, LangExtractDeriver, Settings, candidates
    from memfw_adapter_langextract import _ports as seam
    from memfw_ports.models import ModelReply
    from memfw_ports.testing import check_deriver
    from memfw_ports.types import DeriveRequest

    assert seam.ModelReply is ModelReply, seam.ModelReply
    _ok("import memfw_adapter_langextract (ports from memfw_ports)")
    vault = root / "lx-vault"
    (vault / "memories").mkdir(parents=True)
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    text = "The backup job copies the vault to the NAS."
    for memory_id, privacy in (("m-pub", "public"), ("m-priv", "local-private")):
        (vault / "memories" / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\nprivacy: {privacy}\nversion: 1\ntags: []\n---\n{text}\n",
            encoding="utf-8",
        )

    class Backend:
        name, local, tasks = "smoke", True, (TASK,)

        def run(self, task: str, data: dict[str, object], *, max_tokens: int) -> ModelReply:
            return ModelReply("```json\n{}\n```", 5, 5)

    sent: list[object] = []

    def runner(documents: object, call: object, buffer: int) -> list[dict[str, object]]:
        sent.append(documents)
        assert callable(call) and call("prompt") == "```json\n{}\n```"
        span = {"start_pos": 4, "end_pos": 14}
        row = {
            "extraction_class": "entity",
            "extraction_text": "backup job",
            "char_interval": span,
            "alignment_status": "match_exact",
            "attributes": {"type": "service"},
        }
        return [{"document_id": "m-pub", "text": text, "extractions": [row]}]

    deriver = LangExtractDeriver(Settings(), backend=Backend(), runner=runner)
    view = check_deriver(
        deriver, vault=vault, request=DeriveRequest("entities", ("m-pub", "m-priv"))
    )
    assert view.cited_ids() == ("m-pub",) and sent == [[("m-pub", text)]], (view, sent)
    assert len(candidates(view)) == 1
    _ok("check_deriver LangExtractDeriver (replayed output)")


def _lightrag(root: Path) -> None:
    """The deriver wheel over the memfw-ports wheel, against an in-process fake server."""

    import io
    import json

    from memfw_adapter_lightrag import LightRagDeriver, Settings, candidates
    from memfw_adapter_lightrag import _ports as seam
    from memfw_adapter_lightrag.deriver import source_name
    from memfw_ports.reference._vault import read_memory
    from memfw_ports.testing import check_deriver
    from memfw_ports.types import DeriveRequest

    assert seam.DerivedView.__module__.startswith("memfw_ports"), seam.DerivedView
    _ok("import memfw_adapter_lightrag (ports from memfw_ports)")
    vault = root / "lr-vault"
    (vault / "memories").mkdir(parents=True)
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    for memory_id, privacy in (("m-pub", "public"), ("m-priv", "local-private")):
        (vault / "memories" / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\nprivacy: {privacy}\nversion: 2\ntags: []\n---\nbody\n",
            encoding="utf-8",
        )
    sent: list[str] = []
    memory = read_memory(vault, "m-pub")
    assert memory is not None
    name = source_name(memory, Settings().max_chars)
    local = "http://127.0.0.1:11434"
    config = {"llm_binding_host": local, "embedding_binding_host": local}
    health = {"status": "healthy", "core_version": "1.5.7", "configuration": config}

    def opener(request: object, timeout: float) -> io.BytesIO:
        url = request.full_url  # type: ignore[attr-defined]
        sent.append(url)
        if url.endswith("/health"):
            return io.BytesIO(json.dumps(health).encode("utf-8"))
        entity = {"entity_name": "Backup", "entity_type": "service", "file_path": name}
        data = {"entities": [entity], "relationships": []}
        reply = {"status": "success", "message": "", "data": data, "metadata": {}}
        return io.BytesIO(json.dumps(reply).encode("utf-8"))

    deriver = LightRagDeriver(Settings(), environ={"LIGHTRAG_API_KEY": "smoke"}, opener=opener)
    request = DeriveRequest("graph", ("m-pub", "m-priv"), {"query": "backup"})
    view = check_deriver(deriver, vault=vault, request=request)
    assert view.cited_ids() == ("m-pub",), view
    assert sent[-2:] == ["http://127.0.0.1:9621/health", "http://127.0.0.1:9621/query/data"], sent
    assert len(candidates(view)) == 1
    _ok("check_deriver LightRagDeriver (fake server)")


def _graphrag(root: Path) -> None:
    """The deriver wheel over the memfw-ports wheel, reading a tiny CSV output (no GraphRAG)."""

    from memfw_adapter_graphrag import GraphRagDeriver, Settings, candidates
    from memfw_adapter_graphrag import _ports as seam
    from memfw_adapter_graphrag.deriver import input_name
    from memfw_ports.reference._vault import read_memory
    from memfw_ports.testing import check_deriver
    from memfw_ports.types import DeriveRequest

    assert seam.DerivedView.__module__.startswith("memfw_ports"), seam.DerivedView
    _ok("import memfw_adapter_graphrag (ports from memfw_ports)")
    vault = root / "gr-vault"
    (vault / "memories").mkdir(parents=True)
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    for memory_id, privacy in (("m-pub", "public"), ("m-priv", "local-private")):
        (vault / "memories" / f"{memory_id}.md").write_text(
            f"---\nid: {memory_id}\nprivacy: {privacy}\nversion: 2\ntags: []\n---\nbody\n",
            encoding="utf-8",
        )
    project = root / "gr-project"
    output = project / "output"
    output.mkdir(parents=True)
    names = {}
    for memory_id in ("m-pub", "m-priv"):
        memory = read_memory(vault, memory_id)
        assert memory is not None
        names[memory_id] = input_name(memory)
    tables = {
        "documents": f"id,title,text_unit_ids\nd1,{names['m-pub']},['u1']\n"
        f"d2,{names['m-priv']},['u2']\n",
        "text_units": "id,document_id\nu1,d1\nu2,d2\n",
        "entities": "id,title,type,description,text_unit_ids\n"
        "e1,BACKUP,service,a job,['u1']\ne2,KEYS,concept,private,['u2']\n",
    }
    for name, text in tables.items():
        (output / f"{name}.csv").write_text(text, encoding="utf-8")
    deriver = GraphRagDeriver(Settings(root=str(project)), runner=lambda *a: 1)
    request = DeriveRequest("graph", ("m-pub", "m-priv"))
    view = check_deriver(deriver, vault=vault, request=request)
    assert view.cited_ids() == ("m-pub",) and "KEYS" not in view.content, view
    assert len(candidates(view)) == 1
    _ok("check_deriver GraphRagDeriver (recorded-shape output)")


def _pipeline(root: Path) -> None:
    """The Stage runner wheel over the memfw-ports wheel: build, then unchanged."""

    import json

    from memfw_pipeline import _ports as seam
    from memfw_pipeline import load_config, run_stage

    assert seam.SystemClock.__module__.startswith("memfw_ports"), seam.SystemClock
    _ok("import memfw_pipeline (Clock from memfw_ports)")
    base = root.resolve() / "pipeline"
    source = base / "source"
    source.mkdir(parents=True)
    for index in range(3):
        (source / f"n{index}.md").write_text(f"note {index}\n", encoding="utf-8")
    config = base / "pipeline.json"
    config.write_text(
        json.dumps(
            {
                "pipeline": {"state_dir": str(base / "state")},
                "stages": {
                    "example": {
                        "factory": "memfw_pipeline.example:factory",
                        "target": str(base / "out" / "example"),
                        "options": {"source": str(source)},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    spec = load_config(config).stage("example")
    code, status = run_stage(spec)
    assert code == 0 and status["result"] == "built" and status["last_items"] == 3, status
    code, status = run_stage(spec)
    assert code == 0 and status["result"] == "unchanged", status
    _ok("run_stage example (built, then unchanged)")


def _tailnet(root: Path) -> None:
    """The ingestor wheel over the memfw-ports wheel, on a synthetic status document."""

    from memfw_adapter_tailnet import TailnetIngestor, build_scan, parse_status
    from memfw_adapter_tailnet import _ports as seam
    from memfw_ports.testing import check_ingestor

    assert seam.IngestItem.__module__.startswith("memfw_ports"), seam.IngestItem
    _ok("import memfw_adapter_tailnet (ports from memfw_ports)")
    vault = root / "tn-vault"
    vault.mkdir()
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    status = parse_status(
        {
            "BackendState": "Running",
            "Self": {
                "ID": "n1",
                "HostName": "laptop-a",
                "DNSName": "laptop-a.example-tailnet.ts.net.",
                "TailscaleIPs": ["100.64.0.10"],
            },
            "Peer": {"k2": {"ID": "n2", "HostName": "example-nas", "Online": False,
                            "TailscaleIPs": ["fd7a:115c:a1e0::b"]}},
            "User": {"1": {"LoginName": "smoke-canary@example.com"}},
        }
    )
    scan = build_scan(status, None, now=T0, privacy="local-private", allowlist=frozenset(
        {"laptop-a"}), offline_hours=24.0, mode="input")
    assert scan.report["counts"]["unknown"] == 1, scan.report
    result = check_ingestor(TailnetIngestor(), vault=vault, items=scan.items)
    assert len(result.staged) == 2, result
    staged = "".join(p.read_text(encoding="utf-8") for p in vault.rglob("*.json"))
    assert "local-private" in staged and "smoke-canary" not in staged
    assert "example-tailnet" not in staged  # the DNS suffix is hashed
    _ok("check_ingestor TailnetIngestor (synthetic status)")


def _wikigen(root: Path) -> None:
    """The wiki page deriver wheel over the memfw-ports wheel, stub backend, synthetic job."""

    import hashlib
    import json

    from memfw_adapter_wikigen import _ports as seam
    from memfw_adapter_wikigen import candidates, factory
    from memfw_ports.staging import stage_candidates
    from memfw_ports.testing import check_deriver, check_wiki_page
    from memfw_ports.types import DeriveRequest
    from memfw_ports.wiki import (
        WikiConcept,
        WikiJob,
        WikiJobSource,
        WikiSource,
        wiki_job_digest,
    )

    assert seam.WikiJob is WikiJob, seam.WikiJob
    _ok("import memfw_adapter_wikigen (ports from memfw_ports)")
    deriver = factory({"backend": "memfw_adapter_wikigen.stub:factory"})
    assert deriver.available().available, deriver.available().reason
    generator = deriver.generator_config()
    texts = {
        "mem:m-smoke-a@v2": "The smoke backup runs nightly at 02:00.",
        "mem:m-smoke-b@v1": "Retention keeps 30 daily snapshots.",
    }
    sources = tuple(
        WikiJobSource(
            WikiSource(ref, "memory", hashlib.sha256(text.encode()).hexdigest(), "shared", "none"),
            text,
        )
        for ref, text in texts.items()
    )
    concept = WikiConcept("concept:smoke:backup", "Smoke backup")
    digest = wiki_job_digest(
        concept=concept, tenant="", sources=sources, open_questions=(), previous_page=None,
        generator=generator, checker_version="wiki-gate-0.1.0",
    )  # fmt: skip
    job = WikiJob("job-smoke", digest, "", concept, sources, generator, "wiki-gate-0.1.0", "v1")
    vault = root / "wg-vault"
    (vault / "memories").mkdir(parents=True)
    (vault / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    view = check_deriver(
        deriver,
        vault=vault,
        request=DeriveRequest(
            "wiki_page", ("m-smoke-a", "m-smoke-b"), {"job": json.dumps(job.to_json())}
        ),
    )
    page = check_wiki_page(json.loads(view.content)["page"], job=job)
    assert page.build.job_digest == digest and page.build.model == "stub-extractive"
    result = stage_candidates(
        vault, "wikigen", candidates(view), proposal_id=digest, source="wikigen"
    )
    assert len(result.staged) == 1, result
    _ok("check_deriver WikigenDeriver (stub backend)")


def _wiki_gate() -> None:
    """The wiki gate wheel over the memfw-ports wheel: one page, one attack claim."""

    import hashlib

    from memfw_ports.testing import check_wiki_page
    from memfw_ports.wiki import (
        WikiConcept,
        WikiJob,
        WikiJobSource,
        WikiSource,
        wiki_job_digest,
    )
    from memfw_wiki_gate import CHECKER_VERSION, check_page
    from memfw_wiki_gate import _ports as seam

    assert seam.WikiPage.__module__.startswith("memfw_ports"), seam.WikiPage
    _ok("import memfw_wiki_gate (wiki formats from memfw_ports)")
    text = "Backups run nightly at 02:00 and keep 30 days of snapshots."
    ref = "mem:mem-20261101-backup@v1"
    source = WikiSource(ref, "memory", hashlib.sha256(text.encode()).hexdigest(), "shared", "none")
    concept = WikiConcept("concept:example:backup", "Backup")
    generator = {
        "generator": "wikigen",
        "generator_version": "0.1.0",
        "model": "example-model",
        "model_digest": "sha256:" + "a" * 64,
        "prompt_version": "wiki-v1",
    }
    sources = (WikiJobSource(source, text),)
    digest = wiki_job_digest(
        concept=concept,
        tenant="",
        sources=sources,
        open_questions=(),
        previous_page=None,
        generator=generator,
        checker_version=CHECKER_VERSION,
    )
    job = WikiJob("job-1", digest, "", concept, sources, generator, CHECKER_VERSION, "view-1")

    def claim(cid: str, text: str) -> dict[str, object]:
        return {
            "cid": cid,
            "text": text,
            "cites": [ref],
            "causal": "none",
            "kind": "statement",
            "epistemic": "inference",
            "checks": {"tokens": "not_run"},
        }

    page = {
        "format": "memfw-wiki-page/1",
        "page_key": job.page_key,
        "concept": concept.oid,
        "tenant": "",
        "privacy": "public",
        "build": {
            **generator,
            "checker_version": CHECKER_VERSION,
            "nli_model": "example-nli",
            "view_version": "view-1",
            "job_digest": digest,
        },
        "sources": [source.to_json()],
        "sections": [
            {
                "id": "summary",
                "claims": [
                    claim("c1", "Backups run nightly at 02:00."),
                    claim("c2", "Backups keep 30 days of snapshots."),
                    claim("c3", "Backups keep 40 days, because the disk is large."),
                ],
            }
        ],
        "open_questions": [],
        "built_from_digest": "sha256:" + "0" * 64,
    }
    report = check_page(page, job.to_json())
    assert report.verdict == "publish", report.to_json()
    assert [c.accepted for c in report.claims] == [True, True, False], report.to_json()
    assert set(report.claims[2].reasons) == {
        "causal_wording_unhedged",
        "token_unsupported_number",
    }, report.claims[2].reasons
    assert report.privacy == "shared" and "privacy_recomputed" in report.page_reasons
    check_wiki_page(report.page, job=job)
    assert text not in report.to_bytes().decode("utf-8")
    _ok("check_page memfw_wiki_gate (publish, attack dropped)")


def main(argv: list[str]) -> int:
    if importlib.util.find_spec("memfw") is not None:
        print("memfw is importable here; run this in a venv without memfw", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="memfw-wheel-smoke-") as tmp:
        root = Path(tmp)
        _ports(root)
        if "--recall" in argv:
            _recall(root)
        if "--deepseek" in argv:
            _deepseek()
        if "--bm25s" in argv:
            _bm25s(root)
        if "--qdrant" in argv:
            _qdrant(root)
        if "--qmd" in argv:
            _qmd(root)
        if "--ocr" in argv:
            _ocr(root)
        if "--pageindex" in argv:
            _pageindex(root)
        if "--langextract" in argv:
            _langextract(root)
        if "--lightrag" in argv:
            _lightrag(root)
        if "--graphrag" in argv:
            _graphrag(root)
        if "--pipeline" in argv:
            _pipeline(root)
        if "--tailnet" in argv:
            _tailnet(root)
        if "--wikigen" in argv:
            _wikigen(root)
        if "--wiki-gate" in argv:
            _wiki_gate()
    print("standalone wheel smoke passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
