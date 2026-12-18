#!/usr/bin/env bash
# Runs ON the training VM while a run trains (train.sh starts it, when the AWS hand-over is set): the run's progress
# to s3://<bucket>/handover/<run>/live/ with the upload-only key, so the AWS console shows it live (Runs page: stages,
# loss charts, the log). The console reads handover/*/live/ only; the registrar deletes it with the hand-over.
#
#   bash deploy/hyperstack/live_upload.sh <run>           # once
#   bash deploy/hyperstack/live_upload.sh <run> --loop    # every LIVE_INTERVAL seconds (default 60) until killed
# Uploaded: training/outputs/<run>/events.jsonl and report.json (when they exist), and the training log as train.log.
# A failed upload is retried at the next round: it never stops the training.
set -uo pipefail
source "$(dirname "$0")/../common.sh"
RUN="${1:?usage: bash deploy/hyperstack/live_upload.sh <run> [--loop]}"
[[ "$RUN" =~ ^[a-z0-9][a-z0-9_-]{1,62}$ ]] || die "run: lower-case letters, digits, _ and - (2-63)"
LOG_FILE="${LIVE_LOG:-$ROOT/$LOGS/train.log}"
DIR="$LOGS/live_$RUN"                       # staging copy (a stable snapshot per round), removed on exit
source "$(dirname "$0")/handover_cli.sh"
handover_cli "$DIR"
trap 'rm -rf "${ROOT:?}/${DIR:?}"' EXIT

round() {
  rm -rf "${ROOT:?}/${DIR:?}" && mkdir -p "$ROOT/$DIR" || return 1
  for f in events.jsonl report.json; do
    [ -f "$ROOT/training/outputs/$RUN/$f" ] && cp "$ROOT/training/outputs/$RUN/$f" "$ROOT/$DIR/$f"
  done
  [ -f "$LOG_FILE" ] && cp "$LOG_FILE" "$ROOT/$DIR/train.log"
  [ -n "$(ls -A "$ROOT/$DIR")" ] || return 0
  awscli s3 sync "$SRC" "s3://$BUCKET/handover/$RUN/live/" --only-show-errors --no-progress
}

if [ "${2:-}" = "--loop" ]; then
  while true; do round || true; sleep "${LIVE_INTERVAL:-60}"; done
else
  round
fi
