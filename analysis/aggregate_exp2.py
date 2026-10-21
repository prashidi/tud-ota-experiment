#!/usr/bin/env python3
"""
Aggregate Experiment 2 (security) across trials. Detection/FP are deterministic
(seeded) — reported as a range + validity check. MTTD gets mean±sd error bars,
overall and per-attack, plus a cross-arm comparison.

Reads results/trials/exp2_<variant>_t*.json. Outputs analysis/exp2_aggregate.{json,csv}.
Usage: python3 analysis/aggregate_exp2.py --variants serverless container serverless-provisioned
"""
import argparse, csv, glob, json, statistics
from pathlib import Path

ATTACKS = ["bad_auth", "tampered_pkg", "wrong_key", "replay_sig"]

def _mean_sd(vals):
    vals = [v for v in vals if v is not None]
    if not vals: return None, None
    return statistics.mean(vals), (statistics.stdev(vals) if len(vals) >= 2 else 0.0)

def load(trials_dir, variant):
    out = []
    for f in sorted(glob.glob(str(trials_dir / f"exp2_{variant}_t*.json"))):
        try:
            out.append((f, json.loads(Path(f).read_text())))
        except (OSError, json.JSONDecodeError) as e:
            print(f"  ! skip {f}: {e}")
    return out

def aggregate(trials):
    ms  = [d["metrics"] for _f, d in trials]
    det = [m["detection_rate_pct"] for m in ms]
    fp  = [m["false_positive_pct"] for m in ms]
    errs = sum(m.get("n_errors", 0) for m in ms)
    o_mean, o_sd = _mean_sd([m.get("mttd_overall_ms") for m in ms])
    per_attack = {}
    for a in ATTACKS:
        mean, sd = _mean_sd([m.get("mttd_by_attack_ms", {}).get(a) for m in ms])
        per_attack[a] = {"mttd_mean_ms": round(mean, 2) if mean is not None else None,
                        "mttd_sd_ms":   round(sd, 2)   if sd   is not None else None}
    return {
        "n_trials": len(ms),
        "detection_pct_min": min(det) if det else None,
        "detection_pct_max": max(det) if det else None,
        "fp_pct_min": min(fp) if fp else None,
        "fp_pct_max": max(fp) if fp else None,
        "n_errors_total": errs,
        "mttd_overall_mean_ms": round(o_mean, 2) if o_mean is not None else None,
        "mttd_overall_sd_ms":   round(o_sd, 2)   if o_sd   is not None else None,
        "mttd_by_attack": per_attack,
    }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials-dir", default=None)
    ap.add_argument("--variants", nargs="+", default=["serverless", "container", "serverless-provisioned"])
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    tdir = Path(args.trials_dir) if args.trials_dir else root / "results" / "trials"
    odir = Path(args.out_dir) if args.out_dir else root / "analysis"
    odir.mkdir(parents=True, exist_ok=True)

    aggs = {}
    for v in args.variants:
        tr = load(tdir, v)
        if not tr:
            print(f"! no exp2 trial files for '{v}' in {tdir}")
            continue
        a = aggregate(tr); aggs[v] = a
        print(f"\n── {v} (exp2, {a['n_trials']} trials) ──")
        print(f"   detection {a['detection_pct_min']}–{a['detection_pct_max']}%   "
            f"FP {a['fp_pct_min']}–{a['fp_pct_max']}%   errors {a['n_errors_total']}")
        print(f"   MTTD overall {a['mttd_overall_mean_ms']}±{a['mttd_overall_sd_ms']} ms")
        for at in ATTACKS:
            pa = a["mttd_by_attack"][at]
            print(f"     {at:<14} {pa['mttd_mean_ms']}±{pa['mttd_sd_ms']} ms")

    if aggs:
        print("\n── Cross-arm MTTD (overall, mean±sd ms) ──")
        for v, a in aggs.items():
            flag = "" if (a["n_errors_total"] == 0 and a["detection_pct_min"] == 100) else "  ⚠ check"
            print(f"   {v:<24} {a['mttd_overall_mean_ms']}±{a['mttd_overall_sd_ms']}{flag}")

    (odir / "exp2_aggregate.json").write_text(json.dumps(aggs, indent=2))
    print(f"\nJSON → {odir/'exp2_aggregate.json'}")
    with (odir / "exp2_aggregate.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["variant", "n_trials", "detection_min", "detection_max", "fp_min", "fp_max",
                    "n_errors", "mttd_overall_mean", "mttd_overall_sd",
                    *[f"mttd_{a}_mean" for a in ATTACKS], *[f"mttd_{a}_sd" for a in ATTACKS]])
        for v, a in aggs.items():
            w.writerow([v, a["n_trials"], a["detection_pct_min"], a["detection_pct_max"],
                        a["fp_pct_min"], a["fp_pct_max"], a["n_errors_total"],
                        a["mttd_overall_mean_ms"], a["mttd_overall_sd_ms"],
                        *[a["mttd_by_attack"][x]["mttd_mean_ms"] for x in ATTACKS],
                        *[a["mttd_by_attack"][x]["mttd_sd_ms"] for x in ATTACKS]])
    print(f"CSV  → {odir/'exp2_aggregate.csv'}")

if __name__ == "__main__":
    main()