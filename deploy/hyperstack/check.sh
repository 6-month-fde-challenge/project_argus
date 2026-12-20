#!/usr/bin/env bash
# Run ON the training VM any time: is it ready to train, and what is it doing?
#   bash deploy/hyperstack/check.sh           # GPU, disk, Docker, .env, data, the training image, runs
#   bash deploy/hyperstack/check.sh --full    # + a real forward pass on the GPU inside the training image,
#                                             #   gated-model access for the profile, and the training tests
source "$(dirname "$0")/../common.sh"
FAILS=0
fail() { bad "$*"; FAILS=$((FAILS + 1)); }

echo "ARGUS training VM check  ($(hostname), $(date '+%F %T'), $ROOT)"
echo "[host]"
if nvidia-smi >/dev/null 2>&1; then ok "GPU: $(nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader | head -1)"
else fail "nvidia-smi failed (no GPU / driver)"; fi
FREE_GB=$(df -Pk . | awk 'NR==2{print int($4/1024/1024)}')
[ "$FREE_GB" -ge 20 ] && ok "disk free: ${FREE_GB} GB" || fail "disk free only ${FREE_GB} GB"
$DOCKER info >/dev/null 2>&1 && ok "docker: $($DOCKER --version | cut -d, -f1)" || fail "docker not running (sudo systemctl start docker)"
command -v tmux >/dev/null && ok "tmux installed" || fail "tmux missing (setup_vm.sh)"

echo "[.env]"
[ -f argus_sample_data/data/manifest.json ] && ok "dataset argus_sample_data/data present" \
  || fail "dataset argus_sample_data/data missing (push the code again: hs.py push)"
info "profile: ${PROFILE:-$(env_get ARGUS_PROFILE)}  HF_TOKEN $([ -n "$(env_get HF_TOKEN)" ] && echo set || echo unset)"
[ -n "$(env_get ARGUS_HANDOVER_KEY_ID)" ] && ok "S3 hand-over set (s3://$(env_get ARGUS_MODEL_BUCKET)/handover/)" \
  || info "no S3 hand-over settings: runs stay on this VM until downloaded"

echo "[data + image]"
for s in train validation holdout; do
  n=$(ls training/data/raw/training/sft/$s/*.jsonl.gz 2>/dev/null | wc -l)
  [ "$n" -gt 0 ] && ok "sft/$s: $n files" || fail "sft/$s missing (setup_vm.sh step 5)"
done
for t in features labels transactions customers; do
  [ -f "training/data/db/$t.parquet" ] || fail "table snapshot $t.parquet missing (setup_vm.sh step 5)"
done
$DOCKER image inspect argus-training:latest >/dev/null 2>&1 && ok "image argus-training" || fail "image argus-training missing (setup_vm.sh step 4)"

echo "[runs]"
tmux has-session -t train 2>/dev/null && info "training RUNNING -> tail -f $LOGS/train.log" || info "no training running"
[ -f "$LOGS/train.log" ] && info "last log line: $(tail -n 1 "$LOGS/train.log" | cut -c1-120)"
# shellcheck disable=SC2045  # newest first by mtime; run names are [a-z0-9_-]
for d in $(ls -1dt training/outputs/*/ 2>/dev/null); do
  name=$(basename "$d"); case "$name" in _*|mlruns) continue ;; esac
  [ -f "${d}report.json" ] || continue
  python3 - "${d}report.json" "$name" <<'EOF' 2>/dev/null || info "$name: report.json unreadable"
import json, sys
r = json.load(open(sys.argv[1])); st = r.get("stages", {})
failed = [k for k, v in st.items() if v.get("status") == "failed"]
acc = st.get("acceptance", {})
print(f"  ..   {sys.argv[2]}: {len(st)} stages, " + (f"FAILED at {failed[0]}" if failed else "ok")
      + (f", holdout {acc.get('verdict', acc.get('status', '?'))}"
         + (f" ({', '.join(acc['failing'])})" if acc.get('failing') else "") if acc else ""))
EOF
done

if [ "${1:-}" = "--full" ]; then
  echo "[full]"
  # a real forward pass on the GPU (not only "CUDA is available"): catches a driver / toolkit mismatch before a paid run
  compose run --rm --no-deps -T trainer python -c "
import torch
assert torch.cuda.is_available(), 'no CUDA'
x = torch.randn(1024, 1024, device='cuda', dtype=torch.bfloat16)
y = (x @ x).float().sum().item()
print(torch.__version__, torch.cuda.get_device_name(0), 'forward pass ok')" >/tmp/argus_torch 2>&1 \
    && ok "GPU forward pass in the training image: $(tail -1 /tmp/argus_torch)" || { fail "GPU in the training image:"; tail -5 /tmp/argus_torch; }
  CHECK_PROFILE="${PROFILE:-$(env_get ARGUS_PROFILE)}"
  if [ -n "$CHECK_PROFILE" ]; then
    cfg="$(config_for_profile "$CHECK_PROFILE")"
    compose run --rm --no-deps -T trainer python -m argus_ft.prefetch --config "configs/$cfg.yaml" --check-only >/tmp/argus_pf 2>&1 \
      && ok "model access for $cfg" || { fail "model access for $cfg:"; grep FAIL /tmp/argus_pf; }
  else
    info "no profile chosen yet (ARGUS_PROFILE): model access not checked"
  fi
  compose run --rm --no-deps -T -v "$ROOT/training/tests:/workspace/tests:ro" -v "$ROOT/training/pytest.ini:/workspace/pytest.ini:ro" \
    trainer sh -c "pip install -q pytest==9.2.0 && python -B -m pytest -q -p no:cacheprovider tests" \
    >/tmp/argus_tt 2>&1 && ok "training tests: $(tail -1 /tmp/argus_tt)" || { fail "training tests:"; tail -15 /tmp/argus_tt; }
fi

echo
[ "$FAILS" -eq 0 ] && echo -e "\033[32mALL GOOD\033[0m" || { echo -e "\033[31m$FAILS problem(s)\033[0m: fix the FAIL lines above"; exit 1; }
