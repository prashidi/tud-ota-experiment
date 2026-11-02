"""
Experiment 1 — Serverless OTA Pipeline Performance

Hits the live POST /ota endpoint at concurrency levels 1/5/10/25/50.
Each level sends N_REQUESTS requests (≥30), measures wall-clock latency
per request, and reports P50/P95/P99, throughput (req/s), and timeout%.

Usage:
    export VEHICLE_SECRET="<deployed secret>"
    export OTA_API_URL="https://<id>.execute-api.eu-west-1.amazonaws.com/dev/ota"
    python3 experiments/exp1_performance.py

Output:
    results/exp1_serverless.json   — raw + aggregated results
    results/exp1_serverless.csv    — one row per concurrency level
"""

import os
import sys
import json
import hmac
import hashlib
import time
import statistics
import csv
import threading
import ssl, http.client
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from datetime import datetime, timezone

import random

import urllib.request
import urllib.error

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

# ── config ────────────────────────────────────────────────────────────────────

API_URL = os.environ.get("OTA_API_URL", "")
SECRET  = os.environ.get("VEHICLE_SECRET", "").encode()
VARIANT = os.environ.get("VARIANT", "")
_TRUSTED_PRIV_PEM = os.environ.get("TRUSTED_PRIVATE_KEY_PEM", "").replace("\\n", "\n").encode() or None

if not API_URL:
    sys.exit("ERROR: set OTA_API_URL")
if not SECRET:
    sys.exit("ERROR: set VEHICLE_SECRET")
if not VARIANT:
    sys.exit("ERROR: set VARIANT")

CONCURRENCY_LEVELS = [1, 5, 10, 25, 50]
N_REQUESTS         = 50       # requests per concurrency level (≥30)
TIMEOUT_S          = 10.0     # per-request timeout
RESULTS_DIR        = Path(__file__).parent.parent / "results"

# ── trial / warm-up / ordering controls ──────────────────────────────────────
TRIAL           = os.environ.get("TRIAL", "").strip()           # "1".."N"; blank = single flat run
WARMUP_REQUESTS = int(os.environ.get("WARMUP_REQUESTS", "30"))  # discarded pre-measurement requests
SHUFFLE_LEVELS  = os.environ.get("SHUFFLE_LEVELS", "1") != "0"  # randomise level order (removes ordering confound)
_SEED_ENV       = os.environ.get("RANDOM_SEED", "")
_RNG            = random.Random(int(_SEED_ENV)) if _SEED_ENV else random.Random()
LEVEL_MAX_RETRIES  = int(os.environ.get("LEVEL_MAX_RETRIES", "3"))
LEVEL_RETRY_WAIT_S = float(os.environ.get("LEVEL_RETRY_WAIT_S", "10"))

# ── build a valid signed request once — reused across all requests ────────────

_PACKAGE    = b"firmware-v2.0.bin"

_parsed  = urlparse(API_URL)
_IS_TLS  = _parsed.scheme == "https"
_HOST    = _parsed.netloc
_PATH    = _parsed.path or "/"
_SSL_CTX = ssl.create_default_context() if _IS_TLS else None
_tls_local = threading.local()

if _TRUSTED_PRIV_PEM:
    _private_key = serialization.load_pem_private_key(_TRUSTED_PRIV_PEM, password=None)
else:
    _key_file = Path(__file__).parent.parent / ".trusted_key_pair.json"
    if _key_file.exists():
        import json as _json
        _private_key = serialization.load_pem_private_key(
            _json.loads(_key_file.read_text())["priv"].encode(), password=None)
    else:
        sys.exit("ERROR: set TRUSTED_PRIVATE_KEY_PEM or create .trusted_key_pair.json")
_public_key_pem = _private_key.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

_signature  = _private_key.sign(_PACKAGE, ec.ECDSA(hashes.SHA256())).hex()

def _build_payload(i: int) -> bytes:
    vehicle_id = f"vehicle-perf-{i:04d}"
    auth_token = hmac.new(SECRET, vehicle_id.encode(), hashlib.sha256).hexdigest()
    return json.dumps({
        "vehicleId":  vehicle_id,
        "auth_token": auth_token,
        "package":    _PACKAGE.decode(),
        "signature":  _signature,
        "public_key": _public_key_pem,
    }).encode()

