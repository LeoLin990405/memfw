from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "memfw-red-green"


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _run_tool(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def test_usage_errors_exit_2(tmp_path: Path) -> None:
    assert SCRIPT.is_file(), f"missing script: {SCRIPT}"
    assert os.access(SCRIPT, os.X_OK), f"script is not executable: {SCRIPT}"

    # 1. Missing required flags
    repo = _init_repo(tmp_path)
    base = _commit_files(repo, {"src/app.py": "VAL = 1\n"}, "base")
    res_missing = _run_tool(repo, "--base", base)
    assert res_missing.returncode == 2

    # 2. Invalid git ref
    res_bad_ref = _run_tool(repo, "--base", base, "--tip", "nonexistent-ref-xyz")
    assert res_bad_ref.returncode == 2

    # 3. Path traversal in --suite
    res_traversal = _run_tool(
        repo, "--base", base, "--tip", base, "--suite", "../outside"
    )
    assert res_traversal.returncode == 2

    # 4. Absolute path in --suite
    res_abs = _run_tool(
        repo, "--base", base, "--tip", base, "--suite", "/tmp/tests/acceptance/foo"
    )
    assert res_abs.returncode == 2

    # 5. Explicitly specified --suite missing in tip
    res_missing_suite = _run_tool(
        repo, "--base", base, "--tip", base, "--suite", "tests/acceptance/does_not_exist"
    )
    assert res_missing_suite.returncode == 2

    # 6. Non-git directory
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    res_non_git = _run_tool(non_git, "--base", "HEAD", "--tip", "HEAD")
    assert res_non_git.returncode == 2

    # 7. Invalid --json output path (existing directory)
    bad_json = tmp_path / "dir_as_json"
    bad_json.mkdir()
    res_bad_json = _run_tool(
        repo, "--base", base, "--tip", base, "--json", str(bad_json)
    )
    assert res_bad_json.returncode == 2


@pytest.mark.parametrize("bad_ref", ["-flag", "--evil", "", "   "])
def test_flag_like_and_blank_refs_exit_2(tmp_path: Path, bad_ref: str) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(repo, {"src/app.py": "VAL = 1\n"}, "base")
    res = _run_tool(repo, "--base", base, f"--tip={bad_ref}")
    assert res.returncode == 2
    assert str(repo) not in res.stderr
    assert str(tmp_path) not in res.stderr


def test_red_green_ok_and_outputs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {
            "src/demo_pkg/__init__.py": "def answer() -> int:\n    return 1\n",
        },
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/demo_pkg/__init__.py": "def answer() -> int:\n    return 42\n",
            "tests/acceptance/demo/test_answer.py": (
                "from demo_pkg import answer\n\n"
                "def test_returns_42() -> None:\n"
                "    assert answer() == 42\n"
            ),
        },
        "tip: implement 42 + acceptance test",
    )

    out_json = tmp_path / "out.json"
    res = _run_tool(repo, "--base", base, "--tip", tip, "--strict", "--json", str(out_json))
    assert res.returncode == 0, res.stderr
    assert out_json.is_file()

    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["base"]["commit"] == base
    assert payload["tip"]["commit"] == tip
    assert payload["suite"] == "tests/acceptance"
    assert payload["mode"] == "strict"
    assert payload["ok"] is True
    assert payload["counts"] == {
        "total_new": 1,
        "red_green_ok": 1,
        "green_on_base": 0,
        "dirty_red": 0,
        "red_on_tip": 0,
        "xpass_strict": 0,
    }
    assert len(payload["nodes"]) == 1
    node = payload["nodes"][0]
    assert node["nodeid"] == "tests/acceptance/demo/test_answer.py::test_returns_42"
    assert node["category"] == "red_green_ok"
    assert node["base"]["status"] == "failed_assertion"
    assert node["base"]["error_type"] == "AssertionError"
    assert node["tip"]["status"] == "passed"

    # Markdown table on stdout
    assert "| Node | Base | Tip | Category |" in res.stdout
    assert "tests/acceptance/demo/test_answer.py::test_returns_42" in res.stdout
    assert "red_green_ok" in res.stdout


