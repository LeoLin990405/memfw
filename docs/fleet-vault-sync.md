# Fleet vault sync

`scripts/fleet-vault-sync.sh` keeps a local, read-only mirror of an authority's
admitted memories for `memfw-mcp --fleet-compat`. The vault root is fixed:
`scripts/fleet_vault_publish.py` replaces only the derived content (`memories/`,
`concepts/`, `vault.yaml`, the search index). The local event chain (`events.*`,
`.log/`) stays where it is and is never pulled. Keep both files in one directory,
or set `FLEET_SYNC_PUBLISHER`.

## Settings

The script has no default for anything that describes a deployment. It exits 2,
before it touches anything, if one of these is missing. Keep the real values in
the private configuration of the machine (for example the scheduler's job
definition), not in this repository.

| Variable | Value |
|---|---|
| `FLEET_SYNC_VENV` | virtual environment with memfw installed |
| `FLEET_SYNC_VIEW_SRC` | `authority.example:/srv/view/` |
| `FLEET_SYNC_CONCEPTS_SRC` | `authority.example:/srv/authority/concepts/` |
| `FLEET_SYNC_CAND_REMOTE` | `authority.example:/srv/authority/_candidates` |
| `FLEET_SYNC_NOTES_ENDPOINT` | `http://127.0.0.1:<port>/mcp` |

## Exit status

| Code | Meaning | What to do |
|---|---|---|
| 0 | done | |
| 2 | bad argument, or a setting is missing | fix the call |
| 3, 5 | the mirror is empty, or below 90 % of the current memories | check the authority |
| 4 | the index build failed | see the `FAIL` line |
| 10 | history missing, forked, or not verifiable | stop and investigate, see below |
| 11 | not published | the next run recovers; look at the `FAIL` line if it repeats |
| 12 | the vault lock was not acquired in time | the next run repeats it |
| 13 | published, but the follow-up failed | the next run repeats it |
| 20 | an `rsync` or `ssh` call failed; the line names the call and its own status | check the connection |

`rsync` has its own 10 to 13. They are always reported as 20, so 10 to 13 keep
the meaning above.

After exit 10, do not delete `checkpoint.json`, `sync-start.json` or
`journal.json` in `fleet-vault-sync-state/` to make the sync run again. They are
the evidence that events existed; without them any valid chain is accepted, an
empty one included. Copy the vault and the state directory first, then find out
what replaced the chain.

## Acceptance of a deployment

**Use a baseline with events.** The check is that the chain from before the sync
is a prefix of the chain after it. A baseline of 0 events is a prefix of every
chain, so a run that starts from 0 passes even if the sync resets the history.

1. Run the installed script once, so that the vault exists.
2. Let at least one event be committed, for example by a search through
   `memfw-mcp`.
3. Run `fleet-vault-sync.sh --require-nonzero`. It exits 10, before it pulls
   anything, if there is no vault or no event in it.
4. Check that the `ok` line reports `kept N events` with N above 0, then repeat
   step 3 and check that N did not go down.

Leave `--require-nonzero` out of the scheduled job: a new vault has no events
yet, which is not an error there.

The tests replace `ssh`, `rsync` and the `python -I` start of the publisher with
stubs. The steps above are what covers them, so run them with the installed
environment.
