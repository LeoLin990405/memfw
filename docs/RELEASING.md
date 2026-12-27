# Releasing memfw

One release is one version, one tag and one GitHub Release, cut by a person. CI
never tags, publishes or creates a Release; a tag push only re-runs the suite.

## 1. Release pull request

From a `main` commit whose `checks` run is green, open one pull request that:

- moves the finished entries from `## [Unreleased]` into a new heading
  `## [X.Y.Z] — YYYY-MM-DD` at the top of `CHANGELOG.md`, leaving the
  `[Unreleased]` heading in place at the end of the file;
- sets the version everywhere it lives: `pyproject.toml`,
  `src/memfw/__init__.py` (`__version__`; the MCP `serverInfo.version` follows
  it), `uv.lock` (the `memfw` package's `version`), the two tests that assert
  `serverInfo.version` (`tests/test_mcp_vault_yaml_snapshot.py` and
  `tests/test_wire_fleet_notes_gateway.py`), and the release tables in
  `README.md` and `README.zh-CN.md`;
- moves the one allowlisted `CHANGELOG.md` entry in
  `tests/docs_leak_allowlist.json`: inserting a heading at the top shifts the
  line it pins (the 0.8.6 bump, `2daf910b`, changed exactly that `line`).

## 2. Gates

The commands are the ones in `.github/workflows/ci.yml`; when they change there,
change them here too. Run them in an isolated worktree with its own environment,
never in the main clone:

```sh
ruff check src/memfw tests packages/adapters packages/memfw-pipeline packages/memfw-wiki-gate
mypy src && mypy packages/memfw-pipeline/src && mypy packages/memfw-wiki-gate/src
python .github/scripts/run-pytest.py --scope full
python3 scripts/memfw-spec-trace --check-manifest --out /tmp/spec-trace.json
```

Then wait for the pull request's `checks` job and for the `checks` run of the
merge commit on `main`. A red run means: do not tag. Fix forward and release a
later commit. A tag is never placed on a commit whose `main` run failed.

### v0.8.7 sync gate (C1)

C1 blocks release. The `checks` job reads the existing shard reports in both
scopes. All 147 evidence cases and 79 script cases must run once and pass.
Review changes to these counts with the tests. A skip (including xfail) blocks
C1 even when pytest exits zero. Check for `rsync`, `/usr/bin/python3` and a
non-root test user before diagnosing a regression.

To reproduce only C1, use a fresh report directory and require both exits to
be zero. The tests use a synthetic offline host. Deployment and observation
of a production sync are separate steps.

```sh
reports=$(mktemp -d) &&
  env -u SA_MEMFW_VAULT python -m pytest -q -o junit_family=xunit1 \
    --junitxml="$reports/junit-rest.xml" \
    tests/test_fleet_vault_sync_evidence.py tests/test_fleet_vault_sync_script.py &&
  python .github/scripts/check-shards.py --c1-only --reports "$reports"
```

## 3. Tag

Tag the merge commit on `main` and push only the tag:

```sh
git tag -a vX.Y.Z -m "MemFW vX.Y.Z" <merge-commit>
git push origin vX.Y.Z
```

The tag push runs CI again in the full scope (`PYTEST_SCOPE=full`). Wait for
that run's `checks` to be green before publishing anything.

## 4. Check the tag against the CHANGELOG

Run on the commit that is about to be tagged, or was:

```sh
v=X.Y.Z
grep -c "^## \[$v\] — " CHANGELOG.md                    # prints 1
grep -n '^version = "' pyproject.toml                  # the same version
for t in $(git tag -l 'v[0-9]*'); do                   # every tag has a section
  grep -q "^## \[${t#v}\] — " CHANGELOG.md || echo "no CHANGELOG section for $t"
done
```

The loop prints nothing when every tag has its section. It does not ask the
reverse: a section without a tag is allowed (see “Do not backfill”).

## 5. GitHub Release

The Release body is the CHANGELOG section of that version, unchanged, read from
the tagged commit so that later edits on `main` cannot change what was released:

```sh
v=X.Y.Z
git show "v$v:CHANGELOG.md" \
  | awk -v s="## [$v] " 'index($0, s) == 1 {p = 1; next} p && /^## \[/ {exit} p' \
  | sed '1{/^$/d;}' > release-body.md
gh release create "v$v" --verify-tag --title "MemFW v$v" --notes-file release-body.md
```

`--verify-tag` makes the command fail when the tag is not on the remote, so a
Release can never create a tag by accident. Do not pass `--generate-notes` and
do not write a summary by hand. The Release bodies checked so far (`v0.8.2` to
`v0.8.7`) are summaries, not the CHANGELOG text; this rule holds from the next
release on.

## Do not backfill

A version that has a CHANGELOG section and no tag stays that way unless the
maintainer decides otherwise in an issue or pull request. Today those are
`0.8.4` and `0.8.5` (first shipped in `v0.8.6`) and `0.5.1` (on `main` as
`6a70e62d`). Backfilling is never part of a documentation or clean-up change: a
backdated tag asserts a release that did not happen and names a commit that no
release run of CI covered. Existing tags are never moved or deleted to make
history look tidy.

Other deviations on record, to be left alone for the same reason:

- `v0.8.7` was pushed seconds after its `main` push run started. That run
  (`50635165852`) failed and the tag's own run (`50635176827`) succeeded; what
  to do about it is tracked in the roadmap (P0-1).
- The tag run of `v0.8.3` failed.
- `v0.1.1` points at a commit whose `pyproject.toml` still says `0.1.0`.
