#!/usr/bin/env bash
# Run on YOUR machine (Linux / macOS / Git Bash). A whole training run on Hyperstack, unattended:
#   create the VM (Hyperstack API) -> code + training settings -> setup -> train -> upload the bundle to the AWS
#   hand-over (when set) -> download a laptop copy -> delete the VM (billing stops)
#
#   PROFILE=prod  bash deploy/hyperstack/pipeline.sh            # the production run (prod: A100, else H100 / L40)
#   PROFILE=smoke bash deploy/hyperstack/pipeline.sh            # the test profile: is everything healthy? (~30 min)
#   KEEP_VM=1 PROFILE=smoke bash deploy/hyperstack/pipeline.sh  # keep the VM afterwards (delete: vm.sh delete -y)
#   REPLACE=1 PROFILE=smoke bash deploy/hyperstack/pipeline.sh  # replace a local training/outputs/<run> of the same name
#   PROFILE=prod bash deploy/hyperstack/pipeline.sh --set pilot.max_steps=30   # extra pipeline arguments
# Same as: python deploy/hyperstack/hs.py pipeline --profile prod   (Windows PowerShell: python instead of python3)
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="$(command -v python3 || command -v python)"
PROFILE="${PROFILE:-$(grep -E '^ARGUS_PROFILE=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\r' || true)}"
[ -n "$PROFILE" ] || { echo "Choose a profile: PROFILE=prod|smoke bash $0" >&2; exit 1; }
ARGS=(pipeline --profile "$PROFILE")
[ "${KEEP_VM:-0}" = "1" ] && ARGS+=(--keep-vm)
[ "${REPLACE:-0}" = "1" ] && ARGS+=(--replace)
[ -n "${RUN_NAME:-}" ] && ARGS+=(--run-name "$RUN_NAME")
[ $# -gt 0 ] && ARGS+=(-- "$@")
exec "$PY" deploy/hyperstack/hs.py "${ARGS[@]}"
