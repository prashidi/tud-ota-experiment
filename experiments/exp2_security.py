"""
Experiment 2 — OTA Pipeline Security

Sends 200 OTA requests to the live POST /ota endpoint:
  - 75% legitimate  (valid auth + valid signature)
  - 25% malicious   split across 4 attack types:
        bad_auth        — forged/missing auth_token
        tampered_pkg    — package bytes modified after signing
        wrong_key       — signed with an untrusted key
        replay_sig      — signature from a different package reused

Usage:
    export VEHICLE_SECRET="<deployed secret>"
    export OTA_API_URL="https://<id>.execute-api.eu-west-1.amazonaws.com/dev/ota"
    export TRUSTED_PRIVATE_KEY_PEM="<pem>"   # optional; falls back to fresh key
    export VARIANT="serverless"              # or "container"
    python3 experiments/exp2_security.py

Output:
    results/exp2_<VARIANT>.json
    results/exp2_<VARIANT>.csv
"""

import os
import sys
import json
import hmac
import hashlib
import time
import csv
import random
import ssl
import urllib.error
import http.client
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

# ── config ────────────────────────────────────────────────────────────────────

API_URL           = os.environ.get("OTA_API_URL", "")
SECRET            = os.environ.get("VEHICLE_SECRET", "").encode()
_TRUSTED_PRIV_PEM = os.environ.get("TRUSTED_PRIVATE_KEY_PEM", "").replace("\\n", "\n").encode() or None
VARIANT           = os.environ.get("VARIANT", "serverless")

if not API_URL:
    sys.exit("ERROR: set OTA_API_URL")
if not SECRET:
    sys.exit("ERROR: set VEHICLE_SECRET")

N_TOTAL        = 200
MALICIOUS_RATE = 0.25
TIMEOUT_S      = 10.0
CONCURRENCY    = 5
RESULTS_DIR    = Path(__file__).parent.parent / "results"
RANDOM_SEED    = 42
ATTACK_TYPES   = ["bad_auth", "tampered_pkg", "wrong_key", "replay_sig"]
TRIAL = os.environ.get("TRIAL", "").strip()

# ── key material ──────────────────────────────────────────────────────────────

if _TRUSTED_PRIV_PEM:
    _trusted_key = serialization.load_pem_private_key(_TRUSTED_PRIV_PEM, password=None)
else:
    # fall back to .trusted_key_pair.json in repo root
    _key_file = Path(__file__).parent.parent / ".trusted_key_pair.json"
    if _key_file.exists():
        import json as _json
        _trusted_key = serialization.load_pem_private_key(
            _json.loads(_key_file.read_text())["priv"].encode(), password=None)
    else:
        sys.exit("ERROR: set TRUSTED_PRIVATE_KEY_PEM or create .trusted_key_pair.json")

_trusted_pub_pem = _trusted_key.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

_attacker_key = ec.generate_private_key(ec.SECP256R1())
_attacker_pub_pem = _attacker_key.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

VEHICLE_ID = "vehicle-sec-001"
PACKAGE    = b"firmware-v2.0.bin"
DECOY_PKG  = b"firmware-v1.9.bin"

_auth_token = hmac.new(SECRET, VEHICLE_ID.encode(), hashlib.sha256).hexdigest()
_valid_sig  = _trusted_key.sign(PACKAGE, ec.ECDSA(hashes.SHA256())).hex()
_decoy_sig  = _trusted_key.sign(DECOY_PKG, ec.ECDSA(hashes.SHA256())).hex()


# ── request builders ──────────────────────────────────────────────────────────

def _legit_request() -> dict:
    return {
        "vehicleId":  VEHICLE_ID,
        "auth_token": _auth_token,
        "package":    PACKAGE.decode(),
        "signature":  _valid_sig,
        "public_key": _trusted_pub_pem,
    }


def _malicious_request(attack: str) -> dict:
    base = _legit_request()
    if attack == "bad_auth":
        base["auth_token"] = hmac.new(b"wrong-secret", VEHICLE_ID.encode(), hashlib.sha256).hexdigest()
    elif attack == "tampered_pkg":
        base["package"] = "firmware-v2.0.bin-TAMPERED"
    elif attack == "wrong_key":
        base["signature"]  = _attacker_key.sign(PACKAGE, ec.ECDSA(hashes.SHA256())).hex()
        base["public_key"] = _attacker_pub_pem
    elif attack == "replay_sig":
        base["signature"] = _decoy_sig
    return base


