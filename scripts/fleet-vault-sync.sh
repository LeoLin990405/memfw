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
# Exit status: 0 done, 2 bad argument or setting, 3 empty mirror, 4 index build failed, 5 mirror shrank, 6 a local step
# failed before anything was published, 10-13 only for what fleet_vault_publish.py means by them (see there), 20 an rsync
# or ssh call failed (its own status is in the FAIL line). Every failure writes one FAIL line.
set -euo pipefail
log() { echo "$(date -u +%FT%TZ) $*"; }
failed=; stage="setup"; unhandled=6
fail() { failed=1; log "FAIL $2"; exit "$1"; }  # fail <status> <message>; not in a subshell, or the trap reports it again
trap 'rc=$?; [ "$rc" -eq 0 ] || [ -n "$failed" ] || { log "FAIL local step: $stage (exit $rc)"; exit "$unhandled"; }' EXIT
nonzero=()
case "$#:${1:-}" in
  0:) ;;
  1:--require-nonzero) nonzero=(--require-nonzero) ;;
  *) fail 2 "usage: fleet-vault-sync.sh [--require-nonzero]" ;;
esac
for name in FLEET_SYNC_VENV FLEET_SYNC_VIEW_SRC FLEET_SYNC_CONCEPTS_SRC FLEET_SYNC_CAND_REMOTE FLEET_SYNC_NOTES_ENDPOINT; do
  [ -n "${!name:-}" ] || fail 2 "$name is not set"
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
[ -x "$PY" ] || fail 2 "FLEET_SYNC_VENV has no bin/python"
[ -f "$PUBLISHER" ] || fail 2 "there is no publisher at $PUBLISHER"
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15"
remote() {  # remote <what> <command...>: rsync has its own 10-13, so its status never becomes ours
  local what=$1 rc=0; shift
  "$@" || rc=$?
  [ "$rc" -eq 0 ] || fail 20 "$what ($1 exit $rc)"
}
publisher() {  # publisher <what> <arguments...>
  local what=$1 rc=0; shift
  "$PY" -I "$PUBLISHER" "$@" >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || fail "$rc" "$what (exit $rc)"
}
count() {  # count <variable> <directory>: 0 only if the directory is absent; not being able to count is a failure
  local n
  n=$("$PY" -I "$PUBLISHER" count "$2") && [[ $n =~ ^[0-9]+$ ]] || fail 6 "cannot count the memories in $2"
  printf -v "$1" %s "$n"
}
# 0. before anything is pulled or sent, under one vault lock: undo a publish that was killed, check the chain against
#    checkpoint.json and a START left by a sync that did not finish, and only then record it as START (exit 10 = stop)
stage="state directory"
mkdir -p "$STATE"; chmod 700 "$STATE"
publisher "history check before sync" start "$DST" "$STATE" ${nonzero[@]+"${nonzero[@]}"}
stage="staging directory"
rm -rf "$NEXT"; mkdir -p "$NEXT"; chmod 700 "$NEXT"
# 1. pull (seed from the current mirror so rsync only moves changes)
stage="staging of the current content"
[ -d "$DST/memories" ] && cp -a "$DST/memories" "$NEXT/memories"
remote "pull of the view" rsync -a --delete --rsync-path="sudo -n rsync" -e "$SSH" \
  --include='/memories/***' --include='/vault.yaml' --exclude='*' \
  "$SRC" "$NEXT/"
[ -d "$DST/concepts" ] && cp -a "$DST/concepts" "$NEXT/concepts"
remote "pull of the concepts" rsync -a --delete -e "$SSH" \
  --include='*/' --include='*.md' --exclude='*' "$CONCEPTS_SRC" "$NEXT/concepts/"
