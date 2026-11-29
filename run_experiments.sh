#!/usr/bin/env bash
set -euo pipefail
# Run N trials of exp1 (performance) and exp2 (security) for ONE arm.
# Per-trial results are written to results/trials/ for the aggregators to pool.
#
# Usage (from repo root), once per arm:
#   VARIANT=serverless \
#     OTA_API_URL="$(cd infra/serverless && terraform output -raw ota_api_url)" \
#     VEHICLE_SECRET="<secret this arm was deployed with>" \
#     N_TRIALS=3 bash run_experiments.sh
#
# Key material: set TRUSTED_PRIVATE_KEY_PEM, or keep .trusted_key_pair.json in the
# repo root (the key the arms were deployed to trust). Use the SAME secret and key
# for every arm, or the signed requests will be rejected.

VARIANT="${VARIANT:?set VARIANT=serverless|container|serverless-provisioned}"
: "${OTA_API_URL:?set OTA_API_URL}"
: "${VEHICLE_SECRET:?set VEHICLE_SECRET}"
N_TRIALS="${N_TRIALS:-3}"
export VARIANT OTA_API_URL VEHICLE_SECRET

echo "== ${VARIANT}: ${N_TRIALS} trials of exp1 + exp2 =="
for t in $(seq 1 "${N_TRIALS}"); do
  echo "-- trial ${t}/${N_TRIALS} --"
  TRIAL="${t}" python3 experiments/exp1_performance.py
  TRIAL="${t}" python3 experiments/exp2_security.py
done
echo "== done: results/trials/exp{1,2}_${VARIANT}_t*.json =="
