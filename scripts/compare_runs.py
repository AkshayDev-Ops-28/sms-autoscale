"""Compare a reactive run with a predictive run, and score the latency model.

Reads both runs from Prometheus (port-forward on localhost:9090, started by run.ps1 up) and writes
to results/compare/:
    summary.csv        reactive vs predictive table (also printed)
    comparison.png     pods, request rate, observed p95, deadline-miss ratio, both modes overlaid
    model_accuracy.png predicted (model) vs observed p95 for each mode, plus a scatter

Runs are found automatically. A run is a stretch of traffic (>= 1 req/s, at least 2 minutes long) and
its mode is read from how many triggers the scaler had at the time (1 = reactive, 2 = predictive).

    python scripts/compare_runs.py --window-start "2026-11-29 16:30:00" --window-end "2026-11-29 17:00:00"

Without a window it looks at the last 3 hours. Times are local clock time (default IST, +330 min).
To skip detection, give both start times by hand:
    python scripts/compare_runs.py --reactive-start "2026-11-29 16:40:00" --predictive-start "2026-11-29 16:49:00"
Each run is aligned to the first second where the request rate reaches 1 req/s.
"""
import argparse
import csv
import math
import os
import statistics as st
import sys
import time
from datetime import datetime, timedelta, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import requests

# ---- calibrated model (keep in sync with scripts/estimator.py and make_dashboard.py) ----
S0, RR, BETA, P95_RATIO, THRESHOLD, DEADLINE_MS = 0.052, 2.2, 0.25, 1.6, 6.0, 1000.0

READY = 'max(kube_deployment_status_replicas_ready{deployment="sms-spam"})'
QUERIES = {
    "pods": READY,
    "rate": "sum(rate(sms_requests_total[20s]))",
    "p95": "1000*histogram_quantile(0.95, sum by (le) (rate(sms_request_seconds_bucket[30s])))",
    "pred": (f"1000*{P95_RATIO}*{S0}*(1+{RR}*avg(avg_over_time(sms_inflight_requests[20s])))"
             f"*(1+{BETA}*clamp_min({READY}-1,0))"),
    "missed": 'sum(rate(sms_deadline_total{outcome="missed"}[30s]))',
    "total": "sum(rate(sms_deadline_total[30s]))",
}
# number of triggers on the scaler: 1 = reactive, 2 = predictive (count by name merges restart duplicates)
TRIGGERS = ('count(count by (metric_name) '
            '(kube_horizontalpodautoscaler_spec_target_metric{horizontalpodautoscaler="keda-hpa-sms-spam-scaler"}))')
COLORS = {"reactive": "#d95f02", "predictive": "#1f4e9c"}


def parse_local(text, tz_minutes):
    tz = timezone(timedelta(minutes=tz_minutes))
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp()


def fmt_local(epoch, tz_minutes):
    return datetime.fromtimestamp(epoch, timezone(timedelta(minutes=tz_minutes))).strftime("%Y-%m-%d %H:%M:%S")


def fetch(prom, query, start, end, step):
    r = requests.get(f"{prom}/api/v1/query_range",
                     params={"query": query, "start": start, "end": end, "step": step}, timeout=60)
    r.raise_for_status()
    body = r.json()
    if body.get("status") != "success":
        sys.exit(f"Prometheus error for query: {query}\n{body}")
    result = body["data"]["result"]
    if not result:
        return {}
    out = {}
    for t, v in result[0]["values"]:
        v = float(v)
        if math.isfinite(v):
            out[float(t)] = v
    return out


def detect_runs(prom, w_start, w_end, step, tz_minutes, min_len=120, gap=60):
    """Return [{'start','end','mode'}] for each stretch of traffic in the window."""
    rate = fetch(prom, QUERIES["rate"], w_start, w_end, step)
    segs, cur, last = [], None, None
    for t in sorted(rate):
        if rate[t] >= 1.0:
            cur = t if cur is None else cur
            last = t
        elif cur is not None and t - last >= gap:
            segs.append((cur, last))
            cur = None
    if cur is not None:
        segs.append((cur, last))
    segs = [s for s in segs if s[1] - s[0] >= min_len]
    trig = fetch(prom, TRIGGERS, w_start, w_end, step)
    runs = []
    for s0, s1 in segs:
        vals = [v for t, v in trig.items() if s0 <= t <= s1]
        mode = None
        if vals:
            n = st.median_low(vals)
            mode = "reactive" if round(n) == 1 else "predictive" if round(n) >= 2 else None
        runs.append({"start": s0, "end": s1, "mode": mode})
    print(f"\nRuns found between {fmt_local(w_start, tz_minutes)} and {fmt_local(w_end, tz_minutes)}:")
    for i, r in enumerate(runs, 1):
        print(f"  {i}. start {fmt_local(r['start'], tz_minutes)}  length {r['end'] - r['start']:.0f} s  "
              f"mode {r['mode'] or 'unknown'}")
    if not runs:
        sys.exit("No traffic found in that window: check the window and that Prometheus holds that period.")
    return runs


