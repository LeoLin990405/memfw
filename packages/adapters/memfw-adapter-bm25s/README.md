# memfw-adapter-bm25s

An in-process `RecallProvider` for the memfw recall coordinator that ranks a
vault's memories with [bm25s](https://github.com/xhluca/bm25s) (BM25, numpy
backend). Chinese text is segmented with jieba, as memfw's own FTS does. It
returns memory ids and scores only, never text. Import it as
`memfw_adapter_bm25s`.

Licences (re-checked from each project's `LICENSE`): bm25s 0.3.16 is MIT,
jieba 0.42.1 is MIT, PyYAML 6.0.3 is MIT, numpy is BSD-3-Clause. This package itself is
Apache-2.0, like memfw. It depends on `memfw-ports` for the port contract and
the stdlib vault reader, and on nothing else of memfw; memfw never imports it.

It is off until `vault.yaml` names it:

```yaml
runtime:
  recall:
    adapters:
      - factory: "memfw_adapter_bm25s:factory"
        options: {clearance: "public,shared"}
```

Only memories whose privacy level is in `clearance` (default `public,shared`)
are indexed. The index is built on demand outside the vault, under
`~/.local/share/memfw/adapters/bm25s/<vault key>/` (0700, hashed tokens, no
corpus). `memfw-adapter-bm25s build --vault PATH` builds it ahead of the
first search. See `docs/adapter-bm25s.md` in the memfw repository.

## Incremental refresh

The default `mmap: true` retries a failed disk load without mapping. Set
`mmap: false` or pass `--no-mmap` to disable it. Format 3 rebuilds older
projections once. On a changed fingerprint the adapter rechecks Markdown
admission and compares tenant and text digests with the static rows. It
segments only the differences and scores them in a separate BM25 model.
Each layer uses its own document frequencies, so scores can change after
compaction. Tenant filtering and masking precede the combined top-k cut.

A new generation reuses the immutable matrix via hard links when available.
`delta.json` holds hashed rows and tombstones. `docs.json` lists physical
ids including masked rows so default-location cascade and residue scans
can find them. Masking does not physically erase the base. Above
`delta_threshold: 128` distinct changed or removed ids, refresh rebuilds from
Markdown. Use `--delta-threshold N` for the CLI. Stop writers before removing
a damaged index directory. The next search recreates it.

## Optional path candidates

`include_cards` and `include_wiki` default to false. The CLI equivalents are
`--include-cards` and `--include-wiki`. Only direct Markdown children of
`knowledge/cards/` and `wiki/` are eligible. Supply an exact string tenant
and an admitted privacy level. Native cards may inherit these from a nonempty
list of admitted memory source refs with a single tenant. Missing, mixed or
unsupported sources exclude a document. Wiki pages require explicit privacy
and either `status: approved` or boolean `approved: true`. Conflicting approval
fields exclude the page. The provider emits relative path candidates. Consumers
need a path resolver for these directories. The core default path resolver
only resolves memory files.
