#!/bin/bash
# fleet-vault-sync.sh: local read-only mirror of an authority's admitted memory view, for memfw-mcp --fleet-compat.
# The vault root is fixed: fleet_vault_publish.py replaces only the derived content in it. The local event chain
# (events.*, .log/) and .memfw.lock never move and are never pulled.
# State (journal, checkpoints, last two old generations): fleet-vault-sync-state/.
# vault.yaml is composed locally: view basics, conversation sharing from the conversation vault, mcp.fleet_compat,
# mcp.notes_gateway, conversation_store.path, search.fts.cjk_short_scoring and the runtime timeouts. The view's own
# runtime.recall adapters are dropped: they point at services local to the authority.
# The only writes to the authority are new candidates (step 4). Refuses a mirror with < 90 % of the current memories.
#
# Required settings; there is no default because they describe the deployment:
#   FLEET_SYNC_VENV            virtual environment with memfw installed
#   FLEET_SYNC_VIEW_SRC        host:/path/ of the admitted view
#   FLEET_SYNC_CONCEPTS_SRC    host:/path/ of the ontology concepts (recall alias expansion)
#   FLEET_SYNC_CAND_REMOTE     host:/path of the authority's _candidates
#   FLEET_SYNC_NOTES_ENDPOINT  http://127.0.0.1:<port>/mcp, the local end of the notes tunnel
#
# Usage: fleet-vault-sync.sh [--require-nonzero]
#   --require-nonzero  for acceptance runs: exit 10 unless the vault already holds events. With none, "the history was
#                      kept" is true of any history, so such a run proves nothing. Not for the first install.
#
# Exit status: 0 done, 2 bad argument or setting missing, 3 empty mirror, 4 index build failed, 5 mirror shrank, 10-13 only for
# what fleet_vault_publish.py means by them (see there), 20 an rsync or ssh call failed (its own status is in the FAIL line).
set -euo pipefail
log() { echo "$(date -u +%FT%TZ) $*"; }
nonzero=()
case "$#:${1:-}" in
  0:) ;;
  1:--require-nonzero) nonzero=(--require-nonzero) ;;
  *) log "FAIL usage: fleet-vault-sync.sh [--require-nonzero]"; exit 2 ;;
esac
for name in FLEET_SYNC_VENV FLEET_SYNC_VIEW_SRC FLEET_SYNC_CONCEPTS_SRC FLEET_SYNC_CAND_REMOTE FLEET_SYNC_NOTES_ENDPOINT; do
  [ -n "${!name:-}" ] || { log "FAIL $name is not set"; exit 2; }
done
BASE=${FLEET_SYNC_BASE:-$HOME/.local/share/memfw}
DST=$BASE/fleet-vault
NEXT=$BASE/fleet-vault.next
STATE=$BASE/fleet-vault-sync-state
START=$STATE/sync-start.json
CONV=${FLEET_SYNC_CONV:-$HOME/.local/share/memfw/vault/vault.yaml}
MEMFW=$FLEET_SYNC_VENV/bin/memfw
PY=$FLEET_SYNC_VENV/bin/python
PUBLISHER=${FLEET_SYNC_PUBLISHER:-$(cd "$(dirname "$0")" && pwd)/fleet_vault_publish.py}
SRC=$FLEET_SYNC_VIEW_SRC
CONCEPTS_SRC=$FLEET_SYNC_CONCEPTS_SRC
RC=$FLEET_SYNC_CAND_REMOTE
NOTES_ENDPOINT=$FLEET_SYNC_NOTES_ENDPOINT
CONV_STORE=${FLEET_SYNC_CONV_STORE:-$HOME/.local/share/memfw/conversations.sqlite}
CJK_SCORING=${FLEET_SYNC_CJK_SCORING:-bm25}   # search.fts.cjk_short_scoring: off | bm25
LIST_TIMEOUT_MS=${FLEET_SYNC_LIST_TIMEOUT_MS:-60000}   # runtime.conversations.list_timeout_ms: integer 1000..120000
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15"
remote() {  # remote <what> <command...>: rsync has its own 10-13, so its status never becomes ours
  local what=$1 rc=0; shift
  "$@" || rc=$?
  [ "$rc" -eq 0 ] || { log "FAIL $what ($1 exit $rc)"; exit 20; }
}
publisher() {  # publisher <what> <arguments...>
  local what=$1 rc=0; shift
  "$PY" -I "$PUBLISHER" "$@" >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || { log "FAIL $what (exit $rc)"; exit "$rc"; }
}
# 0. undo a publish that was killed, then record the chain this sync must keep (exit 10 = history problem, stop)
mkdir -p "$STATE"; chmod 700 "$STATE"
#    A START left by a sync that did not finish is still evidence: checkpoint extends it or refuses, never resets it.
if [ -d "$DST" ]; then
  publisher "recovery" recover "$DST" "$STATE"
  publisher "history check before sync" checkpoint "$DST" --out "$START"
  publisher "baseline check" verify "$DST" --against "$START" ${nonzero[@]+"${nonzero[@]}"}
