"""
Experiment 3 — OTA Energy Model

Reads analysis/exp1_aggregate.json (produced by aggregate.py) and
applies an energy model to estimate power consumption per request and at
fleet scale across each concurrency level.

Energy model (SPECpower-derived, standard in cloud energy literature):
    E_request = (P_idle + utilisation * (P_peak - P_idle)) * duration_s
                + E_network

Where:
    P_idle      — variant-specific idle power (see constants below)
    P_peak      — variant-specific peak power (see constants below)
    utilisation = billed_ms / wall_ms  (proxy for CPU busy fraction)
    E_network   = 0.000072 kWh/GB * payload_kb / 1024 / 1024
                  (Aslan et al. 2018 — 0.06 kWh/GB network energy)

    billed_ms   — fixed fraction of mean_ms_mean (see NOTE below)

NOTE — billed_ms proxy:
    The aggregate carries no per-invocation compute time.  billed_ms is
    estimated as mean_ms * 0.12 (a flat 12 % compute fraction measured
    from process_ota pipeline timings during development).  This makes
    utilisation a constant 0.12 for every level; the energy difference
    across concurrency levels comes entirely from mean_ms scaling.
    Replace with CloudWatch billed-Duration means when available.

Fleet scale: project to 10k / 100k / 1M vehicles per day.

Outputs:
    results/exp3_{VARIANT}.json
    results/exp3_{VARIANT}.csv

Usage (run AFTER aggregate.py):
    python3 experiments/exp3_energy.py
    VARIANT=container python3 experiments/exp3_energy.py
    # or override the aggregate file:
    AGG_JSON=analysis/exp1_aggregate.json python3 experiments/exp3_energy.py
"""

import json
import csv
import os
import sys
from pathlib import Path
from datetime import datetime, timezone

# ── energy model constants ────────────────────────────────────────────────────

VARIANT = os.environ.get("VARIANT", "serverless")

# Lambda power envelope (W) — 2048 MB ≈ 1 vCPU (AWS allocates CPU proportional to memory)
# Lannelongue et al. 2021 (Green Algorithms): ~1.0 W idle / ~4.0 W peak per vCPU at this tier
_LAMBDA_IDLE_W = 1.0    # idle power for a warm 2048 MB / ~1 vCPU Lambda environment
_LAMBDA_PEAK_W = 4.0    # peak power during active compute (ECDSA + HMAC) at 1 vCPU

# Fargate power envelope (W) — 1 vCPU / 2048 MB task (infra/container/main.tf: cpu=1024)
# Hähnel et al. 2012 vCPU share model: idle ≈ 1 × 3.84 W TDP fraction; peak ≈ 1 × 6.0 W
# Task is always-on (not per-invocation); idle power is amortised across concurrent requests.
_FARGATE_IDLE_W = 3.84
_FARGATE_PEAK_W = 6.0

if VARIANT == "container":
    P_IDLE_W = _FARGATE_IDLE_W
    P_PEAK_W = _FARGATE_PEAK_W
else:
    P_IDLE_W = _LAMBDA_IDLE_W
    P_PEAK_W = _LAMBDA_PEAK_W

# Network energy coefficient (kWh per GB transferred) — Aslan et al. 2018
NETWORK_KWH_PER_GB = 0.06

# Approximate payload size per OTA request (KB) — auth_token + signature + PEM key
PAYLOAD_KB = 3.5

# PUE (Power Usage Effectiveness) of AWS data centres — AWS sustainability report 2023
AWS_PUE = 1.15

# Fleet projection scenarios (requests per day)
FLEET_SCENARIOS = {
    "10k_vehicles":  10_000,
    "100k_vehicles": 100_000,
    "1M_vehicles":   1_000_000,
}

# Carbon intensity — EU average grid (gCO2/kWh) — IEA 2023
CARBON_G_PER_KWH = 255.0

RESULTS_DIR  = Path(__file__).parent.parent / "results"
_ANALYSIS_DIR = Path(__file__).parent.parent / "analysis"
AGG_JSON     = Path(os.environ.get("AGG_JSON", _ANALYSIS_DIR / "exp1_aggregate.json"))


# ── energy model ──────────────────────────────────────────────────────────────

# def _energy_per_request_j(duration_ms: float, wall_ms: float) -> float:
#     """
#     Estimate energy (Joules) for one invocation.

