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
| Fleet explore of a disappeared file | remote clearance drops the hit when history or the hybrid-index frontmatter is not admitted (`local-private`, or no readable copy). An admitted public or shared copy keeps the old row and `source_error`, and the label is not wider than the recovered level (`shared` is not rewritten to `public`) | The disappeared-file leak. `test_memory_explore_live_read_failure_keeps_result_and_emits_source_error` stays: its public file is removed during search and history has no Markdown yet, so the index frontmatter (`privacy: public`) is what keeps the row. |
| Handoff JSON with the privacy switch on | a remote clearance also replaces a withheld body that `build_pack` already trimmed (`…` at 1024 or 2048 bytes), longest body first, including a quote inside an admitted `memories` entry | The pack must not keep a local-private prefix and then label itself `public`. Switch off still returns the same object with no new keys and no scrub. |
| `memfw okf export --clearance public,shared` and `memfw project obsidian` | an empty privacy string is withheld (legacy `local-private`). Switch off still exports it, matching `normalize_privacy("")` → public. The strings `none` and `null` are not missing-like: sensitivity `shared` still stamps them `shared` | The export entrances named in the privacy spec. `normalize_privacy` itself is unchanged. |
| `tests/acceptance/catalog/test_catalog_privacy_hold123.py` public Obsidian and OKF boards | `g2-empty` (`privacy: ""`) leaves the public id set and must not appear. The QMD `projection export` in the same file still exports it (`G2_PUBLIC`) | Those two exits use the unified reader. The QMD classifier is unchanged. |
| `tests/test_gemini_070_privacy_export.py` OKF full clearance | `m-ws-field` (`privacy: "   "`) is admitted as `local-private`. The same id stays out of the Obsidian full-clearance board because `privacy_class()` adds an `unknown` floor | Whitespace is missing-like on the OKF admit path. The Obsidian extra floor is stricter and was already withholding the id. |
| `tests/test_gemini_070_privacy_export.py` empty privacy plus `sensitivity: shared` | the `public,shared` bundle omits the file; a clearance that includes `local-private` writes it stamped `local-private` | Shared sensitivity must not loosen a missing-like field. `none` / `null` keep the old shared stamp. |
| `tests/docs_leak_allowlist.json` | `CHANGELOG.md` tailnet line 498 → 541 → 556; `tests/test_dream_skills.py` home-path lines 487 → 489 and 534 → 536. Same hashes | The 0.8.3 section and two skill-privacy lines shifted the hits. The review-round notes moved the tailnet line again. The rules were not removed. |
| Compacted DELETE summaries | `details.content_hash` is kept. After `compact_log`, a missing sidecar still blocks `add --apply` | The DELETE event stays the truth once it leaves the live tail. |
| `memfw projection export --skip-privacy local-private` and off-host export | a missing key (default legacy `local-private`), `privacy: ""`, and other malformed values are not written, including when a tag tightens that field to `unknown`. A previous generation built with the switch off is not re-certified by the no-change fast path. `tests/test_projection.py` skip count for the synthetic vault is the whole previously projected set. `tests/test_gemini3_070_projection_export_privacy.py` no longer admits off-host `pub-normal` (`privacy: ""`); shared and explicit public still go out. With `MEMFW_CATALOG_ADMIT_QMD=1`, `filter_decision` on a resolve payload drops that same missing key for clearance `public,shared` and keeps it when `local-private` is included (`tests/test_privacy_missing_unified.py`). A non-ok join in that payload carries `admission_unified_level: null` and no level. `{none, local-private}` expands `none` to `public` and `shared`, so a missing key whose legacy default is public or shared stays; `{none}` alone stays on the catalogue verdict. Off-host still drops a stamped `local-private` | Those bodies used to leave as the legacy public class. Switch off does not bind this skip. The catalogue `admit()` API still treats an absent field as public. |
| Handoff pack privacy | a withheld body shorter than 8 stripped characters forces `privacy: local-private` | The scrub floor cannot mask it. Longer withheld bodies are still replaced with `[withheld]`. |
| `candidate-apply` with `write.tombstone_check: false` | a candidate whose frontmatter says `tombstoned: true` is applied. `is_tombstoned` does not read a broken sidecar | Rollback of the write switch. The flag is honored again when the switch is on. |
| Conversation worker | a verbatim copy of a deleted body is not staged. A short claim that passes verify-first is staged and marked `tombstoned` when the hash matches | The worker no longer bypasses verify-first. The mark is applied by dream staging. |
