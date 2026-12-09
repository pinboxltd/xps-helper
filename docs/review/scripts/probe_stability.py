r"""Is the machine's all-core throughput stable over a short window?

Two different compute loops are measured repeatedly (small-int LCG vs the review's
growing-int loop) together with the % Processor Performance counter, to find out
whether throughput drifts with time and whether the counter tracks it.

Run ELEVATED. Prints JSON lines.
"""

from __future__ import annotations

import ctypes
import datetime
import json
import multiprocessing as mp
import subprocess
import sys
import time

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

SECONDS = 12.0
RUNS = 4
GAP = 5.0


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _lcg_worker(k, stop_ev, ready, start_ev, iters):
    ready.value = ready.value + 1
    start_ev.wait()
    hard = time.perf_counter() + 60
    x = 12345 + k
    i = 0
    while True:
        for _ in range(8192):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
            i += 1
        if stop_ev.is_set() or time.perf_counter() > hard:
            break
    iters[k] = i


def _grow_worker(k, stop_ev, ready, start_ev, iters):
    ready.value = ready.value + 1
    start_ev.wait()
    hard = time.perf_counter() + 60
    total = 0
    i = 0
    while True:
        for _ in range(8192):
            total = (total + i * i) % 1000003
            i += 1
        if stop_ev.is_set() or time.perf_counter() > hard:
            break
    iters[k] = i


def measure(fn, seconds):
    ctx = mp.get_context("spawn")
    stop_ev, start_ev = ctx.Event(), ctx.Event()
    ready = ctx.Value("i", 0)
    iters = ctx.Array("q", 8)
    procs = [ctx.Process(target=fn, args=(k, stop_ev, ready, start_ev, iters)) for k in range(8)]
    for p in procs:
        p.start()
    while ready.value < 8:
        time.sleep(0.01)
    t0 = time.perf_counter()
    start_ev.set()
    time.sleep(seconds)
    stop_ev.set()
    for p in procs:
        p.join()
    elapsed = time.perf_counter() - t0
    total = sum(int(v) for v in iters)
    return {"rate": round(total / elapsed, 1), "elapsed": round(elapsed, 3),
            "workers": [int(v) for v in iters]}


def perf():
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-CimInstance -ClassName Win32_PerfFormattedData_Counters_ProcessorInformation "
             "| Where-Object { $_.Name -eq '_Total' }) | "
             "Select-Object PercentProcessorPerformance,ProcessorFrequency,PercentProcessorTime "
             "| ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=40,
        )
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}


def main() -> int:
    from xpshelper import thermal

    thermal.set_thermal_mode("Ultra")
    time.sleep(2)
    for run in range(RUNS):
        css = perf()
        t = now()
        lcg = measure(_lcg_worker, SECONDS)
        time.sleep(GAP)
        grow = measure(_grow_worker, SECONDS)
        print(json.dumps({"run": run + 1, "utc": t, "perf": css, "lcg": lcg, "grow": grow}), flush=True)
        time.sleep(GAP)
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