# ── build plan ────────────────────────────────────────────────────────────────

def _build_plan() -> list[dict]:
    random.seed(RANDOM_SEED)
    n_malicious = int(N_TOTAL * MALICIOUS_RATE)
    n_legit     = N_TOTAL - n_malicious
    plan = [{"kind": "legit", "attack": None, "payload": _legit_request()} for _ in range(n_legit)]
    for i in range(n_malicious):
        attack = ATTACK_TYPES[i % len(ATTACK_TYPES)]
        plan.append({"kind": "malicious", "attack": attack, "payload": _malicious_request(attack)})
    random.shuffle(plan)
    return plan


# ── per-thread connection (keep-alive, avoids port exhaustion) ───────────────

_parsed   = urlparse(API_URL)
_SSL_CTX  = ssl.create_default_context() if _parsed.scheme == "https" else None
_HOST     = _parsed.netloc
_PATH     = _parsed.path

_local = __import__("threading").local()

def _conn() -> http.client.HTTPConnection:
    """Return a per-thread persistent connection."""
    if not hasattr(_local, "conn") or _local.conn is None:
        if _SSL_CTX:
            _local.conn = http.client.HTTPSConnection(_HOST, context=_SSL_CTX, timeout=TIMEOUT_S)
        else:
            _local.conn = http.client.HTTPConnection(_HOST, timeout=TIMEOUT_S)
    return _local.conn


# ── send one request (retry up to 3× on transport errors) ────────────────────

