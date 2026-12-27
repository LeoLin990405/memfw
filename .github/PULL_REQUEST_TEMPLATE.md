<!-- Pull request description template. -->
<!-- Replace the guidance in angle brackets. -->

## What this pull request solves

Answer all five questions, or link an OpenSpec design note that answers them.

1. **Problem.** What goes wrong today, and what happens if this is not changed.
2. **Options.** The other ways to solve it, and why this one was chosen.
3. **Data flow and state.** The steps a request and its data go through, and
   where state is stored.
4. **Failure.** Where it can fail, how that is noticed, and how to recover or
   stop.
5. **Tests.** Which tests verify the change, what they prove, and what they do
   not prove.

A change with its own design note answers the same five questions in
`openspec/changes/<change-id>/design.md`; link it here instead of repeating it.

## Checks

- [ ] `CHANGELOG.md`: an entry under `Unreleased`, or "no user-visible change".
- [ ] `docs/`: updated when behaviour, an interface or a default changes.
- [ ] OpenSpec change under `openspec/changes/` for a behaviour change.
- [ ] No version number in the title: the release pull request bumps it
      in a dedicated release commit. **New convention proposed by this
      template, not an existing documented repository rule.**
- [ ] A new switch is off by default, and the closed-state reply is byte-identical.
      Base ref compared against: <ref, or name the other evidence>. The two
      base-ref byte comparisons in `tests/test_mcp_split.py` are skipped unless
      `MEMFW_ARCH_BASE_REF` is set, so a G4 pass without it is not evidence.
- [ ] Timing tests carry `load_sensitive` when they cannot tell red from green
      on a loaded host.
- [ ] No personal path, host name or credential in the diff, checked by hand.
      `tests/test_docs_leak_scan.py` catches only known patterns (some path
      prefixes, one domain suffix, private IPv4 ranges, some credential
      prefixes); it does not recognise bare host names or other paths.

### Frozen acceptance suites

Did this pull request change a file under `tests/acceptance/<suite>/` that has a
`MANIFEST.sha256`?

- [ ] No.
- [ ] Yes: name the suite and the files, say why the suite had to change, and
      confirm `python3 scripts/memfw-spec-trace --check-manifest` passes with
      the manifest updated in this same pull request.

## Review record

**New convention proposed by this template, not yet an established repository
process:** reviews are files, not comments. Each reviewer adds one under
`reports/reviews/<stage>/<change-id>-<reviewer>.md` with its verdict
(`APPROVE`, `REQUEST_CHANGES`) and findings graded `P0` to `P2`. The pull
request merges when every record is `APPROVE` and no `P0` or `P1` is open.
The reviewer is not the author. `reports/reviews/` does not yet exist in the
repository; create it only when this convention is adopted.

- [ ] Review record(s): <paths, or "pending">
- [ ] Open `P0` / `P1`: <none, or list>
- [ ] `P2` items: each one is fixed here or named in the task it is deferred to.

## Verification

Gates run on this exact commit, with the worktree's own `.venv/bin` first on
`PATH`. Paste the command and its exit code for each; write "not run" for the
ones you skipped.

| Gate | Command | Exit code |
|---|---|---|
| G1 | `python3 scripts/memfw-spec-trace --check-manifest --out /tmp/spec-trace.json` | |
| G2 | `ruff check src/memfw tests packages/adapters packages/memfw-pipeline packages/memfw-wiki-gate` | |
| G2 | `mypy src && mypy packages/memfw-pipeline/src && mypy packages/memfw-wiki-gate/src` | |
| G3 | `python -m pytest -q` | |
| G4 | `python -m pytest tests/test_mcp_split.py tests/test_architecture_layers.py -q` | |

Test totals (passed / failed / skipped) and the commit's `main` or pull-request
CI run: <fill in>