def _parse_body(raw: bytes) -> dict:
    """Parse a response body as JSON; a non-JSON body (ALB/API-GW HTML error page)
    becomes a non-pipeline error dict instead of crashing the whole run."""
    try:
        return json.loads(raw or b"{}")
    except (json.JSONDecodeError, ValueError):
        return {"error": "non-json body", "raw": raw[:120].decode("utf-8", "replace")}

def _conn() -> http.client.HTTPConnection:
    c = getattr(_tls_local, "conn", None)
    if c is None:
        c = (http.client.HTTPSConnection(_HOST, context=_SSL_CTX, timeout=TIMEOUT_S)
            if _IS_TLS else http.client.HTTPConnection(_HOST, timeout=TIMEOUT_S))
        _tls_local.conn = c
    return c

# ── single request ────────────────────────────────────────────────────────────

def _send_request(i: int) -> dict:
    """One POST /ota over a per-thread KEEP-ALIVE connection (mirrors exp2).
    Returns absolute t0/t1 (perf_counter) so overlap/concurrency can be derived,
    in addition to the latency/status/body the aggregation already uses."""
    payload = _build_payload(i)
    headers = {"Content-Type": "application/json"}
    t0 = time.perf_counter()
    last = None
    for attempt in range(3):
        try:
            conn = _conn()
            conn.request("POST", _PATH, body=payload, headers=headers)
            resp = conn.getresponse()
            raw  = resp.read()                      # must fully read before reuse
            t1 = time.perf_counter()
            return {"t0": t0, "t1": t1, "latency": t1 - t0,
                    "status_code": resp.status, "body": _parse_body(raw),
                    "timed_out": False}
        except (http.client.HTTPException, OSError, TimeoutError, ValueError) as exc:
            last = exc
            try:
                if getattr(_tls_local, "conn", None) is not None:
                    _tls_local.conn.close()
            except Exception:
                pass
            _tls_local.conn = None
            time.sleep(0.2 * (attempt + 1))
    t1 = time.perf_counter()
    return {"t0": t0, "t1": t1, "latency": t1 - t0,
            "status_code": None, "body": {"error": str(last)}, "timed_out": True}

def _warmup(n: int, concurrency: int) -> None:
    """Fire n requests at the given concurrency and discard the results.

    Warms Lambda execution environments / Fargate gunicorn workers and opens
    TCP keep-alive connections BEFORE measurement, so the first measured level
    doesn't absorb cold-start + connection-setup cost. Together with randomised
    level order this removes the run-order confound where later levels appear
    faster only because earlier levels warmed the system.
    """
    if n <= 0:
        return
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        for fut in as_completed([pool.submit(_send_request, i) for i in range(n)]):
            fut.result()


def concurrency_metrics(records, target_n):
    intervals = [(r["t0"], r["t1"]) for r in records if "t0" in r and "t1" in r]
    if not intervals:
        return {"target_n": target_n, "peak_inflight": 0, "mean_inflight": 0.0,
                "ratio_serial_over_wall": 0.0, "wall_s": 0.0, "serial_sum_s": 0.0}
    events = []
    for s, e in intervals:
        events.append((s, +1)); events.append((e, -1))
    events.sort(key=lambda x: (x[0], -x[1]))   # ties: starts before ends → inclusive peak
    cur = peak = 0
    for _, delta in events:
        cur += delta
        peak = max(peak, cur)
    t_start = min(s for s, _ in intervals)
    t_end   = max(e for _, e in intervals)
    wall_s  = t_end - t_start
    serial_sum_s = sum(e - s for s, e in intervals)
    mean_inflight = serial_sum_s / wall_s if wall_s > 0 else 0.0
    return {"target_n": target_n, "peak_inflight": peak,
            "mean_inflight": round(mean_inflight, 2),
            "ratio_serial_over_wall": round(mean_inflight, 2),  # same quantity
            "wall_s": round(wall_s, 4), "serial_sum_s": round(serial_sum_s, 4)}

# ── run one concurrency level ─────────────────────────────────────────────────

