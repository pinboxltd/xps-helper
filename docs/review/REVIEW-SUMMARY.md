# XPS Helper — team review, 2026-12-07

Four reviewers worked in parallel against the real machine and against Dell's own
assemblies. This is the synthesis; the four detailed reports are linked at the end.

The question asked was: **"is this program actually working as intended when
compared to the Dell software?"**

Short answer: **the firmware protocol is right, the charge control works, and the
thermal modes genuinely do nothing measurable on this machine — but the tool also
fails honestly in several places, and that is the part that needs fixing.**

The distinction matters. "The thermal modes have no effect" is a fact about the
hardware. "The program reports success it did not verify, and still ships claims it
has disproven" is a defect in the program, and it is why the tool cannot be trusted
even where it is correct.

---

## 1. What was verified correct

**The write path is byte-for-byte identical to Dell's.** This was the central
suspicion and it is settled:

| Element | Dell | Ours | Match |
|---|---|---|---|
| Transport | `root/wmi :: BDat` + `DoBFn` | same | ✓ |
| Class / Selector | 17 / 19 | 17 / 19 | ✓ |
| `cbArg1` read/write | 0 / 1 | 0 / 1 | ✓ |
| `cbRes1` preseed | -3 (`0xFFFFFFFD`) | same | ✓ |
| Mode values | Balanced 1, Cool 2, Quiet 4, Ultra 8 | same | ✓ |
| Reply offsets | status@20, supported@24, current@28, fan@31 | same | ✓ |
| Frame size | 44 bytes, sequential, LE | same | ✓ |

Dell's `MakeBiosCall` and our code even use the same WMI objects. So the transport
is not the problem and never was.

**The `aac` parameter is a red herring.** `SetUsttInformation(mode, aac)` takes a
nullable AAC (Active Acoustic Control) value, and our implementation accepts
`aac` but never uses it. That looked like a smoking gun; it is not. No caller
anywhere in Dell's installation ever passes a non-null AAC (all pass
`default(Nullable<UInt32>)`), and with `aac = null` the wire bytes are identical
to what we send. It is a dead parameter in our code, not a missing step.

**Charge control works end to end** on the same ACPI-WMI firmware surface:
`Adaptive -> Standard` wrote and read back, persisted, and was restored. This is
the one feature whose effect is directly observable, and it does what it says.

**The mode write really does reach firmware**, and this was proven negatively as
well as positively: deliberately out-of-range writes (`0x10`, `0x07`) are accepted
with status 0 and silently normalised by the firmware (`0x10 -> Balanced`,
`0x07 -> Quiet`). A write path that echoed without acting could not do that.

---

## 2. What was measured — the thermal modes do nothing measurable

This is now established to a decent standard, and it is why the doubt was correct.

Primary evidence is a **paired ABBA all-core test**: Quiet and Ultra applied in
alternating adjacent pairs, 8 worker processes on all 8 logical CPUs, fixed work,
8-second windows, 9 analysed pairs. Pairing in time cancels the very large
run-to-run drift on this laptop (measured at 16-46%).

| Metric (all-core, identical work) | Quiet | Ultra | Quiet − Ultra |
|---|---|---|---|
| Paired ABBA throughput, 9 pairs | 18.42 M it/s | 18.40 M it/s | **+0.23 %** (95 % CI −2.72 … +3.19 %) |
| Fixed-work, 3 reps | 8.701 s | 8.581 s | +1.4 % (spread 33-37 %) |
| Sustained 60 s, perf %, pass 1 | 229.79 | 238.96 | −3.8 % |
| Sustained 60 s, perf %, replication | 237.33 | 233.69 | +1.6 % (sign flips) |

4 of 9 pairs favoured Quiet. The sustained-load measurement hinted at a Quiet-only
decline, but the Q-U-U-Q replication reversed the sign, so that was an artefact.

**Conclusion:** any tens-of-percent power-limit difference of the kind the project
used to claim is excluded. The direction "Quiet is slower, Ultra is faster" is not
supported on this hardware. The modes are stored, persist across idle and
sleep/resume, and change nothing measurable about CPU throughput.

**What this does NOT mean.** It is "could not measure", not "provably nothing", for
two effects:

- **Fan / skin temperature.** Dell's own UI copy says the modes adjust "processor
  **and cooling fan speed**" — and fan RPM, skin temperature and package power are
  all unreadable on this unit right now (see §5). A fan-curve-only effect would be
  invisible to every measurement available here.
