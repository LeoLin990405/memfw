# Frozen acceptance suite audit: 0.8.4 and 0.8.5

Record of task P0-6, written on 2026-12-20. The historical audit baseline is
`5eeb0d6b` (v0.8.7); the follow-up check ran at `d7a7b449`, whose changes from
`5eeb0d6b` did not touch `tests/acceptance/`. This revision fixes the historical
claims to `5eeb0d6b` and records the three later suite commits through
`5f225bcc`. The original audit was read-only: its statements were checked with
`git show`, `git diff`, `git log` and `shasum -a 256`, and the CI job conclusions
with the GitHub API. Nothing in a suite directory was changed.

## 1. What the manifest check does

`python3 scripts/memfw-spec-trace --check-manifest` reads every
`tests/acceptance/*/MANIFEST.sha256` (25 suites at `5eeb0d6b`). Each line is
`<sha256>  <relative path>`. It hashes the listed file's bytes and reports:

- `modified`: a listed file's hash differs, or a manifest line is malformed;
- `missing`: a listed file cannot be read;
- `unlisted`: a `conftest.py` or `test_*.py` under the suite is not in the
  manifest.

It exits 1 when any of the three is non-empty. Helper modules and READMEs are
checked only when the suite's manifest lists them; the check does not require
them to be listed. CI runs it as the first `run:` step of the
`standalone-wheels` job, and `checks` needs that job.

## 2. PR #138 and `add-native-hooks` (v0.8.5, `130dbe32`)

- `130dbe32` is a squash merge with one parent, `5cbd58b0`. The commit the
  third-party review looked at, `be7d1d53`, has the same parent and is not an
  ancestor of `main`.
- `git diff --stat 5cbd58b0 130dbe32 -- tests/acceptance/add-native-hooks/`:
  two files, `anh_support.py` (+3/-1) and `MANIFEST.sha256` (+1/-1).
- The change to `anh_support.py` adds one approved command row:

  ```python
  OTHER_APPROVED_ROWS = (re.compile(r"^│ working\s"), re.compile(r"^│ wiki\s"))
  ```

  `help_difference_is_allowed` (`anh_support.py:985-1007`) uses it to ignore
  single inserted rows that match an approved pattern, and then requires that
  the `hook` row is the only difference left. The new `memfw wiki` sub-app adds
  the `wiki` row, which the recorded baseline does not have. As long as that
  baseline stays as recorded, the T0 test
  `test_t0_golden_closed_state.py::test_help_text_gains_exactly_one_line`
  (`:152-168`) refuses the listing without this change, because it compares the
  real `--help` output with the baseline.
- `test_t6_device_selfcheck.py` does not depend on the `wiki` row. It compares
  two real `--help` runs with each other (`:818-824`) and checks the rule itself
  on invented help texts that contain no `wiki` row (`:829-988`).
- No `test_*.py` in the suite changed and no test was added.
- The manifest was updated in the same commit: the `anh_support.py` line went
  from `e01c2981…` (the hash at `5cbd58b0`) to `b2ba63df…`, which is the
  hash of the file at `130dbe32`, at `be7d1d53` and at `5eeb0d6b`.
- `git diff be7d1d53 130dbe32 -- tests/acceptance/add-native-hooks/` is empty:
  the ten files changed after the review contain no suite file.
- Precedent: `8023e096` (v0.8.2) made the same one-row extension for the
  `working` row and updated the manifest with it.

Finding: the edit is the smallest change that keeps a frozen suite truthful
about a new command group, and the manifest matches. What was missing is the
record: the PR description does not mention the suite.

## 3. Every commit since v0.8.3 that touched a suite directory

| Commit | PR | Change inside `tests/acceptance/` | Manifest in the same commit |
|---|---|---|---|
| `930dae83` | #136 | `risk_matrix/test_r2.py`: removed the `xfail(strict=True)` mark and its import | No |
| `5cbd58b0` | #137 | `risk_matrix/MANIFEST.sha256`: the `test_r2.py` line | Yes (repairs the row above) |
| `130dbe32` | #138 | `add-native-hooks/anh_support.py` and its manifest line | Yes |

`git show --stat <sha> -- tests/acceptance/` is empty for #139 (`19b3eadc`),
#140 (`2daf910b`) and #141 (`5eeb0d6b`).

The #136 gap in detail:

- At `930dae83` the manifest listed `test_r2.py` as `1db8f5ad…`, the hash of
  the file at the parent `7d8a22de`. The file at `930dae83` hashes to
  `f6e3bd2f…`.
- The check would have reported `modified` and exited 1 there. It did not run:
  `ci.yml` at `930dae83` has no `memfw-spec-trace` step, and `checks` needed
  only `[lint, pytest]`. The push run `50501131419` and the nightly run
  `50502269246` both have `standalone-wheels: success`.
- #137 added the check to `standalone-wheels`, made `checks` need that job,
  and updated the row. The manifest matches at `5cbd58b0`.

## 4. `fix-cjk-short-term-scoring` (the latency gate suite)

Its manifest was written and revised by six commits on 2026-12-08 and
2026-12-09 (`07f67105`, `70216963`, `baf22839`, `db67e2c9`, `c88efd8a`,
`314b9cc6`), all ancestors of the #130 merge and all before v0.8.2.
`git log v0.8.3..5eeb0d6b -- tests/acceptance/fix-cjk-short-term-scoring/` is
empty. The latency gate that failed on `main` (run `50635165852`) therefore
ran the suite as frozen at the v0.8.7 tag. This is a historical finding, not a
claim about `5f225bcc`: `3bde9c3f`, `13a0919c` and `d5a63e0f` later changed
`test_latency_gate.py`, `README.md` and `MANIFEST.sha256` in this suite.

## 5. State at `5eeb0d6b`

- 25 manifests, 291 lines, all well-formed; `shasum -a 256 -c` passes for
  every line; no unlisted `conftest.py` or `test_*.py`.
- The follow-up working tree at `d7a7b449` also had a clean
  `tests/acceptance`; `git diff --stat 5eeb0d6b d7a7b449 -- tests/acceptance/`
  was empty.

## 6. Limits of the manifest check

A helper module that a suite's manifest does not list can change without the
check noticing. 8 of the 25 manifests list a README; helper modules are listed
only where a suite chose to list them. The check is a tamper-evident record
of what it lists, not a proof that a suite is unchanged.

## 7. What this audit did not do

- The initial audit used `shasum -a 256 -c`; a follow-up run of
  `python3 scripts/memfw-spec-trace --check-manifest --out /tmp/p06-spec-trace.json`
  on 2026-12-20 exited 0 and reported empty `modified`, `unlisted`, and
  `missing` lists. The script's manifest logic is at
  `scripts/memfw-spec-trace:275-329, 400-404`.
- It covers commits on `main` only. The internal commits squashed into
  `930dae83`, `5cbd58b0` and `130dbe32` cannot be enumerated from `main`.