#     duration_ms  — billed compute duration proxy (≈ pipeline compute time)
#     wall_ms      — end-to-end wall clock latency (includes network RTT)
#     """
#     duration_s   = duration_ms / 1000
#     utilisation  = min(duration_ms / wall_ms, 1.0) if wall_ms > 0 else 1.0

#     # compute energy (J)
#     power_w      = P_IDLE_W + utilisation * (P_PEAK_W - P_IDLE_W)
#     e_compute_j  = power_w * duration_s * AWS_PUE

#     # network energy (J) — convert kWh → J (1 kWh = 3_600_000 J)
#     payload_gb   = (PAYLOAD_KB / 1024) / 1024
#     e_network_j  = NETWORK_KWH_PER_GB * payload_gb * 3_600_000

#     return e_compute_j + e_network_j

def _energy_components_j(duration_ms: float, wall_ms: float) -> dict:
    duration_s  = duration_ms / 1000
    utilisation = min(duration_ms / wall_ms, 1.0) if wall_ms > 0 else 1.0
    power_w     = P_IDLE_W + utilisation * (P_PEAK_W - P_IDLE_W)
    e_compute_j = power_w * duration_s * AWS_PUE
    payload_gb  = (PAYLOAD_KB / 1024) / 1024
    e_network_j = NETWORK_KWH_PER_GB * payload_gb * 3_600_000
    return {"compute_j": e_compute_j, "network_j": e_network_j, "total_j": e_compute_j + e_network_j}


def _carbon_g(energy_j: float) -> float:
    """Convert Joules to grams of CO2."""
    energy_kwh = energy_j / 3_600_000
    return energy_kwh * CARBON_G_PER_KWH


