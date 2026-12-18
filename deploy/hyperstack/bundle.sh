#!/usr/bin/env bash
# Run on YOUR machine. A trained run's bundle (models, calibrators, reports, bundle.json with every sha256):
#   bash deploy/hyperstack/bundle.sh download <run> [--replace]  # the VM -> training/outputs/<run> here (the laptop copy)
#   bash deploy/hyperstack/bundle.sh upload <run>     # on the VM: -> the AWS hand-over (s3://<bucket>/handover/<run>/)
#   bash deploy/hyperstack/bundle.sh handover <run>   # the laptop copy -> the AWS hand-over (no VM needed: e.g. after
#                                                     # `terraform destroy` and a new `ops.py up`, without retraining)
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="$(command -v python3 || command -v python)"
case "${1:-}" in
  download|upload|handover) exec "$PY" deploy/hyperstack/hs.py "$1" "${2:?usage: bundle.sh $1 <run>}" "${@:3}" ;;
  *) sed -n '2,6p' "$0"; exit 1 ;;
esac
