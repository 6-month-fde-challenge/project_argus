#!/usr/bin/env bash
# Shared by the deploy shell scripts (deploy/compose/*.sh on a Linux Docker host, deploy/hyperstack/*.sh on the
# training VM): run from the repository root (argus_solution/), print helpers, .env access, the profile choice.
# Sourced, never run on its own.

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
# shellcheck disable=SC2034  # ROOT is used by the scripts that source this file
ROOT="$(pwd)"
LOGS="training/outputs/_logs"            # same place as the UI's console logs
DEPLOY_OUT="training/outputs/_deploy"    # state the scripts hand to each other (the Hyperstack VM record, ...)
mkdir -p "$LOGS" "$DEPLOY_OUT"

ok()   { echo -e "  \033[32mOK\033[0m   $*"; }
bad()  { echo -e "  \033[31mFAIL\033[0m $*"; }
info() { echo -e "  \033[33m..\033[0m   $*"; }
step() { echo; echo -e "\033[1;34m=== [$(date '+%H:%M:%S')] $*\033[0m"; }
die()  { echo -e "\033[31m$*\033[0m" >&2; exit 1; }

# docker without sudo once the user is in the docker group; sudo docker right after setup_vm.sh added it
if docker info >/dev/null 2>&1; then DOCKER="docker"; else DOCKER="sudo docker"; fi
compose() { $DOCKER compose "$@"; }

env_get() {  # value of KEY in .env (last one wins), empty if absent
  [ -f .env ] && grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '\r' || true
}

env_set() {  # set KEY=VALUE in .env (replace or append), keeps the file private
  touch .env && chmod 600 .env
  if grep -qE "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi
}

env_ensure_secret() {  # generate a random value for KEY once
  [ -n "$(env_get "$1")" ] || { env_set "$1" "$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"; info "generated $1 in .env"; }
}

# host ports (docker-compose.yml): .env overrides, defaults otherwise. Containers keep their internal ports.
UI_PORT="$(env_get ARGUS_UI_PORT)";               UI_PORT="${UI_PORT:-3000}"
API_PORT="$(env_get ARGUS_API_PORT)";             API_PORT="${API_PORT:-8090}"
MLFLOW_PORT="$(env_get ARGUS_MLFLOW_PORT)";       MLFLOW_PORT="${MLFLOW_PORT:-5000}"
SCORING_PORT="$(env_get ARGUS_SCORING_PORT)";     SCORING_PORT="${SCORING_PORT:-8080}"
EXPLAINER_PORT="$(env_get ARGUS_EXPLAINER_PORT)"; EXPLAINER_PORT="${EXPLAINER_PORT:-8000}"
STREAM_PORT="$(env_get ARGUS_STREAM_PORT)";       STREAM_PORT="${STREAM_PORT:-8003}"

# profile -> its training config (training/configs/<config>.yaml) and the run it produces
config_for_profile() {
  case "$1" in
    prod)  echo "prod_a100" ;;
    smoke) echo "smoke" ;;
    *)     echo "$1" ;;  # any training/configs/<name>.yaml
  esac
}
run_for_profile() {
  local cfg; cfg="$(config_for_profile "$1")"
  local run; run="$(grep -E '^run_name:' "training/configs/$cfg.yaml" 2>/dev/null | awk '{print $2}' | tr -d '\r')"
  # a profile that extends another inherits its run_name
  if [ -z "$run" ]; then
    local parent; parent="$(grep -E '^extends:' "training/configs/$cfg.yaml" 2>/dev/null | awk '{print $2}' | tr -d '\r')"
    [ -n "$parent" ] && run="$(run_for_profile "${parent%.yaml}")"
  fi
  echo "$run"
}

# The profile is never assumed: PROFILE on the command line (one run), else ARGUS_PROFILE in .env (the UI's Settings
# page sets it), else stop. prod trains the production run; smoke is the test profile (its runs are never served).
resolve_profile() {
  local p="${PROFILE:-$(env_get ARGUS_PROFILE)}"
  if [ -z "$p" ]; then
    echo -e "\033[31mChoose a profile: PROFILE=prod|smoke bash $0   (or ARGUS_PROFILE in .env / the UI's Settings page)\033[0m" >&2
    echo "  prod   prod_a100 on an A100 80GB: the production run" >&2
    echo "  smoke  the test profile: every stage with tiny models (~20 min); its runs are tagged test, never served" >&2
    return 1
  fi
  # prod, smoke, or any other profile of training/configs (made on the Profiles page or by hand; base is not a run)
  case "$p" in
    prod|smoke) ;;
    *) if [[ ! "$p" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]] || [ "$p" = base ] || [ "$p" = prod_a100 ] \
            || [ ! -f "training/configs/$p.yaml" ]; then
         echo "unknown profile '$p': prod, smoke or a profile in training/configs (not base; prod_a100 is prod)" >&2; return 1
       fi ;;
  esac
  echo "$p"
}
