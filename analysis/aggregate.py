 #!/usr/bin/env python3
"""
Aggregate Experiment 1 across trials — pooled percentiles + between-trial mean/std-dev,
and a serverless-vs-container comparison.

Reads per-trial files written by exp1_performance.py with TRIAL set:
    results/trials/exp1_serverless_t*.json
    results/trials/exp1_container_t*.json

For each (variant, concurrency):
- pooled P50/P95/P99  — percentiles recomputed over raw latencies POOLED across all
                        trials (3x50 = 150 samples → a stable tail, unlike one 50-sample run)
- mean ± sd           — between-trial variance of each trial's P50/P95/P99 & throughput
                        (the "are my numbers stable run-to-run?" view)

Outputs: analysis/exp1_aggregate.json, analysis/exp1_aggregate.csv, + printed tables.

Usage (from repo root, after running trials for both variants):
    python3 analysis/aggregate.py
    python3 analysis/aggregate.py --variants serverless container --trials-dir results/trials
"""

import argparse
import csv
import glob
import json
import statistics
from pathlib import Path

METRICS = ["p50_ms", "p95_ms", "p99_ms", "mean_ms", "throughput_rps", "timeout_pct", "compute_ms"]


def _percentile(sorted_data, p):
    if not sorted_data:
        return None
    k = (len(sorted_data) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(sorted_data) - 1)
    return sorted_data[lo] + (sorted_data[hi] - sorted_data[lo]) * (k - lo)


def _mean_sd(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return None, None
    mean = statistics.mean(vals)
    sd = statistics.stdev(vals) if len(vals) >= 2 else 0.0
    return mean, sd


def load_trials(trials_dir: Path, variant: str):
    files = sorted(glob.glob(str(trials_dir / f"exp1_{variant}_t*.json")))
    trials = []
    for f in files:
        try:
            trials.append((f, json.loads(Path(f).read_text())))
        except (OSError, json.JSONDecodeError) as e:
            print(f"  ! skipping {f}: {e}")
    return trials


def aggregate_variant(trials):
    by_conc = {}
    for _f, data in trials:
        for lvl in data.get("levels", []):
            c = lvl["concurrency"]
            slot = by_conc.setdefault(c, {"levels": [], "raw": []})
            slot["levels"].append(lvl)
            slot["raw"].extend(lvl.get("raw_latencies_ms", []))

    agg = {}
    for c in sorted(by_conc):
        levels = by_conc[c]["levels"]
        pooled = sorted(by_conc[c]["raw"])
        entry = {
            "concurrency":    c,
            "n_trials":       len(levels),
            "pooled_samples": len(pooled),
            "pooled_p50_ms":  round(_percentile(pooled, 50), 2) if pooled else None,
            "pooled_p95_ms":  round(_percentile(pooled, 95), 2) if pooled else None,
            "pooled_p99_ms":  round(_percentile(pooled, 99), 2) if pooled else None,
        }
        for m in METRICS:
            mean, sd = _mean_sd([lvl.get(m) for lvl in levels])
            entry[f"{m}_mean"] = round(mean, 2) if mean is not None else None
            entry[f"{m}_sd"]   = round(sd, 2) if sd is not None else None
        agg[c] = entry
    return agg


def _fmt(mean, sd):
    if mean is None:
        return "-"
    return f"{mean:.1f}±{sd:.1f}" if sd is not None else f"{mean:.1f}"


def print_variant_table(variant, agg):
    print(f"\n── {variant} — pooled percentiles | between-trial mean±sd " + "─" * 8)
    print(f"{'Conc':>5} {'trials':>6} {'pP50':>8} {'pP95':>9} {'pP99':>9} "
        f"{'P50 mu±sd':>12} {'tput mu±sd':>13}")
    print("-" * 72)
    for c in sorted(agg):
        e = agg[c]
        print(f"{c:>5} {e['n_trials']:>6} "
            f"{str(e['pooled_p50_ms']):>8} {str(e['pooled_p95_ms']):>9} {str(e['pooled_p99_ms']):>9} "
            f"{_fmt(e['p50_ms_mean'], e['p50_ms_sd']):>12} "
            f"{_fmt(e['throughput_rps_mean'], e['throughput_rps_sd']):>13}")


def print_comparison(aggs):
    sv, ct = aggs.get("serverless", {}), aggs.get("container", {})
    concs = sorted(set(sv) | set(ct))
    if not concs:
        return
    print("\n── Serverless vs Container — pooled P50 & mean throughput " + "─" * 8)
    print(f"{'Conc':>5} {'SLS pP50':>9} {'CTR pP50':>9} {'P50 ratio':>10} "
        f"{'SLS tput':>10} {'CTR tput':>10}")
    print("-" * 64)
    for c in concs:
        s, t = sv.get(c, {}), ct.get(c, {})
        s_p50, t_p50 = s.get("pooled_p50_ms"), t.get("pooled_p50_ms")
        ratio = round(s_p50 / t_p50, 2) if s_p50 and t_p50 else None
        print(f"{c:>5} {str(s_p50):>9} {str(t_p50):>9} {str(ratio):>10} "
            f"{str(s.get('throughput_rps_mean')):>10} {str(t.get('throughput_rps_mean')):>10}")
    print("\n(P50 ratio > 1 -> serverless slower than container at that level)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials-dir", default=None)
    ap.add_argument("--variants", nargs="+", default=["serverless", "container"])
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    trials_dir = Path(args.trials_dir) if args.trials_dir else repo_root / "results" / "trials"
    out_dir = Path(args.out_dir) if args.out_dir else repo_root / "analysis"
    out_dir.mkdir(parents=True, exist_ok=True)

    aggs = {}
    for v in args.variants:
        trials = load_trials(trials_dir, v)
        if not trials:
            print(f"! no trial files for '{v}' in {trials_dir} (expected exp1_{v}_t*.json)")
            continue
        print(f"Loaded {len(trials)} trial(s) for {v}: "
            + ", ".join(Path(f).name for f, _ in trials))
        aggs[v] = aggregate_variant(trials)
        print_variant_table(v, aggs[v])

    if aggs:
        print_comparison(aggs)

    json_out = out_dir / "exp1_aggregate.json"
    json_out.write_text(json.dumps(aggs, indent=2))
    print(f"\nJSON → {json_out}")

    csv_out = out_dir / "exp1_aggregate.csv"
    cols = (["variant", "concurrency", "n_trials", "pooled_samples",
            "pooled_p50_ms", "pooled_p95_ms", "pooled_p99_ms"]
            + [f"{m}_{s}" for m in METRICS for s in ("mean", "sd")])
    with csv_out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for v, agg in aggs.items():
            for c in sorted(agg):
                w.writerow({"variant": v, **agg[c]})
    print(f"CSV  → {csv_out}")


if __name__ == "__main__":
    main()