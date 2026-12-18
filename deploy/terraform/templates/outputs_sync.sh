# The console task's outputs-sync container (aws-cli image, sh): every 60 s, the small files of the runs into the
# platform's outputs folder, so the console's Runs page shows them.
#   models/<run>/          registered runs (reports, metrics, events, the training log, bundle.json)
#   handover/<run>/live/   runs still training on Hyperstack (events.jsonl, report.json, train.log; live_upload.sh)
# A live run's folder is excluded from the models/ sync, whose --delete would otherwise remove its files each minute.
# Environment: BUCKET (the models bucket), OUT (default /workspace/outputs), LIVE (staging, default /tmp/live),
# ONCE=1 (one round, for the tests).
OUT="$${OUT:-/workspace/outputs}"
LIVE="$${LIVE:-/tmp/live}"
while true; do
  aws s3 sync "s3://$BUCKET/handover/" "$LIVE/" --exclude '*' --include '*/live/*' --delete --only-show-errors --no-progress
  set --
  for d in "$LIVE"/*/live; do
    [ -d "$d" ] || continue
    run=$(basename "$(dirname "$d")")
    if aws s3api head-object --bucket "$BUCKET" --key "models/$run/bundle.json" >/dev/null 2>&1; then
      continue                                    # registered meanwhile: models/ has the final files
    fi
    set -- "$@" --exclude "$run/*"
    mkdir -p "$OUT/$run"
    for f in "$d"/*; do                           # replaced in one step: a reader never sees a half-written file
      cp -f "$f" "$OUT/$run/.$(basename "$f").tmp" && mv -f "$OUT/$run/.$(basename "$f").tmp" "$OUT/$run/$(basename "$f")"
    done
  done
  aws s3 sync "s3://$BUCKET/models/" "$OUT/" --exclude '*' --include '*.json' --include '*.md' --include '*.jsonl' \
    --include '*.log' --delete "$@" --only-show-errors --no-progress
  [ "$${ONCE:-0}" = "1" ] && break
  sleep 60
done
