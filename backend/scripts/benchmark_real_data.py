"""Measure the detectors on public, labelled incident data.

    python scripts/benchmark_real_data.py --rcaeval path/to/RE1-OB [--runs 345]
    python scripts/benchmark_real_data.py --kpi path/to/phase2_train.csv [--half held]

Nothing is downloaded. Get the data from its authors:

  RCAEval RE1 (OB, SS, TT)  https://zenodo.org/records/14590730   CC BY 4.0
      Faults injected into three microservice applications: 5 services, 5 fault
      types and 5 repeats each, 125 cases per application.
  NetManAIOps KPI finals    https://github.com/NetManAIOps/KPI-Anomaly-Detection
      Real metrics from internet companies with anomalies labelled by operators.

Method notes, because they decide what the numbers mean:

* RCAEval publishes a p50, a p90, a request count and an error count per service
  per second, not single requests. Requests are redrawn from a log-normal through
  both percentiles, at most 40 per second. So the incidents are real, the
  individual requests are a reconstruction.
* A detector that alerts all the time "detects" everything. Each detection rate
  is therefore printed next to `chance`: what the same false-alert rate, measured
  before the fault, would hit by luck in a window of the same length.
* Settings were chosen on RE1-OB repeats 1 and 2 and on every other KPI series
  (`--half dev`). Everything else was only ever measured.
"""
import argparse
import csv
import glob
import math
import os
import statistics
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from anomaly_detector import rank_origins  # noqa: E402
from metric_detector import MetricDetector  # noqa: E402
from request_detector import RequestDetector  # noqa: E402

BEFORE, WARMUP, AFTER = 720, 120, 360   # most seconds used before the fault, of which warm-up, and after it
RANK_AFTER = 30                         # seconds after the first alert at which the origin is ranked
MAX_PER_SECOND = 40
# Who calls whom, from the published architecture of each application. Train
# Ticket's is not listed, so its origins are ranked without it.
CALLS = {
    "RE1-OB": {"frontend": "adservice cartservice checkoutservice currencyservice productcatalogservice recommendationservice shippingservice",
               "checkoutservice": "cartservice currencyservice emailservice paymentservice productcatalogservice shippingservice",
               "recommendationservice": "productcatalogservice"},
    "RE1-SS": {"front-end": "catalogue carts user orders", "orders": "carts user payment shipping"},
}
FAULTS = ("cpu", "mem", "disk", "delay", "loss")
# (p50, p90, requests, errors) column endings used by the RCAEval files. Seconds.
COLUMNS = (
    ("_istio-latency-50", "_istio-latency-90", "_istio-request-total", "_istio-error-total"),
    ("_latency-50", "_latency-90", "_workload", "_error"),
    ("_latency", None, "_load", "_error"),
)


# RCAEval -------------------------------------------------------------------
def load_case(folder: str):
    """-> (seconds relative to the fault, {service: (latencies per second, errors per second)})"""
    with open(os.path.join(folder, "inject_time.txt")) as f:
        fault_at = int(f.read())
    with open(os.path.join(folder, "data.csv")) as f:
        rows = csv.reader(f)
        head = next(rows)
        at = {name: i for i, name in reversed(list(enumerate(head)))}
        wanted = sorted({i for name, i in at.items() if name == "time" or any(name.endswith(c) for s in COLUMNS for c in s if c)})
        slot = {col: k for k, col in enumerate(wanted)}
        table = np.array([[float(row[i]) if row[i] not in ("", "nan", "inf") else np.nan for i in wanted] for row in rows])
    clock = table[:, slot[at["time"]]] - fault_at
    keep = (clock >= -BEFORE) & (clock < AFTER + 5)
    clock, table = clock[keep], table[keep]

    def column(service, ending):
        name = f"{service}{ending}"
        return table[:, slot[at[name]]] if ending and name in at else None

    seed, services = int(os.path.basename(folder)), {}
    for p50_end, p90_end, count_end, error_end in COLUMNS:
        for name in head:
            service = name[:-len(p50_end)]
            if not name.endswith(p50_end) or service in services or (p50_end == "_latency-50" and "istio" in name):
                continue
            p50 = column(service, p50_end) * 1000
            if np.nansum(p50 > 0) > 30:
                p90 = column(service, p90_end)
                services[service] = (p50, None if p90 is None else p90 * 1000, column(service, count_end), column(service, error_end))
    return clock, {
        service: _redraw(*series, np.random.default_rng(seed * 1000 + k)) for k, (service, series) in enumerate(sorted(services.items()))
    }


def _redraw(p50, p90, counts, errors, rng):
    latencies, failed = [], []
    for i, middle in enumerate(p50):
        count = counts[i] if counts is not None else 10
        n = int(min(MAX_PER_SECOND, max(1, round(count)))) if middle > 0 and count > 0 else 0
        spread = math.log(p90[i] / middle) / 1.2816 if n and p90 is not None and p90[i] > middle else 0.5
        latencies.append((middle * np.exp(spread * rng.standard_normal(n))).tolist() if n else [])
        bad = errors[i] if errors is not None else 0
        failed.append(int(rng.binomial(n, min(1, bad / max(count, 1)))) if n and bad > 0 else 0)
    return latencies, failed


