#!/usr/bin/env bash
# Run on YOUR machine. The Hyperstack training VM, one step at a time (python deploy/hyperstack/hs.py does the work):
#   bash deploy/hyperstack/vm.sh create            # create it (Hyperstack API); SSH open to this machine's IP only
#   bash deploy/hyperstack/vm.sh status | list     # this machine's VM | every ARGUS training VM
#   bash deploy/hyperstack/vm.sh push              # code + the training settings of .env
#   PROFILE=prod bash deploy/hyperstack/vm.sh setup   # setup_vm.sh on it
#   PROFILE=prod bash deploy/hyperstack/vm.sh train   # train.sh on it (tmux; then: vm.sh logs)
#   bash deploy/hyperstack/vm.sh check [--full]    # check.sh on it
#   bash deploy/hyperstack/vm.sh logs              # follow its training log
#   bash deploy/hyperstack/vm.sh ssh [command]     # a shell on it
#   bash deploy/hyperstack/vm.sh delete [-y]       # delete it: billing stops
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="$(command -v python3 || command -v python)"
cmd="${1:-status}"; shift || true
case "$cmd" in
  setup|train) exec "$PY" deploy/hyperstack/hs.py "$cmd" --profile "${PROFILE:?set PROFILE=prod|smoke}" "$@" ;;
  create)      exec "$PY" deploy/hyperstack/hs.py create --profile "${PROFILE:-prod}" "$@" ;;
  status|list|push|check|logs|ssh|delete) exec "$PY" deploy/hyperstack/hs.py "$cmd" "$@" ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
