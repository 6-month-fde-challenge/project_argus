# shellcheck shell=bash
# Sourced by upload.sh, upload_partial.sh and report_failure.sh (after common.sh): the AWS CLI with the upload-only hand-over key.
#   handover_cli <local folder>   ->  sets BUCKET, SRC (the folder as the CLI sees it) and the function awscli
# The key (ARGUS_HANDOVER_KEY_ID / _SECRET in .env, from `python deploy/ops.py handover-env`) may only write under
# s3://<bucket>/handover/: it can neither read nor delete anything.
# shellcheck disable=SC2034  # BUCKET and SRC are read by the scripts that source this file
handover_cli() {
  HANDOVER_DIR="$1"               # global: awscli runs after this function returned
  BUCKET="$(env_get ARGUS_MODEL_BUCKET)"; KEY_ID="$(env_get ARGUS_HANDOVER_KEY_ID)"; KEY_SECRET="$(env_get ARGUS_HANDOVER_KEY_SECRET)"
  REGION="$(env_get AWS_REGION)"; REGION="${REGION:-ap-south-1}"
  [ -n "$BUCKET" ] && [ -n "$KEY_ID" ] && [ -n "$KEY_SECRET" ] \
    || die "ARGUS_MODEL_BUCKET, ARGUS_HANDOVER_KEY_ID and ARGUS_HANDOVER_KEY_SECRET must be set in .env (python deploy/ops.py handover-env)"
  # the AWS CLI when installed, else its official image (nothing to install on the VM)
  if command -v aws >/dev/null 2>&1; then
    awscli() { AWS_ACCESS_KEY_ID="$KEY_ID" AWS_SECRET_ACCESS_KEY="$KEY_SECRET" AWS_SESSION_TOKEN="" AWS_REGION="$REGION" aws "$@"; }
    SRC="$HANDOVER_DIR"
  else
    # AWS_ENDPOINT_URL only when set (an emulator such as Floci; never on AWS)
    ENDPOINT=(); [ -z "${AWS_ENDPOINT_URL:-}" ] || ENDPOINT=(-e "AWS_ENDPOINT_URL=$AWS_ENDPOINT_URL")
    # and the emulator's Docker network (the local rehearsal: Floci answers as host "aws" there), never on AWS
    [ -z "${AWS_ENDPOINT_URL:-}" ] || [ -z "${ARGUS_AWS_CLI_NETWORK:-}" ] || ENDPOINT+=(--network "$ARGUS_AWS_CLI_NETWORK")
    awscli() { $DOCKER run --rm -e AWS_ACCESS_KEY_ID="$KEY_ID" -e AWS_SECRET_ACCESS_KEY="$KEY_SECRET" -e AWS_REGION="$REGION" \
                 "${ENDPOINT[@]}" -v "$ROOT/$HANDOVER_DIR:/bundle:ro" amazon/aws-cli:2.27.50 "$@"; }
    SRC="/bundle"
  fi
}
