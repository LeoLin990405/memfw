# P0-4 coverage baseline — v0.8.7

## Scope and provenance

- Baseline: `main @ 5eeb0d6bbfb7d43ec16017e732981369227d6620` (`v0.8.7`).
- Path placeholders: `<tmp>` stands for the host's macOS private temp root and `<home>` for the operator's home directory; both were neutralized for the public repo, and the remaining path segments are unchanged.
- Measurement worktree: `<tmp>/memfw-p0-4-coverage-baseline`, detached at the baseline commit.
- Measurement environment: worktree-local `.venv`, Python `3.11.16`, pytest `9.2.0`, pytest-cov `7.1.0`, coverage `7.18.0`, Pydantic `2.14.4`, Typer `0.29.5`, PyYAML `6.0.5`.
- Authoring worktree: `<home>/.conductor/worktrees/st_mxvhnwk9_e09c/fh_4_4-0a7e`, HEAD `d7a7b44965d13b60754318435b490910b1f5bad7`. The baseline itself was measured in the separate detached worktree above.
- Coverage type: statement/line coverage only; branch coverage was not enabled.
- Final artifacts: `<tmp>/memfw-p0-4-coverage-artifacts/coverage.data`, `coverage.json`, and `coverage.xml`.
- SHA-256: `coverage.data` = `067c3a75de78c3cec3e282d8b56d536967ea9de8f0acc7579668f9ce51a064a1`; `coverage.json` = `4a56fafdb7f02bec0edbb9d6e1edf5dbd286ea56f6ef302c8d3bfad7f974daed`.

The first parallel attempt inherited the host `SA_MEMFW_VAULT` and was stopped after the real-home guard fired. Its partial artifacts under `<tmp>/memfw-p0-4-coverage-artifacts-unsanitized` were discarded. Every run used for the numbers below unset all `SA_*` variables. The final PATH-sensitive reruns also put the worktree venv first and excluded host user bins.

## Changes

| File | Change |
|---|---|
| `pyproject.toml` | Added `pytest-cov>=6.0` to the `dev` extra. |
| `uv.lock` | Added `coverage==7.18.0`, `pytest-cov==7.1.0`, and their locked dependencies. Kept the existing lock format header at `revision = 5`. |
| `.github/workflows/ci.yml` | Added a schedule-only, 8-shard `coverage` matrix job using the existing full-scope pytest runner and `--cov=src/memfw --cov-append --cov-report=`. Each shard uploads its coverage data. Added an `always()` schedule-only `coverage-summary` job that downloads, combines, and publishes text/JSON/XML reports. |
| `.github/workflows/ci.yml` | Both new jobs use `continue-on-error: true`; `coverage` is not in `checks.needs`; no `--fail-under`/`--cov-fail-under` was added. Existing required jobs and their blocking semantics are unchanged. |
| `tests/test_ci_pytest_scope.py` | Added `test_nightly_coverage_is_record_only_and_not_part_of_checks` to lock down schedule-only execution, non-blocking behavior, sharding, full scope, append mode, artifact/report flow, and absence of a coverage threshold. |
| `reports/coverage-baseline-0.8.7.md` | This report. |

Implementation diff before adding this report: 240 insertions across `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, and `tests/test_ci_pytest_scope.py`.

Protected paths were not modified by this worker: `CHANGELOG.md`, `README.md`, `README.zh-CN.md`, `docs/ROADMAP.md`, `.github/PULL_REQUEST_TEMPLATE.md`, and `openspec`. No git commit, push, stash, or reset was performed. No uv/pip command was run in `<home>/Documents/memfw`.

## Coverage result

Command (exit code `0`):

```bash
cd <tmp>/memfw-p0-4-coverage-baseline
export COVERAGE_FILE=<tmp>/memfw-p0-4-coverage-artifacts/coverage.data
.venv/bin/python -m coverage combine --keep \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-1 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-2 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-3 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-4 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-5 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-6 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-7 \
  <tmp>/memfw-p0-4-coverage-artifacts/.coverage.shard-8
.venv/bin/python -m coverage report \
  --include='src/memfw/runtime/fleet_compat.py,src/memfw/runtime/runtime.py,src/memfw/cli.py'