def _run_level(concurrency: int, n: int) -> dict:
    results   = [None] * n
    lock      = threading.Lock()
    completed = [0]

    wall_start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(_send_request, i): i for i in range(n)}
        for future in as_completed(futures):
            idx = futures[future]
            results[idx] = future.result()
            with lock:
                completed[0] += 1

    wall_elapsed = time.perf_counter() - wall_start

    conc_check = concurrency_metrics(results, concurrency)

    timed_out   = sum(1 for r in results if r["timed_out"])
    accepted    = sum(1 for r in results if r["body"].get("status") == "accepted")
    rejected    = sum(1 for r in results if r["body"].get("status") == "rejected")
    
    # VALID = a real pipeline decision. Anything else (HTTP 5xx, empty body) is
    # infrastructure noise and must NOT enter the latency sample.
    valid       = [r for r in results if not r["timed_out"]
                    and r["body"].get("status") in ("accepted", "rejected")]
    invalid     = len(results) - timed_out - len(valid)
    latencies   = [r["latency"] for r in valid]
    compute_ms_vals = [
        r["body"]["timings"]["total"] * 1000 
        for r in valid
        if isinstance(r["body"].get("timings"), dict)
        and r["body"]["timings"].get("total") is not None
    ]

    latencies_sorted = sorted(latencies)

    def percentile(data, p):
        if not data:
            return None
        k = (len(data) - 1) * p / 100
        lo, hi = int(k), min(int(k) + 1, len(data) - 1)
        return data[lo] + (data[hi] - data[lo]) * (k - lo)

    return {
        "concurrency":   concurrency,
        "n_requests":    n,
        "n_completed":   len(latencies),
        "n_timed_out":   timed_out,
        "n_accepted":    accepted,
        "n_rejected":    rejected,
        "n_invalid":     invalid,
        "timeout_pct":   round(timed_out / n * 100, 2),
        "throughput_rps": round(n / wall_elapsed, 2),
        "wall_s":        round(wall_elapsed, 3),
        "p50_ms":        round(percentile(latencies_sorted, 50) * 1000, 2) if latencies_sorted else None,
        "p95_ms":        round(percentile(latencies_sorted, 95) * 1000, 2) if latencies_sorted else None,
        "p99_ms":        round(percentile(latencies_sorted, 99) * 1000, 2) if latencies_sorted else None,
        "mean_ms":       round(statistics.mean(latencies) * 1000, 2) if latencies else None,
        "min_ms":        round(min(latencies) * 1000, 2) if latencies else None,
        "max_ms":        round(max(latencies) * 1000, 2) if latencies else None,
        "raw_latencies_ms": [round(l * 1000, 3) for l in latencies],
        "compute_ms":       round(statistics.mean(compute_ms_vals), 3) if compute_ms_vals else None,
        "raw_compute_ms":   [round(v, 3) for v in compute_ms_vals],
        "concurrency_check": conc_check,
    }

def _run_level_validated(concurrency: int, n: int) -> dict:
    """Retry a level while any request returns a non-pipeline (HTTP error) response.
    Transient API-Gateway/ALB 5xx never reach the pipeline, so they are infra noise:
    retry the whole level, and abort the trial (rather than record contaminated data)
    if it cannot come clean."""
    last = None
    for attempt in range(1, LEVEL_MAX_RETRIES + 1):
        last = _run_level(concurrency, n)
        if last["n_invalid"] == 0 and last["n_timed_out"] == 0:
            return last
        print(f"    ⚠ c={concurrency} attempt {attempt}/{LEVEL_MAX_RETRIES}: "
            f"{last['n_invalid']} invalid, {last['n_timed_out']} timeouts — "
            f"retry in {LEVEL_RETRY_WAIT_S}s", flush=True)
        time.sleep(LEVEL_RETRY_WAIT_S)
    raise RuntimeError(
        f"level c={concurrency} still had {last['n_invalid']} invalid / "
        f"{last['n_timed_out']} timed-out responses after {LEVEL_MAX_RETRIES} retries — "
        f"aborting trial, not writing contaminated results.")

# ── main ──────────────────────────────────────────────────────────────────────