def test_only_new_nodes_by_function_and_parametrized_id(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {
            "src/calc.py": (
                "def double(x: int) -> int:\n"
                "    if x == 1:\n"
                "        return 2\n"
                "    return -1\n"
            ),
            "tests/acceptance/calc/test_calc.py": (
                "import pytest\n"
                "from calc import double\n\n"
                "def test_existing_ok() -> None:\n"
                "    assert double(1) == 2\n\n"
                "@pytest.mark.parametrize('n,expected', [(1, 2)], ids=['one'])\n"
                "def test_param(n: int, expected: int) -> None:\n"
                "    assert double(n) == expected\n"
            ),
        },
        "base with existing acceptance tests",
    )
    tip = _commit_files(
        repo,
        {
            "src/calc.py": "def double(x: int) -> int:\n    return x * 2\n",
            "tests/acceptance/calc/test_calc.py": (
                "import pytest\n"
                "from calc import double\n\n"
                "def test_existing_ok() -> None:\n"
                "    assert double(1) == 2\n\n"
                "@pytest.mark.parametrize(\n"
                "    'n,expected',\n"
                "    [(1, 2), (2, 4), (3, 6)],\n"
                "    ids=['one', 'two', 'three'],\n"
                ")\n"
                "def test_param(n: int, expected: int) -> None:\n"
                "    assert double(n) == expected\n\n"
                "def test_brand_new() -> None:\n"
                "    assert double(5) == 10\n"
            ),
        },
        "tip adds parametrized cases and a new function",
    )

    out_json = tmp_path / "diff.json"
    res = _run_tool(repo, "--base", base, "--tip", tip, "--strict", "--json", str(out_json))
    assert res.returncode == 0, res.stderr
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    nodeids = [n["nodeid"] for n in payload["nodes"]]
    assert nodeids == [
        "tests/acceptance/calc/test_calc.py::test_param[two]",
        "tests/acceptance/calc/test_calc.py::test_param[three]",
        "tests/acceptance/calc/test_calc.py::test_brand_new",
    ]
    assert all(n["category"] == "red_green_ok" for n in payload["nodes"])


def test_green_on_base_warn_vs_strict(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/demo.py": "def value() -> int:\n    return 10\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/demo.py": "def value() -> int:\n    return 10\n",
            "tests/acceptance/demo/test_always_green.py": (
                "from demo import value\n\n"
                "def test_already_passes_on_base() -> None:\n"
                "    assert value() == 10\n"
            ),
        },
        "tip: test already green on base",
    )

    out_warn = tmp_path / "warn.json"
    res_warn = _run_tool(repo, "--base", base, "--tip", tip, "--json", str(out_warn))
    assert res_warn.returncode == 0, res_warn.stderr
    warn_data = json.loads(out_warn.read_text(encoding="utf-8"))
    assert warn_data["mode"] == "warn"
    assert warn_data["ok"] is False
    assert warn_data["counts"]["green_on_base"] == 1
    assert warn_data["nodes"][0]["category"] == "green_on_base"
    assert warn_data["nodes"][0]["base"]["status"] == "passed"
    assert warn_data["nodes"][0]["tip"]["status"] == "passed"

    res_strict = _run_tool(repo, "--base", base, "--tip", tip, "--strict")
    assert res_strict.returncode == 1
    assert "green_on_base" in res_strict.stdout


