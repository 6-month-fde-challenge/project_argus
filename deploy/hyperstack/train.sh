#!/usr/bin/env bash
# Run ON the training VM. One ladder run of a profile in tmux session "train" (survives SSH drops); when it finishes,
# the run's bundle (bundle.json with every file's sha256) is uploaded to the S3 hand-over prefix if the VM has the
# hand-over settings (ARGUS_MODEL_BUCKET, ARGUS_HANDOVER_KEY_ID / _SECRET in .env).
#
#   PROFILE=prod  bash deploy/hyperstack/train.sh                  # prod_a100: the production run
#   PROFILE=smoke bash deploy/hyperstack/train.sh                  # the test profile
#   PROFILE=prod  bash deploy/hyperstack/train.sh --set pilot.max_steps=30   # extra pipeline arguments
#   PROFILE=my_profile bash deploy/hyperstack/train.sh                # any other profile of training/configs
#   RESUME=1 RUN_NAME=argus_prod_202612 PROFILE=prod bash deploy/hyperstack/train.sh   # continue a failed run from
#                                                                     # its first unfinished stage
#   RUN_NAME=argus_prod_202612 PROFILE=prod bash deploy/hyperstack/train.sh   # another run name than the profile's
#   UPLOAD_ONLY=1 bash deploy/hyperstack/train.sh <run>            # no training: upload an existing run's bundle
#   NO_UPLOAD=1 ...                                                # train, keep the run on the VM only
#   FORCE=1 ...                                                    # replace a run still in progress
#   SYNC=1  ...                                                    # download data changes first (default: cached)
# Follow:  tail -f training/outputs/_logs/train.log      or  tmux attach -t train   (detach: Ctrl-B then D)
# Done when the log's last line is "[train.sh] finished with exit code N" (N=0: trained and, if set, uploaded).
set -euo pipefail
source "$(dirname "$0")/../common.sh"

if [ "${UPLOAD_ONLY:-0}" = "1" ]; then
  RUN="${1:?usage: UPLOAD_ONLY=1 bash deploy/hyperstack/train.sh <run>}"
  exec bash deploy/hyperstack/upload.sh "$RUN"
fi

PROFILE="$(resolve_profile)" || exit 1
CFG="$(config_for_profile "$PROFILE")"
RUN="$(run_for_profile "$PROFILE")"
[ -f "training/configs/$CFG.yaml" ] || die "no profile training/configs/$CFG.yaml"
if [ -n "${RUN_NAME:-}" ]; then   # another run name than the profile's (the retrain Lambda dates its runs)
  [[ "$RUN_NAME" =~ ^[a-z0-9][a-z0-9_-]{1,62}$ ]] || die "RUN_NAME: lower-case letters, digits, _ and - (2-63)"
  RUN="$RUN_NAME"
fi
[ -n "$RUN" ] || die "training/configs/$CFG.yaml has no run_name"

if tmux has-session -t train 2>/dev/null; then
  [ "${FORCE:-0}" = "1" ] || die "a training run is in progress (tmux 'train'): tail -f $LOGS/train.log, or FORCE=1 to replace it"
  tmux kill-session -t train
fi

# shellcheck disable=SC2206  # $DOCKER is "docker" or "sudo docker"
CMD=($DOCKER compose run --rm -T trainer python -m argus_ft.pipeline --config "configs/$CFG.yaml")
[ "${SYNC:-0}" = "1" ] || CMD+=(--no-sync)
[ -z "${RUN_NAME:-}" ] || CMD+=(--set "run_name=$RUN")
if [ "${RESUME:-0}" = "1" ]; then   # continue training/outputs/<run> from its first unfinished stage
  [ -f "training/outputs/$RUN/report.json" ] || die "RESUME=1: training/outputs/$RUN/report.json is missing (nothing to resume)"
  CMD+=(--resume)
