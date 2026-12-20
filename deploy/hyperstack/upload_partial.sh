#!/usr/bin/env bash
# Runs ON the training VM when a run fails (train.sh): the run's finished stages, as one tar file, to
# s3://<bucket>/handover/<run>/partial.tar with the upload-only hand-over key, so a new VM can resume the run from
# its first unfinished stage (console: Launch -> resume; `{"action": "start", "resume": true}` to the retrain Lambda).
# A failed run is never registered: the registrar acts on handover/<run>/bundle.json only, and deletes partial.tar
# together with the rest of handover/<run>/ once the resumed run is registered (the bucket expires handover/ after
# 14 days: the window to resume).
#
#   bash deploy/hyperstack/upload_partial.sh <run>
# Left out, as in every bundle: checkpoints and optimizer / scheduler / RNG states (bundle.py EXCLUDE). The tar is
# streamed (no second copy on the disk); --expected-size lets the CLI pick part sizes for large runs.
set -euo pipefail
source "$(dirname "$0")/../common.sh"
RUN="${1:?usage: bash deploy/hyperstack/upload_partial.sh <run>}"
[[ "$RUN" =~ ^[a-z0-9][a-z0-9_-]{1,62}$ ]] || die "run: lower-case letters, digits, _ and - (2-63)"
DIR="training/outputs/$RUN"
[ -f "$DIR/report.json" ] || die "no run $DIR to keep (report.json missing: no stage finished)"
source "$(dirname "$0")/handover_cli.sh"
handover_cli "training/outputs"

EXCLUDES=(--exclude="*checkpoint-*" --exclude="*optimizer.pt" --exclude="*scheduler.pt" --exclude="*rng_state*"
          --exclude="*.lock" --exclude="bundle.json" --exclude="*/__pycache__/*")
BYTES=$(du -sb "$DIR" | cut -f1)
EXPECTED=$(( BYTES + BYTES / 10 + 10 * 1024 * 1024 ))
DEST="s3://$BUCKET/handover/$RUN/partial.tar"
step "the finished stages of $RUN -> $DEST ($(( BYTES / 1024 / 1024 )) MB)"
# the AWS CLI reads the tar from stdin ("-"); through its image that needs -i
if command -v aws >/dev/null 2>&1; then
  tar -C training/outputs -cf - "${EXCLUDES[@]}" "$RUN" \
    | awscli s3 cp - "$DEST" --expected-size "$EXPECTED" --only-show-errors --no-progress
else
  ENDPOINT=(); [ -z "${AWS_ENDPOINT_URL:-}" ] || ENDPOINT=(-e "AWS_ENDPOINT_URL=$AWS_ENDPOINT_URL")
  # the rehearsal's VM: the emulator is host "aws" on its Docker network only (as in handover_cli.sh)
  [ -z "${AWS_ENDPOINT_URL:-}" ] || [ -z "${ARGUS_AWS_CLI_NETWORK:-}" ] || ENDPOINT+=(--network "$ARGUS_AWS_CLI_NETWORK")
  tar -C training/outputs -cf - "${EXCLUDES[@]}" "$RUN" \
    | $DOCKER run --rm -i -e AWS_ACCESS_KEY_ID="$KEY_ID" -e AWS_SECRET_ACCESS_KEY="$KEY_SECRET" -e AWS_REGION="$REGION" \
        "${ENDPOINT[@]}" amazon/aws-cli:2.27.50 s3 cp - "$DEST" --expected-size "$EXPECTED" --only-show-errors --no-progress
fi
ok "kept for resume: $DEST (resume the run on a new VM; it starts from its first unfinished stage)"
