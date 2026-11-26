#!/usr/bin/env bash
# Thin shim: the shared runner lives one level up (tests/acceptance/run_at_ref.sh).
#   tests/acceptance/v08/run_at_ref.sh <ref> [pytest args...]
# The git dir and the interpreter come from the shared runner's defaults or
# from MEMFW_GIT_DIR / MEMFW_VENV; nothing here is machine specific
# (Leo 2026-11-25, MX18-8).  MEMFW_SUITE_TARGET narrows to a single file.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${HERE}/../run_at_ref.sh" v08 "$@"
