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
| 2 | bad argument, or a setting is missing or points nowhere | fix the call |
| 3, 5 | the mirror is empty, or below 90 % of the current memories | check the authority |
| 4 | the index build failed | see the `FAIL` line |
| 6 | a local step failed before anything was published: a view without `vault.yaml`, a rejected setting, a full disk, memories that cannot be counted, a forwarding ledger that cannot be searched | the `FAIL` line names the step, stderr has the original error; fix that and run again. The live vault still has the old content |
| 10 | history missing, forked, or not verifiable | stop and investigate, see below |
| 11 | not published | the next run recovers; look at the `FAIL` line if it repeats |
| 12 | the vault lock was not acquired in time | the next run repeats it |
| 13 | published, but the follow-up failed; with `history check before sync` in the `FAIL` line, that is an earlier publish and this run pulled nothing | the next run repeats it; look at the `FAIL` line if it repeats |
| 20 | an `rsync` or `ssh` call failed; the line names the call and its own status | check the connection |

`rsync` has its own 10 to 13. They are always reported as 20, so 10 to 13 keep
the meaning above, and 20 is used for nothing but a remote call. Any other status
means that the publisher itself did not start or was killed; the `FAIL` line has
the status and stderr the reason. The next run recovers.

The history is checked before anything is pulled or sent: under one vault lock
the chain must contain what `journal.json`, `checkpoint.json` and a left-over
`sync-start.json` recorded. Only then does it become the baseline of this run. The
publish checks it again, before and after its commit. After that the run compares
the chain with `checkpoint.json` too, which also covers events committed while it was
pulling. If the `FAIL` line of an exit 10 says `history check after publish`, the
new content is already live, but the history is not what the publish saw. The
event count in the `ok` line comes from this last check.

A record that exists but cannot be read (an I/O or permission error, a dangling
link) also ends in exit 10. It is not treated as missing and not overwritten.

After exit 10, do not delete `checkpoint.json`, `sync-start.json` or
`journal.json` in `fleet-vault-sync-state/` to make the sync run again. They are
the evidence that events existed; without them any valid chain is accepted, an
empty one included. Copy the vault and the state directory first, then find out
what replaced the chain. Once the right chain is back, the next run continues by
itself. An interrupted publish has its old content restored even then; only the
journal stays.

## Acceptance of a deployment

**Use a baseline with events.** The check is that the chain from before the sync
is a prefix of the chain after it. A baseline of 0 events is a prefix of every
chain, so a run that starts from 0 passes even if the sync resets the history.

The script checks itself against records it writes itself, and a count alone
cannot tell a kept chain from a replaced one of the same length or longer. So keep
a separate checkpoint, in a directory the sync never writes to (not in
`fleet-vault-sync-state/`), and compare against that:

```bash
VAULT=~/.local/share/memfw/fleet-vault
PROOF=~/fleet-vault-acceptance          # outside the sync state directory
PUBLISH="$FLEET_SYNC_VENV/bin/python -I <installed directory>/fleet_vault_publish.py"
```

1. Run the installed script once, so that the vault exists. This shows only that
   the first install works.
2. Let at least one event be committed on a supported path, for example by a
   search through `memfw-mcp`. Then save the checkpoint, and the identity of the
   root and its lock file:

   ```bash
   $PUBLISH checkpoint "$VAULT" --out "$PROOF/round-1.json"   # must report N > 0
   ls -di "$VAULT" "$VAULT/.memfw.lock" > "$PROOF/inodes"
   ```

3. Have a known change waiting at the authority: a new or edited memory with a
   word that the local mirror does not find yet.
4. Run `fleet-vault-sync.sh --require-nonzero`. It must exit 0. It exits 10,
   before it pulls anything, if there is no vault or no event in it.
5. Check the result independently of the script's own output:

   ```bash
   $PUBLISH verify "$VAULT" --against "$PROOF/round-1.json" --require-nonzero
   ls -di "$VAULT" "$VAULT/.memfw.lock" | diff "$PROOF/inodes" -
   "$FLEET_SYNC_VENV/bin/memfw" search -r "$VAULT" "<the new word>"
   ```

   The first N events must be the same ones (new events may follow), the inodes
   must not change, and the search must now find the change. Without the last
   check a sync that does nothing would pass.
6. Commit another event, save `round-2.json`, prepare another change and repeat
   steps 4 and 5. Check round 2 against **both** files.

Any exit 10 ends the acceptance as failed. Keep the scene: do not delete a
checkpoint or the journal to get past it. That these checks do catch a sync that
resets the chain is shown on synthetic data by the negative control in
`tests/test_fleet_vault_sync_script.py`, never on a real vault.

Leave `--require-nonzero` out of the scheduled job: a new vault has no events
yet, which is not an error there.

The tests replace `ssh`, `rsync` and the `python -I` start of the publisher with
stubs. The steps above are what covers them, so run them with the installed
environment.
