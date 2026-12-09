r"""Tight paired A/B: Quiet vs Ultra all-core throughput, drift-cancelling.

Why this exists
---------------
The blocked benchmark (bench_throughput.py) showed that this machine's sustained
all-core throughput drifts substantially over minutes, independent of the thermal
mode: identical work ran 48% faster at the end of a 10-minute session than at the
start. Any per-mode comparison that puts minutes between two runs is therefore
confounded.

This test makes the two modes adjacent in time. Each pair is:

    set Quiet -> settle -> 8 s all-core load -> set Ultra -> settle -> 8 s load

and consecutive pairs alternate the order (ABBA...) so a monotonic drift cancels.
The pair difference d = (Quiet - Ultra) / Ultra x100 is the statistic; its mean,
spread and 95% CI answer "is there a reproducible gap?".

If the firmware really limits Quiet to ~11 W vs Ultra's ~25 W, this gap would be
tens of percent and cannot be hidden by a ~2% drift across a 20 s pair.

Run ELEVATED. Writes %TEMP%\xps-empirical\paired-ab.json and a progress file.
"""

from __future__ import annotations

import ctypes
import datetime
import json
import math
import multiprocessing as mp
import os
import sys
import tempfile
import time

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

OUTDIR = os.path.join(tempfile.gettempdir(), "xps-empirical")
OUT = os.path.join(OUTDIR, "paired-ab.json")
PROGRESS = os.path.join(OUTDIR, "paired-ab-progress.json")

PAIRS = 10           # first pair is conditioning and is not analysed
LOAD_SECONDS = 8.0
SETTLE_SECONDS = 1.5
STOP_CHECK_EVERY = 8192
HARD_WORKER_SECONDS = 60.0


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def progress(detail: str, **extra) -> None:
    payload = {"updated_utc": now(), "pid": os.getpid(), "detail": detail, **extra}
    try:
        tmp = PROGRESS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, PROGRESS)
    except OSError:
        pass


def set_thermal(mode: str) -> dict:
    from xpshelper import thermal

    return thermal.set_thermal_mode(mode).as_dict()


def read_thermal() -> dict:
    from xpshelper import thermal

    return thermal.read_thermal_mode().as_dict()


def _worker(k, stop_ev, ready, start_ev, iters):
    ready.value = ready.value + 1
    start_ev.wait()
    hard = time.perf_counter() + HARD_WORKER_SECONDS
    total = 0
    i = 0
    while True:
        for _ in range(STOP_CHECK_EVERY):
            total = (total + i * i) % 1000003
            i += 1
        if stop_ev.is_set() or time.perf_counter() > hard:
            break
    iters[k] = i


def measure(seconds: float, n: int = 8) -> dict:
    ctx = mp.get_context("spawn")
    stop_ev, start_ev = ctx.Event(), ctx.Event()
    ready = ctx.Value("i", 0)
    iters = ctx.Array("q", n)
    procs = [ctx.Process(target=_worker, args=(k, stop_ev, ready, start_ev, iters))
             for k in range(n)]
    for p in procs:
        p.start()
    elapsed = 0.0
    try:
        while ready.value < n:
            time.sleep(0.01)
        t0 = time.perf_counter()
        start_ev.set()
        time.sleep(seconds)
        elapsed = time.perf_counter() - t0
    finally:
        stop_ev.set()
        for p in procs:
            p.join(timeout=20)
        for p in procs:
            if p.is_alive():
                p.terminate()
                p.join(timeout=5)
    counts = [int(v) for v in iters]
    total = sum(counts)
    mean = total / len(counts)
    return {
        "elapsed_s": round(elapsed, 4),
        "iterations_total": total,
        "iterations_per_second": round(total / elapsed, 1) if elapsed else None,
        "workers": counts,
        "worker_imbalance": round((max(counts) - min(counts)) / mean, 4) if mean else None,
    }


def one(mode: str) -> dict:
    entry: dict = {"mode": mode}
    entry["readback"] = set_thermal(mode)
    time.sleep(SETTLE_SECONDS)
    entry["measurement"] = measure(LOAD_SECONDS)
    return entry