def _send(item: dict, max_retries: int = 3) -> dict:
    payload = json.dumps(item["payload"]).encode()
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(max_retries):
        t0 = time.perf_counter()
        try:
            conn = _conn()
            conn.request("POST", _PATH, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()                     # must fully read before reuse
            latency = time.perf_counter() - t0
            body = json.loads(raw or b"{}")
            # 200 = accepted, 403 = rejected — both are valid pipeline responses
            return {**item, "latency_ms": latency * 1000, "status_code": resp.status,
                    "pipeline_status": body.get("status"), "stage_failed": body.get("stage_failed"),
                    "timed_out": False, "audited": True, "attempts": attempt + 1}
        except (http.client.HTTPException, OSError, TimeoutError, ValueError) as e:
            # transport-level failure (dropped conn, partial read): reset and retry
            last_err = e
            try:
                if getattr(_local, "conn", None) is not None:
                    _local.conn.close()
            except Exception:
                pass
            _local.conn = None
            time.sleep(0.2 * (attempt + 1))
            continue
    # all retries exhausted — record loudly, never silently as a clean timeout
    return {**item, "latency_ms": None, "status_code": None, "pipeline_status": None,
            "stage_failed": None, "timed_out": True, "audited": False,
            "attempts": max_retries, "error": str(last_err)}
    


# ── metrics ───────────────────────────────────────────────────────────────────

def _compute_metrics(results: list[dict]) -> dict:
    legit     = [r for r in results if r["kind"] == "legit"]
    malicious = [r for r in results if r["kind"] == "malicious"]
    detected  = [r for r in malicious if r["pipeline_status"] == "rejected"]
    fp        = [r for r in legit if r["pipeline_status"] == "rejected"]
    audited   = [r for r in results if r["audited"]]
    errors    = [r for r in results if r.get("error")]

    detection_rate = len(detected) / len(malicious) * 100 if malicious else 0
    fp_rate        = len(fp) / len(legit) * 100 if legit else 0
    audit_pct      = len(audited) / len(results) * 100

    mttd_by_attack = {}
    for attack in ATTACK_TYPES:
        subset = [r for r in detected if r["attack"] == attack]
        mttd_by_attack[attack] = round(sum(r["latency_ms"] for r in subset) / len(subset), 2) if subset else None

    attack_breakdown = {}
    for attack in ATTACK_TYPES:
        subset = [r for r in malicious if r["attack"] == attack]
        det    = [r for r in subset if r["pipeline_status"] == "rejected"]
        attack_breakdown[attack] = {
            "total":          len(subset),
            "detected":       len(det),
            "detection_rate": round(len(det) / len(subset) * 100, 1) if subset else 0,
            "mttd_ms":        mttd_by_attack[attack],
            "stage_failed":   det[0]["stage_failed"] if det else None,
        }

    return {
        "n_total":                len(results),
        "n_legit":                len(legit),
        "n_malicious":            len(malicious),
        "n_detected":             len(detected),
        "n_false_positives":      len(fp),
        "n_errors":               len(errors),
        "detection_rate_pct":     round(detection_rate, 2),
        "false_positive_pct":     round(fp_rate, 2),
        "audit_completeness_pct": round(audit_pct, 2),
        "mttd_overall_ms":        round(sum(r["latency_ms"] for r in detected) / len(detected), 2) if detected else None,
        "mttd_by_attack_ms":      mttd_by_attack,
        "attack_breakdown":       attack_breakdown,
    }


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    RESULTS_DIR.mkdir(exist_ok=True)

    print(f"Experiment 2 — {VARIANT} OTA Security")
    print(f"Endpoint   : {API_URL}")
    print(f"Total reqs : {N_TOTAL}  ({int(N_TOTAL * (1 - MALICIOUS_RATE))} legit / {int(N_TOTAL * MALICIOUS_RATE)} malicious)")
    print(f"Attacks    : {ATTACK_TYPES}\n")

    plan    = _build_plan()
    results = [None] * len(plan)

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futures = {pool.submit(_send, item): i for i, item in enumerate(plan)}
        done = 0
        for future in as_completed(futures):
            idx = futures[future]
            results[idx] = future.result()
            done += 1
            if done % 20 == 0:
                print(f"  {done}/{N_TOTAL} completed...")

    metrics = _compute_metrics(results)

    print("\n── Security Metrics ─────────────────────────────────────────────────")
    print(f"  Detection rate      : {metrics['detection_rate_pct']}%  ({metrics['n_detected']}/{metrics['n_malicious']})")
    print(f"  False positive rate : {metrics['false_positive_pct']}%  ({metrics['n_false_positives']}/{metrics['n_legit']})")
    print(f"  MTTD (overall)      : {metrics['mttd_overall_ms']} ms")
    print(f"  Audit completeness  : {metrics['audit_completeness_pct']}%")
    if metrics["n_errors"]:
        print(f"  Transport errors    : {metrics['n_errors']} (check raw for details)")
    print("\n── Per-Attack Breakdown ─────────────────────────────────────────────")
    print(f"  {'Attack':<18} {'Total':>6} {'Detected':>9} {'Rate':>7} {'MTTD ms':>9} {'Stage'}")
    print("  " + "-" * 60)
    for attack, b in metrics["attack_breakdown"].items():
        print(
            f"  {attack:<18} {b['total']:>6} {b['detected']:>9} "
            f"{b['detection_rate']:>6}% {str(b['mttd_ms']):>9}  {b['stage_failed'] or '-'}"
        )

    output = {
        "experiment": f"exp2_{VARIANT}_security",
        "timestamp":  datetime.now(timezone.utc).isoformat(),
        "api_url":    API_URL,
        "variant":    VARIANT,
        "config": {
            "n_total": N_TOTAL,
            "malicious_rate": MALICIOUS_RATE,
            "attack_types": ATTACK_TYPES,
            "random_seed": RANDOM_SEED,
        },
        "metrics": metrics,
        "raw":     [{k: v for k, v in r.items() if k != "payload"} for r in results],
    }

    suffix  = f"_t{TRIAL}" if TRIAL else ""
    out_dir = (RESULTS_DIR / "trials") if TRIAL else RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"exp2_{VARIANT}{suffix}.json"
    json_path.write_text(json.dumps(output, indent=2))
    print(f"\nJSON → {json_path}")

    csv_path = out_dir / f"exp2_{VARIANT}{suffix}.csv"
    with csv_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["attack_type", "total", "detected", "detection_rate_pct", "mttd_ms", "stage_failed"])
        for attack, b in metrics["attack_breakdown"].items():
            writer.writerow([attack, b["total"], b["detected"], b["detection_rate"], b["mttd_ms"], b["stage_failed"]])
        writer.writerow(["OVERALL", metrics["n_malicious"], metrics["n_detected"],
                         metrics["detection_rate_pct"], metrics["mttd_overall_ms"], ""])
    print(f"CSV  → {csv_path}")


if __name__ == "__main__":
    main()
