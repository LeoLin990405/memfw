#!/usr/bin/env bash
# Thin shim: the shared runner lives one level up (tests/acceptance/run_at_ref.sh).
#   tests/acceptance/conv_truncation/run_at_ref.sh <ref> [pytest args...]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${HERE}/../run_at_ref.sh" conv_truncation "$@"