def main() -> int:
    os.makedirs(OUTDIR, exist_ok=True)
    out: dict = {
        "started_utc": now(),
        "method": (
            "Tight ABBA pairing of Quiet vs Ultra. Pair statistic is percentage "
            "difference in aggregate all-core iterations/second; 95% CI via t "
            "distribution. First pair is conditioning and excluded."
        ),
        "load_seconds": LOAD_SECONDS,
        "settle_seconds": SETTLE_SECONDS,
        "pairs": [],
        "host": {"logical_cpus": mp.cpu_count(),
                 "elevated": bool(ctypes.windll.shell32.IsUserAnAdmin())},
    }

    # Condition the machine: one discarded pair's worth of load.
    progress("warmup")
    try:
        set_thermal("Ultra")
        time.sleep(2.0)
        measure(20.0)
    except Exception as exc:  # noqa: BLE001
        out["warmup_error"] = repr(exc)

    for pair in range(PAIRS):
        # ABBA ordering cancels a monotonic trend across the session.
        quiet_first = pair % 4 in (0, 3)
        order = ["Quiet", "Ultra"] if quiet_first else ["Ultra", "Quiet"]
        pair_entry: dict = {"pair": pair + 1, "order": order, "started_utc": now()}
        try:
            first = one(order[0])
            second = one(order[1])
        except Exception as exc:  # noqa: BLE001
            pair_entry["error"] = repr(exc)
            out["pairs"].append(pair_entry)
            continue
        pair_entry["first"] = first
        pair_entry["second"] = second
        q = next(x for x in (first, second) if x["mode"] == "Quiet")
        u = next(x for x in (first, second) if x["mode"] == "Ultra")
        qr = q["measurement"]["iterations_per_second"]
        ur = u["measurement"]["iterations_per_second"]
        pair_entry["quiet_it_s"] = qr
        pair_entry["ultra_it_s"] = ur
        pair_entry["quiet_minus_ultra_pct"] = round(100.0 * (qr - ur) / ur, 2) if ur else None
        pair_entry["quiet_first"] = quiet_first
        out["pairs"].append(pair_entry)
        try:
            with open(OUT + ".partial", "w", encoding="utf-8") as fh:
                json.dump(out, fh, indent=2)
        except OSError:
            pass
        progress(
            "pair complete",
            pair=pair + 1,
            order=order,
            quiet_it_s=qr,
            ultra_it_s=ur,
            diff_pct=pair_entry["quiet_minus_ultra_pct"],
        )

    analysed = [
        p for p in out["pairs"]
        if p.get("quiet_minus_ultra_pct") is not None and p["pair"] != 1
    ]
    diffs = [p["quiet_minus_ultra_pct"] for p in analysed]
    if diffs:
        n = len(diffs)
        mean = sum(diffs) / n
        if n > 1:
            var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
            sd = math.sqrt(var)
            sem = sd / math.sqrt(n)
            t_crit = 2.306 if n == 9 else 2.262  # n=9 -> t(0.975,8); else n=10
            ci = [round(mean - t_crit * sem, 2), round(mean + t_crit * sem, 2)]
        else:
            sd = sem = None
            ci = None
        out["result"] = {
            "pairs_analysed": n,
            "differences_pct": diffs,
            "mean_diff_pct": round(mean, 2),
            "sd_pct": round(sd, 2) if sd is not None else None,
            "sem_pct": round(sem, 2) if sem is not None else None,
            "ci95_pct": ci,
            "pairs_favouring_quiet": sum(1 for d in diffs if d > 0),
            "pairs_favouring_ultra": sum(1 for d in diffs if d < 0),
        }
    try:
        out["restore_ultra"] = set_thermal("Ultra")
    except Exception as exc:  # noqa: BLE001
        out["restore_ultra_error"] = repr(exc)
    out["finished_utc"] = now()
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    progress("finished", result=out.get("result"))
    print(json.dumps(out.get("result"), indent=2))
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