.venv/bin/python -m coverage json -o <tmp>/memfw-p0-4-coverage-artifacts/coverage.json
.venv/bin/python -m coverage xml -o <tmp>/memfw-p0-4-coverage-artifacts/coverage.xml
```

Real output from `coverage report`:

```text
Name                                 Stmts   Miss  Cover
--------------------------------------------------------
src/memfw/cli.py                      2188    368    83%
src/memfw/runtime/fleet_compat.py     3921    563    86%
src/memfw/runtime/runtime.py          1930    191    90%
--------------------------------------------------------
TOTAL                                8039   1122    86%
```

JSON precision:

| Module | Statements | Covered | Missing | Coverage |
|---|---:|---:|---:|---:|
| `src/memfw/runtime/fleet_compat.py` | 3,921 | 3,358 | 563 | 85.64% |
| `src/memfw/runtime/runtime.py` | 1,930 | 1,739 | 191 | 90.10% |
| `src/memfw/cli.py` | 2,188 | 1,820 | 368 | 83.18% |
| **Three-module total** | **8,039** | **6,917** | **1,122** | **86.04%** |

For context, the full `src/memfw` report contains 81,616 statements, 8,442 missing, and 89.66% coverage (displayed as 90%). The three requested modules are the table above, not an estimate.

## Test execution and exit codes

### Static checks

| Command | Result |
|---|---|
| `<tmp>/memfw-p0-4-coverage-baseline/.venv/bin/python -m pytest -q tests/test_ci_pytest_scope.py` | `53 passed`; exit `0` |
| `<tmp>/memfw-p0-4-coverage-baseline/.venv/bin/ruff check tests/test_ci_pytest_scope.py` | exit `0` |
| `git diff --check` | exit `0` |
| `uvx --from 'uv==0.13.3' uv sync --frozen --dry-run --extra dev --python 3.11` | exit `0`; lock accepted with `revision = 5` |
| `actionlint` | Not run; binary is not installed. |

### Coverage shards

The following command shape was run concurrently for `i=1..8`; each shard wrote its own log, exit-code file, pytest report, and `.coverage.shard-$i`:

```bash
base=<tmp>/memfw-p0-4-coverage-baseline
art=<tmp>/memfw-p0-4-coverage-artifacts
for i in 1 2 3 4 5 6 7 8; do
  (
    for name in $(env | cut -d= -f1 | grep '^SA_'); do unset "$name"; done
    cd "$base" || exit 125
    export COVERAGE_FILE="$art/.coverage.shard-$i"
    export PYTEST_ADDOPTS="--cov=src/memfw --cov-append --cov-report="
    "$base/.venv/bin/python" .github/scripts/run-pytest.py \
      --scope full --shard "$i/8" \
      --durations-file .github/test-durations.json \
      --report-dir "$art/pytest-report-$i" \
      --record-dir "$art/latency-records-$i" \
      > "$art/shard-$i.log" 2>&1
    echo $? > "$art/shard-$i.exit"
  ) &
done
wait
```

| Shard | Exit | Pytest summary |
|---:|---:|---|
| 1 | 0 | 1,331 passed, 8 skipped, 5 xfailed, 2 xpassed (includes 11 isolated/record-only nodes) |
| 2 | 1 | 2,113 passed, 2 skipped, 1 failed, 9 deselected |
| 3 | 1 | 2,342 passed, 11 skipped, 33 failed, 1 xfailed, 3 xpassed |
| 4 | 0 | 3,029 passed, 3 skipped, 5 xfailed, 7 xpassed |
| 5 | 0 | 2,918 passed, 4 skipped, 2 deselected |
| 6 | 0 | 2,858 passed, 8 skipped, 1 xfailed |
| 7 | 0 | 3,072 passed, 10 skipped, 6 xfailed |
| 8 | 1 | 5,734 passed, 34 skipped, 2 failed, 11 xfailed, 3 xpassed |

Original 8-shard totals: 23,397 passed, 36 failed, 80 skipped, 29 xfailed, 15 xpassed; 11 collected tests were deselected because the runner executes them as isolated nodes. This was not a single all-green full-suite run.

### Failure reruns

All 36 original failures were accounted for by targeted reruns:

| Rerun | Environment | Result |
|---|---|---|
| `tests/acceptance/conversations_v3/test_conversations_v3.py` and `tests/acceptance/searchable_memory/test_searchable_memory.py` | Worktree venv first on `PATH`; host user bins excluded; coverage appended to shard 3 | `120 passed, 1 xfailed, 3 xpassed`; exit `0` |
| `tests/test_m3_optional_cli_parity.py::test_m3_b3_real_check_jsonschema_parity` and `...::test_m3_b3_real_precommit_4_7_0_parity` | Same sanitized `PATH`; coverage appended to shard 8 | `2 skipped`; exit `0` |
| `tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py::test_the_4k_section_latency_gate[remote-default-native]` | Sanitized `PATH`, run alone, coverage disabled | `1 passed in 59.86s`; exit `0` |

The shard-3 failures were caused by the host `<home>/.local/bin/memfw` being selected by acceptance subprocesses. The shard-8 failures were caused by a host `pre-commit` being visible without its optional `check-jsonschema` companion. The shard-2 failure was the existing latency gate under coverage and parallel load: `delta_p95=209.0 ms` versus the `150 ms` limit, with load1 `14.74 -> 13.90`; the same node passed when rerun alone without coverage.

Coverage data includes the sanitized shard-3 and shard-8 reruns. The shard-2 rerun intentionally had coverage disabled, so its coverage contribution remains the one from the original shard-2 run.

## Not done

- No GitHub Actions nightly run was triggered; the workflow commands were exercised locally, not on GitHub-hosted runners.
- No coverage threshold or required coverage status was added.
- No branch coverage, differential coverage, or per-test coverage was produced.
- No changes were made to the three measured source modules.
- No full lint/typecheck suite was run for this task; only the targeted Python lint and static tests listed above were run.
- No protected document was edited, and no git commit/push/stash/reset was performed.
