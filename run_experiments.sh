#!/usr/bin/env bash
set -euo pipefail
# Usage (from repo root):
#   VARIANT=serverless OTA_API_URL="https://.../dev/ota" VEHICLE_SECRET="..." \
#     bash run_experiments.sh
#   VARIANT=container  OTA_API_URL="http://<alb-dns>/ota"  VEHICLE_SECRET="..." \
#     bash run_experiments.sh

VARIANT="${VARIANT:?set VARIANT=serverless or container}"
: "${OTA_API_URL:?set OTA_API_URL}"
: "${VEHICLE_SECRET:?set VEHICLE_SECRET}"
export OTA_API_URL VEHICLE_SECRET VARIANT

# ── generate or reuse trusted key pair ───────────────────────────────────────
KEY_FILE=".trusted_key_pair.json"
if [ -f "$KEY_FILE" ]; then
  echo "== reusing trusted key pair from $KEY_FILE =="
else
  echo "== generating trusted ECDSA key pair =="
  python3 - <<'PY'
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
import json
priv = ec.generate_private_key(ec.SECP256R1())
pub_pem  = priv.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
priv_pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
with open(".trusted_key_pair.json", "w") as f:
    json.dump({"pub": pub_pem, "priv": priv_pem}, f)
print("written")
PY
fi

export TRUSTED_PUBLIC_KEY_PEM=$(python3 -c "import json; print(json.load(open('$KEY_FILE'))['pub'])")
export TRUSTED_PRIVATE_KEY_PEM=$(python3 -c "import json; print(json.load(open('$KEY_FILE'))['priv'])")

# ── deploy trusted key to the stack ──────────────────────────────────────────
echo "== deploying TRUSTED_PUBLIC_KEY_PEM to $VARIANT stack =="
if [ "$VARIANT" = "serverless" ]; then
  (cd infra/serverless && terraform apply -auto-approve \
    -var="vehicle_secret=${VEHICLE_SECRET}" \
    -var="trusted_public_key_pem=${TRUSTED_PUBLIC_KEY_PEM}")
else
  # sync current public key into auto.tfvars so terraform always deploys the matching key
  python3 -c "
import json
key = json.load(open('$KEY_FILE'))['pub']
with open('infra/container/trusted_key.auto.tfvars', 'w') as f:
    f.write('trusted_public_key_pem = ' + json.dumps(key) + '\n')
"
  (cd infra/container && terraform apply -auto-approve \
    -var="vehicle_secret=${VEHICLE_SECRET}" \
    -var="desired_count=2")
  echo "== waiting for ECS rolling deploy to stabilise =="
  aws ecs wait services-stable \
    --cluster fleetlyx-ota-cluster \
    --services fleetlyx-ota-svc \
    --region "${AWS_DEFAULT_REGION:-eu-west-1}"
  echo "== ECS stable =="
fi

echo "== exp1 performance ($VARIANT) =="
python3 experiments/exp1_performance.py

echo "== exp2 security ($VARIANT) =="
python3 experiments/exp2_security.py

echo "== exp3 energy ($VARIANT) =="
EXP1_JSON="results/exp1_${VARIANT}.json" python3 experiments/exp3_energy.py

echo "== done — results/*_${VARIANT}.* =="
ls -1 results/*_"${VARIANT}".* 2>/dev/null || true