def _fleet_projection(energy_per_req_j: float, n_per_day: int) -> dict:
    total_j      = energy_per_req_j * n_per_day
    total_kwh    = total_j / 3_600_000
    total_carbon = _carbon_g(total_j)
    return {
        "requests_per_day": n_per_day,
        "total_energy_j":   round(total_j, 4),
        "total_energy_kwh": round(total_kwh, 6),
        "total_carbon_g":   round(total_carbon, 4),
    }


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    RESULTS_DIR.mkdir(exist_ok=True)

    if not AGG_JSON.exists():
        sys.exit(f"ERROR: {AGG_JSON} not found — run analysis/aggregate.py first")

    agg = json.loads(AGG_JSON.read_text())
    if VARIANT not in agg:
        sys.exit(f"ERROR: variant '{VARIANT}' not in {AGG_JSON}. Available: {list(agg.keys())}")
    arm = agg[VARIANT]

    print("Experiment 3 — OTA Energy Model")
    print(f"Input      : {AGG_JSON}")
    print(f"Variant    : {VARIANT}  (P_idle={P_IDLE_W}W  P_peak={P_PEAK_W}W)")
    print(f"Model      : SPECpower-derived  PUE={AWS_PUE}  carbon={CARBON_G_PER_KWH}gCO2/kWh\n")

    energy_levels = []

    for k in sorted(arm, key=int):
        level       = arm[k]
        concurrency = level["concurrency"]
        mean_ms     = level.get("mean_ms_mean")
        p50_ms      = level.get("pooled_p50_ms")

        if not mean_ms or mean_ms <= 0 or p50_ms is None:
            print(f"  concurrency={concurrency}: skipping — missing mean_ms_mean or pooled_p50_ms")
            continue

        # real server-side compute (process_ota timings.total) when available;
        # fall back to the flat 12% proxy for aggregates predating compute capture
        _real = level.get("compute_ms_mean")
        billed_ms_estimate = _real if _real is not None else mean_ms * 0.12
        compute_source = "measured" if _real is not None else "proxy_0.12"

        # e_per_req_j  = _energy_per_request_j(billed_ms_estimate, mean_ms)
        # e_per_req_uj = e_per_req_j * 1_000_000   # microjoules — more readable
        # carbon_ug    = _carbon_g(e_per_req_j) * 1_000_000
        comp          = _energy_components_j(billed_ms_estimate, mean_ms)
        e_per_req_j   = comp["total_j"]
        e_per_req_uj  = e_per_req_j * 1_000_000
        e_compute_uj  = comp["compute_j"] * 1_000_000
        e_network_uj  = comp["network_j"] * 1_000_000
        carbon_ug           = _carbon_g(e_per_req_j)       * 1_000_000
        compute_carbon_ug   = _carbon_g(comp["compute_j"]) * 1_000_000

        fleet = {
            scenario: _fleet_projection(e_per_req_j, n)
            for scenario, n in FLEET_SCENARIOS.items()
        }

        row = {
            "concurrency":        concurrency,
            "n_trials":           level.get("n_trials"),
            "pooled_samples":     level.get("pooled_samples"),
            "mean_latency_ms":    mean_ms,
            "mean_ms_sd":         level.get("mean_ms_sd"),
            "p50_latency_ms":     p50_ms,
            "billed_ms_estimate": round(billed_ms_estimate, 3),
            "energy_per_req_uj":  round(e_per_req_uj, 4),
            "carbon_per_req_ug":  round(carbon_ug, 4),
            "fleet":              fleet,
            "energy_compute_uj": round(e_compute_uj,4), 
            "energy_network_uj": round(e_network_uj,4),
            "compute_carbon_ug": round(compute_carbon_ug,4),
            "compute_source": compute_source,
        }
        energy_levels.append(row)

        print(
            f"  concurrency={concurrency:>2}  billed≈{billed_ms_estimate:.1f}ms  "
            f"E_total={e_per_req_uj:,.0f}μJ  (compute={e_compute_uj:,.0f}  network={e_network_uj:,.0f})  "
            f"CO₂_compute={compute_carbon_ug:.4f}μg"
        )

        

    # ── fleet scale summary ───────────────────────────────────────────────────
    print("\n── Fleet Projections (concurrency=1, baseline) ──────────────────────")
    if energy_levels:
        baseline = energy_levels[0]
        print(f"  {'Scenario':<18} {'Energy kWh/day':>16} {'CO2 g/day':>12}")
        print("  " + "-" * 50)
        for scenario, proj in baseline["fleet"].items():
            print(
                f"  {scenario:<18} "
                f"{proj['total_energy_kwh']:>16.6f} "
                f"{proj['total_carbon_g']:>12.4f}"
            )

    # ── write JSON ────────────────────────────────────────────────────────────
    output = {
        "experiment": f"exp3_{VARIANT}_energy",
        "timestamp":  datetime.now(timezone.utc).isoformat(),
        "model": {
            "p_idle_w":            P_IDLE_W,
            "p_peak_w":            P_PEAK_W,
            "aws_pue":             AWS_PUE,
            "network_kwh_per_gb":  NETWORK_KWH_PER_GB,
            "payload_kb":          PAYLOAD_KB,
            "carbon_g_per_kwh":    CARBON_G_PER_KWH,
            "source":              "SPECpower + Lannelongue2021 + Aslan2018 + IEA2023",
        },
        "levels": energy_levels,
    }

    json_path = RESULTS_DIR / f"exp3_{VARIANT}.json"
    json_path.write_text(json.dumps(output, indent=2))
    print(f"\nJSON → {json_path}")

    # ── write CSV ─────────────────────────────────────────────────────────────
    csv_path = RESULTS_DIR / f"exp3_{VARIANT}.csv"
    with csv_path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "concurrency", "n_trials", "pooled_samples",
            "mean_latency_ms", "mean_ms_sd", "p50_latency_ms",
            "billed_ms_estimate", "energy_per_req_uj", "carbon_per_req_ug",
            "fleet_10k_kwh_day", "fleet_100k_kwh_day", "fleet_1M_kwh_day",
            "fleet_10k_carbon_g", "fleet_100k_carbon_g", "fleet_1M_carbon_g",
            "energy_compute_uj", "energy_network_uj", "compute_carbon_ug",
        ])
        for r in energy_levels:
            writer.writerow([
                r["concurrency"],
                r["n_trials"],
                r["pooled_samples"],
                r["mean_latency_ms"],
                r["mean_ms_sd"],
                r["p50_latency_ms"],
                r["billed_ms_estimate"],
                r["energy_per_req_uj"],
                r["carbon_per_req_ug"],
                r["fleet"]["10k_vehicles"]["total_energy_kwh"],
                r["fleet"]["100k_vehicles"]["total_energy_kwh"],
                r["fleet"]["1M_vehicles"]["total_energy_kwh"],
                r["fleet"]["10k_vehicles"]["total_carbon_g"],
                r["fleet"]["100k_vehicles"]["total_carbon_g"],
                r["fleet"]["1M_vehicles"]["total_carbon_g"],
                r["energy_compute_uj"], 
                r["energy_network_uj"], 
                r["compute_carbon_ug"]
            ])
    print(f"CSV  → {csv_path}")


if __name__ == "__main__":
    main()
