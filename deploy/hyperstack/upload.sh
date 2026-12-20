#!/usr/bin/env bash
# Upload a finished run's bundle to the AWS hand-over prefix: s3://$ARGUS_MODEL_BUCKET/handover/<run>/.
# Runs ON the training VM (train.sh calls it after a run) or on any Linux / macOS machine with Docker or the AWS CLI.
#
#   bash deploy/hyperstack/upload.sh argus_prod_a100
#
# Credentials: ARGUS_HANDOVER_KEY_ID / ARGUS_HANDOVER_KEY_SECRET in .env - the upload-only key Terraform creates
# (`python deploy/ops.py handover-env --write` puts them in .env). It may only write under handover/: it can neither read
# nor delete anything. The files go first and bundle.json last, so the registrar Lambda only ever sees a complete
# bundle; it checks every sha256, copies the bundle to models/<run>/ and registers it in MLflow.
set -euo pipefail
source "$(dirname "$0")/../common.sh"
RUN="${1:?usage: bash deploy/hyperstack/upload.sh <run>}"
DIR="training/outputs/$RUN"
[ -f "$DIR/report.json" ] || die "no finished run $DIR (report.json missing)"
source "$(dirname "$0")/handover_cli.sh"
handover_cli "$DIR"

step "bundle.json for $RUN"
python3 deploy/hyperstack/bundle.py "$DIR"
DEST="s3://$BUCKET/handover/$RUN"
step "upload $DIR -> $DEST/"
# the same exclusions as bundle.py (EXCLUDE): checkpoints and optimizer / scheduler / RNG states stay behind
awscli s3 sync "$SRC" "$DEST/" --only-show-errors --no-progress \
  --exclude "*checkpoint-*" --exclude "*optimizer.pt" --exclude "*scheduler.pt" --exclude "*rng_state*" \
  --exclude "*.lock" --exclude "bundle.json" --exclude "*/__pycache__/*"
awscli s3 cp "$SRC/bundle.json" "$DEST/bundle.json" --only-show-errors --no-progress
ok "uploaded: $DEST/bundle.json last (the registrar checks the checksums and registers $RUN in MLflow)"
