# Empirical findings: do the Dell thermal modes actually do anything?

**Reviewer:** empirical (independent tester)
**Date:** 2026-12-07 (UTC), session 16:33–~18:25
**Machine:** Dell XPS 13 7390 2-in-1, Intel Core i7-1065G7 (4C/8T, 1.3 GHz base, 15 W class),
BIOS 1.35.0, 32 GB-class configuration irrelevant; Windows 11 IoT Enterprise LTSC build 26100.
**Tool under review:** XPS Helper 0.7.4 (`wmi-bios` control backend, packaged `xps-helper.exe` +
an installed privileged helper Scheduled Task).
**Data:** raw JSON in `%TEMP%\xps-empirical\`; helper scripts in `docs/review/scripts/`.

---

## 1. Verdict (short version)

1. **The thermal-mode write path is real and reaches firmware.** Every valid write
   (`Quiet`, `Ultra`, `Balanced`, `Cool`) is stored by the firmware and reads back correctly.
   Out-of-range raw values are **not rejected** — the firmware silently normalises them to a
   supported mode and still reports status 0. So "the write is being ignored" is **ruled out**:
   the value genuinely is stored.
2. **On this machine, the modes nevertheless show no measurable effect on multi-core CPU
   throughput.** In a drift-cancelling paired A/B test (Quiet vs Ultra, adjacent in time,
   all 8 logical CPUs, ABBA ordering), the mean difference was **+0.23 %** with a 95 %
   confidence interval of **[-2.72 %, +3.19 %]** over 9 pairs (4 pairs favoured Quiet,
   5 favoured Ultra). A real 11 W-vs-25 W-style power-limit gap (tens of percent) would be
   impossible to hide in that design.
3. **The project's current conclusion ("no reproducible throughput difference") therefore
   survives this much stronger test — but its quoted precision does not.** The shipped text
   (`src/xpshelper/thermal.py`, `THERMAL_MODE_CAVEAT`) says four single-threaded runs
   "completed the same work within about 2-8 %". In this session the *same configuration*
   varied by **16–46 %** run to run under the fixed-work method. The honest statement is
   "no effect larger than ~3 % could be detected on multi-core throughput; single-run
   benchmarks on this machine are too noisy to resolve smaller effects."
4. **The 60 s sustained-load frequency data hinted at a Quiet-specific decline in the first
   pass (Quiet's `% Processor Performance` fell from ~240 to ~190 in the second half of the
   run, while Ultra stayed ~240), but a replication pass with reversed order did not reproduce
   it (Quiet +1.6 % vs Ultra). It is treated as a transient session artefact, not a mode
   effect. See §7. A sleep/resume cycle also failed to reveal a mode-specific change: both
   modes slowed similarly for a while after wake (§8).**
5. **Temperature/power telemetry could not be measured at all** on this machine: the Intel
   DPTF WMI zone class exists but publishes **zero instances**, even elevated, so peak/steady
   temperatures and DPTF trip points are not obtainable (§5). The "sensors" feature is
   therefore non-functional on this unit right now, regardless of the thermal-mode question.
6. **The privileged helper is not concurrency-safe** — a genuine product defect found while
   working (§8). Two overlapping privileged operations collide on one request file and the
   loser blocks for 180 s before reporting failure although the task succeeds.

**Net answer to the user's complaint:** the program is *writing* the thermal setting
correctly (that part is verified end-to-end), but on this specific laptop the Dell thermal
mode appears to make no measurable difference to CPU performance. If the user expects a
performance change like Dell Power Manager's UI implies, that expectation is not supported by
measurement on this machine.

### Key numbers at a glance

| Quantity (all-core, same work in every mode) | Quiet | Ultra | Quiet − Ultra |
|---|---|---|---|
| **Primary: paired ABBA throughput, 8 s windows, 9 pairs** | **18.42 M it/s** | **18.40 M it/s** | **+0.23 % (95 % CI −2.72…+3.19 %)** |
| Fixed work, 3 repeats (wall time) | 8.701 s | 8.581 s | +1.4 % (spread 33–37 %) |
| Sustained 60 s load, pass 1: `% Processor Performance` mean | 229.79 | 238.96 | −3.8 % |
| Sustained 60 s load, replication Q·U·U·Q: mean | 237.33 | 233.69 | **+1.6 %** (direction flips) |
| Mode readback after 60 s idle | survives | survives | — |
| Mode readback after sleep/resume | survives | survives | — |


---

## 2. Machine and starting state (recorded before any change)

| Item | Value |
|---|---|
| Model | XPS 13 7390 2-in-1, BIOS 1.35.0 |
| CPU | i7-1065G7, 4 cores / 8 logical CPUs, max clock 1498 MHz reported, nominal 1298 MHz |
| OS | Windows 11 IoT Enterprise LTSC, build 26100 |
| Uptime at start | since 2026-11-13T04:23:57Z (~24 days) |
| Power | on AC, battery 100 % |
| Active power plan | Balanced (`381b4222-…`) |
| Sleep states | S0 Low Power Idle (Modern Standby) + Hibernate; wake timers enabled on AC |
| Thermal mode at start | **Ultra** (raw value 8), supported mask 0x0F = Balanced/Cool/Quiet/Ultra |
| Charge setting at start | **`PrimaryBattChargeCfg = Adaptive`**, `CustomChargeStart = 50`, `CustomChargeStop = 90` |

> **Discrepancy worth flagging:** the review brief said the starting charge setting was
> "Custom 50-90", but the firmware readback at review start (elevated, twice, via the
> project's own `WmiBiosBackend`) was **Adaptive** with thresholds 50/90 stored. That is the
> actual observed start state. Per the brief's explicit instruction the machine was restored
> to **Custom start 50 stop 90** at the end (readback verified), which is *not* identical to
> the observed start. Whoever relies on the pre-review state should know this.

Thermal reset value: **Ultra** — restored and verified at the end of every stage.
**Final state at 18:29 UTC, after all experiments:** thermal **Ultra**, charge
**Custom:50-90** (independent elevated readback); no leftover Scheduled Tasks, no stray
processes; AC, 100 % battery.

---

## 3. Method

- All writes/reads of the Dell thermal interface (`root\wmi :: BFn`, DA class 17) and of the
  BIOS charge attributes were done from an **elevated, detached Python process** started via
  the app's own privileged helper. The helper runs were kept strictly serial: its request
  file is a single well-known path (§8).
- Load tests used **8 worker processes, one per logical CPU**, released by a shared barrier so
  all workers start together. Every run is reported with its raw number and the spread.
- Load was bounded: fixed-work runs ≈ 9–15 s each, sustained runs 45–60 s each, with 10–15 s
  cool-downs; total measured load across the session ≈ 25 min, interleaved rather than one
  long burn, because a user shares this laptop.
- Two independent throughput methods were used because the first proved too noisy:
  - **method A (fixed work):** time to complete an identical fixed integer loop on every
    worker. Metric = wall time (a slow *single* worker inflates it).
  - **method B (throughput):** each worker counts iterations completed during a fixed
    wall-clock window. Metric = total iterations / elapsed (a disturbance on one CPU moves
    the total by 1/8 as much).
- Mode order was deliberately varied/blocked, and the decisive Quiet-vs-Ultra comparison was
  additionally done as a **paired ABBA test** to cancel the machine's large session drift.

Reproduction scripts (all `docs/review/scripts/`):

| Script | Purpose |
|---|---|
| `probe_state.py` | elevated state snapshot (thermal, charge, DPTF, platform) |
| `probe_ustt_writes.py` | raw USTT write map / rejection behaviour (experiment 5) |
| `thermal_experiment.py` | control, bench v1, perf-counter stage, idle persistence, sleep test, charge, restore |
| `bench_throughput.py` | blocked throughput benchmark (method B) |
| `paired_ab.py` | drift-cancelling Quiet-vs-Ultra paired test |
| `probe_stability.py` | machine-throughput stability check |
| `pilot_load.py`, `detached_test.py`, `test_typeperf.py` | diagnostics/plumbing tests |

Launch template (elevated, detached):

```powershell
$p  = (Resolve-Path '.venv\Scripts\xps-helper.exe').Path
$py = (Resolve-Path '.venv\Scripts\python.exe').Path
& $p privileged-run -- powershell -NoProfile -Command "Start-Process -FilePath '$py' -ArgumentList '-u','<script>' -WindowStyle Hidden"
```

---

## 4. Experiment 5 — control: does the write path reach firmware? (positive control, independent of any performance effect)

**Valid writes are stored and read back.** `Quiet` (0x4) written → fresh read reports
`current_mode=4` (`Quiet`). All four modes behaved this way in every stage (see tables).

**Out-of-range raw writes are accepted, not rejected.** Sending values directly through the
same USTT transport (`DA_CLASS_THERMAL`, selector 19, `cbArg1=1`; bypasses the CLI's own
validation) always returned firmware status 0 (`error: null`), and the *stored* mode was then
the firmware's normalisation of the value:

| raw write (`cbArg2`) | firmware status | mode read back after |
|---|---|---|
| `0x00` | 0 (Success) | Balanced (1) |
| `0x01` | 0 | Balanced (1) |
| `0x02` | 0 | Cool (2) |
| `0x03` | 0 | Cool (2) |
| `0x04` | 0 | Quiet (4) |
| `0x05` | 0 | Quiet (4) |
| `0x06` | 0 | Quiet (4) |
| `0x07` | 0 | Quiet (4) |
| `0x0E` | 0 | Ultra (8) |
| `0x0F` | 0 | Ultra (8) |
| `0x10` (out of range) | 0 | Balanced (1) |
| `0xFF` (out of range) | 0 | Ultra (8) |

Repeated identical writes are deterministic (`0x10→Balanced` twice; `0x04→Quiet` twice).
The normalisation is consistent with "low nibble, highest set bit wins, 0 → Balanced",
i.e. the firmware coerces rather than rejects. The app's own CLI rejects unknown mode *names*
client-side (`ThermalError: unknown thermal mode 'DefinitelyNotAMode'`), so a malformed CLI
invocation cannot reach the firmware at all.

**Interpretation.** Exact response to "does the write actually work?":
it works; the firmware stores the requested supported mode; there is **no 180-degrees
distinction to draw between "write silently ignored" and "write works but has no effect" —
the write is not ignored.** There is also no "rejected write" error path to report for
out-of-range values through this transport: the firmware acks and normalises.

---

## 5. Experiment 3 — thermal behaviour: **could not be measured** (no DPTF telemetry)

Everything below was checked **elevated** (the project's own note is that
`EsifDeviceInformation` returns nothing unelevated by design).

| Check | Result |
|---|---|
| `Get-CimInstance root/wmi EsifDeviceInformation` (CIM stack) | class exists, **0 instances** |
| `Get-WmiObject root/wmi EsifDeviceInformation` (legacy DCOM stack) | **0 instances** |
| `MSAcpi_ThermalZoneTemperature` | **0 instances** |
| `\Thermal Zone Information(*)\Temperature` PDH counter set | **no instances** |
| Esif/DPTF WMI provider registered in `root/wmi` / `root/cimv2` | **not present** |
| Intel DPTF devices | all present, `Status = OK`: Dynamic Tuning Manager `ACPI\INT3400`, Generic Participants `INT3403\SKIN,NGFF,CHRG,TMEM,WRLS`, Processor Participant `PCI\VEN_8086&DEV_8A03` |
| Intel DPTF driver | 8.7.10802.26924 (2022), `esifsvc` service **running** |
| Dell Command Monitor / LibreHardwareMonitor / OpenHardwareMonitor | not installed → no alternative probes |

So on this machine, right now, there is **no readable temperature**, no DPTF zone power, and
no Ac0/Ac1/Crt trip points. The "temperature/thermal behaviour per mode" and "trip points per
mode" experiments are **unmeasurable with the available interfaces** — this is a hard
"could not measure", not "no effect". The consequence for the review: the project's claim that
these zones are "the only live temperature source" is **not true on this unit at this time**;
its `sensors` feature returns nothing.

The symptom is anomalous versus the brief's expectation (one team member previously saw nine
populated zones on this same machine). I could not reproduce that, and since a reboot is out
of scope I cannot say whether the provider was re-registered differently across boots or
whether the driver stack has changed since. Restarting the DPTF PnP device was **not**
attempted (it is invasive); a service restart (`Restart-Service esifsvc`) also was **not**
attempted — it is recorded here as possible but unexercised.

No fan RPM is available either (needs Dell Command | Monitor; the EC fan is not exposed), and
package power/PL1/PL2 need RDMSR, which needs a driver this tool does not ship. Therefore
**fan noise and true power limits could not be measured**; all performance conclusions below
rest on throughput and the OS frequency counter.

---

## 6. Experiment 1 (primary) — multi-threaded throughput, Quiet vs Ultra and all four modes

### 6.1 Method A, fixed work, 3 repeats per mode, varied order (run 17:17–17:22)

8 workers × identical deterministic integer loop (17,089,883 iterations each; p95 worker
duration 9.2 s in calibration). Order: R1 Quiet,Ultra,Balanced,Cool → R2 Ultra,Cool,Quiet,
Balanced → R3 Balanced,Quiet,Ultra,Cool. Cooldown 12 s, settle 3 s.

| Mode | runs (wall s) | mean wall (s) | min–max | spread |
|---|---|---|---|---|
| Quiet | 10.587, 7.767, 7.749 | 8.701 | 7.749–10.587 | **32.6 %** |
| Ultra | 8.640, 6.962, 10.141 | 8.581 | 6.962–10.141 | **37.0 %** |
| Balanced | 8.702, 7.966, 7.278 | 7.982 | 7.278–8.702 | 17.8 % |
| Cool | 9.498, 8.078, 9.153 | 8.910 | 8.078–9.498 | 15.9 % |

Ranking per round: R1 Quiet slowest, Ultra fastest; R2 Ultra fastest, Cool slowest;
R3 Ultra **slowest** (10.14 s), Balanced fastest. The ranking flips, and Quiet's mean
(8.70 s) and Ultra's (8.58 s) differ by only 1.4 % while the within-mode spread is 33–37 %.
Worker-level times inside one run also differed by up to 20 % (e.g. 7.54–9.23 s in the
calibration verification), which is why a single delayed worker dominates this metric.

**This method has no resolving power below ~20 % on this machine.**

### 6.2 Method B, time-window throughput, 4 blocked rounds × 4 modes (run 17:42–17:52)

8 workers counting iterations for 15 s; metric = total iterations ÷ elapsed. Each round
contains each mode once, order randomised with a fixed seed:
R1 U,B,C,Q · R2 U,C,Q,B · R3 Q,B,C,U · R4 B,U,Q,C.

| Round | Ultra (M it/s) | Quiet (M it/s) | Balanced (M it/s) | Cool (M it/s) |
|---|---|---|---|---|
| 1 | 13.95 | 15.28 | 14.58 | 13.77 |
| 2 | 16.55 | 16.45 | 16.76 | 16.21 |
| 3 | 16.44 | 16.20 | 17.19 | 17.09 |
| 4 | 19.50 | 20.62 | 16.97 | 20.54 |

Per-mode means over all four rounds: Ultra 16.61, Quiet 17.14, Balanced 16.38, Cool 16.90
M it/s; **within-mode spread 16–40 %**, i.e. the differences between modes are smaller than
the run-to-run spread. Within-round Quiet-vs-Ultra differences (paired in time only to that
round): **+9.49 %, −0.59 %, −1.45 %, +5.75 %** → mean +3.3 %, sign flips three times.

The dominant signal is a **session-wide drift**: the same workload ran ~40–48 % faster in
round 4 than in round 1 (13.8–15.3 → 19.5–20.6 M it/s) with no mode change; the OS
`% Processor Performance` counter over the same runs rose from 146–150 % to 154–156 %.
A separate 2.5 min stability probe (two different loop kernels) confirmed the machine's
throughput is not stationary over minutes. **Consequence: any mode comparison that is not
adjacent in time is confounded on this machine, which is why the primary test below is paired.**

### 6.3 Primary decisive test — tight paired ABBA, Quiet vs Ultra (run 18:04–18:09)

Each pair: set Quiet → settle 1.5 s → 8 s all-core load → set Ultra → settle 1.5 s → 8 s
all-core load; consecutive pairs alternate order so a monotonic drift cancels. First pair
conditioning, excluded. 9 analysed pairs:

| pair | order | Quiet (M it/s) | Ultra (M it/s) | Quiet − Ultra |
|---|---|---|---|---|
| 2 | U,Q | 18.64 | 19.08 | −2.29 % |
| 3 | U,Q | 18.31 | 18.71 | −2.16 % |
| 4 | Q,U | 18.39 | 18.78 | −2.08 % |
| 5 | Q,U | 18.56 | 18.67 | −0.60 % |
| 6 | U,Q | 18.56 | 18.47 | +0.47 % |
| 7 | U,Q | 17.85 | 18.37 | −2.79 % |
| 8 | Q,U | 18.30 | 16.68 | **+9.71 %** (single disturbed run) |
| 9 | Q,U | 18.54 | 18.31 | +1.22 % |
| 10 | U,Q | 18.65 | 18.53 | +0.63 % |

**Result: mean difference +0.23 %, SD 3.85 %, SEM 1.28 %, 95 % CI [−2.72 %, +3.19 %];
4/9 pairs favoured Quiet, 5/9 favoured Ultra.** Excluding the one obvious disturbance
(pair 8, +9.71 %): mean −0.95 %, SD 1.57 %, 95 % CI ≈ [−2.2 %, +0.3 %].
Either way, **a gap larger than ~3 % is excluded, and the direction is not reproducible.**

Note on scope: these are 8 s windows, chosen so pairs are adjacent in time. A power limit
that takes tens of seconds to engage would not show here — that is what the sustained
60 s stage in §7 was for.

---

## 7. Experiment 2 — Windows performance counters during 60 s sustained all-core load

Counter set: `Win32_PerfFormattedData_Counters_ProcessorInformation` (`_Total`), sampled by
`typeperf` every 2 s during an 8-process, 60 s all-core load; stats over the load window,
29 samples per mode. `ProcessorFrequency` (≈1285–1297 MHz) and `% of Maximum Frequency`
(≈78–83 %) were **static/derived** and carried no information on this CPU; only
`% Processor Performance` moved. Pass 1 order: Ultra, Quiet, Balanced, Cool (17:57–18:03).

| Mode | mean perf % | mean (skip first 3) | mean last 15 samples (~last 30 s) | min | max |
|---|---|---|---|---|---|
| Ultra | 238.96 | 239.57 | **239.51** | 226.40 | 251.43 |
| Quiet | 229.79 | 228.75 | **218.32** | 184.27 | 249.93 |
| Balanced | 221.77 | 222.15 | 228.66 | 191.51 | 249.68 |
| Cool | 237.73 | 239.84 | 240.63 | 195.92 | 251.32 |

Raw Quiet series: first ~16 samples 235–250 (same as Ultra), then a sustained step down:
`235 215 226 210 228 223 229 228 227 212 222 184 201 187`. Ultra's series stayed 226–251
throughout. Read naively, that is a **Quiet-specific sustained frequency decline of
~15–20 %** that only appears after ~30–40 s of continuous all-core load — exactly the shape a
slow-acting power/thermal cap makes. Balanced's series was noisier and did not show a clean
decline; Cool did not decline at all.

**But this is one run per mode and it disagrees with the paired test.** Three caveats:
1. Same counter, same load, different session: `% Processor Performance` read ~133–156 %
   during the 16:56 and 17:42–17:49 loads, but ~222–239 % at 17:57–18:03. The counter's
   absolute level is not stable across the session, so a step inside one run could be a
   measurement/states artefact.
2. The Quiet run was second in pass 1; the Balanced run between Quiet and Cool was *lower*
   than Quiet overall, which no power-limit story predicts.
3. A single 60 s run is not evidence by the review's own standard.

**Replication pass** (same 60 s protocol, order Q · U · U · Q, 18:09–18:15) — this is the
test of whether the pass-1 Quiet decline is real:

| Run (order) | mean perf % | mean of last 15 samples | min | max |
|---|---|---|---|---|
| Quiet #1 | 233.71 | 232.73 | 199.66 | 246.29 |
| Ultra #1 | 233.82 | 231.16 | 202.29 | 248.76 |
| Ultra #2 | 233.55 | 240.95 | 198.46 | 252.20 |
| Quiet #2 | 240.95 | 240.26 | 224.29 | 250.77 |

Quiet mean over the two replication runs = 237.33 %, Ultra mean = 233.69 % → Quiet is
**+1.6 %**, i.e. the opposite direction to pass 1, and the Quiet runs show no sustained tail
decline (Quiet #1 dips in its last three samples, but Ultra #1 dips to 202/203 at the same
point). **The pass-1 Quiet-specific decline did not reproduce; it is treated as a transient /
session artefact, not a mode effect.** Best summary of the sustained-load frequency evidence:
no reproducible difference between modes, with the caveat that the counter's absolute level is
not stable enough across the session to rule out small (<5 %) differences.

---

## 8. Experiment 4 — does the setting survive? (persistence)

**60 s idle (all four modes):** set mode → fresh readback immediately → wait 60 s with no load
→ fresh readback. Result: **Quiet, Ultra, Balanced and Cool all still matched after 60 s**
(`still_matches=True` for all four). The value is genuinely stored, not transient.

**Sleep/resume (Quiet and Ultra, 18:16–18:22).** Method: set mode, two fixed-work
measurements, then `SetSuspendState(False, False, False)` (sleep, *not* hibernate; S0 Low
Power Idle) with a resuming waitable timer at +12 s **and** a `-WakeToRun` Scheduled Task as a
backup at +52 s; after resume, read the mode back and repeat two measurements.

| Mode | mode readback before → after wake | before wake (worker max, s) | after wake (worker max, s) | perf % before → after |
|---|---|---|---|---|
| Quiet | Quiet → **Quiet** | 4.10, 3.94 | 5.29, 4.77 | 230.4, 230.5 → 199.4, 213.6 |
| Ultra | Ultra → **Ultra** | 4.11, 4.99 | 5.80, 6.01 | 229.6, 211.0 → 187.2, 162.4 |

- **Both suspend/resume cycles really happened**: `SetSuspendState` returned success, the
  power log contains Kernel-Power 42 (enter sleep) / 107 (resume) plus the connected-standby
  transition events inside the window, the machine froze for ~80 s of observable wall-clock
  time, and it resumed on its own. (Requested wake was +12 s but `SetSuspendState` returned
  79–83 s after being called, so either the wake timer fired late, a network-activity wake
  came first, or Modern Standby resume itself was slow — the exact sleep duration is
  ambiguous, the cycle itself is not. `powercfg /lastwake` reports "Presume Wake Timer".)
  AC and 100 % battery before and after.
- **The thermal mode survives sleep/resume** — readback still matches exactly for both modes.
- **No mode-specific change appears after resume.** Both modes became ~25–30 % slower
  immediately after wake (post-resume background activity is the obvious cause; the two
  samples after wake are noisy), and if anything **Ultra** was the slower one after resume
  (5.8–6.0 s vs Quiet's 4.8–5.3 s). That is the **opposite** of what the "DPTF only reloads
  the USTT table on resume" hypothesis predicts. The hypothesis is therefore **not supported
  by throughput measurements**, with the caveat that the DPTF consumer's internal state cannot
  be observed at all on this machine (§5).

---

## 9. Experiment 6 — charge-setting control on the same transport

Purpose: prove that the same elevated ACPI-WMI transport changes a setting whose effect is
directly observable/readable, independent of thermal modes.

| Step | Result |
|---|---|
| Read at start | `PrimaryBattChargeCfg = Adaptive` (thresholds 50/90 stored) |
| Write `Standard` | write accepted; fresh readback **`Standard`** |
| Wait 20 s, read again | still **`Standard`** (persists) |
| Restore `Custom` start 50 stop 90 | readback **`Custom:50-90`** (raw `CustomChargeStart=50`, `CustomChargeStop=90`) |

So the charge-setting portion of the same control path demonstrably works end-to-end and is
verifiable by readback — the transport is not the problem. (At 100 % battery on AC, no
charging-behaviour difference is observable in the short term, and that was not attempted.)

---

## 10. A separate product defect found while working: the privileged helper is not concurrency-safe

This is independent of the thermal question but is a real, user-reachable defect.

**Observation:** while two elevated helper operations overlapped (my calls plus another
reviewer's), both blocked for the helper's full `DEFAULT_TIMEOUT = 180 s` and reported
`error: The privileged helper did not report back within 180s, so nothing can be confirmed as
changed.` — yet the Scheduled Task itself later reported `LastTaskResult = 0`. Once the helper
was used strictly serially, every call succeeded in ~3–6 s (I made ~30 serial calls, including
mode writes, charge writes and DPTF reads, all reliable).

**Mechanism** (from `src/xpshelper/privileged.py`):
- `request_path()` returns **one fixed per-user file**, `%TEMP%\xps-helper-privileged\request-<sid>.json`.
  Concurrent writers overwrite each other's request (it is written via temp + `os.replace`, so
  it is never half-written — but the *last* writer wins).
- The Scheduled Task is registered with `New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew`,
  so a second start while the first child is running is dropped.
- Each parent then polls for its own unique `code_file` sentinel for up to **180 s**
  (`run_via_helper`). The loser's sentinel is never written, so it waits the whole 180 s and
  reports failure even though *some* request did run successfully.

**Why it is reachable in normal use:** the GUI intentionally allows a read to run while a
write is in flight (a `_run_read` path that bypasses the `_busy` slot), and both go through
this helper. A user clicking a charge button while a thermal read is running (or two app
instances, or the tray + CLI) can hit a phantom 180 s failure. Suggested fixes (for the report,
not implemented here): per-request unique file names, a lock/mutex around helper use, or
detecting/retrying the busy-task case instead of waiting out the timeout.

**Method impact:** because of this, all measurements in this report were made with strictly
serial helper usage / detached elevated processes. The defect did not affect the numerical
results, but it did cost time and would affect a user.

---

## 11. What remains uncertain

- **Slow-engaging mode effects.** The paired test excludes a >~3 % throughput gap only for
  8 s windows. The §7 pass-1 "Quiet declines in the last 30 s" pattern would be invisible to
  it; the Q·U·U·Q 60 s replication tested that possibility and did **not** reproduce it.
- **Power and temperature are unmeasured, not merely "no effect".** No DPTF zone, no MSR, no
  fan RPM. A mode that changes fan curve/skin temperature without changing CPU throughput
  would be invisible to every method available here. "No effect on throughput" is not
  "no effect at all".
- **Run-to-run variance is intrinsic on this shared machine.** Background load from the
  user's own apps and from this review's harness was present; `% Processor Time` during the
  saturated runs was 94–99 %, so the machine was mostly but not perfectly saturated. The
  session drift (§6.2) is real and large; it is not explained by the OS frequency counter,
  whose absolute values were not stable enough to serve as a covariate.
- **One mode-effect direction is not testable without reboot.** The lead's hypothesis is that
  firmware stores the USTT index but the Intel DPTF consumer only reloads thermal tables on
  boot. Sleep/resume was tested (§8) and showed no mode-specific effect; **reboot was out of
  scope by instruction**, so "would a reboot make the mode take effect?" is unanswered.
- **The DPTF zone anomaly** (expected nine populated zones by prior team knowledge, 0 now)
  is unexplained. No reboot was performed to see whether it is boot-dependent.
- **The project's own `THERMAL_MODE_CAVEAT` text is wrong about its evidence quality**
  (claims 2–8 % run spread; observed 16–46 % for that single-threaded-style method). This is a
  documentation accuracy issue independent of the hardware result.

---

## 12. Recommended wording for the project (evidence-based)

- "The firmware accepts and stores the thermal mode, and the app reads it back correctly."
  — **supported.**
- "No reproducible effect on CPU throughput was detected on the review machine (Quiet vs
  Ultra: +0.2 %, 95 % CI −2.7 % to +3.2 % in paired all-core tests)." — **supported.**
- "Four runs completed the same work within 2–8 %." — **not supported; remove.** Single-run
  fixed-work benchmarks vary by 16–46 % on this machine, so such a claim overstates precision.
- "Temperature telemetry from DPTF zones" — **does not work on this unit at review time**
  (0 zones elevated). The UI/doctor should not imply it does without a live check.
- "The thermal mode changes fan behaviour / skin temperature" — **unknown**, cannot be
  measured here.

---

## Appendix A — reproduction notes and traps found

1. `typeperf -si` accepts **integer seconds only**; passing `2.0` makes typeperf exit with a
   usage error *before creating the CSV*, which silently yields empty statistics. (First perf
   pass produced empty stats for this reason and was re-run.)
2. `set_thermal_mode()` in `src/xpshelper/thermal.py` verifies by a fresh read; direct
   `_execute()` calls are needed to send out-of-range raw values, because `resolve_mode()`
   validates client-side. This is good design for users, and it is what experiment 5 used.
3. `ChargeConfig.from_token("Custom")` returns `None` by design (Custom without thresholds is
   invalid), so a restore must build `ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=90)`
   explicitly rather than parse the token. A restore path that parses "Custom" fails.
4. Killing a detached `multiprocessing` parent does **not** kill its worker processes; they
   must be terminated explicitly (or given a hard wall-clock deadline, as the final scripts
   do). Eight orphaned workers at 100 % CPU were observed and cleaned up.
5. `Signal` for bench method B: stop-flag checks must not run every loop iteration. Checking a
   `multiprocessing.Event` per iteration dominated the loop and produced its own 17–30 %
   noise; checking every 8192 iterations fixed it.
