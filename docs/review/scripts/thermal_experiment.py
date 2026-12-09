r"""Does changing the Dell thermal mode change anything measurable on an XPS 13 7390 2-in-1?

This is the empirical review's experiment runner. It must be started ELEVATED and
DETACHED (see docs/review/empirical-findings.md for the exact PowerShell launch
line), because:

  * the Dell ACPI-WMI USTT read/write (root\wmi :: BFn) needs administrator rights;
  * the Intel DPTF WMI zones and the BIOS charge attributes need administrator
    rights;
  * a full run takes ~20 minutes, longer than the privileged helper's 180 s cap.

Stages (each writes its results to the results JSON immediately, so a crash or a
failed sleep/resume cannot lose earlier evidence):

  control  - is the write path reaching firmware at all? (invalid-mode writes)
  bench    - PRIMARY: fixed integer work on 8 logical CPUs, 4 modes x 3 repeats,
             varied order, cooldowns, same fixed work for every run
  perf     - Windows CPU perf counters sampled every 2 s during 60 s all-core load
  idle     - does the mode readback survive 60 s idle?
  sleep    - does Quiet vs Ultra change after a sleep/resume cycle? (mode readback
             before/after, throughput before/after)
  charge   - control: the same ACPI-WMI transport, for a setting we can read back
  restore  - thermal -> Ultra, charge -> Custom 50-90, verified

Discipline:
  * every run reports its raw numbers and the run-to-run spread;
  * a stage that cannot be measured records an explicit error, never a guess;
  * the restore stage always runs, even if an earlier stage raised.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import multiprocessing as mp
import os
import subprocess
import sys
import tempfile
import time
import traceback

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

OUTDIR = os.path.join(tempfile.gettempdir(), "xps-empirical")
RESULTS_PATH = os.path.join(OUTDIR, "thermal-experiment-results.json")
PROGRESS_PATH = os.path.join(OUTDIR, "thermal-experiment-progress.json")
LOG_PATH = os.path.join(OUTDIR, "thermal-experiment.log")

N_LOGICAL = 8
SETTLE_SECONDS = 3.0
BENCH_COOLDOWN_SECONDS = 12.0
PERF_LOAD_SECONDS = 60.0
PERF_COOLDOWN_SECONDS = 12.0
IDLE_SECONDS = 60.0
SLEEP_SECONDS = 12.0

#: Counter paths sampled by typeperf. The first is the only one that actually
#: moves on this CPU: "% of Maximum Frequency" and "Processor Frequency" are
#: static here (they report nominal 1298 MHz / 86% regardless of load), which the
#: pilot proved and which is recorded in the findings.
COUNTER_PATHS = [
    r"\Processor Information(_Total)\% Processor Performance",
    r"\Processor Information(_Total)\% of Maximum Frequency",
    r"\Processor Information(_Total)\Processor Frequency",
]

PERF_ORDER = ["Ultra", "Quiet", "Balanced", "Cool"]
#: Second sustained-load pass (replication), run with --results pointing at a
#: separate file. Order is ABBA for Quiet/Ultra so a session-wide drift cannot
#: fake a mode effect: Q U U Q.
PERF_ORDER_REPLICATION = ["Quiet", "Ultra", "Ultra", "Quiet"]
#: The v1 45 s repeats were dropped after the typeperf interval bug was found and
#: fixed: the four 60 s runs plus the separate blocked throughput benchmark carry
#: the reproducibility evidence instead.
PERF_REPEAT_ORDER: list[str] = []

BENCH_ROUNDS = [
    ("R1", ["Quiet", "Ultra", "Balanced", "Cool"]),
    ("R2", ["Ultra", "Cool", "Quiet", "Balanced"]),
    ("R3", ["Balanced", "Quiet", "Ultra", "Cool"]),
]


# ---------------------------------------------------------------------------
# tiny logging helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


_LOG_FH = None


def log(message: str) -> None:
    global _LOG_FH
    line = f"[{now_iso()}] {message}"
    try:
        if _LOG_FH is None:
            os.makedirs(OUTDIR, exist_ok=True)
            _LOG_FH = open(LOG_PATH, "a", encoding="utf-8")  # noqa: SIM115
        _LOG_FH.write(line + "\n")
        _LOG_FH.flush()
    except OSError:
        pass


def progress(stage: str, detail: str = "", **extra) -> None:
    payload = {
        "updated_utc": now_iso(),
        "pid": os.getpid(),
        "stage": stage,
        "detail": detail,
        **extra,
    }
    try:
        tmp = PROGRESS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, PROGRESS_PATH)
    except OSError:
        pass
    log(f"{stage}: {detail} {extra if extra else ''}".rstrip())


def save_results(results: dict) -> None:
    tmp = RESULTS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2, default=str)
    os.replace(tmp, RESULTS_PATH)


def load_results() -> dict:
    try:
        with open(RESULTS_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# thermal / charge / system helpers (all direct: this process is elevated)
# ---------------------------------------------------------------------------
def read_thermal() -> dict:
    from xpshelper import thermal as T

    tables = T.read_thermal_mode()
    return tables.as_dict()


def set_thermal(mode: str) -> dict:
    from xpshelper import thermal as T

    tables = T.set_thermal_mode(mode)
    return tables.as_dict()


def read_charge() -> dict:
    from xpshelper.backends.wmi_bios import (
        WmiBiosBackend,
        current_value,
        find_attribute,
    )

    bios = WmiBiosBackend()
    bios.refresh()
    config = bios.read_charge_config()
    raw: dict = {}
    try:
        entries = bios._entries()  # noqa: SLF001
        for name in ("PrimaryBattChargeCfg", "CustomChargeStart", "CustomChargeStop"):
            entry = find_attribute(entries, (name,))
            if entry is not None:
                raw[name] = current_value(entry)
    except Exception as exc:  # noqa: BLE001
        raw["error"] = repr(exc)
    return {
        "config": config.to_dict() if config else None,
        "raw_attributes": raw,
        "last_error": bios.last_error,
    }


def write_charge(mode: str, start: int | None = None, stop: int | None = None) -> dict:
    from xpshelper.backends.wmi_bios import WmiBiosBackend
    from xpshelper.model import ChargeConfig, ChargeMode

    bios = WmiBiosBackend()
    bios.refresh()
    # ChargeConfig.from_token() deliberately returns None for a bare "Custom"
    # token because a Custom config is invalid without thresholds, so resolve the
    # mode and build the config explicitly instead of parsing the token.
    mode_enum = ChargeMode.from_token(mode)
    if mode_enum is None:
        raise ValueError(f"unknown charge mode {mode!r}")
    config = ChargeConfig(mode=mode_enum, start=start, stop=stop)
    bios.set_charge_config(config)
    return read_charge()


def system_power() -> dict:
    import subprocess as sp

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$b=Get-CimInstance Win32_Battery;"
        "$a=Get-CimInstance -Namespace root/cimv2 -ClassName Win32_ComputerSystem;"
        "[ordered]@{battery_pct=$b.EstimatedChargeRemaining;"
        "battery_status=$b.BatteryStatus;"
        "on_ac=($b.BatteryStatus -ge 2)} | ConvertTo-Json -Compress"
    )
    try:
        p = sp.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=40,
        )
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}


def perf_counter_snapshot() -> dict:
    """One instantaneous read of the CPU perf counters (for context)."""
    import subprocess as sp

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance -ClassName Win32_PerfFormattedData_Counters_ProcessorInformation "
        "| Where-Object { $_.Name -eq '_Total' } "
        "| Select-Object Name,PercentProcessorPerformance,PercentofMaximumFrequency,ProcessorFrequency,PercentProcessorTime "
        "| ConvertTo-Json -Compress"
    )
    try:
        p = sp.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=40,
        )
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}


def event_log_window(since: datetime.datetime) -> list[dict]:
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$s=[datetime]::Parse('{since.strftime('%Y-%m-%dT%H:%M:%S')}');"
        "Get-WinEvent -FilterHashtable @{LogName='System'; StartTime=$s} "
        "| Where-Object { $_.ProviderName -eq 'Microsoft-Windows-Kernel-Power' } "
        "| Select-Object -First 40 TimeCreated,Id,LevelDisplayName,ProviderName "
        "| ConvertTo-Json -Compress"
    )
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=60,
        )
        text = (p.stdout or "").strip()
        if not text:
            return []
        data = json.loads(text.splitlines()[-1])
        return data if isinstance(data, list) else [data]
    except Exception:  # noqa: BLE001
        return []


def powercfg(*args: str) -> str:
    try:
        p = subprocess.run(
            ["powercfg", *args], capture_output=True, text=True, timeout=60
        )
        return (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return f"error: {exc!r}"


# ---------------------------------------------------------------------------
# the fixed-work benchmark
# ---------------------------------------------------------------------------
def fixed_work(count: int) -> int:
    total = 0
    for i in range(count):
        total = (total + i * i) % 1000003
    return total


def _bench_worker(index: int, count: int, ready, start_ev, out_times) -> None:
    ready.value = ready.value + 1
    start_ev.wait()
    t0 = time.perf_counter()
    fixed_work(count)
    out_times[index] = time.perf_counter() - t0


def measure_fixed(count: int, n: int = N_LOGICAL) -> dict:
    """Run the fixed job on `n` processes, all released at the same instant."""
    ctx = mp.get_context("spawn")
    ready = ctx.Value("i", 0)
    start_ev = ctx.Event()
    times = ctx.Array("d", n)
    procs = [
        ctx.Process(target=_bench_worker, args=(i, count, ready, start_ev, times))
        for i in range(n)
    ]
    for p in procs:
        p.start()
    deadline = time.time() + 60
    while ready.value < n and time.time() < deadline:
        time.sleep(0.01)
    all_ready = ready.value == n
    t0 = time.perf_counter()
    start_ev.set()
    for p in procs:
        p.join()
    wall = time.perf_counter() - t0
    worker_times = [float(t) for t in times]
    return {
        "wall_s": round(wall, 4),
        "worker_s": [round(t, 4) for t in worker_times],
        "worker_max_s": round(max(worker_times), 4) if worker_times else None,
        "worker_mean_s": round(sum(worker_times) / len(worker_times), 4)
        if worker_times else None,
        "workers_ready": all_ready,
        "count": count,
    }


def _spin_worker(stop_ev, ready, start_ev) -> None:
    ready.value = ready.value + 1
    start_ev.wait()
    total = 0
    i = 0
    while not stop_ev.is_set():
        total = (total + i * i) % 1000003
        i += 1


def measure_sustained(duration_s: float, n: int = N_LOGICAL) -> dict:
    """All-core load for a wall-clock duration. Returns actual elapsed time."""
    ctx = mp.get_context("spawn")
    stop_ev = ctx.Event()
    start_ev = ctx.Event()
    ready = ctx.Value("i", 0)
    procs = [
        ctx.Process(target=_spin_worker, args=(stop_ev, ready, start_ev))
        for _ in range(n)
    ]
    for p in procs:
        p.start()
    deadline = time.time() + 60
    while ready.value < n and time.time() < deadline:
        time.sleep(0.01)
    all_ready = ready.value == n
    t0 = time.perf_counter()
    start_ev.set()
    time.sleep(duration_s)
    stop_ev.set()
    for p in procs:
        p.join()
    elapsed = time.perf_counter() - t0
    return {"requested_s": duration_s, "actual_s": round(elapsed, 3), "workers_ready": all_ready}


# ---------------------------------------------------------------------------
# typeperf sampling
# ---------------------------------------------------------------------------
def start_typeperf(path: str, duration_s: float, interval_s: float = 2.0) -> subprocess.Popen:
    samples = int(duration_s / interval_s) + 2
    # typeperf's -si takes whole seconds only. Passing "2.0" makes it exit with a
    # usage error before it ever creates the CSV, which silently produced empty
    # stats until a standalone probe caught it.
    cmd = [
        "typeperf",
        *COUNTER_PATHS,
        "-sc", str(samples),
        "-si", str(int(round(interval_s))),
        "-f", "CSV",
        "-o", path,
    ]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def parse_typeperf(path: str) -> list[dict]:
    import csv

    rows: list[dict] = []
    try:
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                return rows
            for row in reader:
                if len(row) < 4:
                    continue
                if not row[0] or not row[0][0].isdigit():
                    continue

                def as_float(cell: str) -> float | None:
                    try:
                        return float(cell.strip())
                    except ValueError:
                        return None

                rows.append(
                    {
                        "timestamp": row[0].strip(),
                        "perf_pct": as_float(row[1]),
                        "maxfreq_pct": as_float(row[2]),
                        "freq_mhz": as_float(row[3]),
                    }
                )
    except OSError:
        pass
    return rows


def _parse_ts(text: str) -> datetime.datetime | None:
    for fmt in ("%m/%d/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S.%f"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def stats(values: list[float | None]) -> dict | None:
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return {
        "n": len(clean),
        "mean": round(sum(clean) / len(clean), 2),
        "min": round(min(clean), 2),
        "max": round(max(clean), 2),
    }


def window_stats(
    samples: list[dict],
    start_wall: datetime.datetime,
    end_wall: datetime.datetime,
) -> dict:
    """Mean/min/max of each counter over the load window, matched by timestamp."""
    inside = []
    unparsed = 0
    for sample in samples:
        ts = _parse_ts(sample["timestamp"])
        if ts is None:
            unparsed += 1
            continue
        if start_wall <= ts <= end_wall:
            inside.append(sample)
    return {
        "samples_total": len(samples),
        "samples_in_window": len(inside),
        "samples_unparsed": unparsed,
        "load_start_local": start_wall.isoformat(),
        "load_end_local": end_wall.isoformat(),
        "percent_processor_performance": stats([s["perf_pct"] for s in inside]),
        "percent_of_max_frequency": stats([s["maxfreq_pct"] for s in inside]),
        "processor_frequency_mhz": stats([s["freq_mhz"] for s in inside]),
        "raw_in_window": inside,
    }


# ---------------------------------------------------------------------------
# stages
# ---------------------------------------------------------------------------
def stage_preflight(results: dict) -> None:
    from xpshelper import thermal as T

    info = {
        "started_utc": now_iso(),
        "pid": os.getpid(),
        "elevated": bool(ctypes.windll.shell32.IsUserAnAdmin()),
        "python": sys.version,
        "logical_cpus": mp.cpu_count(),
        "thermal_initial": read_thermal(),
        "charge_initial": read_charge(),
        "power_initial": system_power(),
        "perf_snapshot_initial": perf_counter_snapshot(),
        "powercfg_active": powercfg("/getactivescheme").strip(),
        "powercfg_sleep_states": powercfg("/a").strip(),
        "powercfg_lastwake": powercfg("/lastwake").strip(),
    }
    try:
        import subprocess as sp

        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "[ordered]@{"
            "model=(Get-CimInstance Win32_ComputerSystem).Model;"
            "bios=(Get-CimInstance Win32_BIOS).SMBIOSBIOSVersion;"
            "os=(Get-CimInstance Win32_OperatingSystem).Caption;"
            "build=(Get-CimInstance Win32_OperatingSystem).BuildNumber;"
            "boot=(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('o');"
            "dptf_devices=@(Get-PnpDevice | Where-Object { $_.FriendlyName -match 'Dynamic Tuning' } | Select-Object Status,FriendlyName,InstanceId);"
            "dptf_services=@(Get-Service | Where-Object { $_.Name -match 'esif|Dynamic' -or $_.DisplayName -match 'Dynamic Tuning' } | Select-Object Name,Status);"
            "dptf_esif_count=@(Get-CimInstance -Namespace root/wmi -ClassName EsifDeviceInformation).Count;"
            "dptf_acpi_zone_count=@(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature).Count;"
            "dptf_classic_esif_count=@(Get-WmiObject -Namespace root/wmi -Class EsifDeviceInformation).Count;"
            "dptf_driver=@(Get-CimInstance Win32_PnPSignedDriver | Where-Object { $_.DeviceName -match 'Dynamic Tuning' } | Select-Object DeviceName,DriverVersion,DriverDate,InfName)"
            "} | ConvertTo-Json -Compress -Depth 5"
        )
        p = sp.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
        info["platform"] = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001
        info["platform_error"] = repr(exc)
    results["preflight"] = info
    save_results(results)
    progress("preflight", "state recorded", thermal=info["thermal_initial"].get("current_mode_name"),
             charge=(info["charge_initial"].get("config") or {}).get("mode"))


def stage_control(results: dict) -> None:
    """Is the write path reaching firmware at all? (experiment 5)"""
    from xpshelper import thermal as T

    control: dict = {"started_utc": now_iso(), "observations": []}

    def snapshot(label: str) -> dict:
        try:
            state = read_thermal()
        except Exception as exc:  # noqa: BLE001
            state = {"error": repr(exc)}
        return {"label": label, "thermal": state}

    control["before"] = snapshot("before")
    control["original_mode"] = control["before"]["thermal"].get("current_mode_name")

    # (a) A valid write changes the stored value: Quiet -> readback Quiet.
    try:
        applied = set_thermal("Quiet")
        control["valid_write_quiet"] = {
            "write": "Quiet (0x4)",
            "readback": applied,
            "changed": applied.get("current_mode_name") == "Quiet",
        }
    except Exception as exc:  # noqa: BLE001
        control["valid_write_quiet"] = {"error": repr(exc)}
    control["observations"].append(snapshot("after valid write Quiet"))

    # (b) Invalid raw mode values, sent through the *same* transport but bypassing
    # the CLI's client-side validation, so only the firmware can reject them.
    for value in (0x10, 0x07):
        entry: dict = {"arg2": value, "note": "raw DA_CLASS_THERMAL USTT write, bypasses CLI validation"}
        try:
            reply = T._execute(T.DA_ARG_WRITE, value)  # noqa: SLF001
            entry["reply"] = reply.as_dict()
        except Exception as exc:  # noqa: BLE001
            entry["reply_exception"] = repr(exc)
        entry["readback_after"] = snapshot(f"after invalid write 0x{value:02x}")
        entry["readback_changed"] = (
            entry["readback_after"]["thermal"].get("current_mode_name") != "Quiet"
        )
        control["observations"].append(entry["readback_after"])
        control["invalid_writes"] = control.get("invalid_writes", []) + [entry]

    # (c) The CLI's own validation rejects an unknown name before any write.
    try:
        T.resolve_mode("DefinitelyNotAMode")
        control["cli_invalid_name"] = "NOT REJECTED (unexpected)"
    except Exception as exc:  # noqa: BLE001
        control["cli_invalid_name"] = f"rejected client-side: {exc!r}"

    # (d) Restore the original mode and prove the readback matches.
    try:
        restored = set_thermal(control["original_mode"] or "Ultra")
        control["restore_original"] = {
            "target": control["original_mode"],
            "readback": restored,
            "ok": restored.get("current_mode_name") == control["original_mode"],
        }
    except Exception as exc:  # noqa: BLE001
        control["restore_original"] = {"error": repr(exc)}

    control["finished_utc"] = now_iso()
    results["control"] = control
    save_results(results)
    progress("control", "invalid-mode write probe complete",
             invalid_writes=len(control.get("invalid_writes", [])))


def calibrate(results: dict) -> int:
    """Choose one fixed work count, used unchanged for every benchmark run."""
    progress("calibration", "measuring single-thread speed")
    probe = 1_000_000
    t0 = time.perf_counter()
    fixed_work(probe)
    single = time.perf_counter() - t0
    per_iter = single / probe
    # All-core 8-thread throughput per worker is roughly 40% of one thread on a
    # 15 W 4c/8t part, so aim count at ~9 s of loaded work.
    target = 9.0
    count = int(target / (per_iter * 0.40))
    count = max(count, 250_000)
    pilot = measure_fixed(count)
    if pilot["worker_max_s"]:
        count = int(count * target / pilot["worker_max_s"])
    verification = measure_fixed(count)
    results["calibration"] = {
        "single_thread_probe_s": round(single, 4),
        "seconds_per_iteration_single_thread": per_iter,
        "target_worker_seconds": target,
        "chosen_count": count,
        "pilot": pilot,
        "verification": verification,
    }
    save_results(results)
    progress("calibration", f"fixed count = {count}",
             pilot_worker_max_s=pilot["worker_max_s"],
             verification_worker_max_s=verification["worker_max_s"])
    return count


def stage_bench(results: dict, count: int) -> None:
    """PRIMARY EVIDENCE: all-core fixed-work throughput per thermal mode."""
    bench: dict = {
        "started_utc": now_iso(),
        "method": (
            "8 spawn processes, one per logical CPU; each performs the SAME deterministic "
            "integer loop count; all workers released by one shared Event; wall time is "
            "measured from the release to the last join, and each worker's own elapsed "
            "time is recorded. Identical work in every mode, so a slower wall time means "
            "the CPU did less work per second."
        ),
        "fixed_count": count,
        "settle_s": SETTLE_SECONDS,
        "cooldown_s": BENCH_COOLDOWN_SECONDS,
        "runs": [],
    }
    run_index = 0
    for round_name, modes in BENCH_ROUNDS:
        for position, mode in enumerate(modes):
            run_index += 1
            progress(
                "bench",
                f"run {run_index}: setting {mode}",
                run=run_index,
                mode=mode,
                round=round_name,
            )
            entry: dict = {
                "run": run_index,
                "round": round_name,
                "position_in_round": position + 1,
                "mode_requested": mode,
                "started_utc": now_iso(),
            }
            try:
                readback_before = set_thermal(mode)
                entry["mode_readback_before"] = readback_before
            except Exception as exc:  # noqa: BLE001
                entry["set_mode_error"] = repr(exc)
                bench["runs"].append(entry)
                save_results(results)
                continue
            time.sleep(SETTLE_SECONDS)
            measurement = measure_fixed(count)
            entry["measurement"] = measurement
            try:
                entry["mode_readback_after"] = read_thermal()
            except Exception as exc:  # noqa: BLE001
                entry["readback_after_error"] = repr(exc)
            entry["finished_utc"] = now_iso()
            bench["runs"].append(entry)
            save_results(results)
            log(
                f"bench run {run_index}: {mode} wall={measurement['wall_s']}s "
                f"worker_max={measurement['worker_max_s']}s"
            )
            time.sleep(BENCH_COOLDOWN_SECONDS)

    # Per-mode summary with spread.
    summary: dict = {}
    for mode in ("Quiet", "Ultra", "Balanced", "Cool"):
        walls = [
            r["measurement"]["wall_s"]
            for r in bench["runs"]
            if r.get("measurement") and r["mode_requested"] == mode
        ]
        worker_max = [
            r["measurement"]["worker_max_s"]
            for r in bench["runs"]
            if r.get("measurement") and r["mode_requested"] == mode
        ]
        if walls:
            summary[mode] = {
                "runs": len(walls),
                "wall_s": walls,
                "wall_mean_s": round(sum(walls) / len(walls), 4),
                "wall_min_s": min(walls),
                "wall_max_s": max(walls),
                "wall_spread_pct_of_mean": round(
                    100.0 * (max(walls) - min(walls)) / (sum(walls) / len(walls)), 3
                ),
                "worker_max_s": worker_max,
            }
    bench["summary"] = summary
    bench["finished_utc"] = now_iso()
    results["bench"] = bench
    save_results(results)
    progress("bench", "all runs complete", summary={
        m: v["wall_mean_s"] for m, v in summary.items()
    })


def stage_perf(results: dict, order: list[str] | None = None) -> None:
    """Sustained 60 s all-core load per mode, with Windows CPU perf counters."""
    perf: dict = {
        "started_utc": now_iso(),
        "method": (
            "typeperf samples the Processor Information _Total counters every 2 s while an "
            "8-process time-based load saturates all logical CPUs for 60 s. The stats are "
            "computed only over the load window, matched by timestamp. "
            "PercentProcessorPerformance is the only counter that moves on this CPU."
        ),
        "counter_paths": COUNTER_PATHS,
        "runs": [],
    }

    def one(mode: str, duration: float, label: str) -> None:
        entry: dict = {
            "mode_requested": mode,
            "label": label,
            "requested_load_s": duration,
            "started_utc": now_iso(),
        }
        try:
            entry["mode_readback_before"] = set_thermal(mode)
        except Exception as exc:  # noqa: BLE001
            entry["set_mode_error"] = repr(exc)
            perf["runs"].append(entry)
            save_results(results)
            return
        time.sleep(SETTLE_SECONDS)
        csv_path = os.path.join(OUTDIR, f"perf-{mode}-{label}-{int(time.time())}.csv")
        tp = start_typeperf(csv_path, duration + 6.0, interval_s=2.0)
        time.sleep(2.0)  # two idle samples before the load starts
        start_wall = datetime.datetime.now()
        load = measure_sustained(duration)
        end_wall = datetime.datetime.now()
        try:
            tp.wait(timeout=30)
        except subprocess.TimeoutExpired:
            tp.kill()
        samples = parse_typeperf(csv_path)
        entry["load"] = load
        entry["load_start_local"] = start_wall.isoformat()
        entry["load_end_local"] = end_wall.isoformat()
        entry["stats"] = window_stats(samples, start_wall, end_wall)
        entry["samples_all"] = [
            {"timestamp": s["timestamp"], "perf_pct": s["perf_pct"],
             "maxfreq_pct": s["maxfreq_pct"], "freq_mhz": s["freq_mhz"]}
            for s in samples
        ]
        entry["csv_path"] = csv_path
        try:
            entry["mode_readback_after"] = read_thermal()
        except Exception as exc:  # noqa: BLE001
            entry["readback_after_error"] = repr(exc)
        entry["finished_utc"] = now_iso()
        perf["runs"].append(entry)
        save_results(results)
        progress(
            "perf",
            f"{mode} {label}: perf% mean="
            f"{(entry['stats']['percent_processor_performance'] or {}).get('mean')}",
            mode=mode,
            label=label,
        )
        time.sleep(PERF_COOLDOWN_SECONDS)

    for mode in (order or PERF_ORDER):
        one(mode, PERF_LOAD_SECONDS, "60s")
    for mode in PERF_REPEAT_ORDER:
        one(mode, 45.0, "45s-repeat")

    summary: dict = {}
    for run in perf["runs"]:
        if "stats" not in run:
            continue
        st = run["stats"]["percent_processor_performance"]
        summary.setdefault(run["mode_requested"], []).append(
            {"label": run["label"], "perf_pct": st}
        )
    perf["summary"] = summary
    perf["finished_utc"] = now_iso()
    results["perf"] = perf
    save_results(results)
    progress("perf", "all runs complete")


def stage_idle(results: dict) -> None:
    """Does the setting still read back after 60 s of idle? (experiment 4a)"""
    idle: dict = {"started_utc": now_iso(), "checks": []}
    for mode in ("Quiet", "Ultra", "Balanced", "Cool"):
        entry: dict = {"mode": mode, "idle_s": IDLE_SECONDS}
        try:
            entry["readback_immediate"] = set_thermal(mode)
        except Exception as exc:  # noqa: BLE001
            entry["set_mode_error"] = repr(exc)
            idle["checks"].append(entry)
            save_results(results)
            continue
        time.sleep(IDLE_SECONDS)
        try:
            after = read_thermal()
            entry["readback_after_idle"] = after
            entry["still_matches"] = after.get("current_mode_name") == mode
        except Exception as exc:  # noqa: BLE001
            entry["readback_error"] = repr(exc)
        idle["checks"].append(entry)
        save_results(results)
        progress("idle", f"{mode}: still_matches={entry.get('still_matches')}")
    results["idle"] = idle
    save_results(results)


# -- sleep/resume support ----------------------------------------------------
def enable_shutdown_privilege() -> dict:
    """SetSuspendState and a resuming waitable timer need SeShutdownPrivilege."""
    try:
        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", ctypes.c_ulong), ("HighPart", ctypes.c_long)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", ctypes.c_ulong)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [
                ("PrivilegeCount", ctypes.c_ulong),
                ("Privileges", LUID_AND_ATTRIBUTES * 1),
            ]

        TOKEN_ADJUST_PRIVILEGES = 0x0020
        TOKEN_QUERY = 0x0008
        SE_PRIVILEGE_ENABLED = 0x0002

        token = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            ctypes.byref(token),
        ):
            return {"ok": False, "error": f"OpenProcessToken failed: {ctypes.GetLastError()}"}
        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid)):
            return {"ok": False, "error": f"LookupPrivilegeValue failed: {ctypes.GetLastError()}"}
        tp = TOKEN_PRIVILEGES(
            1, (LUID_AND_ATTRIBUTES * 1)(LUID_AND_ATTRIBUTES(luid, SE_PRIVILEGE_ENABLED))
        )
        if not advapi32.AdjustTokenPrivileges(
            token, False, ctypes.byref(tp), 0, None, None
        ):
            return {"ok": False, "error": f"AdjustTokenPrivileges failed: {ctypes.GetLastError()}"}
        err = ctypes.GetLastError()
        # ERROR_NOT_ALL_ASSIGNED (1300) means the privilege is not held at all.
        return {"ok": err == 0, "win_error": err}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)}


def start_wake_timer(seconds: float) -> dict:
    """A waitable timer that resumes the system when it fires (fResume=TRUE)."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateWaitableTimerW.restype = ctypes.c_void_p
        kernel32.CreateWaitableTimerW.argtypes = [
            ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p
        ]
        kernel32.SetWaitableTimer.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_longlong),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_bool,
        ]
        kernel32.SetWaitableTimer.restype = ctypes.c_bool
        handle = kernel32.CreateWaitableTimerW(None, False, None)
        if not handle:
            return {"ok": False, "error": f"CreateWaitableTimer failed: {ctypes.GetLastError()}"}
        due = ctypes.c_longlong(-int(seconds * 10_000_000))  # negative = relative
        ok = kernel32.SetWaitableTimer(handle, ctypes.byref(due), 0, None, None, True)
        return {"ok": bool(ok), "handle": int(handle) if ok else None,
                "error": None if ok else f"SetWaitableTimer failed: {ctypes.GetLastError()}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)}


def create_wake_task(seconds: float) -> dict:
    """Backup wake source: a Scheduled Task with WakeToRun, due in `seconds`."""
    script = (
        "$ErrorActionPreference='Stop';"
        "$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c exit';"
        f"$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddSeconds({int(seconds)}));"
        "$settings = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 2);"
        "Register-ScheduledTask -TaskName 'XPS Review Wake' -Action $action "
        "-Trigger $trigger -Settings $settings -Force | Out-Null;"
        "Write-Output 'ok'"
    )
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=90,
        )
        return {"ok": p.returncode == 0, "stdout": p.stdout.strip()[:300],
                "stderr": p.stderr.strip()[:300]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)}