def test_dirty_red_import_collection_and_setup_errors(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/feature.py": "READY = False\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/feature.py": "READY = True\n",
            "src/new_only_in_tip.py": "def greet() -> str:\n    return 'hi'\n",
            "tests/acceptance/dirty/test_top_import.py": (
                "from new_only_in_tip import greet\n\n"
                "def test_top_level_import() -> None:\n"
                "    assert greet() == 'hi'\n"
            ),
            "tests/acceptance/dirty/test_body_and_setup.py": (
                "import pytest\n"
                "import feature\n\n"
                "def test_body_import() -> None:\n"
                "    from new_only_in_tip import greet\n"
                "    assert greet() == 'hi'\n\n"
                "@pytest.fixture\n"
                "def broken_on_base() -> str:\n"
                "    if not feature.READY:\n"
                "        raise RuntimeError('fixture boom on base')\n"
                "    return 'ok'\n\n"
                "def test_setup_error(broken_on_base: str) -> None:\n"
                "    assert broken_on_base == 'ok'\n"
            ),
            "tests/acceptance/dirty/test_clean_sibling.py": (
                "import feature\n\n"
                "def test_clean_assertion() -> None:\n"
                "    assert feature.READY is True\n"
            ),
        },
        "tip: dirty red cases plus clean sibling",
    )

    out_json = tmp_path / "dirty.json"
    res_warn = _run_tool(repo, "--base", base, "--tip", tip, "--json", str(out_json))
    assert res_warn.returncode == 0, res_warn.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {n["nodeid"]: n for n in data["nodes"]}

    assert by_id["tests/acceptance/dirty/test_top_import.py::test_top_level_import"][
        "category"
    ] == "dirty_red"
    assert by_id["tests/acceptance/dirty/test_top_import.py::test_top_level_import"][
        "base"
    ]["status"] == "collection_error"

    assert by_id["tests/acceptance/dirty/test_body_and_setup.py::test_body_import"][
        "category"
    ] == "dirty_red"
    assert by_id["tests/acceptance/dirty/test_body_and_setup.py::test_body_import"][
        "base"
    ]["status"] == "import_error"

    assert by_id["tests/acceptance/dirty/test_body_and_setup.py::test_setup_error"][
        "category"
    ] == "dirty_red"
    assert by_id["tests/acceptance/dirty/test_body_and_setup.py::test_setup_error"][
        "base"
    ]["status"] == "setup_error"

    assert by_id["tests/acceptance/dirty/test_clean_sibling.py::test_clean_assertion"][
        "category"
    ] == "red_green_ok"
    assert data["counts"]["dirty_red"] == 3
    assert data["counts"]["red_green_ok"] == 1

    res_strict = _run_tool(repo, "--base", base, "--tip", tip, "--strict")
    assert res_strict.returncode == 1


def test_red_on_tip_cases(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/status.py": "OK = True\nFIXED = False\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/status.py": "OK = False\nFIXED = False\n",
            "tests/acceptance/failtip/test_failtip.py": (
                "import pytest\n"
                "import status\n\n"
                "def test_still_red_on_tip() -> None:\n"
                "    assert status.FIXED is True\n\n"
                "def test_regression_on_tip() -> None:\n"
                "    assert status.OK is True\n\n"
                "@pytest.mark.xfail(strict=True, reason='still broken')\n"
                "def test_xfail_still_failing_on_tip() -> None:\n"
                "    assert status.FIXED is True\n"
            ),
            "tests/acceptance/failtip/test_broken_syntax.py": (
                "def test_syntax_broken(:\n    pass\n"
            ),
        },
        "tip: failing tests and broken test file",
    )

    out_json = tmp_path / "red_tip.json"
    res_warn = _run_tool(repo, "--base", base, "--tip", tip, "--json", str(out_json))
    assert res_warn.returncode == 0, res_warn.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {n["nodeid"]: n for n in data["nodes"]}

    assert by_id["tests/acceptance/failtip/test_failtip.py::test_still_red_on_tip"][
        "category"
    ] == "red_on_tip"
    assert by_id["tests/acceptance/failtip/test_failtip.py::test_regression_on_tip"][
        "category"
    ] == "red_on_tip"
    assert by_id[
        "tests/acceptance/failtip/test_failtip.py::test_xfail_still_failing_on_tip"
    ]["category"] == "red_on_tip"
    assert by_id["tests/acceptance/failtip/test_broken_syntax.py"]["category"] == "red_on_tip"
    assert by_id["tests/acceptance/failtip/test_broken_syntax.py"]["tip"]["status"] == (
        "collection_error"
    )
    assert data["counts"]["red_on_tip"] == 4
    assert data["ok"] is False

    res_strict = _run_tool(repo, "--base", base, "--tip", tip, "--strict")
    assert res_strict.returncode == 1