- **Reboot-dependent behaviour.** DPTF potentially re-reads thermal tables at boot.
  Sleep/resume was tested and changed nothing; reboot was out of scope.

Dell itself does not verify either: its `SetThermalMode` is `void`,
fire-and-forget, with no read-back, no retry and no reboot hint. Our read-back is
actually *stronger* than Dell's — which also means "Dell's app works and ours does
not" is not supportable: both send the same bytes.

---

## 3. What Dell's own software claims each mode does

Extracted from the Dell Power Manager Store app's own resources (these are Dell's
words, not ours):

- **Cool** — "Processor and cooling fan speed are adjusted to help maintain a
  cooler system surface temperature. This may mean reduced system performance and
  more noise."
- **Quiet** — "Processor and cooling fan speed are adjusted to reduce fan noise.
  This may mean a higher system surface temperature and reduced performance."
- **Ultra Performance** — "Processor and cooling fan speed is increased for more
  performance. This may mean higher system surface temperature and more noise."
- **Thermal Management** (overview) — "…adjust your system's processor and cooling
  settings to manage performance, system surface temperature, and fan noise."
- **Active Acoustics Controller** — "overrides the active fan settings and enhances
  system performance by increasing fan speed under certain ambient noise
  conditions. … associated with each thermal mode."

So Dell promises a processor effect for Cool and Quiet ("reduced performance") that
this review could not reproduce on this machine. Either the firmware table on this
particular unit is inert, or Dell's description is generic across platforms. That
is worth knowing, and the app should not pretend to know which.

---

## 4. Defects found — the tool's own honesty problem

Ranked by severity. These are the reason the tool is not trustworthy yet, and most
are cheap to fix.

### P0 — false failure and false success

1. **The privileged helper is not concurrency-safe** (`privileged.py:184-195, 267,
   513-587`). One well-known request file, a scheduled task registered
   `-MultipleInstances IgnoreNew`, and a 180-second poll. Two overlapping privileged
   operations collide: the second request file overwrites the first (so an
   operation can be silently dropped), and the loser waits out the full 180 s and
   reports failure even though the task later succeeds. Reproduced directly.
   Worse, the request file is **not deleted on timeout**, so a write reported as
   failed can still execute afterwards.
   Reachable in ordinary use: the GUI deliberately lets a background read run while
   a write is in flight (`gui/app.py:845-871`, `_run_read` bypasses `_busy`), and
   both thermal reads and writes route through the helper. Clicking a mode button
   just after launch can hit this.

2. **Charge writes through the helper skip verification but report success**
   (`service.py:497-499` appends `--no-verify`; `cli.py:384-410` never reads back).
   The GUI then says "applied". This directly contradicts the README's central
   safety promise at `README.md:625-627`: "A write is not successful until it is
   read back." It is true on the direct/elevated path and false on the
   helper path — which is the path the documented no-prompt install uses.

3. **An empty or unparseable completion sentinel is treated as exit code 0**
   (`privileged.py:596-599`): `int(_read("code_file").strip() or 0)` and
   `except ValueError: code = 0`. A failed or interrupted child can therefore be
   reported as success.

### P0 — claims that are still shipped

4. **The disproven "~11 W CPU cap" text is still in the product**, despite
   CHANGELOG v0.7.4 claiming it was removed: `model.py:123-142`
   ("CPU power is capped (~11 W on XPS 13)"), surfaced by `cli.py:70-71, 238-239`,
   plus `README.md:14` and `CREDITS.md:114-117`. A test actively locks the claim in
   (`tests/test_model.py:113-117`).

5. **The read-back is described as proving the mode was applied.** It proves the
   index was *stored*; storage and application are indistinguishable in this
   design (`thermal.py:463-485`, message "Thermal mode applied", `README.md:232-234`).

6. **The precision claim in our own caveat is unsupported.** `thermal.py:191-201`
   says the modes landed "within about 2-8%"; measured run-to-run spread on this
   machine was 16-46%.

### P1 — misleading diagnostics

7. `capabilities` says XPS Helper "does not write it yet"
   (`cli.py:736-739`) while thermal writes work.
8. `doctor` says thermal profiles "cannot be changed on this model" / "not
   applicable" (`doctor.py:255-260, 483-497, 563-570`) while also reporting the
   thermal interface present and used.
9. The GUI disables charge controls and claims writes "will be refused" even when
   the installed helper would handle them (`gui/app.py:481-484, 538-542`).