fi
CMD+=("$@")
UPLOAD=1
[ "${NO_UPLOAD:-0}" = "1" ] && UPLOAD=0
{ [ -n "$(env_get ARGUS_MODEL_BUCKET)" ] && [ -n "$(env_get ARGUS_HANDOVER_KEY_ID)" ]; } || UPLOAD=0
LOG="$ROOT/$LOGS/train.log"
RUNNER="$ROOT/$LOGS/.train_runner.sh"  # what tmux runs: exact argv, any quoting, under bash
{
  echo "#!/usr/bin/env bash"
  printf 'cd %q\n' "$ROOT"
  # with the hand-over set: the run's progress to S3 every minute while it trains (the AWS console shows it live)
  [ "$UPLOAD" = "1" ] && printf 'bash deploy/hyperstack/live_upload.sh %q --loop >/dev/null 2>&1 & live=$!\n' "$RUN"
  printf '{ echo %q; %s; } 2>&1 | tee -a %q\n' "> ${CMD[*]}" "$(printf '%q ' "${CMD[@]}")" "$LOG"
  echo 'code=${PIPESTATUS[0]}'
  # the trainer runs as root and saves some model files owner-only (0600): give the run to this user, or the bundle's
  # sha256 and the upload cannot read them (Permission denied after a whole training)
  # shellcheck disable=SC2016
  printf '[ -d %q ] && %s run --rm -v %q --entrypoint chown argus-training:latest -R %q /o\n' \
    "training/outputs/$RUN" "$DOCKER" "$ROOT/training/outputs/$RUN:/o" "$(id -u):$(id -g)"
  # the training log goes with the run (bundle, laptop copy, models/<run>/train.log on AWS)
  printf '[ -d %q ] && cp %q %q\n' "training/outputs/$RUN" "$LOG" "training/outputs/$RUN/train.log"
  if [ "$UPLOAD" = "1" ]; then
    printf 'kill "$live" 2>/dev/null; wait "$live" 2>/dev/null; bash deploy/hyperstack/live_upload.sh %q >/dev/null 2>&1\n' "$RUN"
    # a finished run is handed over even when acceptance said NO-GO: the registrar records it as rejected. A run that
    # failed half way is never registered: its finished stages go to handover/<run>/partial.tar, to resume it later
    printf 'if [ -f %q ] && [ "$code" = 0 ]; then bash deploy/hyperstack/upload.sh %q 2>&1 | tee -a %q; up=${PIPESTATUS[0]}; [ "$code" = 0 ] && code=$up;\n' \
      "training/outputs/$RUN/report.json" "$RUN" "$LOG"
    printf 'elif [ -f %q ]; then bash deploy/hyperstack/upload_partial.sh %q 2>&1 | tee -a %q || true; fi\n' \
      "training/outputs/$RUN/report.json" "$RUN" "$LOG"
    # a failed run (no report, a failed stage, a failed upload) is reported to s3://.../handover/<run>/FAILED: the
    # retrain Lambda's reaper deletes the VM within 30 minutes and e-mails the log lines
    printf '[ "$code" = 0 ] || bash deploy/hyperstack/report_failure.sh %q "$code" %q 2>&1 | tee -a %q\n' "$RUN" "$LOG" "$LOG"
  fi
  printf 'echo "[train.sh] finished with exit code $code" | tee -a %q\n' "$LOG"
} > "$RUNNER"
: > "$LOG"
tmux new-session -d -s train "bash '$RUNNER'"
sleep 10
if ! tmux has-session -t train 2>/dev/null && ! grep -q "finished with exit code 0" "$LOGS/train.log"; then
  tail -n 30 "$LOGS/train.log"; die "training failed to start"
fi
echo "Training $PROFILE (configs/$CFG.yaml -> training/outputs/$RUN) started in tmux 'train'."
echo "  follow : tail -f $LOGS/train.log"
[ "$UPLOAD" = "1" ] && echo "  then   : uploaded to s3://$(env_get ARGUS_MODEL_BUCKET)/handover/$RUN/ (the registrar registers it)" \
  || echo "  then   : the run stays on this VM (no hand-over settings, or NO_UPLOAD=1): download it with hs.py download $RUN"
