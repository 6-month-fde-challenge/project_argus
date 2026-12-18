#!/usr/bin/env bash
# One-screen health check of this machine and the ARGUS stack on it. The checks live in deploy/check.py (one
# implementation for Linux and Windows: .\argus.ps1 check); this wrapper keeps the Linux command working.
# The Hyperstack training VM has its own: deploy/hyperstack/check.sh (python deploy/hyperstack/hs.py check).
#   bash deploy/compose/check.sh           # quick: host, .env, data, images, runs, services
#   bash deploy/compose/check.sh --full    # + CUDA inside the training image, model access, the platform and stream tests
exec python3 "$(dirname "$0")/../check.py" "$@"