def test_xpass_strict_category(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\nxfail_strict = true\n",
            "src/buggy.py": "BUG_FIXED = False\n",
        },
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\nxfail_strict = true\n",
            "src/buggy.py": "BUG_FIXED = True\n",
            "tests/acceptance/xf/test_xfail_strict.py": (
                "import pytest\n"
                "import buggy\n\n"
                "@pytest.mark.xfail(strict=True, reason='tracked known defect')\n"
                "def test_explicit_strict_xpass() -> None:\n"
                "    assert buggy.BUG_FIXED is True\n\n"
                "@pytest.mark.xfail(reason='ini strict tracked defect')\n"
                "def test_ini_strict_xpass() -> None:\n"
                "    assert buggy.BUG_FIXED is True\n"
            ),
        },
        "tip: defect fixed while strict xfail marker remains",
    )

    out_json = tmp_path / "xpass.json"
    res_warn = _run_tool(repo, "--base", base, "--tip", tip, "--json", str(out_json))
    assert res_warn.returncode == 0, res_warn.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {n["nodeid"]: n for n in data["nodes"]}

    for name in ("test_explicit_strict_xpass", "test_ini_strict_xpass"):
        nid = f"tests/acceptance/xf/test_xfail_strict.py::{name}"
        assert by_id[nid]["category"] == "xpass_strict"
        assert by_id[nid]["base"]["status"] == "xfail_assertion"
        assert by_id[nid]["tip"]["status"] == "xpass_strict"

    assert data["counts"]["xpass_strict"] == 2
    assert data["ok"] is False

    res_strict = _run_tool(repo, "--base", base, "--tip", tip, "--strict")
    assert res_strict.returncode == 1
    assert "xpass_strict" in res_strict.stdout


def test_suite_filter_limits_scope(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/svc.py": "A_OK = False\nB_OK = True\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/svc.py": "A_OK = True\nB_OK = True\n",
            "tests/acceptance/suite_a/test_a.py": (
                "import svc\n\n"
                "def test_a_feature() -> None:\n"
                "    assert svc.A_OK is True\n"
            ),
            "tests/acceptance/suite_b/test_b.py": (
                "import svc\n\n"
                "def test_b_already_green() -> None:\n"
                "    assert svc.B_OK is True\n"
            ),
        },
        "tip: two suites",
    )

    out_a = tmp_path / "suite_a.json"
    res_a = _run_tool(
        repo,
        "--base",
        base,
        "--tip",
        tip,
        "--suite",
        "tests/acceptance/suite_a",
        "--strict",
        "--json",
        str(out_a),
    )
    assert res_a.returncode == 0, res_a.stderr
    data_a = json.loads(out_a.read_text(encoding="utf-8"))
    assert data_a["suite"] == "tests/acceptance/suite_a"
    assert [n["nodeid"] for n in data_a["nodes"]] == [
        "tests/acceptance/suite_a/test_a.py::test_a_feature"
    ]
    assert data_a["counts"]["red_green_ok"] == 1

    # Without --suite, suite_b's green_on_base triggers exit 1 under --strict.
    res_all = _run_tool(repo, "--base", base, "--tip", tip, "--strict")
    assert res_all.returncode == 1
    assert "tests/acceptance/suite_b/test_b.py::test_b_already_green" in res_all.stdout


