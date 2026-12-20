# The console task's outputs-sync container (aws-cli image, sh): every 60 s, the small files of the runs into the
# platform's outputs folder, so the console's Runs page shows them.
#   models/<run>/          registered runs (reports, metrics, events, the training log, bundle.json)
#   handover/<run>/live/   runs still training on Hyperstack (events.jsonl, report.json, train.log; live_upload.sh)
#   s3://<data bucket>/dataset/<version>/data/  the version dataset/current.json names (the one in the database, so
#                          a rolled-back dataset is shown; the highest version only while no pointer exists): the
#                          dataset's reference files (manifest, quality report, dictionary, rules) and its validation
#                          transactions, into DATA/raw: the Dataset page and the scoring playground's samples (never
#                          the training files or the tables)
# A live run's folder is excluded from the models/ sync, whose --delete would otherwise remove its files each minute.
# Environment: BUCKET (the models bucket), DATA_BUCKET (the data bucket; unset: no dataset), OUT (default
# /workspace/outputs), DATA (default /workspace/data), LIVE (staging, default /tmp/live), ONCE=1 (one round, for tests).
OUT="$${OUT:-/workspace/outputs}"
DATA="$${DATA:-/workspace/data}"
LIVE="$${LIVE:-/tmp/live}"
while true; do
  if [ -n "$${DATA_BUCKET:-}" ]; then
    pre=$(aws s3 cp "s3://$DATA_BUCKET/dataset/current.json" - 2>/dev/null \
      | sed -n 's|.*"prefix": *"\(dataset/[^"]*/data/\)".*|\1|p')
    if [ -z "$pre" ]; then
      ver=$(aws s3api list-objects-v2 --bucket "$DATA_BUCKET" --prefix dataset/ --delimiter / \
        --query 'CommonPrefixes[].Prefix' --output text 2>/dev/null | tr '\t' '\n' | grep -v '^None$' | sort -V | tail -n 1)
      [ -n "$ver" ] && pre="$${ver}data/"
    fi
    [ -n "$pre" ] && aws s3 sync "s3://$DATA_BUCKET/$pre" "$DATA/raw/" --exclude '*' --include '*.json' \
      --include 'DATA_CARD.md' --include 'parquet/transactions/validation/*' --only-show-errors --no-progress
  fi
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
