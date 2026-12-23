#!/usr/bin/env bash
# Run ON the Hyperstack training VM (Ubuntu 22.04 / 24.04 image with the NVIDIA driver). Safe to re-run.
# The VM only trains (Plan D): no scoring, no UI, no tokens. `python deploy/hyperstack/hs.py pipeline` runs this for
# you after creating the VM; by hand:
#
#   PROFILE=prod  bash deploy/hyperstack/setup_vm.sh   # prod (Qwen2.5-7B, Mistral-7B, Qwen2.5-1.5B pilots)
#   PROFILE=smoke bash deploy/hyperstack/setup_vm.sh   # the test profile (tiny models)
#
#  1. checks: NVIDIA GPU, free disk
#  2. Docker Engine + compose plugin + NVIDIA Container Toolkit (skipped when present), tmux, curl
#  3. .env (HF_TOKEN optional; the S3 hand-over settings are optional) and the dataset argus_sample_data/data present
#  4. the training image
#  5. the dataset prepared (argus_sample_data -> training/data), and every model of the profile pre-downloaded (gated
#     access checked first),
#     so paid GPU time is never spent downloading
set -euo pipefail
source "$(dirname "$0")/../common.sh"
PROFILE="$(resolve_profile)" || exit 1
CFG="$(config_for_profile "$PROFILE")"

step "1/5 checks"
command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null || die "no NVIDIA driver / GPU visible: pick a GPU flavour with an NVIDIA image"
ok "GPU: $(nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader | head -1)"
free_gb() { df -Pk "$1" | awk 'NR==2{print int($4/1024/1024)}'; }
FREE_GB=$(free_gb .)
[ "$FREE_GB" -ge 40 ] || die "only ${FREE_GB} GB free for $ROOT; need >= 40 GB (data, model cache, runs)"
ok "disk for the repo ($ROOT): ${FREE_GB} GB free"

step "2/5 Docker, NVIDIA Container Toolkit, tmux"
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
APT="$SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600"
# no automatic package updates on a training VM: an upgrade mid-run reloads systemd, which cuts a running container off
# the GPU. Stopped, not disabled: disabling reloads systemd itself, and the VM lives for one run only.
$SUDO systemctl stop apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
need=(); for p in tmux curl ca-certificates gnupg python3; do dpkg -s "$p" >/dev/null 2>&1 || need+=("$p"); done
[ ${#need[@]} -eq 0 ] || { $APT update -y && $APT install -y "${need[@]}"; }
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | $SUDO sh       # Docker Engine + compose plugin, official convenience script
fi
if ! dpkg -s nvidia-container-toolkit >/dev/null 2>&1; then
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | $SUDO gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
    | $SUDO tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null
  $APT update -y && $APT install -y nvidia-container-toolkit
  $SUDO nvidia-ctk runtime configure --runtime=docker && $SUDO systemctl restart docker
fi
# NVIDIA's fix for "Failed to initialize NVML" / "No CUDA GPUs are available" after a systemd daemon-reload (Docker's
# systemd cgroup driver): /dev/char symlinks for the NVIDIA devices let a running container keep the GPU. Seen on a
# console-started VM: the image's boot steps disabled nvidia-fabricmanager just after training had started.
$SUDO nvidia-ctk system create-dev-char-symlinks --create-all >/dev/null 2>&1 \
  || info "nvidia-ctk could not create /dev/char symlinks (an older toolkit): a systemd reload during training may cut the GPU"
id -nG "$USER" | grep -qw docker || { $SUDO usermod -aG docker "$USER"; info "added $USER to the docker group (new SSH sessions use docker without sudo)"; }
if docker info >/dev/null 2>&1; then DOCKER="docker"; else DOCKER="sudo docker"; fi
DOCKER_ROOT=$($DOCKER info --format '{{.DockerRootDir}}')
DOCKER_FREE=$(free_gb "$DOCKER_ROOT")
[ "$DOCKER_FREE" -ge 30 ] || $DOCKER image inspect argus-training:latest >/dev/null 2>&1 || die "only ${DOCKER_FREE} GB \
free for Docker images in $DOCKER_ROOT; need >= 30 GB (the training image is about 13 GB). Use a large-root-disk \
flavour, or point Docker's data-root at a larger disk (/etc/docker/daemon.json), then re-run"
ok "disk for Docker images ($DOCKER_ROOT): ${DOCKER_FREE} GB free"
$DOCKER run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu24.04 nvidia-smi -L >/dev/null || die "containers cannot see the GPU (NVIDIA Container Toolkit)"
ok "$($DOCKER --version | cut -d, -f1), $($DOCKER compose version --short) and GPU inside containers"

step "3/5 .env"
[ -f .env ] || { touch .env; chmod 600 .env; }
[ -O .env ] || $SUDO chown "$USER": .env
[ -f argus_sample_data/data/manifest.json ] \
  || die "no dataset in $ROOT/argus_sample_data/data (hs.py pushes it with the code; a console-started VM downloads it)"
[ -n "$(env_get ARGUS_PROFILE)" ] || env_set ARGUS_PROFILE "$PROFILE"
if [ -n "$(env_get ARGUS_MODEL_BUCKET)" ] && [ -n "$(env_get ARGUS_HANDOVER_KEY_ID)" ]; then
  ok "S3 hand-over set (s3://$(env_get ARGUS_MODEL_BUCKET)/handover/): finished runs are uploaded to AWS"
else
  info "no S3 hand-over settings (ARGUS_MODEL_BUCKET / ARGUS_HANDOVER_KEY_*): runs stay on this VM until downloaded"
fi
ok ".env ready (profile $PROFILE -> configs/$CFG.yaml)"

step "4/5 the training image (first build 15-25 min)"
compose build trainer
ok "image: $($DOCKER images --filter reference='argus-training' --format '{{.Repository}}:{{.Tag}} {{.Size}}' | head -1)"

step "5/5 data and model weights"
compose run --rm --no-deps -T trainer python -m argus_ft.dataset
compose run --rm --no-deps -T trainer python -m argus_ft.prefetch --config "configs/$CFG.yaml"
ok "data in training/data, models in training/.hf_cache"

echo -e "\n\033[32mVM ready.\033[0m  Next: PROFILE=$PROFILE bash deploy/hyperstack/train.sh"