def run_case(folder: str) -> dict:
    guilty, fault = os.path.basename(os.path.dirname(folder)).rsplit("_", 1)
    clock, services = load_case(folder)
    known = CALLS.get(os.path.basename(os.path.dirname(os.path.dirname(folder))), {})
    calls = [(caller, called) for caller, needs in known.items() for called in needs.split()]
    detectors = {s: RequestDetector() for s in services}
    ready = clock[0] + WARMUP       # some recordings start less than BEFORE seconds ahead of the fault
    early, hits, origin, unaided = 0, [], None, None
    for i, now in enumerate(clock.tolist()):
        for service, (latencies, failed) in services.items():
            for event in detectors[service].update(now, latencies[i], failed[i]):
                if event["kind"] == "opened" and now >= ready:
                    if now < 0:
                        early += 1
                    elif now <= AFTER:
                        hits.append((now, service))
        if hits and origin is None and now >= hits[0][0] + RANK_AFTER:
            open_now = {s: incident for s, d in detectors.items() if (incident := d.incident())}
            origin = rank_origins(open_now, calls)[0][0] if open_now else ""
            unaided = rank_origins(open_now)[0][0] if open_now else ""
    return {"fault": fault, "services": len(services), "early": early, "healthy_hours": -ready / 3600 * len(services), "detected": bool(hits),
            "own": any(s == guilty for _, s in hits), "delay": hits[0][0] if hits else None,
            "origin": None if not hits else origin == guilty, "unaided": None if not hits else unaided == guilty}


def rcaeval(root: str, runs: str, pool) -> None:
    folders = sorted(f for f in glob.glob(os.path.join(root, "*", "*")) if os.path.basename(f) in tuple(runs)
                     and os.path.exists(os.path.join(f, "data.csv")))
    if not folders:
        sys.exit(f"no cases found under {root}")
    cases = list(pool.map(run_case, folders))
    healthy_hours = sum(c["healthy_hours"] for c in cases)
    rate = sum(c["early"] for c in cases) / healthy_hours

    def chance(series):
        return 1 - math.exp(-rate * series * AFTER / 3600)

    detected = [c for c in cases if c["detected"]]
    print(f"\n{os.path.basename(root.rstrip('/'))}, repeats {runs}: {len(cases)} incidents, {healthy_hours:.0f} healthy service-hours")
    print(f"  incident detected            {len(detected) / len(cases):4.0%}   chance {statistics.mean(chance(c['services']) for c in cases):4.0%}")
    print(f"  alert on the faulty service  {statistics.mean(c['own'] for c in cases):4.0%}   chance {chance(1):4.0%}")
    if detected:
        print(f"  origin named correctly       {statistics.mean(c['origin'] for c in detected):4.0%}   chance "
              f"{statistics.mean(1 / c['services'] for c in detected):4.0%}   (of detected incidents)")
        print(f"    without knowing the calls  {statistics.mean(c['unaided'] for c in detected):4.0%}")
        print(f"  median time to detect        {statistics.median(c['delay'] for c in detected):.0f} s")
    print(f"  false alerts                 {rate:.2f} per service-hour")
    by_fault = defaultdict(list)
    for c in cases:
        by_fault[c["fault"]].append(c["own"])
    print("  faulty service, by fault     " + "  ".join(f"{f} {statistics.mean(by_fault[f]):.0%}" for f in FAULTS if by_fault[f]))


# KPI -----------------------------------------------------------------------
def run_series(series) -> tuple[int, int, int, float]:
    """-> (labelled events caught, labelled events, false alerts, days)"""
    step, times, values, labels = series
    per_day = 86400 // step
    detector = MetricDetector(per_day)
    opened = np.array([detector.update(int(t // step), float(v))["event"] == "opened" for t, v in zip(times, values)])
    edges = np.flatnonzero(np.diff(np.r_[0, labels, 0]))
    events = [(a, b) for a, b in zip(edges[::2], edges[1::2]) if a >= 2 * per_day]
    caught, excused = 0, np.zeros(len(values), bool)
    for start, end in events:
        caught += bool(opened[max(0, start - 2):min(end, start + 8)].any())   # must be prompt, not merely overlap
        excused[max(0, start - 2):end + 10] = True
    return caught, len(events), int((opened & ~excused)[2 * per_day:].sum()), (len(values) - 2 * per_day) * step / 86400


def kpi(path: str, half: str, days: int, pool) -> None:
    raw = defaultdict(list)
    with open(path) as f:
        for row in csv.DictReader(f):
            raw[row["KPI ID"]].append((int(row["timestamp"]), float(row["value"]), int(row["label"])))
    chosen = []
    for k, key in enumerate(sorted(raw)):
        if half == "all" or (k % 2 == 0) == (half == "dev"):
            times, values, labels = map(np.array, zip(*raw[key]))
            step = int(np.median(np.diff(times)))
            n = days * 86400 // step
            chosen.append((step, times[:n], values[:n], labels[:n]))
    totals = np.array(list(pool.map(run_series, chosen))).sum(0)
    caught, events, wrong, span = totals
    print(f"\nKPI, {half} half: {len(chosen)} metrics, first {days} days, {events:.0f} labelled events")
    print(f"  events caught promptly       {caught / events:4.0%}")
    print(f"  false alerts                 {wrong / span:.2f} per metric per day")
    print(f"  precision                    {caught / max(caught + wrong, 1):4.0%}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rcaeval", action="append", default=[], metavar="DIR", help="an unpacked RE1-* folder; may be repeated")
    parser.add_argument("--runs", default="12345", help="which repeats of each case to use")
    parser.add_argument("--kpi", metavar="CSV")
    parser.add_argument("--half", choices=("dev", "held", "all"), default="held")
    parser.add_argument("--days", type=int, default=30, help="days of each KPI series to replay")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    args = parser.parse_args()
    if not args.rcaeval and not args.kpi:
        parser.error("give --rcaeval DIR and/or --kpi CSV")
    with ProcessPoolExecutor(args.workers) as pool:
        for root in args.rcaeval:
            rcaeval(root, args.runs, pool)
        if args.kpi:
            kpi(args.kpi, args.half, args.days, pool)


if __name__ == "__main__":
    main()
