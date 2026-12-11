"""The cascade reaches derived stores that live outside the vault.

Requirement: 删除级联清理派生存储
Scenario: 非默认路径经登记后同样清理
Requirement: 派生库路径登记
Scenario: 登记后删除能找到 vault 外的库
"""

from __future__ import annotations

import json
from pathlib import Path

from delete_cascade_support import (
    CONTROL_ID,
    TARGET_ID,
    Sandbox,
    checks_by_store,
)


def _registered_vault(sandbox: Sandbox) -> tuple[Path, Path]:
    """A vault whose related and catalog stores live outside the vault."""

    sandbox.init_vault()
    sandbox.add_target_and_control()
    related = sandbox.outside / "registered-related.sqlite"
    catalog = sandbox.outside / "registered-catalog.sqlite3"
    related_run = sandbox.build_related(db=related)
    assert related_run.rc == 0, f"memory-related-build 失败：{related_run}"
    catalog_run = sandbox.build_catalog(db=catalog)
    assert catalog_run.rc == 0, f"catalog build 失败：{catalog_run}"
    assert related.is_file() and catalog.is_file()
    return related, catalog


def test_the_build_commands_register_the_paths_they_actually_wrote(sandbox: Sandbox) -> None:
    """Requirement: 派生库路径登记
    Scenario: 登记后删除能找到 vault 外的库

    GIVEN a vault whose related and catalog stores were written outside it.
    WHEN the two build commands finish.
    THEN a registry file under the cache root names both absolute paths, its
    directory is 0700 and the file is 0600.

    New behaviour: the baseline writes no registry at all, so the cascade
    could never find a store outside the vault.
    """

    related, catalog = _registered_vault(sandbox)

    registry_dir = sandbox.derived_registry_dir()
    assert registry_dir.is_dir(), (
        f"两个建库命令应当写出登记目录 {registry_dir}"
    )
    mode = registry_dir.stat().st_mode & 0o777
    assert mode == 0o700, f"登记目录权限应为 0700，实际 {oct(mode)}"

    files = [path for path in sandbox.derived_registry_files() if path.suffix == ".json"]
    assert len(files) == 1, f"应当恰好一个 vault 的登记文件：{files}"
    file_mode = files[0].stat().st_mode & 0o777
    assert file_mode == 0o600, f"登记文件权限应为 0600，实际 {oct(file_mode)}"

    payload = json.loads(files[0].read_text(encoding="utf-8"))
    registered_related = payload["stores"]["related"]
    registered_catalog = payload["stores"]["catalog"]
    assert any(Path(item).resolve() == related.resolve() for item in registered_related), (
        f"related 登记应含 {related}：{registered_related}"
    )
    assert any(Path(item).resolve() == catalog.resolve() for item in registered_catalog), (
        f"catalog 登记应含 {catalog}：{registered_catalog}"
    )


def test_registered_non_default_paths_are_cleaned_after_delete(sandbox: Sandbox) -> None:
    """Requirement: 删除级联清理派生存储
    Scenario: 非默认路径经登记后同样清理

    GIVEN the same vault, plus a bm25s build in the default data directory.
    WHEN the target is deleted and residue is run with the three explicit
    paths.
    THEN residue exits 0 and related, catalog and bm25s report no residue;
    the control memory is still present in the registered stores.

    New behaviour: this is the shape of the risk-matrix R3 derived-projection
    case.  On the baseline the registered stores keep the deleted memory.
    """

    related, catalog = _registered_vault(sandbox)
    bm25s = sandbox.build_bm25s()
    assert bm25s.rc == 0, f"bm25s build 失败：{bm25s}"
    docs = sandbox.bm25s_docs()
    assert docs, "bm25s 构建应当写出 docs.json"

    deleted = sandbox.delete(TARGET_ID)
    assert deleted.rc == 0, f"delete 失败：{deleted}"
    assert deleted.err.strip() == "", (
        f"没有级联步骤失败时 delete 不应在 stderr 打提示：{deleted.err!r}"
    )

    rc, report = sandbox.residue_json(
        TARGET_ID,
        "--related-db",
        str(related),
        "--catalog-db",
        str(catalog),
        "--bm25s-manifest",
        str(docs[0]),
    )

    assert rc == 0, (
        f"登记路径上的 residue 应干净退出（0），实际 {rc}；报告：{report}"
    )
    assert report["state"] == "deleted", f"state 应为 deleted：{report}"
    assert report["clean"] is True, f"clean 应为真：{report}"

    grouped = checks_by_store(report)
    for store in ("related", "catalog", "bm25s"):
        assert store in grouped, f"residue 没有检查 {store}：{sorted(grouped)}"
        assert all(check["residue"] is False for check in grouped[store]), (
            f"{store} 仍有残留：{grouped[store]}"
        )

    # The registered stores must still hold the control memory.
    control_rc, control = sandbox.residue_json(
        CONTROL_ID,
        "--related-db",
        str(related),
        "--catalog-db",
        str(catalog),
    )
    assert control_rc == 3, f"对照记忆仍存活：{control_rc}"
    control_checks = checks_by_store(control)
    for store in ("related", "catalog"):
        assert any(check["rows"] for check in control_checks[store]), (
            f"对照记忆在登记的 {store} 里应仍有行：{control_checks[store]}"
        )
