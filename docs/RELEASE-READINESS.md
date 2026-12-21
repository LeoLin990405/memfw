# MemFW release readiness

**Historical record.** This note is the release verification of one past baseline, kept
for reference. It is not the release procedure: [RELEASING.md](RELEASING.md) holds the gates
a release must pass today, and `CHANGELOG.md` says what each version shipped. The measured
numbers below were taken on that baseline and have not been re-run since.

This note records the release verification for the `integrate/w2` baseline at
`4c1760828b1551be1f91768c750fb2e396c95dfb`, plus the documentation-only changes
on `docs/v1-release-sync`.

## Environment and verification

Install the runtime, test tools, and `sqlite-vec` with:

```sh
uv sync --frozen --extra dev
```

The project now has a `test` extra with the same pins as `dev`; CI installs `.[dev]` and does
not use it. Run all checks from the repository root with the
worktree's own environment:

| Check | Command | Measured result |
|---|---|---|
| Readonly service and schema postmortem. The old full-suite headline (622 passed, 0 failed) was not re-run and is withdrawn. | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q tests/test_readonly_service.py tests/test_schema_postmortem.py` | **69 passed, 0 failed**, 3 warnings in 18.32 s |
| Type checking | `.venv/bin/python -m mypy src` | **Passed**: no issues found in 66 source files |
| Linting | `.venv/bin/python -m ruff check src/memfw tests` | **Passed**: all checks passed |

The default test command has no ignore or deselection. Commit `054174c` stubs
`os.getloadavg` for MLX transport cases other than the two explicit load-guard
cases, so the suite no longer depends on a quiet host.

## Known limitations

- With `PYTHONDONTWRITEBYTECODE=1` and a cold bytecode cache, jieba still emits
  a `SyntaxWarning` on import. `tests/test_schema_postmortem.py` ignores that
  warning and fails on any other stderr. The owned run above includes those
  two tests and measured **69 passed, 0 failed**.
- Two tests skip when `reports/day4_baseline_snapshot.zip` is absent. The file
  is a release asset rather than a tracked source file; download and checksum
  instructions are in [`reports/LARGE_FILES.md`](../reports/LARGE_FILES.md).
- `events.state.json` is not keyed (no MAC or signature). Truncating the tail
  of `events.jsonl` while also editing the state file to match is not
  detected. The head/count/`catalog_hash` checks protect against crashes and
  accidental damage, not against deliberate tampering by someone who can
  write the vault.

## Candidate lifecycle

A legacy candidate with a missing or empty `proposal_id` is rejected in both
dry-run and apply modes with `missing_proposal_id`, before any authoritative
write. Re-stage it through `/stage` to obtain the required identity. Commit
`025ee6c` added this fail-closed behavior; the operational details are in
[`docs/v1-integration.md`](v1-integration.md#candidate-staging--write-bridge).

## HTTP contract v2 summary

- Responses carry the contract identifier `memfw-http/2`.
- Read and write credentials are separate. `/search` and `/related` accept
  either token; `/stage` accepts only the write token.
- `/stage` is non-authoritative and writes candidates only under
  `<vault>/_candidates/remember/`.

The contract this section summarizes is `memfw-http/2` (the Conductor planning document
`contract-memfw-http-v2.md`, not published in this repository); the canonical
request/response pairs are under [`tests/fixtures/contract_v2/`](../tests/fixtures/contract_v2/).
This section is only a summary; the contract defines the interface.

The service has since gained `memfw-http/3`, selected with the `MemFW-Contract` request
header (absent, or `memfw-http/2`, selects v2). v3 adds `POST /context` and `POST /forget`;
`/forget` records a deletion-request candidate under `<vault>/_candidates/forget/` and never
deletes anything. Its canonical pairs are under
[`tests/fixtures/contract_v3/`](../tests/fixtures/contract_v3/).
