# Golden notes for fix-privacy-fail-closed-and-lineage

No checked-in golden file was re-recorded. `git diff --stat` against
`afb90a5591f7ef435233fb28c2bace9459efbbe3` does not touch `tests/fixtures/`,
`tests/acceptance/relax_fts/_relaxfts_fixture_golden.py`, or the readonly
service byte goldens.

## Both switches off

`privacy.missing_default_unified: false` and `write.tombstone_check: false`
(real booleans). Unit tests assert the new fields are absent:

- lesson `new_memory` has no `privacy` key (`tests/test_privacy_lineage_inherit.py`)
- handoff JSON has no `privacy` or `memories` key, and a private body stays in the pack text
- DELETE event details have no `content_hash`, and `memfw add --apply` of the same body succeeds (`tests/test_content_tombstone.py`)
- `render_skill(..., privacy=None)` frontmatter stays `name` and `description` only

`normalize_privacy` and `recall.policy.classify_privacy` are unchanged, so catalog admission and strict-recall class labels stay on the baseline path. `index/read_path.py` is unchanged.

## Expected difference even with both switches off

`memfw privacy --help` lists the new `audit` subcommand. The command is read-only and is not an MCP tool. No test golden snapshots `privacy --help`. The MCP tool list is unchanged.

## Switch on (the default): assertions that moved, and why

| Surface | What changed | Why |
| --- | --- | --- |
| `tests/test_dream_skills.py` frontmatter keys | `{name, description}` became `{name, description, privacy: local-private}` | Sessions have no privacy field. The skill draft fails closed. `render_skill` without `privacy` is still the old bytes. |
| DELETE `details` | gains `content_hash` | The tombstone truth. No fixture file stored the old details object. |
| lesson `new_memory`, experience payload, skill `SKILL.md`, handoff JSON | gain `privacy` (handoff also gains `memories`) | Inheritance. Absent when the privacy switch is off. |
| Fleet explore of a disappeared file | remote clearance drops the hit when history or the hybrid-index frontmatter is not admitted (`local-private`, or no readable copy). An admitted public or shared copy keeps the old row and `source_error` | The disappeared-file leak. `test_memory_explore_live_read_failure_keeps_result_and_emits_source_error` stays: its public file is removed during search and history has no Markdown yet, so the index frontmatter (`privacy: public`) is what keeps the row. |
| Handoff JSON with the privacy switch on | a remote clearance also replaces a withheld body that `build_pack` already trimmed (`…` at 1024 or 2048 bytes), longest body first, including a quote inside an admitted `memories` entry | The pack must not keep a local-private prefix and then label itself `public`. Switch off still returns the same object with no new keys and no scrub. |
| `memfw okf export --clearance public,shared` and `memfw project obsidian` | an empty privacy string is withheld (legacy `local-private`). Switch off still exports it, matching `normalize_privacy("")` → public | The export entrances named in the privacy spec. `normalize_privacy` itself is unchanged. |
| Compacted DELETE summaries | `details.content_hash` is kept. After `compact_log`, a missing sidecar still blocks `add --apply` | The DELETE event stays the truth once it leaves the live tail. |