def main():
    RESULTS_DIR.mkdir(exist_ok=True)

    # Measurement order is randomised to remove the sequential-warm-up confound;
    # results are still emitted sorted by concurrency for stable downstream parsing.
    run_levels = list(CONCURRENCY_LEVELS)
    if SHUFFLE_LEVELS:
        _RNG.shuffle(run_levels)

    trial_label = f"  (trial {TRIAL})" if TRIAL else ""
    print(f"Experiment 1 — {VARIANT} OTA Performance{trial_label}")
    print(f"Endpoint : {API_URL}")
    print(f"Requests : {N_REQUESTS} per level")
    print(f"Levels   : {CONCURRENCY_LEVELS}   (run order: {run_levels})")
    print(f"Warm-up  : {WARMUP_REQUESTS} requests @ concurrency {max(CONCURRENCY_LEVELS)}\n")

    _warmup(WARMUP_REQUESTS, max(CONCURRENCY_LEVELS))

    # results_by_conc = {}
    # for c in run_levels:
    #     print(f"  concurrency={c:>2} ... ", end="", flush=True)
    #     r = _run_level(c, N_REQUESTS)
    #     results_by_conc[c] = r
    #     print(
    #         f"P50={r['p50_ms']}ms  P95={r['p95_ms']}ms  P99={r['p99_ms']}ms  "
    #         f"tput={r['throughput_rps']}rps  timeout={r['timeout_pct']}%"
    #     )
    results_by_conc = {}
    try:
        for c in run_levels:
            print(f"  concurrency={c:>2} ... ", end="", flush=True)
            r = _run_level_validated(c, N_REQUESTS)
            results_by_conc[c] = r
            print(
                f"P50={r['p50_ms']}ms  P95={r['p95_ms']}ms  P99={r['p99_ms']}ms  "
                f"tput={r['throughput_rps']}rps  invalid={r['n_invalid']}  timeout={r['timeout_pct']}%"
            )
    except RuntimeError as exc:
        print(f"\n🚨 {exc}")
        sys.exit(2)

    # emit sorted by concurrency regardless of run order
    all_levels = [results_by_conc[c] for c in sorted(results_by_conc)]

    output = {
        "experiment":      f"exp1_{VARIANT}_performance",
        "timestamp":       datetime.now(timezone.utc).isoformat(),
        "api_url":         API_URL,
        "variant":         VARIANT,
        "trial":           TRIAL or None,
        "n_requests":      N_REQUESTS,
        "timeout_s":       TIMEOUT_S,
        "warmup_requests": WARMUP_REQUESTS,
        "run_order":       run_levels,
        "levels":          all_levels,
    }

    suffix  = f"_t{TRIAL}" if TRIAL else ""
    out_dir = (RESULTS_DIR / "trials") if TRIAL else RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / f"exp1_{VARIANT}{suffix}.json"
    json_path.write_text(json.dumps(output, indent=2))
    print(f"\nJSON → {json_path}")

    csv_path = out_dir / f"exp1_{VARIANT}{suffix}.csv"
    csv_cols = [
        "concurrency", "n_requests", "n_completed", "n_timed_out",
        "n_accepted", "n_rejected", "n_invalid", "timeout_pct", "throughput_rps",
        "wall_s", "p50_ms", "p95_ms", "p99_ms", "mean_ms", "min_ms", "max_ms",
    ]
    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=csv_cols, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_levels)
    print(f"CSV  → {csv_path}")

    print("\n── Summary (sorted by concurrency) ──────────────────────────────────")
    print(f"{'Conc':>6} {'P50ms':>8} {'P95ms':>8} {'P99ms':>8} {'tput':>8} {'timeout%':>9}")
    print("-" * 58)
    for r in all_levels:
        print(
            f"{r['concurrency']:>6} {str(r['p50_ms']):>8} {str(r['p95_ms']):>8} "
            f"{str(r['p99_ms']):>8} {r['throughput_rps']:>8} {r['timeout_pct']:>8}%"
        )

    print("\n── Concurrency sanity check ──")
    print(f"{'Conc':>6} {'peak_inflight':>14} {'mean_inflight':>14}")
    for r in all_levels:
        cc = r.get("concurrency_check", {})
        print(f"{r['concurrency']:>6} {cc.get('peak_inflight'):>14} {cc.get('mean_inflight'):>14}")

if __name__ == "__main__":
    main()