def test_worktree_hygiene_dirty_caller_no_stash_and_relative_paths_only(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/mod.py": "VAL = 0\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/mod.py": "VAL = 1\n",
            "src/tip_only.py": "X = 1\n",
            "tests/acceptance/hygiene/test_hygiene.py": (
                "import mod\n\n"
                "def test_clean() -> None:\n"
                "    assert mod.VAL == 1\n\n"
                "def test_dirty() -> None:\n"
                "    import tip_only\n"
                "    assert tip_only.X == 1\n"
            ),
        },
        "tip",
    )

    # Dirty the caller working tree with both a tracked edit and an untracked file.
    (repo / "src" / "mod.py").write_text("VAL = 999  # uncommitted\n", encoding="utf-8")
    (repo / "untracked_note.txt").write_text("keep me\n", encoding="utf-8")
    status_before = _git(repo, "status", "--porcelain")
    wt_before = _git(repo, "worktree", "list", "--porcelain")
    stash_before = _git(repo, "stash", "list")

    out_json = tmp_path / "hygiene.json"
    res = _run_tool(repo, "--base", base, "--tip", tip, "--json", str(out_json))
    assert res.returncode == 0, res.stderr

    # Caller working tree, stash, and worktree list must be completely unchanged.
    assert _git(repo, "status", "--porcelain") == status_before
    assert (repo / "src" / "mod.py").read_text(encoding="utf-8") == "VAL = 999  # uncommitted\n"
    assert (repo / "untracked_note.txt").read_text(encoding="utf-8") == "keep me\n"
    assert _git(repo, "stash", "list") == stash_before
    assert _git(repo, "worktree", "list", "--porcelain") == wt_before

    # Neither stdout nor JSON may contain absolute filesystem paths.
    json_text = out_json.read_text(encoding="utf-8")
    forbidden_fragments = [
        str(tmp_path),
        str(tmp_path.resolve()),
        str(repo),
        str(repo.resolve()),
        str(Path.home()),
        "/var/folders/",
        "/private/var/folders/",
        "/private/tmp/",
    ]
    for blob_name, blob in (("stdout", res.stdout), ("json", json_text)):
        for frag in forbidden_fragments:
            assert frag not in blob, f"leaked absolute path {frag!r} in {blob_name}"

    data = json.loads(json_text)
    for node in data["nodes"]:
        assert not node["nodeid"].startswith("/")
        assert not node["file"].startswith("/")
        assert node["file"].startswith("tests/acceptance/")


def test_zero_new_nodes_exits_0_in_strict_mode(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(repo, {"src/a.py": "X = 1\n"}, "base")
    tip = _commit_files(repo, {"src/a.py": "X = 2\n"}, "tip: code only")

    out_json = tmp_path / "empty.json"
    res = _run_tool(repo, "--base", base, "--tip", tip, "--strict", "--json", str(out_json))
    assert res.returncode == 0, res.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["counts"]["total_new"] == 0
    assert data["ok"] is True
    assert data["nodes"] == []
    assert "No new acceptance test nodes" in res.stdout


def test_pytest_fail_raises_conftest_error_packages_and_direct_shebang(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {
            "packages/demo-pkg/src/demo_sub/__init__.py": (
                "def check(flag: bool) -> int:\n"
                "    if not flag:\n"
                "        return 0\n"
                "    return 1\n"
            ),
        },
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "packages/demo-pkg/src/demo_sub/__init__.py": (
                "def check(flag: bool) -> int:\n"
                "    if not flag:\n"
                "        raise ValueError('bad flag')\n"
                "    return 1\n"
            ),
            "src/tip_helper.py": "HELPER = 'ready'\n",
            "tests/acceptance/clean_helpers/test_helpers.py": (
                "import pytest\n"
                "from demo_sub import check\n\n"
                "def test_raises_clean_red() -> None:\n"
                "    with pytest.raises(ValueError):\n"
                "        check(False)\n\n"
                "def test_pytest_fail_clean_red() -> None:\n"
                "    try:\n"
                "        check(False)\n"
                "    except ValueError:\n"
                "        return\n"
                "    pytest.fail('expected ValueError')\n"
            ),
            "tests/acceptance/bad_conftest/conftest.py": "import tip_helper\n",
            "tests/acceptance/bad_conftest/test_uses_conftest.py": (
                "def test_under_bad_conftest() -> None:\n"
                "    assert True\n"
            ),
        },
        "tip",
    )

    # Invoke via direct shebang executable (without explicit sys.executable)
    env = dict(os.environ)
    env["MEMFW_VENV"] = str(Path(sys.executable).parent.parent)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)
    out_json = tmp_path / "shebang.json"
    res = subprocess.run(
        [str(SCRIPT), "--base", base, "--tip", tip, "--json", str(out_json)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {n["nodeid"]: n for n in data["nodes"]}
    assert by_id["tests/acceptance/clean_helpers/test_helpers.py::test_raises_clean_red"][
        "category"
    ] == "red_green_ok"
    assert by_id[
        "tests/acceptance/clean_helpers/test_helpers.py::test_pytest_fail_clean_red"
    ]["category"] == "red_green_ok"
    assert by_id["tests/acceptance/bad_conftest/test_uses_conftest.py::test_under_bad_conftest"][
        "category"
    ] == "dirty_red"
    assert by_id["tests/acceptance/bad_conftest/test_uses_conftest.py::test_under_bad_conftest"][
        "base"
    ]["status"] == "collection_error"


def test_adversarial_backslash_param_sub_pyproject_tmp_path_and_addopts(
    tmp_path: Path,
) -> None:
    """Covers C2 (tmp_path leak), C3 (backslash param id), I1 (sub pyproject), I2 (PYTEST_ADDOPTS),
    and I3 (single-file --suite with sibling conftest.py)."""
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/escape_mod.py": "def norm(s: str) -> str:\n    return ''\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/escape_mod.py": "def norm(s: str) -> str:\n    return s\n",
            "tests/acceptance/edge/pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-x'\n",
            "tests/acceptance/edge/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def expected_token() -> str:\n"
                "    return r'a\\b'\n"
            ),
            "tests/acceptance/edge/test_edge.py": (
                "from pathlib import Path\n"
                "import pytest\n"
                "from escape_mod import norm\n\n"
                "@pytest.mark.parametrize('raw', [r'a\\b'])\n"
                "def test_backslash_param(raw: str, expected_token: str) -> None:\n"
                "    assert norm(raw) == expected_token\n\n"
                "def test_tmp_path_in_assertion_message(tmp_path: Path) -> None:\n"
                "    marker = tmp_path / 'vault' / 'missing.txt'\n"
                "    assert norm('ok') == 'ok', f'missing at {marker}'\n"
            ),
        },
        "tip: edge cases",
    )

    out_json = tmp_path / "edge.json"
    env = dict(os.environ)
    # Poison PYTEST_ADDOPTS with -k that would deselect everything if not stripped.
    env["PYTEST_ADDOPTS"] = "-k never_matches_anything --runxfail"
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--base",
            base,
            "--tip",
            tip,
            "--suite",
            "tests/acceptance/edge/test_edge.py",
            "--strict",
            "--json",
            str(out_json),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    json_text = out_json.read_text(encoding="utf-8")
    data = json.loads(json_text)
    assert data["counts"]["red_green_ok"] == 2
    assert data["counts"]["total_new"] == 2

    # Ensure tmp_path / username / absolute temp dir never leak into JSON or stdout.
    for blob_name, blob in (("stdout", res.stdout), ("json", json_text)):
        for frag in (
            str(tmp_path),
            str(tmp_path.resolve()),
            str(repo),
            str(repo.resolve()),
            str(Path.home()),
            "pytest-of-",
            "/var/folders/",
            "/private/var/folders/",
        ):
            assert frag not in blob, f"leaked {frag!r} in {blob_name}"


