#!/usr/bin/env bash
# Standalone shadow pilot. Run after the existing predictor. Default dry run.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec 9>/tmp/qf-group-eta-initial.lock
flock -n 9 || exit 0
docker compose run --rm -T --no-deps --entrypoint uv \
  -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e MKL_NUM_THREADS=1 \
  group-eta run --no-sync python -m scripts.group_eta_initial_shadow "$@"