def choose(runs, duration):
    """Pick the latest complete run of each mode."""
    if all(r["mode"] is None for r in runs):
        if len(runs) != 2:
            sys.exit("Could not read the mode from Prometheus and there are not exactly 2 runs: "
                     "give --reactive-start and --predictive-start by hand.")
        print("WARNING: mode metric not available; assuming the first run is reactive and the second predictive.")
        runs[0]["mode"], runs[1]["mode"] = "reactive", "predictive"
    chosen = {}
    for mode in ("reactive", "predictive"):
        c = [r for r in runs if r["mode"] == mode]
        if not c:
            sys.exit(f"No {mode} run found in the window.")
        full = [r for r in c if r["end"] - r["start"] >= 0.8 * duration]
        chosen[mode] = (full or c)[-1]
        if not full:
            print(f"WARNING: the {mode} run is shorter than expected ({chosen[mode]['end'] - chosen[mode]['start']:.0f} s).")
    return chosen


def load_run(prom, label, start, duration, step, skip=10):
    end = start + duration + 120
    series = {k: fetch(prom, q, start - 30, end, step) for k, q in QUERIES.items()}
    rate = series["rate"]
    t0 = next((t for t in sorted(rate) if rate[t] >= 1.0), None)
    if t0 is None:
        sys.exit(f"[{label}] no traffic (>= 1 req/s) found: check the start time and that Prometheus "
                 f"still holds that period.")
    # drop the first `skip` seconds: the p95 over the first few cold requests is a start-up artifact
    ts = [t for t in sorted(rate) if t0 + skip <= t <= t0 + duration]
    run = {"label": label, "t0": t0, "x": [t - t0 for t in ts]}
    for k in series:
        run[k] = [series[k].get(t) for t in ts]
    run["miss_ratio"] = [100 * m / tot if (m is not None and tot) else None
                         for m, tot in zip(run["missed"], run["total"])]
    return run


def mean(xs):
    xs = [x for x in xs if x is not None]
    return st.mean(xs) if xs else float("nan")


def summarize(run):
    miss_sum = sum(x for x in run["missed"] if x is not None)
    tot_sum = sum(x for x in run["total"] if x is not None)
    p95 = [x for x in run["p95"] if x is not None]
    under = [r > THRESHOLD * p for r, p in zip(run["rate"], run["pods"]) if r is not None and p is not None]
    pairs = [(pr, ob) for pr, ob, r in zip(run["pred"], run["p95"], run["rate"])
             if pr is not None and ob is not None and ob > 0 and r is not None and r >= 1.0]
    s = {
        "requests (approx)": tot_sum * (run["x"][1] - run["x"][0]) if len(run["x"]) > 1 else float("nan"),
        "deadline misses (%)": 100 * miss_sum / tot_sum if tot_sum else float("nan"),
        "p95 mean (ms)": mean(p95),
        "p95 peak (ms)": max(p95) if p95 else float("nan"),
        "average ready pods": mean(run["pods"]),
        "time under-provisioned (%)": 100 * sum(under) / len(under) if under else float("nan"),
        "model MAPE vs observed p95 (%)": 100 * mean([abs(pr - ob) / ob for pr, ob in pairs]),
        "model bias, predicted - observed (ms)": mean([pr - ob for pr, ob in pairs]),
    }
    return s, pairs


