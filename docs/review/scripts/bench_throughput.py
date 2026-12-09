r"""Benchmark v2: TIME-BASED all-core throughput, blocked across thermal modes.

Why a second benchmark
----------------------
The v1 fixed-work benchmark (run A in thermal_experiment.py) reported the time to
finish a fixed amount of integer work on 8 processes. That is a "wall time of the
LAST worker" metric: if ONE worker is delayed (background app, scheduler steal),
the whole run looks slow, amplifying single-thread disturbances by ~8x. Measured
run-to-run spread was 37-46%, which is too noisy to resolve a real 10% effect.

This benchmark measures aggregate throughput instead: all 8 workers run for a
fixed wall-clock window and each counts how many loop iterations it completed.
The metric is

    iterations per second = sum(all workers' iteration counts) / actual window

A background thread that steals 20% of one logical CPU reduces the total by only
~2.5% (one eighth of 20%), not 25%. The same window length and same loop shape are
used for every mode.

Design: 4 blocked rounds; in every round each of the 4 modes appears exactly once
in a randomized order (fixed seed, reproducible). Per-round pairing is analysed
as well as the per-mode mean, so a slow drift across the session cannot fake a
mode effect. A continuous 1 Hz typeperf sample gives % Processor Performance
(frequency) and % Processor Time (how much of the machine the load really got)
for every run window. Workers run at NORMAL priority with no affinity pinning, so
the user's machine stays responsive and the load is a fair reflection of the
machine, not a scheduler trick.

Run ELEVATED (mode writes need it). Writes JSON to %TEMP%\xps-empirical\.
"""

from __future__ import annotations

import argparse
import ctypes
import csv
import datetime
import json
import multiprocessing as mp
import os
import random
import subprocess
import sys
import tempfile
import time

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

OUTDIR = os.path.join(tempfile.gettempdir(), "xps-empirical")
RESULTS = os.path.join(OUTDIR, "bench-v2-throughput.json")
CSV_PATH = os.path.join(OUTDIR, "bench-v2-typeperf.csv")

MODES = ["Balanced", "Cool", "Quiet", "Ultra"]
ROUNDS = 4
LOAD_SECONDS = 15.0
SETTLE_SECONDS = 2.5
COOLDOWN_SECONDS = 12.0
WARMUP_SECONDS = 20.0

COUNTERS = [
    r"\Processor Information(_Total)\% Processor Performance",
    r"\Processor Information(_Total)\% Processor Time",
    r"\Processor Information(_Total)\% of Maximum Frequency",
    r"\Processor Information(_Total)\Processor Frequency",
]


#: How many loop iterations run between checks of the stop flag. Checking a
#: multiprocessing.Event every iteration is a cross-process semaphore operation and
#: was measured to dominate this loop entirely (and to add lock contention across
#: 8 processes, which produced 17-30% run-to-run noise in an earlier revision).
STOP_CHECK_EVERY = 8192

#: A worker must never outlive a measurement by much, even if its parent is killed
#: (otherwise orphaned workers saturate all CPUs forever).
HARD_WORKER_SECONDS = 60.0


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def progress(detail: str, **extra) -> None:
    """Write a small progress file so a detached run can be monitored."""
    payload = {"updated_utc": now(), "pid": os.getpid(), "detail": detail, **extra}
    path = os.path.join(OUTDIR, "bench-v2-progress.json")
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def set_thermal(mode: str) -> dict:
    from xpshelper import thermal

    return thermal.set_thermal_mode(mode).as_dict()


def read_thermal() -> dict:
    from xpshelper import thermal

    return thermal.read_thermal_mode().as_dict()


def _worker(k: int, stop_ev, ready, start_ev, iters) -> None:
    """Count iterations until told to stop; report the per-worker count."""
    ready.value = ready.value + 1
    start_ev.wait()
    hard_deadline = time.perf_counter() + HARD_WORKER_SECONDS
    total = 0
    i = 0
    while True:
        # A tight inner chunk keeps the stop check off the hot path.
        for _ in range(STOP_CHECK_EVERY):
            total = (total + i * i) % 1000003
            i += 1
        if stop_ev.is_set() or time.perf_counter() > hard_deadline:
            break
    iters[k] = i


