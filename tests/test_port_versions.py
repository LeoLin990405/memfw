"""The package ↔ ``PORT_VERSION`` compatibility table (architecture sections 4 and 6).

``docs/ports-and-recall.md`` section 1.1 lists, per workspace package and
version, every port it ships or builds on with that port's contract version.
The table must match ``memfw.ports.PORT_VERSIONS`` and the package metadata.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import memfw.ports
from memfw.ports import (
    CLAIMS_PORT_VERSION,
    MODELS_PORT_VERSION,
    PORT_VERSIONS,
    PORTS_API_VERSION,
    USAGE_PORT_VERSION,
    WORKING_GRAPH_PORT_VERSION,
)

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "ports-and-recall.md"
ROW = re.compile(r"^\| `([a-z0-9-]+)` \| ([0-9.]+) \| `([A-Za-z]+)` \| (\d+) \|$")
#: Ports each non-ports package builds on.
CONSUMES = {
    "memfw-recall": {"RecallProvider"},
    "memfw-pipeline": {"Clock"},
    "memfw-adapter-deepseek": {"ModelBackend"},
    "memfw-adapter-bm25s": {"RecallProvider"},
    "memfw-adapter-qdrant": {"RecallProvider"},
    "memfw-adapter-qmd": {"RecallProvider"},
    "memfw-adapter-remote": {"RecallProvider"},
    "memfw-adapter-ocr": {"Deriver"},
    "memfw-adapter-pageindex": {"RecallProvider", "ModelBackend"},
    "memfw-adapter-langextract": {"Deriver", "ModelBackend"},
    "memfw-adapter-lightrag": {"Deriver"},
    "memfw-adapter-graphrag": {"Deriver"},
    "memfw-adapter-tailnet": {"Ingestor"},
    "memfw-adapter-wikigen": {"Deriver", "ModelBackend"},
}


PIN_ROW = re.compile(r"^\| `([a-z0-9-]+)` \| ([0-9.]+) \| ([0-9.]+) \| [^|]+ \|$")
#: Packages that use no port, only ports value types / formats: they pin the
#: ports API version (``memfw-ports==PORTS_API_VERSION``) instead.
API_PINNED = {"memfw-wiki-gate"}
CATALOG_PACKAGES = {
    "memfw-catalog": {"memfw-catalog-contract==0.1.0"},
    "memfw-catalog-contract": set(),
}
STANDALONE_PACKAGES = {
    "memfw-mcp-stdio": set(),
    "memfw-adapter-ocr-ingest": {"memfw-mcp-stdio==0.1.0", "PyYAML==6.0.3"},
}
CATALOG_ROW = re.compile(r"^\| `([a-z0-9-]+)` \| ([0-9.]+) \| (.*?) \|$")


def _standalone_packages() -> list[tuple[str, str, str]]:
    text = DOC.read_text(encoding="utf-8")
    body = text.split("<!-- standalone-packages:start -->", 1)[1]
    body = body.split("<!-- standalone-packages:end -->")[0]
    rows = []
    for line in body.strip().splitlines()[2:]:
        match = CATALOG_ROW.match(line.strip())
        assert match, line
        rows.append((match[1], match[2], match[3]))
    return rows


def _catalog_packages() -> list[tuple[str, str, str]]:
    text = DOC.read_text(encoding="utf-8")
    body = text.split("<!-- catalog-packages:start -->", 1)[1]
    body = body.split("<!-- catalog-packages:end -->")[0]
    rows = []
    for line in body.strip().splitlines()[2:]:
        match = CATALOG_ROW.match(line.strip())
        assert match, line
        rows.append((match[1], match[2], match[3]))
    return rows


def _pins() -> list[tuple[str, str, str]]:
    text = DOC.read_text(encoding="utf-8")
    body = text.split("<!-- ports-api-pins:start -->", 1)[1].split("<!-- ports-api-pins:end -->")[0]
    rows = []
    for line in body.strip().splitlines()[2:]:
        match = PIN_ROW.match(line.strip())
        assert match, line
        rows.append((match[1], match[2], match[3]))
    return rows


def _dependencies(package: str) -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (member,) = [m for m in data["tool"]["uv"]["workspace"]["members"] if Path(m).name == package]
    project = tomllib.loads((ROOT / member / "pyproject.toml").read_text("utf-8"))
    return list(project["project"].get("dependencies", []))


def _table() -> list[tuple[str, str, str, int]]:
    text = DOC.read_text(encoding="utf-8")
    body = text.split("<!-- port-versions:start -->", 1)[1].split("<!-- port-versions:end -->")[0]
    rows = []
    for line in body.strip().splitlines()[2:]:
        match = ROW.match(line.strip())
        assert match, line
        rows.append((match[1], match[2], match[3], int(match[4])))
    return rows


def _version(package: str) -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (member,) = [m for m in data["tool"]["uv"]["workspace"]["members"] if Path(m).name == package]
    project = tomllib.loads((ROOT / member / "pyproject.toml").read_text("utf-8"))
    return str(project["project"]["version"])


def test_ports_rows_are_exactly_port_versions() -> None:
    rows = [row for row in _table() if row[0] == "memfw-ports"]
    assert {(port, number) for _, _, port, number in rows} == set(PORT_VERSIONS.items())
    assert len(rows) == len(PORT_VERSIONS)
    assert {version for _, version, _, _ in rows} == {_version("memfw-ports")}


def test_consumer_rows_match_metadata_and_versions() -> None:
    for package, ports in CONSUMES.items():
        rows = [row for row in _table() if row[0] == package]
        assert {port for _, _, port, _ in rows} == ports, package
        for _, version, port, number in rows:
            assert version == _version(package), package
            assert number == PORT_VERSIONS[port], (package, port)


def test_every_table_package_is_a_workspace_member() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    members = {Path(m).name for m in data["tool"]["uv"]["workspace"]["members"]}
    in_port_table = {row[0] for row in _table()}
    pinned = {row[0] for row in _pins()}
    catalog = {row[0] for row in _catalog_packages()}
    standalone = {row[0] for row in _standalone_packages()}
    assert not in_port_table & pinned
    assert not (in_port_table | pinned) & catalog
    assert not (in_port_table | pinned | catalog) & standalone
    assert in_port_table | pinned | catalog | standalone == members


def test_standalone_non_port_packages_match_metadata_and_documented_boundary() -> None:
    rows = _standalone_packages()
    assert {package for package, _, _ in rows} == set(STANDALONE_PACKAGES)
    for package, version, dependencies in rows:
        assert version == _version(package), package
        expected = STANDALONE_PACKAGES[package]
        documented = {item.strip("`") for item in dependencies.split(", ") if item != "none"}
        assert documented == expected, package
        assert set(_dependencies(package)) == expected, package
        assert not any(dependency.startswith("memfw-ports") for dependency in expected)


def test_standalone_catalog_packages_match_metadata_and_documented_boundary() -> None:
    rows = _catalog_packages()
    assert {package for package, _, _ in rows} == set(CATALOG_PACKAGES)
    for package, version, dependencies in rows:
        assert version == _version(package), package
        expected = CATALOG_PACKAGES[package]
        documented = {item.strip("`") for item in dependencies.split(", ") if item != "none"}
        assert documented == expected, package
        assert set(_dependencies(package)) == expected, package
        assert not any(dependency.startswith("memfw-ports") for dependency in expected)


def test_api_pinned_packages_pin_the_ports_api_version() -> None:
    rows = _pins()
    assert {package for package, _, _ in rows} == API_PINNED
    for package, version, pin in rows:
        assert version == _version(package), package
        assert pin == PORTS_API_VERSION, package
        assert f"memfw-ports=={pin}" in _dependencies(package), package


def test_named_port_constants_feed_the_table() -> None:
    assert PORT_VERSIONS["ClaimVerifier"] == PORT_VERSIONS["ClaimStager"] == CLAIMS_PORT_VERSION
    assert PORT_VERSIONS["UsageSink"] == USAGE_PORT_VERSION
    assert PORT_VERSIONS["ModelBackend"] == MODELS_PORT_VERSION
    assert PORT_VERSIONS["WorkingGraphStore"] == WORKING_GRAPH_PORT_VERSION


def test_every_exported_protocol_has_a_port_version() -> None:
    protocols = {
        name
        for name in memfw.ports.__all__
        if isinstance(getattr(memfw.ports, name), type)
        and getattr(getattr(memfw.ports, name), "_is_protocol", False)
    }
    assert "ModelBackend" in protocols and "UsageSink" in protocols
    assert protocols == set(PORT_VERSIONS), protocols ^ set(PORT_VERSIONS)
