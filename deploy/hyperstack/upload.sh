#!/usr/bin/env bash
# Upload a finished run's bundle to the AWS hand-over prefix: s3://$ARGUS_MODEL_BUCKET/handover/<run>/.
# Runs ON the training VM (train.sh calls it after a run) or on any Linux / macOS machine with Docker or the AWS CLI.
#
#   bash deploy/hyperstack/upload.sh argus_prod_a100
#
# Credentials: ARGUS_HANDOVER_KEY_ID / ARGUS_HANDOVER_KEY_SECRET in .env - the upload-only key Terraform creates
# (`python deploy/ops.py handover-env` prints the lines). It may only write under handover/: it can neither read
# nor delete anything. The files go first and bundle.json last, so the registrar Lambda only ever sees a complete
# bundle; it checks every sha256, copies the bundle to models/<run>/ and registers it in MLflow.
set -euo pipefail
source "$(dirname "$0")/../common.sh"
RUN="${1:?usage: bash deploy/hyperstack/upload.sh <run>}"
DIR="training/outputs/$RUN"
[ -f "$DIR/report.json" ] || die "no finished run $DIR (report.json missing)"
BUCKET="$(env_get ARGUS_MODEL_BUCKET)"; KEY_ID="$(env_get ARGUS_HANDOVER_KEY_ID)"; KEY_SECRET="$(env_get ARGUS_HANDOVER_KEY_SECRET)"
REGION="$(env_get AWS_REGION)"; REGION="${REGION:-ap-south-1}"
[ -n "$BUCKET" ] && [ -n "$KEY_ID" ] && [ -n "$KEY_SECRET" ] \
  || die "ARGUS_MODEL_BUCKET, ARGUS_HANDOVER_KEY_ID and ARGUS_HANDOVER_KEY_SECRET must be set in .env (python deploy/ops.py handover-env)"

step "bundle.json for $RUN"
python3 deploy/hyperstack/bundle.py "$DIR"

# the AWS CLI when installed, else its official image (nothing to install on the VM)
if command -v aws >/dev/null 2>&1; then
  awscli() { AWS_ACCESS_KEY_ID="$KEY_ID" AWS_SECRET_ACCESS_KEY="$KEY_SECRET" AWS_SESSION_TOKEN="" AWS_REGION="$REGION" aws "$@"; }
  SRC="$DIR"
else
  # AWS_ENDPOINT_URL only when set (an emulator such as Floci; never on AWS)
  ENDPOINT=(); [ -z "${AWS_ENDPOINT_URL:-}" ] || ENDPOINT=(-e "AWS_ENDPOINT_URL=$AWS_ENDPOINT_URL")
  awscli() { $DOCKER run --rm -e AWS_ACCESS_KEY_ID="$KEY_ID" -e AWS_SECRET_ACCESS_KEY="$KEY_SECRET" -e AWS_REGION="$REGION" \
               "${ENDPOINT[@]}" -v "$ROOT/$DIR:/bundle:ro" amazon/aws-cli:2.27.50 "$@"; }
  SRC="/bundle"
fi
DEST="s3://$BUCKET/handover/$RUN"
step "upload $DIR -> $DEST/"
# the same exclusions as bundle.py (EXCLUDE): checkpoints and optimizer / scheduler / RNG states stay behind
awscli s3 sync "$SRC" "$DEST/" --only-show-errors --no-progress \
  --exclude "*checkpoint-*" --exclude "*optimizer.pt" --exclude "*scheduler.pt" --exclude "*rng_state*" \
  --exclude "*.lock" --exclude "bundle.json" --exclude "*/__pycache__/*"
awscli s3 cp "$SRC/bundle.json" "$DEST/bundle.json" --only-show-errors --no-progress
ok "uploaded: $DEST/bundle.json last (the registrar checks the checksums and registers $RUN in MLflow)"
