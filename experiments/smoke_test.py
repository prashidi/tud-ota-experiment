"""
Smoke test for the deployed OTA /ota endpoint.

NOT thesis submission code — deployment sanity check only.

Usage:
    export VEHICLE_SECRET="<deployed secret>"
    python3 experiments/smoke_test.py 'https://<id>.execute-api.eu-west-1.amazonaws.com/dev/ota'

Tests:
    1. valid request          → HTTP 200  status=accepted
    2. tampered signature     → HTTP 403  stage_failed=signature
    3. bad auth token         → HTTP 403  stage_failed=auth
"""

import os
import sys
import json
import hmac
import hashlib
import urllib.request
import urllib.error

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

API_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("API_URL", "")
SECRET  = os.environ.get("VEHICLE_SECRET", "").encode()

if not API_URL:
    sys.exit("ERROR: provide the /ota URL as arg 1 or set API_URL")
if not SECRET:
    sys.exit("ERROR: set VEHICLE_SECRET to the value the Lambda was deployed with")

# generate a fresh ECDSA key pair for this test run
_priv    = ec.generate_private_key(ec.SECP256R1())
_pub_pem = _priv.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

VEHICLE_ID = "vehicle-smoke-001"
PACKAGE    = "firmware-v2.0.bin"


def valid_request() -> dict:
    auth = hmac.new(SECRET, VEHICLE_ID.encode(), hashlib.sha256).hexdigest()
    sig  = _priv.sign(PACKAGE.encode(), ec.ECDSA(hashes.SHA256())).hex()
    return {
        "vehicleId":  VEHICLE_ID,
        "auth_token": auth,
        "package":    PACKAGE,
        "signature":  sig,
        "public_key": _pub_pem,
    }


def post(body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(name, code, body, want_code, want_status, want_stage=None) -> bool:
    ok = code == want_code and body.get("status") == want_status
    if want_stage:
        ok = ok and body.get("stage_failed") == want_stage
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: HTTP {code} {json.dumps(body)[:160]}")
    return ok


def main():
    results = []

    # 1) valid request → 200 accepted
    c, b = post(valid_request())
    results.append(check("valid", c, b, 200, "accepted"))

    # 2) tampered signature → 403 rejected at signature stage
    bad = valid_request()
    bad["signature"] = "00" * 70
    c, b = post(bad)
    results.append(check("tampered-signature", c, b, 403, "rejected", "signature"))

    # 3) bad auth token → 403 rejected at auth stage
    bad = valid_request()
    bad["auth_token"] = "badtoken" * 8
    c, b = post(bad)
    results.append(check("bad-auth", c, b, 403, "rejected", "auth"))

    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
