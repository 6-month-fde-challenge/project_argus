#!/usr/bin/env bash
# Runs ON the training VM when a run fails (train.sh after a non-zero exit; the retrain Lambda's cloud-init on a
# setup error): writes s3://<bucket>/handover/<run>/FAILED = the exit code and the last lines of the log, with the
# upload-only hand-over key. The retrain Lambda's reaper deletes the VM when it sees the file (within 30 minutes, not
# after the overrun limit) and e-mails the lines; the file stays in S3 (the bucket expires handover/ after 14 days).
# The registrar ignores it: it acts on handover/<run>/bundle.json only.
#
#   bash deploy/hyperstack/report_failure.sh <run> <exit code> [log file]
set -euo pipefail
source "$(dirname "$0")/../common.sh"
RUN="${1:?usage: bash deploy/hyperstack/report_failure.sh <run> <exit code> [log file]}"
CODE="${2:?usage: bash deploy/hyperstack/report_failure.sh <run> <exit code> [log file]}"
LOG="${3:-$ROOT/$LOGS/train.log}"
[[ "$RUN" =~ ^[a-z0-9][a-z0-9_-]{1,62}$ ]] || die "run: lower-case letters, digits, _ and - (2-63)"
[[ "$CODE" =~ ^[0-9]+$ ]] && [ "$CODE" != 0 ] || die "exit code: a number other than 0 (a run that succeeded is not a failure)"

DIR="$LOGS/failure"                         # the file is written here, uploaded, then removed
source "$(dirname "$0")/handover_cli.sh"
handover_cli "$DIR"                         # the hand-over settings are checked before anything is written
mkdir -p "$ROOT/$DIR"
trap 'rm -rf "${ROOT:?}/${DIR:?}"' EXIT
{
  echo "run: $RUN"
  echo "exit code: $CODE"
  echo "host: $(hostname)"
  echo "time: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  echo "log: $LOG (last 100 lines)"
  echo "----"
  tail -n 100 "$LOG" 2>/dev/null || echo "(no log)"
} > "$ROOT/$DIR/FAILED"
awscli s3 cp "$SRC/FAILED" "s3://$BUCKET/handover/$RUN/FAILED" --only-show-errors --no-progress
ok "reported: s3://$BUCKET/handover/$RUN/FAILED (the reaper deletes this VM and e-mails the log lines)"
