#!/bin/bash
# fleet-vault-sync.sh: local read-only mirror of an authority's admitted memory view, for memfw-mcp --fleet-compat.
# The vault root is fixed: fleet_vault_publish.py replaces only the derived content in it. The local event chain
# (events.*, .log/) and .memfw.lock never move and are never pulled.
# State (journal, checkpoint view, observations, archive and resolutions): fleet-vault-sync-state/.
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
# failed before anything was published (candidates may have been sent by then, see step 4), 10-13 only for what
# fleet_vault_publish.py means by them (see there; 12 is also another run of this script),
# 20 an rsync or ssh call failed (its own status is in the FAIL line),
# 21 everything was done, but a candidate is held: nobody knows whether it reached the authority (see step 4). Every run
# exits 21 until a person settles it. Every failure writes one FAIL line; only exit 0 writes the ok line.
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
# Refuse a mixed install before state creation or any call to the authority. A sentinel keeps
# command substitution from stripping the one required trailing newline from the response.
protocol=$(
  if "$PY" -I "$PUBLISHER" protocol 2; then rc=0; else rc=$?; fi
  printf '\034'
  exit "$rc"
) || fail 2 "publisher protocol handshake failed"
[ "$protocol" = $'2\n\034' ] || fail 2 "publisher protocol mismatch (expected 2)"
SSH="ssh -o BatchMode=yes -o ConnectTimeout=15"
remote() {  # remote <what> <command...>: rsync has its own 10-13, so its status never becomes ours
  local what=$1 rc=0; shift
  "$@" || rc=$?
  [ "$rc" -eq 0 ] || fail 20 "$what ($1 exit $rc)"
}
count() {  # count <variable> <directory>: 0 only if the directory is absent; not being able to count is a failure
  local n
  n=$("$PY" -I "$PUBLISHER" count "$2") && [[ $n =~ ^[0-9]+$ ]] || fail 6 "cannot count the memories in $2"
  printf -v "$1" %s "$n"
}
# Serialize complete shell runs because they share NEXT and the forwarding ledger. Bash keeps
# fd 9 open while child processes run; the kernel releases the lock when this shell exits.
mkdir -p "$BASE"
exec 9>>"$BASE/.fleet-vault-sync.lock"
if "$PY" -I -c 'import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(12)
except OSError:
    raise SystemExit(6)' 2>/dev/null; then
  :
else
  rc=$?
  [ "$rc" -eq 12 ] && fail 12 "another fleet vault sync is running"
  fail 6 "cannot acquire the sync lock (exit $rc)"
fi
export FLEET_SYNC_PROTOCOL=2
# Before anything is pulled or sent, start checks every saved observation against the live
# chain and durably records this full chain. Validate stdout before remote work, then retain
# the exact text so publish and finish receive the same START value.
stage="state directory"
mkdir -p "$STATE"; chmod 700 "$STATE"
started=$("$PY" -I "$PUBLISHER" start "$DST" "$STATE" ${nonzero[@]+"${nonzero[@]}"}) ||
  { rc=$?; fail "$rc" "history check before sync (exit $rc)"; }
if ! printf '%s' "$started" | "$PY" -I -c 'import json, os, re, sys
try:
    value = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
if value is None:
    raise SystemExit(0 if not os.path.lexists(sys.argv[1]) else 1)
if not isinstance(value, dict):
    raise SystemExit(1)
if type(value.get("event_count")) is not int or value["event_count"] < 0:
    raise SystemExit(1)
if not isinstance(value.get("last_hash"), str) or not re.fullmatch(r"[0-9a-f]{64}", value["last_hash"]):
    raise SystemExit(1)
if not isinstance(value.get("digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", value["digest"]):
    raise SystemExit(1)' "$DST" >/dev/null 2>&1; then
  fail 10 "history check before sync returned an invalid checkpoint"
fi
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
#    The ledger has a candidate as pending before it is sent. If this script stops before it can note the result, the
#    next run looks for the file at the authority. If it is not there, it was consumed or never arrived, and sending it
#    again could bring back a candidate that was already decided on: it is held, with a WARN line and exit 21 in every
#    run until it is settled. The rest of the run is not held up by it.
stage="candidates"
LEDGER=$BASE/fleet-vault-forwarded.txt; touch "$LEDGER"
ledger() { "$PY" -I "$PUBLISHER" ledger "$LEDGER" "$@"; }  # ledger <action> <arguments...>
# files that came FROM the authority are recorded too and never forwarded back (else an approved/rejected candidate could
# reappear); one that cannot be recorded must not reach the mirror, where the next run would take it for a local one
pull_candidates() {
  mkdir -p "$NEXT/_candidates"
  remote "pull of the candidates" rsync -a --delete -e "$SSH" "$RC/" "$NEXT/_candidates/"
  held=$(ledger record "$NEXT/_candidates") || fail 6 "cannot record the pulled candidates in the forwarding ledger"
}
fwd() {  # fwd <local subdir> <remote subdir> <suffix>
  local d="$DST/_candidates/$1" list
  [ -d "$d" ] || return 0
  list=$(ledger begin "$1" "$d" "$3") || fail 6 "cannot record $1 as pending in the forwarding ledger; none was sent"
  [ -n "$list" ] || return 0
  remote "forwarding of $1" rsync -a --ignore-existing -e "$SSH" --files-from=- "$d/" "$RC/$2/" <<<"$list"
  ledger sent "$1" <<<"$list" || fail 6 "$1 was sent to the authority, but the forwarding ledger still has it as pending"
  log "forwarded $(printf '%s\n' "$list" | wc -l | tr -d ' ') $1 -> authority $2"
}
held=$(ledger pending) || fail 6 "cannot read the forwarding ledger"
if [ -d "$DST" ]; then
  remote "candidate directory" $SSH "${RC%%:*}" "mkdir -p '${RC#*:}/proposals-memfw'"
  [ -z "$held" ] || pull_candidates   # settles what an earlier run left pending, before anything else is sent
  fwd remember remember .md
  fwd proposals proposals-memfw .json
fi
pull_candidates
[ -z "$held" ] || while IFS= read -r name; do
  log "WARN not sent again: $name may have reached the authority already; settle it in $LEDGER"
done <<<"$held"
# 5. publish. Local-only candidates, staged dreams and _okf_proposals stay where they are: _candidates is merged file
#    by file, and only files the authority had (last mirror or ledger) and dropped are deleted.
# Keep publish's original stdout checkpoint value for finish.
published=$("$PY" -I "$PUBLISHER" publish "$DST" "$NEXT" "$STATE" --started "$started" --forwarded "$LEDGER") ||
  { rc=$?; fail "$rc" "publish (exit $rc)"; }
stage="cleanup after the publish"; unhandled=13
rm -rf "$NEXT"
# finish records the whole chain it reads before checkpoint materialization. Its output supplies the count for the ok line.
kept=$("$PY" -I "$PUBLISHER" finish "$DST" "$STATE" --started "$started" --published "$published" ${nonzero[@]+"${nonzero[@]}"}) ||
  { rc=$?; fail "$rc" "history check after publish (exit $rc)"; }
[ -z "$held" ] || fail 21 "published, $kept, but $(printf '%s\n' "$held" | wc -l | tr -d ' ') candidate(s) held, see WARN"
log "ok memories=$n_new (was $n_old) concepts=$n_concepts; published; $kept"
