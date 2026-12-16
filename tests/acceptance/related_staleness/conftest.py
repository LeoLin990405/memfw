"""Fixtures for the related_staleness acceptance suite.

Every vault is synthetic and lives under pytest's temporary directory.  Scenes
are built lazily, once per session, from the test body (``scenes.<name>()``),
so a failed precondition is a failed assertion and never a pytest ERROR.  Each
use restores the scene's frozen bytes first (see ``Scene.reset``).
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import _tamper as tamper
import pytest
from _embedder import loopback_embedder, query_env
from _support import (
    BODY_PUB,
    RELATED_DB,
    TITLE_OTHER_PRIVATE,
    TITLE_SH_NEW,
    Install,
    Mem,
    Scene,
    add_memory,
    build_related_db,
    build_vault,
    clone_memories,
    fixture_error,
    init_vault,
    materialize_reference,
    rename_memory,
    set_session_home,
    standard_memories,
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "load_sensitive: timing test that cannot tell red from green on a heavily "
        "loaded host (rerun alone)",
    )


@pytest.fixture(scope="session", autouse=True)
def session_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    home = tmp_path_factory.mktemp("home")
    set_session_home(home)
    return home


class _Refs:
    """The two reference releases, unpacked on first use."""

    def __init__(self, factory: pytest.TempPathFactory) -> None:
        self._factory = factory
        self._cache: dict[str, Install] = {}

    def get(self, tag: str) -> Install:
        if tag not in self._cache:
            self._cache[tag] = materialize_reference(tag, self._factory.mktemp("refs"))
        return self._cache[tag]

    def v081(self) -> Install:
        return self.get("v0.8.1")

    def v082(self) -> Install:
        return self.get("v0.8.2")


@pytest.fixture(scope="session")
def refs(tmp_path_factory: pytest.TempPathFactory) -> _Refs:
    return _Refs(tmp_path_factory)


#: Hub fixtures: (neighbour count, score tier of neighbour i, privacy of i).
def _hub_memories(
    count: int, tier: Callable[[int], int], privacy: Callable[[int], str]
) -> tuple[Mem, list[Mem]]:
    """m-hub and count neighbours; neighbour i shares tier(i) words with m-hub.

    The lexical score of an edge grows with the number of words the two
    memories share, so tier(i) fixes the order.  Each neighbour also shares one
    group word with 29 other neighbours, which gives every neighbour its own
    outgoing edges (a realistic, not a star-shaped, edge table) while m-hub
    stays its strongest match.
    """

    hub_words: list[str] = []
    neighbours = []
    for i in range(count):
        words = [f"s{i:04d}k{j:02d}" for j in range(tier(i))]
        hub_words += words
        neighbours.append(
            Mem(
                f"m-n{i:04d}",
                f"nb{i:04d}title",
                " ".join(words) + f" grp{i // 30:03d} filler{i:04d}",
                privacy(i),
            )
        )
    return Mem("m-hub", "hubtitle", " ".join(hub_words), "public"), neighbours


class Scenes:
    """Lazily built, cached scenes."""

    def __init__(self, factory: pytest.TempPathFactory) -> None:
        self._factory = factory
        self._cache: dict[str, Scene] = {}

    def _new(self, name: str) -> Scene:
        return Scene(self._factory.mktemp(name))

    def _derive(
        self, name: str, mutate: Callable[[Scene], None], *, base: str = "standard"
    ) -> Scene:
        """A copy of the base scene, changed by mutate, then frozen."""

        if name not in self._cache:
            source = getattr(self, base)()
            scene = self._new(name)
            source.reset()
            shutil.copytree(source.live, scene.live, symlinks=True)
            mutate(scene)
            self._cache[name] = scene.freeze()
        return self._cache[name]

    # -- the standard vault and its variants ---------------------------------

    def standard(self) -> Scene:
        """m-pub / m-sh / m-priv and a freshly built derived database."""

        if "standard" not in self._cache:
            scene = self._new("standard")
            build_vault(scene.vault, standard_memories())
            self._cache["standard"] = scene.freeze()
        return self._cache["standard"]

    def stale(self) -> Scene:
        """m-sh renamed through memfw update after the build, no rebuild."""

        return self._derive("stale", lambda s: rename_memory(s.vault, "m-sh", TITLE_SH_NEW))

    def stale_old_schema(self) -> Scene:
        """The renamed-without-rebuild vault with an old-schema database."""

        return self._derive(
            "stale-old-schema", lambda s: tamper.drop_tenant_scope(s.db), base="stale"
        )

    def stale_disordered(self) -> Scene:
        """The renamed-without-rebuild vault with out-of-order evidence rows."""

        def mutate(scene: Scene) -> None:
            tamper.clone_edge(scene.db, "m-pub", "m-sh", "lexical", ["zeta", "alpha", "mid"])
            tamper.clone_edge(scene.db, "m-sh", "m-pub", "lexical", ["zeta", "alpha", "mid"])

        return self._derive("stale-disordered", mutate, base="stale")

    def old_schema(self) -> Scene:
        def mutate(scene: Scene) -> None:
            tamper.drop_tenant_scope(scene.db)

        return self._derive("old-schema", mutate)

    def old_schema_outside(self) -> Scene:
        """The old-schema database alone in its own directory ``live/ro``."""

        def mutate(scene: Scene) -> None:
            tamper.drop_tenant_scope(scene.db)
            (scene.live / "ro").mkdir()
            shutil.move(str(scene.db), str(scene.live / "ro" / "related.sqlite"))

        return self._derive("old-schema-outside", mutate)

    def not_sqlite(self) -> Scene:
        return self._derive("not-sqlite", lambda s: tamper.overwrite_not_sqlite(s.db))

    def missing_db(self) -> Scene:
        return self._derive("missing-db", lambda s: s.db.unlink())

    def disordered(self) -> Scene:
        """m-pub->m-sh and m-sh->m-pub gain zeta, alpha, mid (in that order)."""

        def mutate(scene: Scene) -> None:
            tamper.clone_edge(scene.db, "m-pub", "m-sh", "lexical", ["zeta", "alpha", "mid"])
            tamper.clone_edge(scene.db, "m-sh", "m-pub", "lexical", ["zeta", "alpha", "mid"])

        return self._derive("disordered", mutate)

    def evidence_array(self) -> Scene:
        return self._derive(
            "evidence-array",
            lambda s: tamper.set_edge_evidence(s.db, "m-pub", "m-sh", "lexical", "[1,2]"),
        )

    def blob_title(self) -> Scene:
        return self._derive("blob-title", lambda s: tamper.set_item_title_blob(s.db, "m-sh"))

    def no_edges_table(self) -> Scene:
        return self._derive("no-edges", lambda s: tamper.drop_table(s.db, "related_edges"))

    def nan_evidence(self) -> Scene:
        return self._derive(
            "nan-evidence",
            lambda s: tamper.set_edge_evidence(s.db, "m-pub", "m-sh", "lexical", '{"weight": NaN}'),
        )

    def inf_score(self) -> Scene:
        def mutate(scene: Scene) -> None:
            value = tamper.set_edge_score_sql(scene.db, "m-pub", "m-sh", "lexical", "9e999")
            if value != float("inf"):
                raise fixture_error(f"9e999 reads back as {value!r}, not +Infinity")

        return self._derive("inf-score", mutate)

    def cross_vault(self) -> Scene:
        """live/vault is vault A; live/B is vault B; live/B.sqlite is B's database."""

        def mutate(scene: Scene) -> None:
            other = scene.live / "B"
            init_vault(other)
            add_memory(other, Mem("m-pub", "他库标题甲", BODY_PUB, "public"))
            add_memory(
                other,
                Mem(
                    "m-sh",
                    TITLE_OTHER_PRIVATE,
                    "alpha bravo charlie zeppelinmarker",
                    "local-private",
                ),
            )
            build_related_db(other, scene.live / "B.sqlite")

        return self._derive("cross-vault", mutate)

    # -- hubs -----------------------------------------------------------------

    def _hub(self, name: str, hub: Mem, neighbours: list[Mem], *, tags: int = 0) -> Scene:
        if name not in self._cache:
            scene = self._new(name)
            init_vault(scene.vault)
            add_memory(scene.vault, Mem("m-hub", "hubtitle", "placeholder", "public"))
            clone_memories(scene.vault, "m-hub", [hub], tags=0)
            clone_memories(scene.vault, "m-hub", neighbours, tags=tags)
            build_related_db(scene.vault)
            self._cache[name] = scene.freeze()
        return self._cache[name]

    def hub2000(self) -> Scene:
        """2,000 public neighbours of m-hub in 19 score tiers.

        Every neighbour file carries 80 tags, the size of a well-used memory,
        so reading a neighbour from the vault costs what it costs in practice.
        """

        hub, neighbours = _hub_memories(2000, lambda i: 2 + (i * 7) % 19, lambda i: "public")
        return self._hub("hub2000", hub, neighbours, tags=80)

    def hub300(self) -> Scene:
        """300 neighbours; the 200 best-scoring are local-private.

        Private neighbours share 20 words with m-hub; the public ones share 2 to
        16 in tiers of seven, and the better a public neighbour scores the
        larger its id, so the best ten public ones span two score tiers and an
        order by id alone gives another answer than the order by score.
        """

        def tier(i: int) -> int:
            return 20 if i < 200 else 2 + (i - 200) // 7

        def privacy(i: int) -> str:
            return "local-private" if i < 200 else "public"

        hub, neighbours = _hub_memories(300, tier, privacy)
        return self._hub("hub300", hub, neighbours)

    def hub60(self) -> Scene:
        """60 neighbours; the 55 best-scoring are local-private (ruling Q2)."""

        def tier(i: int) -> int:
            return 10 if i < 55 else 2 + (i - 55)

        def privacy(i: int) -> str:
            return "local-private" if i < 55 else "public"

        hub, neighbours = _hub_memories(60, tier, privacy)
        return self._hub("hub60", hub, neighbours)

    # -- semantic edges (ruling Q1) -------------------------------------------

    def semantic(self) -> Scene:
        """Standard memories plus m-far, with semantic edges from a loopback embedder.

        Scores for m-pub: m-sh (near) > m-far (mid) > m-priv (far).  The build
        runs with MEMFW_CATALOG_EMBEDDER_RELATED=1, so every semantic edge
        records the canonical 64-hex fingerprint as its evidence ``model``.
        """

        if "semantic" not in self._cache:
            scene = self._new("semantic")
            mems = [
                Mem("m-pub", "合成标题甲", "alpha bravo charlie zeppelinmarker vechub", "public"),
                Mem("m-sh", "合成标题乙", "alpha bravo charlie zeppelinmarker vecnear", "shared"),
                Mem("m-far", "合成标题戊", "alpha bravo charlie zeppelinmarker vecmid", "public"),
                Mem(
                    "m-priv",
                    "合成标题丙",
                    "alpha bravo charlie zeppelinmarker secretkiwi vecfar",
                    "local-private",
                ),
            ]
            build_vault(scene.vault, mems, db=False)
            with loopback_embedder() as (url, server):
                env = query_env(url)
                build_related_db(
                    scene.vault,
                    env={"MEMFW_CATALOG_EMBEDDER_RELATED": "1"},
                    extra_args=[
                        "--embedding-url",
                        url,
                        "--embedding-model",
                        env["MEMFW_EMBEDDING_MODEL"],
                        "--dimension",
                        env["MEMFW_EMBEDDING_DIMENSION"],
                    ],
                )
                if server.requests < 1:  # type: ignore[attr-defined]
                    raise fixture_error("the build never asked the loopback embedder")
            models = tamper.semantic_models(scene.db, "m-pub")
            if set(models) != {"m-sh", "m-far", "m-priv"} or len(set(models.values())) != 1:
                raise fixture_error(f"unexpected semantic edges of m-pub: {models}")
            self._cache["semantic"] = scene.freeze()
        return self._cache["semantic"]

    def semantic_tampered(self, target: str) -> Scene:
        """The semantic scene with the model of m-pub -> target replaced."""

        name = f"semantic-{target}"
        if name not in self._cache:
            source = self.semantic()
            scene = self._new(name)
            source.reset()
            shutil.copytree(source.live, scene.live, symlinks=True)
            tamper.set_semantic_model(scene.db, "m-pub", target, "f" * 64)
            self._cache[name] = scene.freeze()
        return self._cache[name]


@pytest.fixture(scope="session")
def scenes(tmp_path_factory: pytest.TempPathFactory) -> Scenes:
    return Scenes(tmp_path_factory)


@pytest.fixture(scope="session")
def related_db_name() -> str:
    return RELATED_DB
