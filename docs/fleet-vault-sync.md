# Fleet vault sync

`scripts/fleet-vault-sync.sh` keeps a local, read-only mirror of an authority's
admitted memories for `memfw-mcp --fleet-compat`. Install or roll back the shell
script and `fleet_vault_publish.py` as a pair, see
[Upgrade and rollback](#upgrade-and-rollback).

The vault root is fixed:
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
| 2 | bad argument, a setting is missing or points nowhere, or publisher protocol handshake failed | fix the call or install the matching pair |
| 3, 5 | the mirror is empty, or below 90 % of the current memories | check the authority |
| 4 | the index build failed | see the `FAIL` line |
| 6 | a local step failed before anything was published: a view without `vault.yaml`, a rejected setting, a full disk, memories that cannot be counted, a forwarding ledger that is damaged or cannot be written | the `FAIL` line names the step, stderr has the original error; fix that and run again. The live vault still has the old content, but **candidates may already have reached the authority**, see [Forwarded candidates](#forwarded-candidates) |
| 10 | history missing, forked, or not verifiable | stop, see [Exit 10](#exit-10-what-to-do) |
| 11 | not published | the next run recovers; look at the `FAIL` line if it repeats |
| 12 | another sync is running, or a lock was not acquired in time | let it finish, then run again |
| 13 | published, but the follow-up failed; with `history check before sync` in the `FAIL` line, that is an earlier publish and this run pulled nothing | the next run repeats it; look at the `FAIL` line if it repeats |
| 20 | an `rsync` or `ssh` call failed; the line names the call and its own status | check the connection |
| 21 | the sync completed and the new content is live, but a candidate is held: nobody knows whether it reached the authority. A later run also exits 21 only if the rest of that run succeeds | settle the candidates in the `WARN` lines, see [Forwarded candidates](#forwarded-candidates) |

`rsync` and `ssh` errors are always reported as 20, so 10 to 13 keep
the meaning above, and 20 is used for nothing but a remote call. Any other status
means that the publisher itself did not start or was killed; the `FAIL` line has
the status and stderr the reason. The next run recovers.

Collect both stdout and stderr on failure. The script writes its one `FAIL` line to
stdout; the publisher writes `UNSAVED EVIDENCE` and observation IDs to stderr.

The publisher's own commands:

| Command | 10 | 11 | 12 | 13 |
|---|---|---|---|---|
| `start` | history missing, forked or unreadable | this run's observation or `sync-start.json` could not be written | a lock was not acquired in time | an earlier run could not be brought up to date in `checkpoint.json` or `archive/` |
| `recover` | history missing, forked or unreadable | the interrupted publish could not be undone | a lock was not acquired in time | an earlier publish is live, but not recorded |
| `publish` | history missing, forked or unreadable | not published | a lock was not acquired in time | published, but `checkpoint.json`, `archive/` or the candidates are behind |
| `finish` | history missing, forked or unreadable | - | a lock was not acquired in time | the observation, `checkpoint.json` or `archive/` could not be written |
| `resolve` | the chain does not contain the chosen observation | the decision or `checkpoint.json` could not be written; run it again | a lock was not acquired in time, or a sync is running | - |

All of them exit 2 if the call is wrong.

## History evidence

Whatever a command has read of the event chain goes on record before the command
reports success or replaces anything. `fleet-vault-sync-state/` holds:

| Name | Content |
|---|---|
| `observations/` | one file per chain that was read: every event hash in order, with count, head, digest, time, command and run ID. A file is never changed |
| `archive/` | observations that a longer one is proven to start with. Kept, not read by a sync, and never deleted by the publisher |
| `resolutions/` | decisions of a person, see below. A file is never changed |
| `legacy/` | files of the version before, and views that a person's decision has set aside |
| `checkpoint.json`, `sync-start.json`, `published.json` | views for tools and for older versions. They may be lost or fail to be written without any loss of evidence |
| `journal.json`, `rollback/` | the open publish and the last two old generations |
| `protocol`, `lock` | the version of this layout, and the state lock |

Every command holds every file in `observations/` against the chain in the vault, hash
by hash. If the chain is shorter than one of them, or differs from it anywhere, the
command exits 10, and so does every later run. **Count and time decide nothing**: a
chain of the same length, or a longer one, with other events is a fork. The views are
checked as well. A file that cannot be read, or a dangling link, is never taken for a
missing one.

`start`, `publish` and `finish` record the chain they have read first, and write
`checkpoint.json` after that. While that file cannot be written, each run still records
what it reads. Before that, the chain must pass every older observation, the views and
the checkpoints the caller passed on, also while an older state directory is taken over
or an open journal is closed.

The checkpoint in an open `journal.json` is checked only in the recovery that `start`,
`recover` and `publish` begin with, while an older state directory is taken over, and by
`resolve`.

**Known gap, not fixed yet:** once the state directory has its `protocol` file, `finish`
does not read the journal. If an open journal is the only record of some events, `finish`
accepts a fork without them: it exits 0 and records the fork as `finish-observed` and in
`checkpoint.json`. The next `start` exits 10, also after the old events were restored;
then `resolve` is needed. This publisher records the chain before it opens a journal, so
`finish` still finds the fork by that observation. A journal that an earlier build of
protocol 2 left behind may have no such observation. In a normal run `start` and
`publish` have closed every journal before `finish`.

An observation moves to `archive/` only when `checkpoint.json` and a longer observation
both cover it, and only if this very command has checked it. `archive/` grows by about
68 bytes per event for each sync that saw new events. If it has to be moved to other
storage, do that by hand, while no sync is running.

### What a refused chain leaves behind

A chain that does not pass stops the command with exit 10. There are three kinds of
record, and not every refusal adds a `refused` one:

| Kind | What it holds | Does it bind later runs? |
|---|---|---|
| `refused` | the chain in the vault, if it is not on record yet. A known fork that has only grown is normally not recorded again | no |
| `legacy-import` | what the files of an older state directory say. They are imported before anything is checked | yes, also if they tell of the fork |
| `handoff` | not the refused chain, but the checkpoints the caller passed on to a `publish` or `finish` that failed, unless an observation covers them; see [Locks](#locks) | yes |

If exactly this chain is on record already, for example as `legacy-import`, no `refused`
record is added and the `HISTORY` line names the existing one. If the vault is gone, or
an observation cannot be read, the command stops earlier and no chain is recorded.

### Locks

The order is `.fleet-vault-sync.lock` next to the state directory (held by the script for
its whole run, and by `resolve`), then `fleet-vault-sync-state/lock`, then the vault's
`.memfw.lock`. A second script run exits 12 at once. The system releases the locks of a
process that is killed.

If `publish` or `finish` fails, it saves the checkpoints its caller passed on as `handoff`
observations, under the state lock. If another command holds that lock, it waits for the
lock once more. If that fails too, or if the lock cannot be opened, it adds them
**without the lock**, each as a new file with a random name. This is the only write without
the lock. It replaces nothing, and the holder cannot remove it, because it archives only
files that it has checked itself.
A handoff has `chain_hashes: null`: that process did not see the chain. Its digest covers
all the hashes, so it is checked as strictly as the others.

### Exit 10: what to do

If the `FAIL` line says `history check after publish`, the new content is already live,
but the history is not what the publish saw. In every other case the old content is live.

1. Stop the scheduled job. Copy the vault and the state directory.
2. The `HISTORY` line names the observation that does not fit, and the ID under which
   the chain now in the vault is on record. An ID is a file name without `.json`. A
   chain that was refused has the kind `refused`; it is there to be looked at, and it
   does not block anything.
3. If the old events can be restored, restore **all** event files (`events.*` and
   `.log/`) from one backup. The next run continues, unless a record of the fork binds: a
   `legacy-import`, or a `finish-observed` from the known gap above. Then it exits 10
   again. Go on with step 4 and the ID which that run prints for the restored chain.
4. If the chain in the vault is the one to keep, write the reason to a file and accept it:

   ```bash
   STATE=~/.local/share/memfw/fleet-vault-sync-state
   "$FLEET_SYNC_VENV/bin/python" -I <installed directory>/fleet_vault_publish.py \
     resolve ~/.local/share/memfw/fleet-vault "$STATE" \
     --keep-observation <ID> --reason-file reason.txt
   ```

`<ID>` is an observation in `observations/` that the chain in the vault contains,
normally the one from step 2. `resolve` exits 10 if the chain does not contain it, and 2
for an unknown ID or an empty reason. It writes a file to `resolutions/` with the kept ID,
**every ID that is void from now on**, the SHA-256 of the reason (not its text; keep the
file), the time and the user. The void observations stay where they are. Views and a
journal that contradict the chain move to `legacy/`; an interrupted publish is undone
first. An observation that is not listed still blocks, and so does one that arrives
later. There is no option to force anything or to clear the state.

An observation, resolution or `protocol` file that cannot be read cannot be resolved.
Restore it from a copy. Never edit or delete anything in the state directory to make a
sync go on.

### What this does not cover

- the vault and the whole state directory falling back together, for example by restoring
  one backup of both. Only a checkpoint kept elsewhere shows that, see
  [Acceptance](#acceptance-of-a-deployment);
- a power loss before an observation was synced to the disk, and events that were gone
  before any command had read them;
- somebody who edits or deletes observations;
- an observation that cannot be written, for example on a full disk. The command then
  fails, and stderr has `UNSAVED EVIDENCE` with the count, head and digest, and the
  event hashes if the command has read them. Stop the sync and copy both directories at
  once: **no later run can notice if these events go missing.** If the output is lost
  as well, only the exit status is left.

### Upgrade and rollback

Install the script and the publisher together, and roll them back together. The script
asks for `protocol 2` before it creates or sends anything, and exits 2 if the publisher
answers anything else. The publisher refuses an older script at its first command,
which comes before the first remote call.

The first run takes over the three files of the version before and the open journal as
`legacy-import` observations, and moves the three files to `legacy/` once the chain is
proven to contain all of them and is on record itself. If they contradict each other or the chain, the run exits
10, the files stay in place, and the steps above apply. Before a rollback, copy the state
directory: the version before does not know the observations and checks only the views.

## Forwarded candidates

New local candidates are the only thing the script sends to the authority. The
ledger `fleet-vault-forwarded.txt` has one line for each candidate, with its file
name as the identity:

| Line | Meaning |
|---|---|
| `pending remember/<file>` | written before the candidate is sent; it may or may not have arrived |
| `remember/<file>` | it has been at the authority; it is never sent again |

(`proposals/<file>` works the same way.) The ledger is always replaced as a whole.

An exit 6 or 20, or a kill, can come after the candidate has arrived. The next run
then looks for each `pending` file in the authority's `_candidates`. If it is
there, it is settled. If not, it either never arrived or has already been approved
or rejected, and the script cannot tell which. It does not send that candidate
again, keeps the local file, writes a `WARN not sent again` line, goes on with the
rest and exits 21 at the end, in every run until it is settled. Look at the
authority's review history, then edit the ledger while no sync is running:

- it did arrive: remove the word `pending` and the space after it;
- it never arrived: delete the line, and the next run sends it.

A ledger with an incomplete last line, or a line that is not a record, ends in
exit 6 before any candidate is sent. If the last line was cut off, find out which
file it stands for and complete the line. Delete it only if the authority is known
never to have had the file: a deleted line means "never sent", and older versions of
the script sent a candidate before they wrote its line. Lines that an older version of the script has already glued together
(`remember/partremember/x.md`) look like valid records and are not detected.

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
