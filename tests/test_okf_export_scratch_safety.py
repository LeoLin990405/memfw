"""``okf export`` scratch space: unique, owned, locked, and never a blind delete.

The old export removed a fixed ``<output>.tmp`` without asking whose it was. That
destroyed a user's own file, directory or symlink with that name, and let two
concurrent exports delete each other's half-written bundle.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import memfw
import memfw.okf.export as export_module
from memfw.core.repository import Repository
from memfw.okf import export_okf

SRC = str(Path(memfw.__file__).resolve().parents[1])


def _vault(tmp_path: Path, name: str = "vault") -> Path:
    root = tmp_path / name
    repository = Repository(root)
    repository.init()
    repository.add(title="Greenhouse", body="The sensor reports 18 degrees.", tags=["type:note"])
    return root


def _scratch_entries(parent: Path) -> list[str]:
    return sorted(p.name for p in parent.iterdir() if ".okf-tmp-" in p.name)


def _leftovers(parent: Path) -> list[str]:
    return sorted(
        p.name
        for p in parent.iterdir()
        if ".okf-tmp-" in p.name or p.name.endswith((".tmp", ".okf-export.lock"))
    )


def test_preexisting_tmp_file_is_not_deleted(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    canary = tmp_path / "okf.tmp"
    canary.write_text("file-canary")
    result = export_okf(root, tmp_path / "okf")
    assert result.valid
    assert canary.is_file() and canary.read_text() == "file-canary"
    assert not canary.is_symlink()
    assert _leftovers(tmp_path) == ["okf.tmp"]


def test_preexisting_tmp_dir_is_not_deleted(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    canary = tmp_path / "okf.tmp"
    (canary / "nested").mkdir(parents=True)
    (canary / "nested" / "keep.txt").write_text("dir-canary")
    result = export_okf(root, tmp_path / "okf")
    assert result.valid
    assert (canary / "nested" / "keep.txt").read_text() == "dir-canary"
    assert _leftovers(tmp_path) == ["okf.tmp"]
    # The bundle must not have been built inside the user's directory.
    assert not (canary / "manifest.json").exists()


@pytest.mark.parametrize("kind", ["to-dir", "to-file", "dangling"])
def test_preexisting_tmp_symlink_is_not_deleted_or_followed(tmp_path: Path, kind: str) -> None:
    root = _vault(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target.txt").write_text("target-canary")
    link = tmp_path / "okf.tmp"
    target = {
        "to-dir": outside,
        "to-file": outside / "target.txt",
        "dangling": tmp_path / "does-not-exist",
    }[kind]
    link.symlink_to(target, target_is_directory=(kind == "to-dir"))
    result = export_okf(root, tmp_path / "okf", force=True)
    assert result.valid
    assert link.is_symlink()
    assert os.readlink(link) == os.fspath(target)
    assert sorted(p.name for p in outside.iterdir()) == ["target.txt"]
    assert (outside / "target.txt").read_text() == "target-canary"
    assert not (tmp_path / "does-not-exist").exists()


def test_all_three_canaries_survive_failed_and_forced_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    (tmp_path / "a.tmp").write_text("file")
    (tmp_path / "b.tmp").mkdir()
    (tmp_path / "b.tmp" / "keep").write_text("dir")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("link-target")
    (tmp_path / "c.tmp").symlink_to(victim, target_is_directory=True)

    for name in ("a", "b", "c"):
        export_okf(root, tmp_path / name)
        export_okf(root, tmp_path / name, force=True)

    def boom(path: Path) -> object:
        raise RuntimeError("validation exploded")

    monkeypatch.setattr(export_module, "validate_okf_bundle", boom)
    for name in ("a", "b", "c"):
        with pytest.raises(RuntimeError):
            export_okf(root, tmp_path / name, force=True)

    assert (tmp_path / "a.tmp").read_text() == "file"
    assert (tmp_path / "b.tmp" / "keep").read_text() == "dir"
    assert (tmp_path / "c.tmp").is_symlink()
    assert (victim / "keep").read_text() == "link-target"
    assert sorted(p.name for p in victim.iterdir()) == ["keep"]
    assert _scratch_entries(tmp_path) == []
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".okf-export.lock")]


def test_failed_export_removes_only_its_own_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    stale = tmp_path / ".okf.okf-tmp-deadbeefdeadbeef"
    stale.mkdir()
    (stale / "keep").write_text("someone-elses-scratch")

    def boom(path: Path) -> object:
        raise RuntimeError("validation exploded")

    monkeypatch.setattr(export_module, "validate_okf_bundle", boom)
    with pytest.raises(RuntimeError):
        export_okf(root, tmp_path / "okf")
    assert (stale / "keep").read_text() == "someone-elses-scratch"
    assert _scratch_entries(tmp_path) == [stale.name]
    assert not (tmp_path / "okf").exists()


def test_scratch_is_never_inside_the_published_bundle(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    export_okf(root, tmp_path / "okf")
    names = sorted(p.name for p in (tmp_path / "okf").rglob("*"))
    assert not any("owner" in name for name in names)
    assert (tmp_path / "okf" / "manifest.json").is_file()
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("swap", ["symlink", "foreign-dir"])
def test_cleanup_refuses_a_scratch_path_that_is_no_longer_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    root = _vault(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("victim-canary")
    real_write = export_module._write_bundle

    def swapping_write(temp_path: Path, *args: Any, **kwargs: Any) -> Any:
        scratch = temp_path.parent
        os.rename(scratch, tmp_path / "moved-away")
        if swap == "symlink":
            os.symlink(victim, scratch, target_is_directory=True)
        else:
            scratch.mkdir()
            (scratch / ".memfw-okf-export-owner").write_text("not-our-token\n")
            (scratch / "keep").write_text("foreign-canary")
        raise RuntimeError("fail after the swap")

    monkeypatch.setattr(export_module, "_write_bundle", swapping_write)
    with pytest.raises(RuntimeError, match="after the swap"):
        export_okf(root, tmp_path / "okf")
    monkeypatch.setattr(export_module, "_write_bundle", real_write)

    assert (victim / "keep").read_text() == "victim-canary"
    (entry,) = [p for p in tmp_path.iterdir() if ".okf-tmp-" in p.name]
    if swap == "symlink":
        assert entry.is_symlink()
    else:
        assert (entry / "keep").read_text() == "foreign-canary"


def test_symlink_output_is_refused_and_target_untouched(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    real = tmp_path / "real-bundle"
    export_okf(root, real)
    before = (real / "manifest.json").read_bytes()
    link = tmp_path / "okf"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        export_okf(root, link, force=True)
    assert link.is_symlink() and real.is_dir()
    assert (real / "manifest.json").read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["okf", "real-bundle", "vault"]


def test_dangling_symlink_output_is_refused(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    link = tmp_path / "okf"
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        export_okf(root, link)
    assert not (tmp_path / "elsewhere").exists()
    assert link.is_symlink()


def test_symlink_manifest_does_not_vouch_for_a_foreign_directory(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    real = tmp_path / "real-bundle"
    export_okf(root, real)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("precious")
    (foreign / "manifest.json").symlink_to(real / "manifest.json")
    with pytest.raises(FileExistsError, match="memfw-okf-export"):
        export_okf(root, foreign, force=True)
    assert (foreign / "keep.txt").read_text() == "precious"


def test_symlink_lock_file_is_refused_not_truncated(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-truncate")
    (tmp_path / ".okf.okf-export.lock").symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        export_okf(root, tmp_path / "okf")
    assert victim.read_text() == "do-not-truncate"
    assert not (tmp_path / "okf").exists()
    assert _scratch_entries(tmp_path) == []


def test_stale_lock_file_from_a_crashed_run_does_not_block(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    (tmp_path / ".okf.okf-export.lock").write_text("")
    assert export_okf(root, tmp_path / "okf").valid
    assert _leftovers(tmp_path) == []


def test_second_export_waits_for_the_first_and_cannot_touch_its_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    bundle = tmp_path / "okf"
    export_okf(root, bundle)
    real_write = export_module._write_bundle
    inside = threading.Event()
    release = threading.Event()
    seen: dict[str, Any] = {}

    def paused_write(temp_path: Path, *args: Any, **kwargs: Any) -> Any:
        result = real_write(temp_path, *args, **kwargs)
        if not inside.is_set():
            seen["scratch"] = temp_path.parent
            inside.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(export_module, "_write_bundle", paused_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(export_okf, root, bundle, force=True)
        assert inside.wait(10)
        second = pool.submit(export_okf, root, bundle, force=True)
        # The second export is blocked on the lock; it must not have deleted,
        # renamed or reused the first one's half-written scratch.
        with pytest.raises(TimeoutError):
            second.result(timeout=0.5)
        scratch = seen["scratch"]
        assert scratch.is_dir()
        assert (scratch / "bundle" / "manifest.json").is_file()
        assert _scratch_entries(tmp_path) == [scratch.name]
        release.set()
        assert first.result(timeout=20).valid
        assert second.result(timeout=20).valid
    assert (bundle / "manifest.json").is_file()
    assert len([p for p in tmp_path.iterdir() if ".bak-" in p.name]) == 2
    assert _leftovers(tmp_path) == []


def test_lock_timeout_fails_cleanly_and_leaves_the_holder_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path)
    bundle = tmp_path / "okf"
    export_okf(root, bundle)
    real_write = export_module._write_bundle
    inside = threading.Event()
    release = threading.Event()
    seen: dict[str, Any] = {}

    def paused_write(temp_path: Path, *args: Any, **kwargs: Any) -> Any:
        result = real_write(temp_path, *args, **kwargs)
        if not inside.is_set():
            seen["scratch"] = temp_path.parent
            inside.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(export_module, "_write_bundle", paused_write)
    monkeypatch.setattr(export_module, "_LOCK_TIMEOUT_S", 0.2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(export_okf, root, bundle, force=True)
        assert inside.wait(10)
        with pytest.raises(TimeoutError, match="another export"):
            export_okf(root, bundle, force=True)
        assert (seen["scratch"] / "bundle" / "manifest.json").is_file()
        release.set()
        assert first.result(timeout=20).valid
    assert _leftovers(tmp_path) == []


def test_concurrent_forced_exports_do_not_delete_each_other(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    bundle = tmp_path / "okf"
    export_okf(root, bundle)
    workers = 8
    barrier = threading.Barrier(workers)

    def run(_: int) -> bool:
        barrier.wait(10)
        return export_okf(root, bundle, force=True).valid

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(run, range(workers)))
    assert outcomes == [True] * workers
    assert json.loads((bundle / "manifest.json").read_text())["valid"] is True
    backups = sorted(p for p in tmp_path.iterdir() if ".bak-" in p.name)
    # Every forced export moved the previous complete bundle aside; none was lost.
    assert len(backups) == workers
    assert all((b / "manifest.json").is_file() for b in backups)
    assert _leftovers(tmp_path) == []


def test_concurrent_exports_to_distinct_outputs_in_one_parent(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    names = [f"out{i}" for i in range(8)]
    barrier = threading.Barrier(len(names))

    def run(name: str) -> bool:
        barrier.wait(10)
        return export_okf(root, tmp_path / name).valid

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        assert list(pool.map(run, names)) == [True] * len(names)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*names, "vault"])
    assert all((tmp_path / n / "manifest.json").is_file() for n in names)


_CHILD = """
import sys
from pathlib import Path
from memfw.okf import export_okf
try:
    result = export_okf(Path(sys.argv[1]), Path(sys.argv[2]), force=True)
except Exception as exc:
    print(type(exc).__name__ + ": " + str(exc))
    sys.exit(3)
sys.exit(0 if result.valid else 4)
"""


def test_concurrent_forced_exports_from_separate_processes(tmp_path: Path) -> None:
    root = _vault(tmp_path)
    bundle = tmp_path / "okf"
    export_okf(root, bundle)
    canary = tmp_path / "okf.tmp"
    canary.write_text("file-canary")
    py_path = os.pathsep.join(filter(None, [SRC, os.environ.get("PYTHONPATH", "")]))
    env = {**os.environ, "PYTHONPATH": py_path, "PYTHONDONTWRITEBYTECODE": "1"}
    count = 6
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(root), str(bundle)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(count)
    ]
    outputs = [(proc.communicate(timeout=120)[0], proc.returncode) for proc in procs]
    assert [code for _, code in outputs] == [0] * count, outputs
    assert canary.read_text() == "file-canary"
    assert (bundle / "manifest.json").is_file()
    backups = [p for p in tmp_path.iterdir() if ".bak-" in p.name]
    assert len(backups) == count
    assert all((b / "manifest.json").is_file() for b in backups)
    assert _leftovers(tmp_path) == ["okf.tmp"]
