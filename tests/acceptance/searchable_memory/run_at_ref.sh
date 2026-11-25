#!/usr/bin/env bash
# Thin shim: the shared runner lives one level up (tests/acceptance/run_at_ref.sh).
#   tests/acceptance/searchable_memory/run_at_ref.sh <ref> [pytest args...]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${HERE}/../run_at_ref.sh" searchable_memory "$@"