elif [ ${#nonzero[@]} -gt 0 ]; then
  log "FAIL baseline check: there is no vault yet, so no history to keep (exit 10)"; exit 10
fi
rm -rf "$NEXT"; mkdir -p "$NEXT"; chmod 700 "$NEXT"
# 1. pull (seed from the current mirror so rsync only moves changes)
[ -d "$DST/memories" ] && cp -a "$DST/memories" "$NEXT/memories"
remote "pull of the view" rsync -a --delete --rsync-path="sudo -n rsync" -e "$SSH" \
  --include='/memories/***' --include='/vault.yaml' --exclude='*' \
  "$SRC" "$NEXT/"
[ -d "$DST/concepts" ] && cp -a "$DST/concepts" "$NEXT/concepts"
remote "pull of the concepts" rsync -a --delete -e "$SSH" \
  --include='*/' --include='*.md' --exclude='*' "$CONCEPTS_SRC" "$NEXT/concepts/"
n_concepts=$(find "$NEXT/concepts" -type f -name '*.md' | wc -l | tr -d ' ')
[ "$n_concepts" -gt 0 ] || log "WARN no concepts pulled: recall alias expansion will be off"
mv "$NEXT/vault.yaml" "$NEXT/view-vault.yaml"
# 2. compose vault.yaml
/usr/bin/python3 -I - "$NEXT/view-vault.yaml" "$CONV" "$NEXT/vault.yaml" "$NOTES_ENDPOINT" "$CONV_STORE" "$CJK_SCORING" "$LIST_TIMEOUT_MS" <<'PY'
import sys, re, json
view_text, conv_text = (open(p, encoding="utf-8").read() for p in sys.argv[1:3])
out = sys.argv[3]
notes_endpoint, conv_store, cjk_scoring, list_timeout = sys.argv[4], sys.argv[5], sys.argv[6], sys.argv[7]
if not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}/mcp", notes_endpoint):
    sys.exit("notes endpoint must be http://127.0.0.1:<port>/mcp (loopback end of the SSH tunnel)")
if not conv_store.startswith("/"):
    sys.exit("conversation store path must be absolute")
if cjk_scoring not in ("off", "bm25"):
    sys.exit("FLEET_SYNC_CJK_SCORING must be off or bm25")
if not (re.fullmatch(r"[1-9][0-9]{3,5}", list_timeout) and 1000 <= int(list_timeout) <= 120000):
    sys.exit("FLEET_SYNC_LIST_TIMEOUT_MS must be an integer 1000..120000")
q = json.dumps  # JSON strings are valid YAML double-quoted scalars
notes_gateway = (
    "  notes_gateway:\n"
    '    factory: "memfw_adapter_remote.notes_gateway:notes_gateway_factory"\n'
    "    options:\n"
    '      backend: "qmd-http"\n'
    '      transport: "ssh-tunnel"\n'
    "      endpoint: %s\n"
    '      collection: "knowledge-hub"\n'
    "      timeout_seconds: 20.0\n"
    '      legacy_privacy: "shared"\n'
    "    timeout_seconds: 30.0\n" % q(notes_endpoint))
conv_store_block = "conversation_store:\n  path: %s\n" % q(conv_store)
# one runtime block: recall timeouts + conversation_list deadline (a second top-level runtime: key would be a
# duplicate YAML key; the view's own runtime section is already cut off below, so this is the only one)
recall_block = ("runtime:\n  recall:\n    provider_timeout_seconds: 15.0\n    total_timeout_seconds: 30.0\n"
                "  conversations:\n    list_timeout_ms: %d\n" % int(list_timeout))
search_block = "search:\n  fts:\n    cjk_short_scoring: %s\n" % q(cjk_scoring)
basics = view_text.split("\nruntime:", 1)[0].rstrip() + "\n"
def block(text, key):
    m = re.search(r"(?m)^%s:\n(?:[ \t][^\n]*\n)*" % re.escape(key), text)
    return m.group(0).rstrip() + "\n" if m else ""
parts = [basics, "# --- local mirror config (fleet-vault-sync.sh); runtime.recall adapters intentionally absent ---\n",
         block(conv_text, "conversation_share"), block(conv_text, "conversation_optout"),
         "mcp:\n  fleet_compat: true\n" + notes_gateway, conv_store_block, recall_block, search_block]
open(out, "w", encoding="utf-8").write("".join(parts))
PY
rm -f "$NEXT/view-vault.yaml"
# 3. checks + local index
n_new=$(ls "$NEXT/memories" | wc -l | tr -d ' ')
n_old=$( [ -d "$DST/memories" ] && ls "$DST/memories" | wc -l | tr -d ' ' || echo 0)
[ "$n_new" -gt 0 ] || { log "FAIL empty mirror"; exit 3; }
[ "$n_old" -eq 0 ] || [ $((n_new * 10)) -ge $((n_old * 9)) ] || { log "FAIL shrink refused: $n_old -> $n_new"; exit 5; }
"$MEMFW" index rebuild -r "$NEXT" >/dev/null 2>"$NEXT/.rebuild.err" || { log "FAIL index rebuild: $(tail -1 "$NEXT/.rebuild.err")"; exit 4; }
rm -f "$NEXT/.rebuild.err"
# 4. candidates. memory_remember (fleet-compat) stages _candidates/remember/*.md locally; memory_propose stages
#    _candidates/proposals/*.json. Forward new ones to the authority (append-only, never overwrite), then mirror the
#    authority's _candidates so candidates_stats matches what fleet-memory reports. Proposals go to a separate
#    authority dir (proposals-memfw/) for manual review: no authority-side consumer for that json format yet.
LEDGER=$BASE/fleet-vault-forwarded.txt; touch "$LEDGER"
fwd() {  # fwd <local subdir> <remote subdir> <glob>
  local d="$DST/_candidates/$1" f list
  [ -d "$d" ] || return 0
  list=$(cd "$d" && for f in $3; do [ -f "$f" ] && ! grep -qxF "$1/$f" "$LEDGER" && echo "$f"; done || true)
  [ -n "$list" ] || return 0
  printf '%s\n' "$list" | remote "forwarding of $1" rsync -a --ignore-existing -e "$SSH" --files-from=- "$d/" "$RC/$2/"
  printf '%s\n' "$list" | sed "s|^|$1/|" >> "$LEDGER"
  log "forwarded $(printf '%s\n' "$list" | wc -l | tr -d ' ') $1 -> authority $2"
}
if [ -d "$DST" ]; then
  remote "candidate directory" $SSH "${RC%%:*}" "mkdir -p '${RC#*:}/proposals-memfw'"
  fwd remember remember '*.md'
  fwd proposals proposals-memfw '*.json'
fi
mkdir -p "$NEXT/_candidates"
remote "pull of the candidates" rsync -a --delete -e "$SSH" "$RC/" "$NEXT/_candidates/"
# files that came FROM the authority are never forwarded back (else an approved/rejected candidate could reappear)
(cd "$NEXT/_candidates" && find remember -type f 2>/dev/null) | grep -vxF -f "$LEDGER" >> "$LEDGER" || true
# 5. publish. Local-only candidates, staged dreams and _okf_proposals stay where they are: _candidates is merged file
#    by file, and only files the authority had (last mirror or ledger) and dropped are deleted.
since=(); [ -f "$START" ] && since=(--since "$START")
kept=$("$PY" -I "$PUBLISHER" publish "$DST" "$NEXT" "$STATE" ${since[@]+"${since[@]}"} --forwarded "$LEDGER") ||
  { rc=$?; log "FAIL publish (exit $rc)"; exit "$rc"; }
rm -rf "$NEXT"
if [ -f "$START" ]; then
  publisher "history check after publish" verify "$DST" --against "$START" ${nonzero[@]+"${nonzero[@]}"}
  rm -f "$START"   # used up: checkpoint.json now covers at least these events
fi
log "ok memories=$n_new (was $n_old) concepts=$n_concepts; $kept"
