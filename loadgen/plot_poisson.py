"""Plot the Poisson check from the load generator's per-second ARRIVALS log lines.

    kubectl logs deploy/locust > results/arrivals.log
    python scripts/plot_poisson.py results/arrivals.log --users 5 --skip 30

Selects the seconds where the number of active users equals --users (a flat-load run keeps
lambda constant), drops the first --skip seconds, then draws the observed distribution of
requests per second against the Poisson pmf with the same mean, like a textbook figure.
"""
import argparse
import math
import re
import statistics as st
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

LINE = re.compile(r"ARRIVALS\s+(\d+)\s+(\d+)\s+(\d+)")


def pmf(k, lam):
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("log")
    ap.add_argument("--users", type=int, required=True, help="keep seconds with this many active users")
    ap.add_argument("--skip", type=int, default=30, help="drop this many seconds from the start")
    ap.add_argument("--out", default="results/poisson.png")
    a = ap.parse_args()

    rows = []
    with open(a.log, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = LINE.search(line)
            if m:
                rows.append(tuple(int(x) for x in m.groups()))
    if not rows:
        sys.exit("no ARRIVALS lines found: is the new locustfile deployed and the test started?")
    t0 = rows[0][0]
    counts = [n for (t, n, u) in rows if u == a.users and t - t0 >= a.skip]
    if len(counts) < 30:
        sys.exit(f"only {len(counts)} seconds with users={a.users} after skipping {a.skip}s; run longer")

    mean, var = st.mean(counts), st.pvariance(counts)
    print(f"seconds={len(counts)} mean={mean:.2f} variance={var:.2f} variance/mean={var / mean:.2f} "
          f"(Poisson: variance/mean = 1)")

    kmax = max(max(counts), int(mean + 4 * math.sqrt(mean))) + 1
    ks = list(range(0, kmax + 1))
    obs = [counts.count(k) / len(counts) for k in ks]
    exp = [pmf(k, mean) for k in ks]

    fig, ax = plt.subplots(figsize=(8, 5))
    ax.bar(ks, obs, color="#9fb4e8", label="observed (load generator)")
    ax.plot(ks, exp, "o-", color="#1a2a6c", label=f"Poisson pmf, lambda = {mean:.1f}")
    ax.set_xlabel("k = requests per second")
    ax.set_ylabel("Probability")
    ax.set_title(f"Request arrivals per second vs Poisson (n = {len(counts)} s, var/mean = {var / mean:.2f})")
    ax.legend()
    fig.tight_layout()
    fig.savefig(a.out, dpi=150)
    print("wrote", a.out)


if __name__ == "__main__":
    main()