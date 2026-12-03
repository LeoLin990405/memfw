# OKF projection (`memfw okf`)

`memfw` exports, validates, lints, normalizes, and imports [Open Knowledge Format (OKF)](https://github.com/open-knowledge-format/open-knowledge-format) bundles.

- **Target specification**: OKF **v0.3** (`SPEC.md`), pinned to commit `527e81aff55992be21507e97004286789126f88c` (the upstream repository has no tags or releases).
- **Backward compatibility**: `memfw okf export` defaults to `okf_version="0.2"` for existing callers and supports `--okf-version 0.3` for full `okf-profile-v1` bundles; `validate` and `import` accept both `0.2` and `0.3`.

**The OKF bundle is a derived, rebuildable projection.** Markdown in the memfw vault remains the authority; deleting or regenerating the bundle never changes memory.

The core wheel ships the catalog admission implementation used by OKF.
It uses the standalone catalog contract package when that package is installed.

## Usage

```sh
# Export (v0.2 default, or OKF v0.3 profile)
memfw okf export ./okf-bundle --root ./demo-vault --force
memfw okf export ./okf-v03-bundle --root ./demo-vault --okf-version 0.3 \
  --title "Demo Bundle" --description "Derived OKF v0.3 projection."
# Omit --license for private exports; pass --license Apache-2.0 for public bundles.

memfw okf validate ./okf-v03-bundle
memfw okf lint ./okf-v03-bundle
memfw okf normalize ./raw-notes --out ./normalized-notes --json
```

## Export (`memfw okf export`)

`export` writes one concept per memory, with:

| memfw | OKF v0.2 | OKF v0.3 (`okf-profile-v1`) |
|---|---|---|
| memory id / title | concept id / `title` | concept id / `title`, `x-memfw-id` |
| tag `type:<value>` | `type` (fallback: `Memory`) | §3 vocabulary `type` (fallback: `unclassified` + `status: draft`) |
| first body line / summary | `description` | `description` |
| tags | `tags` | `tags` (omitted when empty) |
| memory id | `resource: urn:memfw:<id>` | `resource: urn:memfw:<id>` |
| source / provenance | `sources`, `generated` | `sources`, `generated: {by, at}` (with offset) |
| timestamps & privacy | `memfw` envelope | `x-memfw-created`, `x-memfw-updated` (with offset), `x-memfw-privacy`, `x-memfw-class` |

- **v0.3 root `index.md` (§7)**: declares `okf_version`, `title`, `description`, and optional `license` (omitted for private exports). All links use paths relative to the containing file's directory without a leading `/` (OKF v0.3 §6).
- **v0.3 wikilink conversion (§5)**: `[[wikilinks]]` outside code blocks/inline code that resolve uniquely to a bundle concept become `[text](relative/path.md)`. Unresolved or ambiguous wikilinks remain verbatim plain text and are counted under `wikilinks.{resolved,unresolved,ambiguous}` in both `manifest.json` and the CLI JSON output.

## Lint (`memfw okf lint`)

Checks a bundle directory or explicit list of files against `okf-profile-v1`:

- **Exit codes**: `0` (no errors; warnings allowed), `1` (one or more errors), `2` (usage error, unreadable input, or symlink refusal).
- **Zero content in reports**: JSON output (`ok`, `files_checked`, `errors`, `warnings`, `error_counts`, `warning_counts`) contains only bundle-relative POSIX IDs and closed diagnostic codes — never file bodies, titles, or absolute host paths.
- **Bundle root**: directory lint and validate require a root `index.md`.
  Version 0.3 requires non-empty title and description. A legacy v0.2 root
  needs only its version. Declared versions in the manifest and index must
  agree. Explicit file-list lint checks the requested files.
- **Reserved & ignored files**: concept lint skips root index metadata, log,
  manifest, dot-files, and patterns in `x-memfw-lint-ignore`.
  Unignored non-Markdown files or concepts without frontmatter fail with
  `okf_no_frontmatter`.
- **Errors**: `okf_no_frontmatter`, `okf_no_type`, `okf_type_unknown`, `okf_title_missing`, `okf_description_missing`, `okf_status_invalid`, `okf_key_conflict:<k>`, `okf_datetime_no_offset:<k>`, `okf_reserved_prefix:<k>`, `okf_generated_missing`.
- **Warnings**: `okf_status_unmapped`, `okf_tags_missing`, `okf_wikilink_only`, `okf_unprefixed_memfw_key:<k>`, `okf_superseded_by_missing`.

## Normalize (`memfw okf normalize`)

Normalizes frontmatter to `okf-profile-v1`:

- Prefixes §2.2 memfw keys (`x-memfw-*`), preserves §2.3 domain keys verbatim, drops empty/null/empty-list values (§2.1), and refuses illegal `x-memfw-*` domain keys or conflicting prefixed/unprefixed keys.
- Maps §3 types (writing `type: unclassified` + `status: draft` when undecidable, never guessing; `canonical` as type becomes `status: stable`).
- Maps §4 statuses to `draft | stable | deprecated`, preserving the verbatim pre-normalization value in `x-memfw-status-original` and recording `x-memfw-progress` for progress-like statuses (`read` / `unread`).
- **Migration draft**: normalizing a bundle or a single concept creates or
  repairs the v0.3 root index, preserves existing navigation, and updates the
  version in an existing manifest. A successful draft passes
  `memfw okf validate`. Review the warnings and run bundle lint before
  integrating the draft.
- **Never overwrites originals**: writes normalized files and a reversible `normalize.diff` unified diff to a distinct `--out` directory (or a new sibling `.normalized` directory under `--apply`), refusing any overlapping output path.

## Import (`memfw okf import`)

`memfw okf import` is an Ingestor: it turns an OKF v0.2 or v0.3 bundle into **staged candidates** under `<vault>/_candidates/remember/` and never writes the authoritative vault. A human applies each candidate with `memfw candidate-apply`.

```sh
memfw okf import ./okf-bundle --root ./vault            # dry run (default): report only
memfw okf import ./okf-bundle --root ./vault --apply    # stage candidates
memfw okf import ./okf-bundle --root ./vault --json     # full report as JSON
```

- Supports both `x-memfw-*` (v0.3) and legacy `memfw.*` (v0.2) metadata, treats empty values/nulls/empty lists as absent (§2.1), validates timezone offsets on `x-memfw-created`/`x-memfw-updated`, and formats `okf_import.bundle_key` as `okf:<hex8>:<hex8>` to avoid secret-scanner false positives while keeping legacy bare 16-hex compatibility via `normalize_bundle_key`.
- An explicit v0.3 declaration triggers the same root index checks as
  directory lint and validate. Undeclared legacy bundles can still be imported
  with root index warnings.
- Explicitly empty privacy or sensitivity can force `local-private`. Review
  older staged candidates before applying them. Reimport reports
  `classification_changed` if a pending candidate has a different classification
  or its classification cannot be verified. The existing file stays in place
  for human review. Resolve or reject that candidate before staging again.
- Security: reads bundles once through `dir_fd` + `O_NOFOLLOW`, refuses symlinks leaving the bundle, symlinked concepts/manifests, non-regular files, oversized files, invalid UTF-8, and YAML anchors/aliases.

## Scope

This is a generic projection: no host, SSH, or external search assumptions. Application-specific enrichment belongs in the adapter or exporter that consumes memfw.