def write_table(sr, sp, out):
    rows = []
    for key in sr:
        r, p = sr[key], sp[key]
        change = (p - r) / r * 100 if (r and math.isfinite(r) and math.isfinite(p)) else float("nan")
        rows.append((key, r, p, change))
    path = os.path.join(out, "summary.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "reactive", "predictive", "change_pct (predictive vs reactive)"])
        for k, r, p, c in rows:
            w.writerow([k, f"{r:.2f}", f"{p:.2f}", f"{c:+.1f}"])
    print(f"\n{'metric':42s} {'reactive':>10s} {'predictive':>11s} {'change':>9s}")
    for k, r, p, c in rows:
        print(f"{k:42s} {r:10.2f} {p:11.2f} {c:+8.1f}%")
    print("\nwrote", path)


def plot_comparison(runs, out):
    fig, ax = plt.subplots(2, 2, figsize=(13, 8), sharex=True)
    spec = [("pods", "Ready pods", ax[0][0]), ("rate", "Request rate (req/s)", ax[0][1]),
            ("p95", "Observed p95 latency (ms)", ax[1][0]), ("miss_ratio", "Deadline-miss ratio (%)", ax[1][1])]
    for key, title, a in spec:
        for run in runs:
            pts = [(x, y) for x, y in zip(run["x"], run[key]) if y is not None]
            a.plot([p[0] for p in pts], [p[1] for p in pts], label=run["label"],
                   color=COLORS[run["label"]], linewidth=1.8)
        a.set_title(title)
        a.grid(alpha=0.25)
    ax[1][0].axhline(DEADLINE_MS, color="grey", linestyle="--", linewidth=1)
    ax[1][0].text(2, DEADLINE_MS * 1.02, "deadline 1000 ms", color="grey", fontsize=8)
    for a in ax[1]:
        a.set_xlabel("seconds since run start")
    ax[0][0].legend()
    fig.suptitle("Reactive vs predictive autoscaling, same load wave")
    fig.tight_layout()
    p = os.path.join(out, "comparison.png")
    fig.savefig(p, dpi=150)
    print("wrote", p)


def plot_accuracy(runs, pairs_by_label, summaries, out):
    fig, ax = plt.subplots(1, 3, figsize=(16, 4.8))
    for a, run in zip(ax[:2], runs):
        for key, name, style in (("p95", "observed p95", "-"), ("pred", "model (predicted p95)", "--")):
            pts = [(x, y) for x, y in zip(run["x"], run[key]) if y is not None]
            a.plot([p[0] for p in pts], [p[1] for p in pts], style, label=name, linewidth=1.8)
        a.set_title(f"{run['label']}: MAPE {summaries[run['label']]['model MAPE vs observed p95 (%)']:.0f}%")
        a.set_xlabel("seconds since run start")
        a.set_ylabel("p95 latency (ms)")
        a.grid(alpha=0.25)
        a.legend()
    top = 1.0
    for run in runs:
        pr = pairs_by_label[run["label"]]
        ax[2].scatter([o for _, o in pr], [p for p, _ in pr], s=12, alpha=0.6, color=COLORS[run["label"]],
                      label=run["label"])
        top = max([top] + [max(o, p) for p, o in pr])
    ax[2].plot([0, top], [0, top], color="grey", linestyle="--", linewidth=1, label="perfect prediction")
    ax[2].set_xlabel("observed p95 (ms)")
    ax[2].set_ylabel("predicted p95 (ms)")
    ax[2].set_title("Predicted vs observed")
    ax[2].grid(alpha=0.25)
    ax[2].legend()
    fig.tight_layout()
    p = os.path.join(out, "model_accuracy.png")
    fig.savefig(p, dpi=150)
    print("wrote", p)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reactive-start", help="local time of the reactive run's Start (skips detection)")
    ap.add_argument("--predictive-start", help="local time of the predictive run's Start (skips detection)")
    ap.add_argument("--window-start", help="local time to start looking for runs")
    ap.add_argument("--window-end", help="local time to stop looking for runs")
    ap.add_argument("--lookback-min", type=int, default=180, help="window length if no window is given")
    ap.add_argument("--prom", default="http://localhost:9090")
    ap.add_argument("--duration", type=int, default=450, help="seconds of each run to analyse")
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--skip", type=int, default=10, help="seconds dropped from the start of each run")
    ap.add_argument("--tz-minutes", type=int, default=330, help="offset of the entered times from UTC")
    ap.add_argument("--out", default=os.path.join("results", "compare"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    if a.reactive_start and a.predictive_start:
        starts = {"reactive": parse_local(a.reactive_start, a.tz_minutes),
                  "predictive": parse_local(a.predictive_start, a.tz_minutes)}
    elif a.reactive_start or a.predictive_start:
        sys.exit("Give both --reactive-start and --predictive-start, or neither to detect the runs.")
    else:
        w_end = parse_local(a.window_end, a.tz_minutes) if a.window_end else time.time()
        w_start = parse_local(a.window_start, a.tz_minutes) if a.window_start else w_end - 60 * a.lookback_min
        chosen = choose(detect_runs(a.prom, w_start, w_end, a.step, a.tz_minutes), a.duration)
        starts = {m: r["start"] for m, r in chosen.items()}
        print("\nUsing:", ", ".join(f"{m} run from {fmt_local(s, a.tz_minutes)}" for m, s in starts.items()))

    runs = [load_run(a.prom, m, starts[m], a.duration, a.step, a.skip) for m in ("reactive", "predictive")]
    summaries, pairs = {}, {}
    for run in runs:
        summaries[run["label"]], pairs[run["label"]] = summarize(run)
    write_table(summaries["reactive"], summaries["predictive"], a.out)
    plot_comparison(runs, a.out)
    plot_accuracy(runs, pairs, summaries, a.out)


if __name__ == "__main__":
    main()