def delete_wake_task() -> dict:
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Unregister-ScheduledTask -TaskName 'XPS Review Wake' -Confirm:$false;"
        "Write-Output 'done'"
    )
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return {"ok": True, "stdout": p.stdout.strip()[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)}


def suspend_system() -> dict:
    try:
        powrprof = ctypes.windll.powrprof
        powrprof.SetSuspendState.argtypes = [ctypes.c_bool, ctypes.c_bool, ctypes.c_bool]
        powrprof.SetSuspendState.restype = ctypes.c_bool
        before = time.time()
        rc = powrprof.SetSuspendState(False, False, False)  # sleep, not hibernate
        after = time.time()
        return {
            "return_value": bool(rc),
            "wall_elapsed_s": round(after - before, 2),
            "get_last_error": ctypes.GetLastError(),
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": repr(exc)}


def sleep_once(seconds: float) -> dict:
    """Suspend, wake via a resuming wake timer, and report what happened."""
    out: dict = {"requested_sleep_s": seconds}
    out["privilege"] = enable_shutdown_privilege()
    out["wake_task"] = create_wake_task(seconds + 40)
    out["timer"] = start_wake_timer(seconds)
    out["power_before"] = system_power()
    out["sleep_states"] = powercfg("/a").strip()
    since = utc_now()
    out["suspend"] = suspend_system()
    out["wall_after_return_utc"] = now_iso()
    out["power_after"] = system_power()
    out["events"] = event_log_window(since - datetime.timedelta(seconds=5))
    out["lastwake"] = powercfg("/lastwake").strip()
    out["cleanup"] = delete_wake_task()
    return out


def timed_fixed_measurement(count: int) -> dict:
    """One fixed-work run plus perf counters sampled across it."""
    csv_path = os.path.join(OUTDIR, f"sleeptest-{int(time.time() * 1000)}.csv")
    tp = start_typeperf(csv_path, 14.0, interval_s=2.0)
    time.sleep(2.0)
    start_wall = datetime.datetime.now()
    measurement = measure_fixed(count)
    end_wall = datetime.datetime.now()
    try:
        tp.wait(timeout=30)
    except subprocess.TimeoutExpired:
        tp.kill()
    samples = parse_typeperf(csv_path)
    measurement["perf"] = window_stats(samples, start_wall, end_wall)
    return measurement


def stage_sleep(results: dict, count: int) -> None:
    """Quiet vs Ultra throughput immediately, and again after sleep/resume."""
    sleep_stage: dict = {
        "started_utc": now_iso(),
        "hypothesis": (
            "If the USTT mode index is only stored by firmware and the Intel DPTF "
            "consumer reloads thermal tables on resume, the effect would appear ONLY "
            "after a sleep/resume cycle."
        ),
        "fixed_count": count,
        "cycles": [],
    }
    for mode in ("Quiet", "Ultra"):
        cycle: dict = {"mode": mode, "started_utc": now_iso()}
        try:
            cycle["set_mode"] = set_thermal(mode)
        except Exception as exc:  # noqa: BLE001
            cycle["set_mode_error"] = repr(exc)
            sleep_stage["cycles"].append(cycle)
            save_results(results)
            continue
        time.sleep(SETTLE_SECONDS)
        # Two fixed-work measurements on each side of the sleep: the v1 benchmark
        # showed large single-run variance, so one sample per side would not be
        # evidence for anything.
        cycle["before_sleep"] = [timed_fixed_measurement(count) for _ in range(2)]
        time.sleep(5.0)
        cycle["mode_readback_before_sleep"] = read_thermal()
        progress("sleep", f"{mode}: suspending for {SLEEP_SECONDS}s")
        cycle["sleep"] = sleep_once(SLEEP_SECONDS)
        # Give the machine a moment to settle after resume before measuring.
        time.sleep(8.0)
        cycle["resumed_utc"] = now_iso()
        try:
            cycle["mode_readback_after_wake"] = read_thermal()
            cycle["mode_survived_sleep"] = (
                cycle["mode_readback_after_wake"].get("current_mode_name") == mode
            )
        except Exception as exc:  # noqa: BLE001
            cycle["readback_after_wake_error"] = repr(exc)
        cycle["after_wake"] = [timed_fixed_measurement(count) for _ in range(2)]
        cycle["power_after_wake"] = system_power()
        cycle["finished_utc"] = now_iso()
        sleep_stage["cycles"].append(cycle)
        save_results(results)
        progress("sleep", f"{mode}: cycle complete",
                 sleep_wall=(cycle.get("sleep") or {}).get("suspend", {}).get("wall_elapsed_s"))
        time.sleep(10.0)
    sleep_stage["finished_utc"] = now_iso()
    results["sleep"] = sleep_stage
    save_results(results)


def stage_charge(results: dict) -> None:
    """Experiment 6: same ACPI-WMI transport, a setting whose value we can see."""
    charge: dict = {"started_utc": now_iso()}
    charge["before"] = read_charge()
    current_mode = (charge["before"].get("config") or {}).get("mode")
    charge["original_mode_observed"] = current_mode
    target = "Standard" if current_mode != "Standard" else "PrimAcUse"
    charge["probe"] = {"target_mode": target}
    try:
        charge["probe"]["after_write"] = write_charge(target)
        charge["probe"]["readback_matches"] = (
            (charge["probe"]["after_write"].get("config") or {}).get("mode") == target
        )
    except Exception as exc:  # noqa: BLE001
        charge["probe"]["write_error"] = repr(exc)
    # Restore to the review's documented baseline: Custom 50-90.
    try:
        charge["restore_custom"] = write_charge("Custom", start=50, stop=90)
        cfg = charge["restore_custom"].get("config") or {}
        charge["restore_custom_ok"] = (
            cfg.get("mode") == "Custom" and cfg.get("start") == 50 and cfg.get("stop") == 90
        )
    except Exception as exc:  # noqa: BLE001
        charge["restore_custom_error"] = repr(exc)
    # And confirm it survives 20 s.
    time.sleep(20.0)
    charge["after_20s"] = read_charge()
    charge["finished_utc"] = now_iso()
    results["charge"] = charge
    save_results(results)
    progress("charge", "probe + custom restore complete",
             probe_ok=charge["probe"].get("readback_matches"))


def stage_restore(results: dict) -> None:
    """Always run: thermal -> Ultra (the review-start mode), charge -> Custom 50-90."""
    restore: dict = {"started_utc": now_iso()}
    try:
        restore["thermal"] = set_thermal("Ultra")
        restore["thermal_ok"] = restore["thermal"].get("current_mode_name") == "Ultra"
    except Exception as exc:  # noqa: BLE001
        restore["thermal_error"] = repr(exc)
    try:
        restore["charge"] = write_charge("Custom", start=50, stop=90)
        cfg = restore["charge"].get("config") or {}
        restore["charge_ok"] = (
            cfg.get("mode") == "Custom" and cfg.get("start") == 50 and cfg.get("stop") == 90
        )
    except Exception as exc:  # noqa: BLE001
        restore["charge_error"] = repr(exc)
    restore["power"] = system_power()
    restore["finished_utc"] = now_iso()
    results["restore"] = restore
    save_results(results)
    progress("restore", "final state restored",
             thermal_ok=restore.get("thermal_ok"), charge_ok=restore.get("charge_ok"))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
ALL_STAGES = ["preflight", "control", "bench", "perf", "idle", "sleep", "charge", "restore"]


def main(argv: list[str] | None = None) -> int:
    global RESULTS_PATH
    parser = argparse.ArgumentParser()
    parser.add_argument("--stages", default=",".join(ALL_STAGES))
    parser.add_argument("--results", default=RESULTS_PATH)
    parser.add_argument("--perf-order", default="", help="comma-separated mode order for the perf stage")
    args = parser.parse_args(argv)

    RESULTS_PATH = args.results
    perf_order = [m.strip() for m in args.perf_order.split(",") if m.strip()] or None

    os.makedirs(OUTDIR, exist_ok=True)
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    results = load_results()
    results.setdefault("run", {})["started_utc"] = results.get("run", {}).get("started_utc") or now_iso()
    results["run"]["stages_requested"] = stages

    log(f"=== experiment started, stages={stages}, pid={os.getpid()} ===")
    progress("start", "experiment starting", stages=stages)

    count = None
    try:
        if "preflight" in stages:
            stage_preflight(results)
        if "control" in stages:
            stage_control(results)
        if "bench" in stages:
            count = calibrate(results)
            stage_bench(results, count)
        if "perf" in stages:
            stage_perf(results, perf_order)
        if "idle" in stages:
            stage_idle(results)
        if "sleep" in stages:
            if count is None:
                count = (results.get("bench", {}).get("fixed_count")
                         or results.get("calibration", {}).get("chosen_count"))
            if count is None:
                count = calibrate(results)
            stage_sleep(results, count)
        if "charge" in stages:
            stage_charge(results)
    except Exception:  # noqa: BLE001
        results.setdefault("errors", []).append(
            {"where": "main", "traceback": traceback.format_exc()}
        )
        save_results(results)
        progress("error", "unhandled exception, restoring state")
        log("unhandled exception:\n" + traceback.format_exc())
    finally:
        # The restore stage always runs, even if a stage above raised.
        if "restore" in stages:
            try:
                stage_restore(results)
            except Exception:  # noqa: BLE001
                results.setdefault("errors", []).append(
                    {"where": "restore", "traceback": traceback.format_exc()}
                )
                save_results(results)
        results.setdefault("run", {})["finished_utc"] = now_iso()
        save_results(results)
        progress("finished", "experiment finished")
        log("=== experiment finished ===")
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