def test_unwritable_json_and_trailing_slash_exit_2(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(repo, {"src/a.py": "X = 1\n"}, "base")

    # Trailing slash in --json
    res_slash = _run_tool(repo, "--base", base, "--tip", base, "--json", f"{tmp_path}/out/")
    assert res_slash.returncode == 2
    assert "Traceback" not in res_slash.stderr

    # Missing parent directory
    res_missing_parent = _run_tool(
        repo, "--base", base, "--tip", base, "--json", str(tmp_path / "nope" / "out.json")
    )
    assert res_missing_parent.returncode == 2
    assert "Traceback" not in res_missing_parent.stderr

    # Read-only directory
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    try:
        res_ro = _run_tool(
            repo, "--base", base, "--tip", base, "--json", str(ro_dir / "out.json")
        )
        assert res_ro.returncode == 2
        assert "Traceback" not in res_ro.stderr
    finally:
        ro_dir.chmod(0o755)


def test_runtime_teardown_skip_nonstrict_xfail_and_subdir_worktree_invocation(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    base = _commit_files(
        repo,
        {"src/rt.py": "MODE = 'base'\n"},
        "base",
    )
    tip = _commit_files(
        repo,
        {
            "src/rt.py": "MODE = 'tip'\n",
            "tests/acceptance/misc/test_misc.py": (
                "import pytest\n"
                "import rt\n\n"
                "def test_runtime_err_on_base() -> None:\n"
                "    if rt.MODE == 'base':\n"
                "        raise KeyError('boom')\n"
                "    assert rt.MODE == 'tip'\n\n"
                "@pytest.fixture\n"
                "def bad_teardown_on_base():\n"
                "    yield\n"
                "    if rt.MODE == 'base':\n"
                "        raise RuntimeError('teardown boom')\n\n"
                "def test_teardown_err_on_base(bad_teardown_on_base) -> None:\n"
                "    assert rt.MODE == 'tip'\n\n"
                "def test_skipped_on_base() -> None:\n"
                "    if rt.MODE == 'base':\n"
                "        pytest.skip('skipped on base')\n"
                "    assert rt.MODE == 'tip'\n\n"
                "def test_skipped_on_tip() -> None:\n"
                "    if rt.MODE == 'tip':\n"
                "        pytest.skip('skipped on tip')\n"
                "    assert False\n\n"
                "@pytest.mark.xfail(strict=False, reason='non-strict fixed')\n"
                "def test_nonstrict_xfail_passes_on_tip() -> None:\n"
                "    assert rt.MODE == 'tip'\n"
            ),
        },
        "tip: misc statuses",
    )

    # Invoke from a linked git worktree subdirectory to verify linked-worktree + subdir cwd.
    linked_wt = tmp_path / "linked_wt"
    _git(repo, "worktree", "add", "--detach", str(linked_wt), tip)
    try:
        sub_cwd = linked_wt / "src"
        out_json = tmp_path / "misc.json"
        res = _run_tool(sub_cwd, "--base", base, "--tip", tip, "--json", str(out_json))
        assert res.returncode == 0, res.stderr
        data = json.loads(out_json.read_text(encoding="utf-8"))
        by_id = {n["nodeid"]: n for n in data["nodes"]}
        p = "tests/acceptance/misc/test_misc.py"
        assert by_id[f"{p}::test_runtime_err_on_base"]["category"] == "dirty_red"
        assert by_id[f"{p}::test_runtime_err_on_base"]["base"]["status"] == "runtime_error"
        assert by_id[f"{p}::test_teardown_err_on_base"]["category"] == "dirty_red"
        assert by_id[f"{p}::test_teardown_err_on_base"]["base"]["status"] == "teardown_error"
        assert by_id[f"{p}::test_skipped_on_base"]["category"] == "dirty_red"
        assert by_id[f"{p}::test_skipped_on_base"]["base"]["status"] == "skipped"
        assert by_id[f"{p}::test_skipped_on_tip"]["category"] == "red_on_tip"
        assert by_id[f"{p}::test_skipped_on_tip"]["tip"]["status"] == "skipped"
        assert by_id[f"{p}::test_nonstrict_xfail_passes_on_tip"]["category"] == "red_green_ok"
        assert by_id[f"{p}::test_nonstrict_xfail_passes_on_tip"]["tip"]["status"] == "xpass"
    finally:
        _git(repo, "worktree", "remove", "--force", str(linked_wt))


def test_editable_caller_src_cannot_leak_into_base_worktree(tmp_path: Path) -> None:
    """Covers C1: a module present in caller working tree (and on PYTHONPATH like editable .pth)
    must not leak into base_wt where that module does not exist yet."""
    repo = _init_repo(tmp_path)
    base = _commit_files(repo, {"src/existing.py": "V = 1\n"}, "base")
    tip = _commit_files(
        repo,
        {
            "src/existing.py": "V = 2\n",
            "src/only_on_tip_c1.py": "SECRET = 42\n",
            "tests/acceptance/iso/test_c1.py": (
                "def test_imports_new_tip_module() -> None:\n"
                "    import only_on_tip_c1\n"
                "    assert only_on_tip_c1.SECRET == 42\n"
            ),
        },
        "tip",
    )

    # Simulate an editable install pointing at caller's repo/src via PYTHONPATH.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo / "src")
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)

    out_json = tmp_path / "c1.json"
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--base", base, "--tip", tip, "--json", str(out_json)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    node = data["nodes"][0]
    assert node["category"] == "dirty_red"
    assert node["base"]["status"] == "import_error"
    assert node["tip"]["status"] == "passed"