10. `_refresh_in_flight` is never reset when a background poll is dropped, which can
    freeze the status panel permanently (`gui/app.py:810-819, 873-899`).
11. Thermal mode is read once and never re-read, so a change made elsewhere (e.g.
    Dell Power Manager) leaves the wrong button highlighted.

### P1 — dead code and tests that cannot fail

12. `assert "cbArg1" in src or True` (`tests/test_thermal.py:111-112`) — a test
    that is unconditionally true. The core write path has no real unit test.
13. `USTT_LAYOUT_CONFIRMED` is defined **twice** (`thermal.py:74` False,
    `thermal.py:217` True) and read by no production code, so the "write is gated
    behind a verified layout" guarantee in the module docstring does not exist.
14. `build_ustt_request(..., aac=...)` accepts a parameter it never uses.

### P2 — feature gaps versus Dell Power Manager

- **Battery Extender** — entirely absent, and it includes a `ReduceCPUPower`
  toggle (found enabled in this machine's Dell registry). This is a real CPU-power
  control that users of Dell's software have and we do not.
- **Active Acoustics Controller (AAC)** — absent. Dell exposes it per thermal mode.
- **Alerts / notifications** — absent (Dell has adapter, battery, dock, thermal
  alerts).
- **Advanced charge schedule** — the capability probe reports it is supported
  (`advanced schedule: yes`) but no read/write path exists anywhere in the code.
- **Battery health / extended battery care** — health reads `null` on this machine
  (design capacity unreadable); no cycles or health report.
- Charge control itself uses a different transport from Dell (BIOS attribute
  `SetAttribute` rather than Dell's DA Class 8/Selector 19). It works, but it is a
  different code path from the one Dell's own software exercises.

---

## 5. The sensor regression

`root\wmi :: EsifDeviceInformation` returned **0 instances even when elevated** on
both WMI stacks during this review (no Esif provider registered, `MSAcpi` 0, PDH
thermal set empty), although DPTF 8.7.10802.26924 is installed with all devices OK
and `esifsvc` running.

Earlier in this project the same query returned **9 zones with live temperatures**.
The difference is unexplained and was not investigated further (no reboot, no
driver restart — both were judged too invasive for a review). Consequences:

- The `sensors` feature is non-functional on this unit right now.
- No temperature, zone power, trip point, fan RPM or package power exists, so the
  thermal modes' thermal side could not be measured at all.

This is recorded as an open question, not a conclusion. A reboot would show whether
it is boot-dependent.

---

## 6. Recommended order of work

**Fix trust first — these are cheap and they are what makes the tool dishonest:**

1. Remove the 11 W claim everywhere, including the test that locks it in.
2. Make the helper concurrency-safe: unique per-call request files, a cross-process
   lock, delete own request in `finally`, strict sentinel parsing (a missing or
   unparseable code file must fail, never pass).
3. Either reinstate read-back on helper charge writes or stop claiming it. Prefer
   reinstating: it is one extra read and it is the promise that justifies trusting
   a firmware writer.
4. Reword the thermal write messages to "stored, effect unconfirmed on this
   hardware", and drop the unsupported 2-8 % precision claim.
5. Fix the contradictory diagnostics (`capabilities`, `doctor`, GUI charge state).
6. Delete the dead `USTT_LAYOUT_CONFIRMED` gate and the unused `aac` parameter;
   replace `assert ... or True` with a real assertion.

**Then decide about the thermal controls.** Given the measurement, the honest
options are (a) keep them labelled as accepted-by-firmware with unconfirmed effect,
or (b) remove them and keep charge. Shipping four buttons that provably change
nothing measurable, described as performance modes, is not defensible.

**Then product work:** sensors regression, CI tag-vs-version check, and — if parity
with Dell matters — Battery Extender and AAC, which are real user-facing features
we lack.

---

## Detailed reports

- [`dell-reference.md`](dell-reference.md) — Dell's own IL, frame layout, `aac`
  semantics, charge transport, all claims quoted from IL.
- [`empirical-findings.md`](empirical-findings.md) — raw numbers, method,
  reproduction scripts, "could not measure" boundaries.
- [`code-audit.md`](code-audit.md) — 912-line defect audit with file:line.
- [`product-review.md`](product-review.md) — parity against Dell Power Manager,
  claim honesty, first-run experience, packaging.

Machine state was restored after the review: thermal **Ultra**, charge
**Custom 50-90**, no leftover processes or scheduled tasks.
