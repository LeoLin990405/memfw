#!/bin/bash
# Negative control, not for use: the smallest sync with the fault fleet-vault-sync.sh had. It builds a whole vault
# from a derived view, whose event log is valid but empty, and swaps it in for the live one.
set -euo pipefail
BASE=$HOME/.local/share/memfw
DST=$BASE/fleet-vault
NEXT=$BASE/fleet-vault.next
PREV=$BASE/fleet-vault.prev
rm -rf "$NEXT"; mkdir -p "$NEXT"
rsync -a --delete -e ssh \
  --include='/memories/***' --include='/events.jsonl' --include='/events.state.json' --include='/vault.yaml' --exclude='*' \
  "$FLEET_SYNC_VIEW_SRC" "$NEXT/"
rsync -a --delete -e ssh "$FLEET_SYNC_CONCEPTS_SRC" "$NEXT/concepts/"
"$FLEET_SYNC_VENV/bin/memfw" index rebuild -r "$NEXT" >/dev/null
rm -rf "$PREV"; [ -d "$DST" ] && mv "$DST" "$PREV"; mv "$NEXT" "$DST"