def measure(seconds: float, n: int = 8) -> dict:
    ctx = mp.get_context("spawn")
    stop_ev = ctx.Event()
    start_ev = ctx.Event()
    ready = ctx.Value("i", 0)
    iters = ctx.Array("q", n)
    procs = [ctx.Process(target=_worker, args=(k, stop_ev, ready, start_ev, iters))
             for k in range(n)]
    for p in procs:
        p.start()
    elapsed = 0.0
    all_ready = False
    try:
        deadline = time.time() + 60
        while ready.value < n and time.time() < deadline:
            time.sleep(0.01)
        all_ready = ready.value == n
        t0 = time.perf_counter()
        start_ev.set()
        time.sleep(seconds)
        elapsed = time.perf_counter() - t0
    finally:
        # Always release the workers, including on an exception in the parent.
        stop_ev.set()
        for p in procs:
            p.join(timeout=20)
        for p in procs:
            if p.is_alive():
                p.terminate()
                p.join(timeout=5)
    counts = [int(v) for v in iters]
    total = sum(counts)
    mean = total / len(counts) if counts else 0
    spread = (max(counts) - min(counts)) / mean if mean else None
    return {
        "requested_s": seconds,
        "elapsed_s": round(elapsed, 4),
        "workers_ready": all_ready,
        "iterations_total": total,
        "iterations_per_worker": counts,
        "iterations_per_second": round(total / elapsed, 1) if elapsed else None,
        "worker_imbalance_fraction": round(spread, 4) if spread is not None else None,
    }


def start_typeperf(seconds: int) -> subprocess.Popen:
    cmd = [
        "typeperf", *COUNTERS,
        "-sc", str(seconds), "-si", "1", "-f", "CSV", "-o", CSV_PATH,
    ]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parse_typeperf() -> list[dict]:
    rows: list[dict] = []
    try:
        with open(CSV_PATH, newline="", encoding="utf-8-sig", errors="replace") as fh:
            reader = csv.reader(fh)
            next(reader, None)
            for row in reader:
                if len(row) < 5 or not row[0] or not row[0][0].isdigit():
                    continue
                vals = []
                for cell in row[1:5]:
                    try:
                        vals.append(float(cell.strip()))
                    except ValueError:
                        vals.append(None)
                rows.append({
                    "timestamp": row[0].strip(),
                    "perf_pct": vals[0],
                    "proc_time_pct": vals[1],
                    "maxfreq_pct": vals[2],
                    "freq_mhz": vals[3],
                })
    except OSError:
        pass
    return rows


