"""Pilot: does an 8-process all-core load move the Windows CPU perf counters?

Also verifies that typeperf sampling, multiprocessing load and CSV parsing all
work before the full multi-mode experiment is built on them.

Run unelevated with the repo venv python:
    .venv\\Scripts\\python.exe docs\\review\\scripts\\pilot_load.py
"""

from __future__ import annotations

import datetime
import multiprocessing as mp
import os
import subprocess
import sys
import tempfile
import time

COUNTERS = [
    r"\Processor Information(_Total)\% Processor Performance",
    r"\Processor Information(_Total)\% of Maximum Frequency",
    r"\Processor Information(_Total)\Processor Frequency",
]


def spin_seconds(seconds: float) -> None:
    """Saturating integer work for a fixed wall-clock duration."""
    end = time.perf_counter() + seconds
    total = 0
    i = 0
    while time.perf_counter() < end:
        total = (total + i * i) % 1000003
        i += 1


def main() -> int:
    outdir = os.path.join(tempfile.gettempdir(), "xps-empirical")
    os.makedirs(outdir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    csv_path = os.path.join(outdir, f"pilot-{stamp}.csv")

    print(f"logical cpus: {mp.cpu_count()}", flush=True)
    typeperf = subprocess.Popen(
        ["typeperf", *COUNTERS, "-sc", "22", "-si", "1", "-f", "CSV", "-o", csv_path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(1.5)  # let the first idle samples land

    t0 = time.perf_counter()
    workers = [mp.Process(target=spin_seconds, args=(12.0,)) for _ in range(8)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    load_seconds = time.perf_counter() - t0
    print(f"all-core load ran {load_seconds:.2f}s", flush=True)

    typeperf.wait(timeout=40)

    with open(csv_path, encoding="utf-8", errors="replace") as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    print("--- raw samples (timestamp, perf%, maxfreq%, freqMHz) ---")
    for line in lines[-22:]:
        print(line)
    print(f"csv: {csv_path}")
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
