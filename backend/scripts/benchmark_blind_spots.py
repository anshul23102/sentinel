"""Are the blind-spot predictions true? Checked on recorded traffic.

    python scripts/benchmark_blind_spots.py --rcaeval path/to/RE1-OB [--runs 345]

Data and its limits are described in benchmark_real_data.py. Two checks:

1. PLANTED FAULTS. The detector learns from a service's healthy recording up to
   five minutes before the end of it and predicts, from the past alone, what it
   would catch. Then each fault is added to the five REAL minutes that follow,
   and the unmodified detector runs over them. A prediction is right when the
   detector does what was predicted. `none` is the same with no fault added:
   how often an alert would have come anyway.

2. THE REAL INCIDENTS. The prediction made just before each recorded incident is
   compared with what that incident then did to every service: was a change
   larger than the stated limit caught, and a smaller one missed?
"""
import argparse
import glob
import os
import random
import statistics
import sys
import zlib
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from benchmark_real_data import load_case  # noqa: E402
from blind_spots import HANG_FACTOR, SIZES, WITHIN_S, Rehearsal  # noqa: E402
from request_detector import RequestDetector  # noqa: E402

FAULTS = ("slowdown", "hanging", "errors")


def replay(state, ticks, fault=None, size=0.0, seed=0) -> bool:
    detector, rng = RequestDetector(state), random.Random(seed)
    for now, latencies, failed in ticks:
        failures = 0
        if fault == "slowdown":
            latencies = [ms * size for ms in latencies]
        elif fault == "hanging":
            latencies = [ms * HANG_FACTOR if rng.random() < size else ms for ms in latencies]
        elif fault == "errors":
            failed = failures = min(len(latencies), failed + sum(rng.random() < size for _ in latencies))
        if any(e["kind"] == "opened" for e in detector.update(now, latencies, failed, failures)):
            return True
    return False


def run_case(folder: str) -> dict:
    clock, services = load_case(folder)
    planted, incidents, controls = [], [], []
    for name, (latencies, failed) in services.items():
        ticks = list(zip(clock.tolist(), latencies, failed))
        seed = zlib.crc32(f"{folder}{name}".encode())
        detector = RequestDetector()
        for tick in ticks:
            if tick[0] >= -WITHIN_S:
                break
            detector.update(*tick)
        if detector.ready and not detector.active:
            state = detector.to_state()
            after = [t for t in ticks if -WITHIN_S <= t[0] < 0]
            if replay(state, after):
                controls.append(1)          # it would have alerted anyway, so this proves nothing
            else:
                controls.append(0)
                rehearsal = Rehearsal(state, seed=seed)
                for fault in FAULTS:
                    for size in SIZES[fault]:
                        planted.append((fault, rehearsal.ask(fault, size)["share"], replay(state, after, fault, size, seed)))
        for tick in ticks:
            if -WITHIN_S <= tick[0] < 0:
                detector.update(*tick)
        if not detector.ready or detector.active:
            continue
        state, base = detector.to_state(), detector.baseline()
        after = [t for t in ticks if 0 <= t[0] < WITHIN_S]
        seen = sorted(ms for t in after for ms in t[1])
        if len(seen) < 20:
            continue
        slowdown = seen[len(seen) // 2] / base["p50"]
        errors = sum(t[2] for t in after) / len(seen) - base["rates"]["errors"]
        rehearsal = Rehearsal(state, seed=seed)
        limits = {f: rehearsal.smallest(f) for f in ("slowdown", "errors")}
        above = any(found and value >= found["size"] for value, found in
                    ((slowdown, limits["slowdown"]), (errors, limits["errors"])))
        changed = slowdown >= SIZES["slowdown"][0] or errors >= SIZES["errors"][0]
        incidents.append((above, changed, replay(state, after)))
    return {"planted": planted, "incidents": incidents, "controls": controls}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rcaeval", action="append", required=True, metavar="DIR")
    parser.add_argument("--runs", default="12345")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    args = parser.parse_args()
    with ProcessPoolExecutor(args.workers) as pool:
        for root in args.rcaeval:
            folders = sorted(f for f in glob.glob(os.path.join(root, "*", "*"))
                             if os.path.basename(f) in tuple(args.runs) and os.path.exists(os.path.join(f, "data.csv")))
            if not folders:
                sys.exit(f"no cases found under {root}")
            cases = list(pool.map(run_case, folders))
            planted = [p for c in cases for p in c["planted"]]
            incidents = [i for c in cases for i in c["incidents"]]
            controls = [x for c in cases for x in c["controls"]]
            print(f"\n{os.path.basename(root.rstrip('/'))}, repeats {args.runs}: {len(cases)} recordings, "
                  f"{len(controls)} services, {len(planted)} planted faults")
            if not controls:
                print("  no planted faults: these recordings have too little healthy traffic before the incident")
            else:
                print(f"  none: alerted without any fault      {statistics.mean(controls):4.0%}")
            bands = (("would catch  (9 or 10 of 10)", 0.9, 1.01), ("uncertain    (2 to 8 of 10)", 0.15, 0.9),
                     ("would miss   (0 or 1 of 10)", -1, 0.15))
            for label, low, high in bands if planted else ():
                hits = [caught for _, share, caught in planted if low <= share < high]
                by_fault = defaultdict(list)
                for fault, share, caught in planted:
                    if low <= share < high:
                        by_fault[fault].append(caught)
                print(f"  said {label}   really caught {statistics.mean(hits) if hits else 0:4.0%} of {len(hits):4d}   "
                      + "  ".join(f"{f} {statistics.mean(v):.0%}" for f, v in by_fault.items()))
            for label, want in (("above the stated limit", True), ("changed, but below it ", False)):
                hits = [caught for above, changed, caught in incidents if above == want and (want or changed)]
                print(f"  real incidents, {label}  really caught {statistics.mean(hits) if hits else 0:4.0%} of {len(hits):4d}")


if __name__ == "__main__":
    main()