def parse_ts(text: str):
    for fmt in ("%m/%d/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S.%f"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def stats(values) -> dict | None:
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return {
        "n": len(clean),
        "mean": round(sum(clean) / len(clean), 2),
        "min": round(min(clean), 2),
        "max": round(max(clean), 2),
    }


def window(samples, start, end) -> dict:
    inside = []
    for sample in samples:
        ts = parse_ts(sample["timestamp"])
        if ts is not None and start <= ts <= end:
            inside.append(sample)
    return {
        "samples": len(inside),
        "perf_pct": stats([s["perf_pct"] for s in inside]),
        "proc_time_pct": stats([s["proc_time_pct"] for s in inside]),
        "freq_mhz": stats([s["freq_mhz"] for s in inside]),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=ROUNDS)
    parser.add_argument("--load-seconds", type=float, default=LOAD_SECONDS)
    parser.add_argument("--seed", type=int, default=7390)
    parser.add_argument("--out", default=RESULTS)
    args = parser.parse_args(argv)

    os.makedirs(OUTDIR, exist_ok=True)
    rng = random.Random(args.seed)
    rounds = []
    for r in range(args.rounds):
        order = list(MODES)
        rng.shuffle(order)
        rounds.append(order)

    expected_seconds = (
        WARMUP_SECONDS + 20
        + args.rounds * 4 * (3.5 + SETTLE_SECONDS + args.load_seconds + 2.0 + COOLDOWN_SECONDS)
        + 30
    )

    out: dict = {
        "started_utc": now(),
        "method": (
            "Time-based 8-process all-core load; metric = total loop iterations / actual "
            "wall-clock window. Blocked design: each round contains each mode once in a "
            "randomized order (seed given). typeperf 1 Hz gives frequency (%% Processor "
            "Performance) and load saturation (%% Processor Time) per run window. "
            "Workers are NORMAL priority, not pinned."
        ),
        "host": {
            "logical_cpus": mp.cpu_count(),
            "elevated": bool(ctypes.windll.shell32.IsUserAnAdmin()),
        },
        "config": {
            "rounds": args.rounds,
            "round_orders": rounds,
            "load_seconds": args.load_seconds,
            "settle_seconds": SETTLE_SECONDS,
            "cooldown_seconds": COOLDOWN_SECONDS,
            "seed": args.seed,
        },
        "warmup": None,
        "runs": [],
    }

    tp = start_typeperf(int(expected_seconds))
    time.sleep(1.5)
    progress("started", rounds=rounds)

    # Warm-up: one discarded run so the CPU/clock state is repeatable.
    try:
        set_thermal("Ultra")
        time.sleep(2.0)
        out["warmup"] = measure(WARMUP_SECONDS)
    except Exception as exc:  # noqa: BLE001
        out["warmup"] = {"error": repr(exc)}
    time.sleep(5.0)

    for r, order in enumerate(rounds):
        for pos, mode in enumerate(order):
            entry: dict = {
                "round": r + 1,
                "position": pos + 1,
                "mode": mode,
                "started_utc": now(),
            }
            try:
                entry["readback_before"] = set_thermal(mode)
            except Exception as exc:  # noqa: BLE001
                entry["set_mode_error"] = repr(exc)
                out["runs"].append(entry)
                continue
            time.sleep(SETTLE_SECONDS)
            start_wall = datetime.datetime.now()
            entry["measurement"] = measure(args.load_seconds)
            end_wall = datetime.datetime.now()
            entry["window_start_local"] = start_wall.isoformat()
            entry["window_end_local"] = end_wall.isoformat()
            try:
                entry["readback_after"] = read_thermal()
            except Exception as exc:  # noqa: BLE001
                entry["readback_after_error"] = repr(exc)
            out["runs"].append(entry)
            print(
                f"round {r + 1} pos {pos + 1} {mode}: "
                f"{entry['measurement']['iterations_per_second']} it/s",
                flush=True,
            )
            progress(
                "run complete",
                round=r + 1,
                position=pos + 1,
                mode=mode,
                iterations_per_second=entry["measurement"]["iterations_per_second"],
                elapsed_s=entry["measurement"]["elapsed_s"],
            )
            # Checkpoint after every run so a crash cannot lose the whole block.
            try:
                with open(args.out + ".partial", "w", encoding="utf-8") as fh:
                    json.dump(out, fh, indent=2)
            except OSError:
                pass
            time.sleep(COOLDOWN_SECONDS)

    try:
        tp.wait(timeout=30)
    except subprocess.TimeoutExpired:
        tp.kill()
    samples = parse_typeperf()
    out["typeperf_csv"] = CSV_PATH

    # Attach the sampled frequency/saturation to each run window.
    for entry in out["runs"]:
        if "window_start_local" not in entry:
            continue
        start = datetime.datetime.fromisoformat(entry["window_start_local"])
        end = datetime.datetime.fromisoformat(entry["window_end_local"])
        entry["sampled"] = window(samples, start, end)

    # Summaries: per mode, and per-round paired difference vs Ultra.
    summary: dict = {}
    for mode in MODES:
        runs = [r for r in out["runs"] if r.get("measurement") and r["mode"] == mode]
        rates = [r["measurement"]["iterations_per_second"] for r in runs]
        perf_means = [
            r["sampled"]["perf_pct"]["mean"]
            for r in runs
            if r.get("sampled") and r["sampled"].get("perf_pct")
        ]
        if rates:
            summary[mode] = {
                "runs": len(rates),
                "iterations_per_second": rates,
                "mean": round(sum(rates) / len(rates), 1),
                "min": min(rates),
                "max": max(rates),
                "spread_pct_of_mean": round(
                    100.0 * (max(rates) - min(rates)) / (sum(rates) / len(rates)), 2
                ),
                "perf_pct_means": perf_means,
                "perf_pct_mean_of_means": round(sum(perf_means) / len(perf_means), 2)
                if perf_means else None,
            }
    out["summary"] = summary

    paired = []
    for r in range(1, args.rounds + 1):
        quiet = next((x for x in out["runs"]
                      if x["round"] == r and x["mode"] == "Quiet" and x.get("measurement")), None)
        ultra = next((x for x in out["runs"]
                      if x["round"] == r and x["mode"] == "Ultra" and x.get("measurement")), None)
        if quiet and ultra:
            q = quiet["measurement"]["iterations_per_second"]
            u = ultra["measurement"]["iterations_per_second"]
            paired.append({
                "round": r,
                "quiet_it_s": q,
                "ultra_it_s": u,
                "quiet_vs_ultra_pct": round(100.0 * (q - u) / u, 2),
            })
    out["quiet_vs_ultra_paired"] = paired

    # Leave the review-start mode in place; callers restore charge separately.
    try:
        out["restore_ultra"] = set_thermal("Ultra")
    except Exception as exc:  # noqa: BLE001
        out["restore_ultra_error"] = repr(exc)

    out["finished_utc"] = now()
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    print(json.dumps({"out": args.out, "summary": summary, "paired": paired}, indent=2))
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
