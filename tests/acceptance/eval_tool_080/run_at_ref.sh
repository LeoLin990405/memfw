#!/usr/bin/env bash
# Thin shim: the shared runner lives one level up (tests/acceptance/run_at_ref.sh).
#   tests/acceptance/eval_tool_080/run_at_ref.sh <ref> [pytest args...]
# Run one file: MEMFW_SUITE_TARGET=tests/acceptance/eval_tool_080/test_<x>.py
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${HERE}/../run_at_ref.sh" eval_tool_080 "$@"