n_concepts=$(find "$NEXT/concepts" -type f -name '*.md' | wc -l | tr -d ' ')
[ "$n_concepts" -gt 0 ] || log "WARN no concepts pulled: recall alias expansion will be off"
[ -f "$NEXT/vault.yaml" ] || fail 6 "the pulled view has no vault.yaml"
[ -d "$NEXT/memories" ] || fail 3 "empty mirror: the pulled view has no memories directory"
mv "$NEXT/vault.yaml" "$NEXT/view-vault.yaml"
# 2. compose vault.yaml
stage="composing vault.yaml"
/usr/bin/python3 -I - "$NEXT/view-vault.yaml" "$CONV" "$NEXT/vault.yaml" "$NOTES_ENDPOINT" "$CONV_STORE" "$CJK_SCORING" "$LIST_TIMEOUT_MS" 2>"$NEXT/.compose.err" <<'PY' ||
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
  { cat "$NEXT/.compose.err" >&2; fail 6 "composing vault.yaml: $(tail -1 "$NEXT/.compose.err")"; }
rm -f "$NEXT/view-vault.yaml" "$NEXT/.compose.err"
# 3. checks + local index
stage="checks and index"
n_new=; n_old=
count n_new "$NEXT/memories"
count n_old "$DST/memories"
[ "$n_new" -gt 0 ] || fail 3 "empty mirror"
[ "$n_old" -eq 0 ] || [ $((n_new * 10)) -ge $((n_old * 9)) ] || fail 5 "shrink refused: $n_old -> $n_new"
"$MEMFW" index rebuild -r "$NEXT" >/dev/null 2>"$NEXT/.rebuild.err" || fail 4 "index rebuild: $(tail -1 "$NEXT/.rebuild.err")"
rm -f "$NEXT/.rebuild.err"
# 4. candidates. memory_remember (fleet-compat) stages _candidates/remember/*.md locally; memory_propose stages
#    _candidates/proposals/*.json. Forward new ones to the authority (append-only, never overwrite), then mirror the
#    authority's _candidates so candidates_stats matches what fleet-memory reports. Proposals go to a separate
#    authority dir (proposals-memfw/) for manual review: no authority-side consumer for that json format yet.
stage="candidates"
LEDGER=$BASE/fleet-vault-forwarded.txt; touch "$LEDGER"
fwd() {  # fwd <local subdir> <remote subdir> <glob>
  local d="$DST/_candidates/$1" f list
  [ -d "$d" ] || return 0
  list=$(cd "$d" || exit; for f in $3; do
    [ -f "$f" ] || continue
    rc=0; grep -qxF "$1/$f" "$LEDGER" || rc=$?   # 1 = not in the ledger, more = the ledger was not searched
    [ "$rc" -le 1 ] || exit "$rc"
    [ "$rc" -eq 0 ] || echo "$f"
  done) || fail 6 "cannot look up $1 in the forwarding ledger"
  [ -n "$list" ] || return 0
  remote "forwarding of $1" rsync -a --ignore-existing -e "$SSH" --files-from=- "$d/" "$RC/$2/" <<<"$list"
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
# and one that cannot be recorded must not reach the mirror, where the next run would take it for a local one
if [ -d "$NEXT/_candidates/remember" ]; then
  pulled=$(cd "$NEXT/_candidates" && find remember -type f)
  rc=0; unrecorded=$(printf '%s\n' "$pulled" | grep -vxF -f "$LEDGER") || rc=$?   # 1 = all are recorded
  [ "$rc" -le 1 ] || fail 6 "cannot compare the pulled candidates with the forwarding ledger (exit $rc)"
  [ -z "$unrecorded" ] || printf '%s\n' "$unrecorded" >> "$LEDGER"
fi
# 5. publish. Local-only candidates, staged dreams and _okf_proposals stay where they are: _candidates is merged file
#    by file, and only files the authority had (last mirror or ledger) and dropped are deleted.
since=(); [ -f "$START" ] && since=(--since "$START")
publisher "publish" publish "$DST" "$NEXT" "$STATE" ${since[@]+"${since[@]}"} --forwarded "$LEDGER"
stage="cleanup after the publish"; unhandled=13
rm -rf "$NEXT"
# against checkpoint.json as well as START: only the former knows the events committed while this run was pulling
# the success line gives the count of this check, not the one the publish saw
kept=$("$PY" -I "$PUBLISHER" finish "$DST" "$STATE" ${nonzero[@]+"${nonzero[@]}"}) ||
  { rc=$?; fail "$rc" "history check after publish (exit $rc)"; }
rm -f "$START"   # used up: checkpoint.json now covers at least these events
log "ok memories=$n_new (was $n_old) concepts=$n_concepts; published; $kept"
