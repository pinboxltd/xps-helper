## v0.7.2

### The black console window, third time -- and why the first two failed

Both earlier attempts were wrong for concrete, different reasons:

1. **FreeConsole only detaches.** It removes this process from the console; it
   does not remove a window that another process still owns. A one-file build is
   **two** processes -- the PyInstaller bootloader parent and the child -- and the
   parent owns the console. Detaching in the child left the parent's black window
   exactly where it was.
2. **ShowWindow(SW_HIDE) was guarded by a wrong test.** That is the call that
   actually hides a window, but it only ran when GetConsoleProcessList reported
   *one* attached process. A one-file launch has two, so the guard was false and
   nothing was ever hidden.

The guard now asks the exact question instead of inferring from a count: **is
anything attached to this console that is not this executable?** A double-click
attaches only the bootloader and the child -- both xps-helper.exe -- so the
window is hidden. Launching from a shell attaches cmd.exe/pwsh.exe too, and
hiding then would blank the user's terminal, so it is left alone. A process that
cannot be inspected counts as foreign, so the default is never to hide.

There is also an escape hatch, because this decision has now been wrong twice and
should not need a rebuild to correct:

`
XPSHELPER_HIDE_CONSOLE=1   always hide
XPSHELPER_HIDE_CONSOLE=0   never hide
`

### Tests

**504 passed**, 6 skipped. New tests cover: hiding when only the app is attached,
refusing when a shell is attached, refusing when a process cannot be inspected, the
case-insensitive name comparison, and that a source run never touches the console.
# Changelog

## v0.9.3

Three complaints, three root causes, all measured rather than guessed.

### "Still so huge, and the buttons are huge"

The display is 3840 x 2400 at 225 % scaling, so the desktop is 1707 x 1067
logical. The previous 849 x 574 window was 1910 x 1292 physical pixels — half the
screen width — and its 188 x 120 mode cards were enormous at that scaling.

The window is now **600 x 400** (1350 x 900 physical, 35 % x 37.5 % of the
desktop), with the same G-Helper design language at a smaller scale:

| Panel | Height | Contents |
|---|---|---|
| Performance Mode | 140 | four **135 x 84** mode cards |
| Charge Mode | 96 | five **104 x 40** buttons |
| Battery Charge Limit | 76 | 380 x 22 slider, 100 % button, Custom start stepper |
| Footer | 68 | four **136 x 30** buttons plus the message strip |

Fonts scale with it (titles 8 pt, captions ~7 pt), and the placement rule still
puts it above the tray: `600x400+1097+609` in work area 1707 x 1019.

### "Such a huge lag between clicking and anything happening"

`service.status()` took **23-27 seconds**, and the window polled it every 5 seconds,
so the app was effectively always busy. Measured breakdown: 9.6 s telemetry
PowerShell, 12.2 s privileged charge read, 13.7 s capability probe, 8.7 s thermal
read.

Now:

- **Warm `status()` is ~1 ms**, with zero PowerShell spawns. The first call in a
  process is still expensive (one-time capability probe + first charge read) but it
  runs **off the UI thread** and no longer blocks anything.
- Provider availability is probed once per process and absent providers are never
  re-queried; static battery data is cached for the process lifetime; the volatile
  percent/AC state comes from the kernel API instead of PowerShell.
- The charge read is cached for 60 s and refreshes in the background, never queueing
  ahead of a user write; DPTF temperatures are cached 60 s too.
- **Every click shows feedback in the same frame**: the clicked control goes into a
  pending state and the message strip says "Applying Quiet…" *before* any work
  starts. Writes queue instead of being dropped, polls pause while a write is in
  flight, and a poll can no longer take the write slot.
- Poll interval is 12 s (was 5 s), and the thermal mode is re-read about once a
  minute.

What is still slow, and why: a firmware operation genuinely takes seconds — the
Dell WMI interface costs ~3 s per call and a privileged round trip adds ~5 s on a
source install. The measured in-process thermal read is 6-8 s, and a trivial
helper round trip is 5.2 s. That is the machine, not the UI; the UI now shows you
immediately that it is working on it.

### "Do we need to have black blank screens come up?"

Those were console windows allocated for child processes. Two causes:

1. The scheduled helper task ran `python.exe` — a console program — so Windows
   created a console before any Python code could act, on every privileged
   operation. The task now registers the sibling **`pythonw.exe`** when present, so
   no console is created at all. Verified: a request serviced by `pythonw -m
   xpshelper.elevated_run` completes in 1.27 s with the output captured to the
   request's files and no console window.
2. The elevated child spawned the real command without the hidden-window flags,
   allocating a second console per privileged command. Fixed, along with the same
   bug in the cctk backend.

Every `subprocess` spawn in `src/` now passes the hidden-window flags — 14 sites,
enforced by a new AST test so a future spawn site cannot regress it.

**One reinstall is required** to replace the already-registered task action with the
windowless one: `xps-helper helper --install --force` (one UAC prompt). Without it
the old registration keeps flashing a console for ~0.4 s per privileged operation.

### Tests

**888 passed**, 6 skipped. New coverage: the 600 x 400 geometry and every control
rect, pending-state rendering and clearing, write queueing and poll arbitration,
poll interval floor, cached providers/static battery/charge TTL and invalidation,
the windowless interpreter selection with fallback, `elevated_run` under absent
stdout/stderr, hidden-window flags on every spawn site, and the console-ownership
guard.

## v0.9.2

### The window is now actually small, like G-Helper

v0.9.0 ported G-Helper's *design canvas* — 849 × 836 — which filled 82 % of a
1019 px work area. That was the wrong number to copy. G-Helper's form is
`AutoSize = GrowAndShrink` and it hides every panel the machine does not support
(`panelGPU.Visible = gpuExists`, and so on), so its real window is only as tall as
the sections that apply.

The window is now **849 × 574** — 56 % of the work area height instead of 82 % —
with four compact panels:

| Panel | Height | Contents |
|---|---|---|
| Performance Mode | 208 | the four 188 × 120 mode cards, unchanged |
| Charge Mode | 144 | five 149 × 64 buttons in one row |
| Battery Charge Limit | 112 | 707 × 36 slider, 100 % button, Custom start stepper |
| Footer | 88 | four 196 × 48 buttons plus the shared hint/status strip |

### Everything else moved into an Extra window

G-Helper's answer to "too many controls" is its separate `Extra` window, and this
does the same: the startup checkboxes, **Doctor**, **Diagnose WMI**, **BIOS pwd**,
**Check for updates**, the version label and the full privilege/helper state line
now live in an **Extra…** window opened from the footer. It is one reusable window
(bottom-right, same palette and panel language); reopening focuses it, closing
hides it, and it hides with the main window. Nothing was removed — every handler and
service call is the same.

Errors and mode descriptions still appear without opening Extra: the footer's 20 px
strip is the `_set_message` surface.

### Custom thresholds in one row

Dell's Custom mode needs a start and a stop value; G-Helper's battery row has one
slider. The stop limit keeps the full 707 px slider (committing once on drag release,
not per pixel), and the start limit is a compact `Start NN %` button beside the 100 %
control that steps by 5 and wraps rather than breaking Dell's `stop − start ≥ 5`.
Both go through the same verified write path, so selection still only moves after a
successful read-back.

### Docs

`docs/ghelper-layout-spec.md` now records the compact stack and the Extra window, and
explains why the designer canvas height was the wrong thing to copy.

### Tests

**822 passed**, 6 skipped. New coverage: the compact panel stack and rects, the four
footer buttons, the Extra window geometry/contents/single-instance reuse, the start
stepper's enablement and wrap rules, and the stop slider committing on release.

## v0.9.1

### The window now pops up at the bottom right, next to the tray

G-Helper's window does not sit in the middle of the screen; it appears anchored to
the notification area. This ports that placement rule, taken from
`Program.SettingsToggle` and `SettingsForm_Resize`:

```
Left = screen.WorkingArea.Right - 10 - Width
Top  = IsTaskbarTop() ? screen.WorkingArea.Top + 10
                      : screen.WorkingArea.Bottom - 10 - Height
```

So the window sits **10 px from the right edge and 10 px above the working-area
bottom** — which is 10 px above the taskbar, because the work area already excludes
it. When the taskbar is docked at the top, the tray is up there too, so the window
flips to the top edge, exactly as G-Helper does.

Verified on this machine: screen 1707 × 1067 with a 48 px bottom taskbar, work area
1707 × 1019, window at `849x836+848+173` — a 10 px right gap and a 58 px bottom gap
(10 margin + 48 taskbar).

Placement is recomputed every time the window is shown, not just at startup, so it
reappears in the corner after being hidden to the tray, and follows a moved taskbar
or a resolution change. The conditional elevation banner still grows the window and
is re-placed afterwards, so it cannot grow off the bottom of the screen.

Closing the window already hid it to the tray rather than quitting, and the tray
icon already re-showed it; both now bring it back to the same corner.

### Tests

**810 passed**, 6 skipped. New tests pin the corner arithmetic, the top-taskbar
flip, clamping on a work area smaller than the window, the Windows-only work-area
query with a full-screen fallback, and that the banner growth keeps the window
anchored rather than pushing it off the bottom edge.

## v0.9.0

### The window is now G-Helper's layout, measured rather than imitated

The previous window was "G-Helper-inspired": the palette came from G-Helper but the
structure was ours. It is now a port of G-Helper's actual `SettingsForm`, with every
measurement taken from `app/Settings.Designer.cs` rather than eyeballed:

| Property | G-Helper | Here |
|---|---|---|
| Client width | 849 | 849 |
| Form padding | 11 | 11 |
| Panel width | 827 | 827 |
| Panel gap | 0 (docked flush) | 0 |
| Section header | 787 × 40, icon 32 px at x=8, title at x=40, value right-aligned at x=387 | same |
| Mode-button table | 787 × 128, equal columns, 188 × 120 buttons, margin 4, icon above caption | same |
| Battery row | 707 × 40 slider, 73 × 36 "100 %" button | same |
| Footer table | 787 × 58, 3 equal columns, 254 × 48 buttons | same |

The panel stack (827 wide, at x = 11, flush): Performance Mode 208, Charge Mode 208,
Battery Charge Limit 160, Startup 50, Options 50, Version 50, Footer 88 — client
**849 × 836**. Verified on real Tk: the client and every panel land on those exact
pixels.

Controls are rendered like G-Helper's `RButton`: flat, 5 px radius, `buttonMain`
fill, `borderMain` 1 px resting border, and when active the border takes the option's
accent with the top edge lightened 15 % plus a fading accent tint. Hover shifts the
fill 4 %, press 8 %, and there is no focus ring. The palette already matched
(`#1c1c1c` surface, `#2e2e2e` / `#242424` buttons, `#f0f0f0` text, and the
green/blue/red/orange accents).

Our features are slotted into G-Helper's slots: four thermal modes in the
performance table, five charge modes in the second table, Dell's Custom thresholds on
two sliders in the battery row, and the diagnostics in the version row where
G-Helper puts its small buttons. G-Helper's 32 px PNG artwork is **not** copied; the
icons are our own vector glyphs at the same size and placement.

### Controls the first port attempt dropped, restored

Restructuring the layout silently removed working features. All of them are back, in
slots G-Helper itself provides:

- **Start with Windows** and **Reapply on power change** checkboxes, in G-Helper's
  `panelStartup` row.
- **Apply saved** and **Reset to default** in the footer; **Quit** stays.
- **BIOS password** in the version row (masked prompt; still session-only and
  never written to disk). This one matters: without it, writes on a
  password-protected BIOS are refused.
- **Doctor report** and **Diagnose WMI** in the version row, in the same scrollable
  popup as before.
- The battery/status summary moved into the section headers, where G-Helper shows
  its own state: battery header = `85% · on AC · health 90.4%`, performance header =
  hottest reading, charge header = active configuration.

Everything the previous release fixed still holds: thermal writes are verified by
read-back and selection only follows the firmware's own report, charge writes are
verified end to end, failed writes revert, the periodic thermal re-read runs, and a
dropped poll cannot freeze the panel.

### Attribution

The layout measurements are G-Helper's, taken from `Settings.Designer.cs`; both
projects are GPL-3.0. `CREDITS.md` now records this precisely, and
[`docs/ghelper-layout-spec.md`](docs/ghelper-layout-spec.md) documents every
extracted number so the port can be checked against the source.

### Tests

**804 passed**, 6 skipped. New coverage: the exact panel stack and rects, the
version-row and startup-row geometry, mode-button sizes and accents,
selected/hover/disabled rendering, slider clamping and drag semantics, the restored
checkbox handlers, the password flow, the Doctor/Diagnose routing, and the header
summary formatting. Widget tests that need a real Tk root skip cleanly on the
Linux CI runner.

## v0.8.0

A four-agent review was run against this tool: Dell's own assemblies, the hardware,
the code, and the product. It found that the firmware layer was already correct and
that the tool nevertheless could not be trusted, because it failed dishonestly in
several places. This release fixes those, and fixes the measurement claims.

The review itself is in `docs/review/` -- see `REVIEW-SUMMARY.md`. It is worth
reading before this entry, because most of what follows exists to make the tool
agree with it.

### The privileged helper could drop a write and report a phantom failure

The helper used one shared request file and a scheduled task registered
`-MultipleInstances IgnoreNew`, so two overlapping privileged operations collided:
the second overwrote the first's request (silently dropping it) and the loser waited
out the full 180-second timeout before reporting failure. The request file was not
deleted on timeout either, so a write reported as failed could still execute later.
An empty or unparseable exit-code file was parsed as **success**.

Now: unique per-call request files, an OS-owned cross-process lock around the whole
round trip, atomic claiming so a request executes at most once, unconditional
cleanup in `finally`, and a strict exit-code sentinel where missing/empty/invalid
means failure. The install self-test now exercises the command that is actually
registered, and a failing self-test fails the install instead of reporting success.

Verified on the machine: two genuinely concurrent privileged calls both succeed in
~11 s total, where both previously timed out.

### Every write is now verified end to end

Charge writes through the helper were sent with `--no-verify`, so the child wrote
the BIOS attribute and exited 0 without reading it back -- and the parent reported
success. That contradicted the README's promise that a write is not successful until
it is read back. The child now reads the configuration back, compares it with the
request, prints the observed value and exits non-zero on any mismatch; settings are
persisted only after that verified success. The in-process path is strict as well.

### The disproven "~11 W CPU power cap" claim is gone

Earlier releases claimed Quiet/Cool cap CPU power at about 11 W. That was never
measured on this hardware, and a proper measurement disproved the direction it
implied. The text has been removed from `model.py`, the CLI, the README and
`CREDITS.md`, along with the `caps_cpu_power` API, and a regression test now forbids
such wording from returning.

### What the thermal modes actually do, stated honestly

The modes are **stored** by the firmware and verified by read-back; they persist
across idle and sleep/resume. They have **no measurable effect on CPU throughput** on
this machine: a paired ABBA benchmark across all 8 logical CPUs (9 pairs) measured a
mean Quiet-minus-Ultra difference of **+0.23 %** (95 % CI -2.72 % to +3.19 %), so
any tens-of-percent power-limit effect is excluded. Fan speed, skin temperature and
package power are unreadable on this unit, so a fan-only effect cannot be ruled out.

The UI and CLI now say exactly that -- "stored and read back, effect unconfirmed on
this hardware" -- instead of implying a performance change. The previous caveat's
claim that results landed "within about 2-8 %" was also wrong: measured run-to-run
spread is 16-46 %.

Dead code removed: the duplicate `USTT_LAYOUT_CONFIRMED` gate (defined twice, read
by nothing, so the "writes are gated" claim was fiction) and the unused `aac`
parameter. Dell never sends a non-null AAC either, so its absence was never the
missing step.

### The GUI no longer shows false or frozen state

- A dropped background poll could leave `_refresh_in_flight` set forever, freezing
  the status panel. The flag is now always released, including when the handler
  raises.
- The thermal mode was read once and never again, so a change made in Dell Power
  Manager left the wrong button highlighted. It is re-read periodically (~1 minute).
- With the helper installed, the window claimed writes "will be refused" and greyed
  out charge controls that work. It now names the helper as the write path, keeps
  the controls enabled, and does not offer a pointless elevation restart.
- A failed write left the clicked mode marked as selected. Selection is now applied
  only after success and reverted on failure.
- Disabling the thermal group never actually disabled it (it called `configure` on a
  Canvas, which raised and was swallowed).

### The status panel and capability report now tell the truth

- Charge showed "unavailable" whenever the process was unelevated, even though the
  installed helper can read it. It is now read through a hidden
  `internal-charge-read` child command.
- The capability report printed "charge modes: none" and "custom thresholds: no" in
  the same situation. It now says the modes are available through the installed
  helper, and prints which write path will be used.
- "advanced schedule: yes" was a false claim: it was inferred from an
  enable/disable token, while no per-day schedule read or write path exists. It now
  reports `not implemented (no read or write path)` and separates the enable token
  from the schedule.
- `doctor` said thermal profiles "cannot be changed on this model" while also saying
  the thermal interface was present and used; and it blamed missing temperatures on
  elevation even when elevated. Both corrected.

### Temperature sensors: a real bug behind the "no sensors" report

DPTF `EsifDeviceInformation` returned nothing, and the tool concluded "no sensors".
The actual bug: an unelevated read is **refused with "Access denied"**, and the
probe swallowed errors, so a refusal was indistinguishable from an empty class. The
probe now uses `-ErrorAction Stop` and captures the error, tries every provider in
order (DPTF, LibreHardwareMonitor, OpenHardwareMonitor, Dell Command | Monitor,
HWiNFO registry, ACPI zone), and when none answers it says so plainly, names the
providers tried, and does not blame elevation when the process is already elevated.

DPTF is working again after the 9 December reboot (8 zone readings). The zero-zone
period was a boot-session condition, not a code defect.

### Battery health now works

Health was null because it read `BatteryStaticData.DesignedCapacity`, which fails on
this machine even elevated. Design capacity is now read from SMBIOS type 22 and
health is computed as full-charge / design, labelled design-relative: **90.4 %** on
this unit (45167 / 49980 mWh), matching Dell Power Manager's 90 %. When no source
works, the reason names each source and its error instead of silently reporting
null.

### Release integrity

- CI now fails before building when the pushed tag does not match `APP_VERSION` and
  `pyproject.toml`, and the Windows job asserts the frozen executable reports that
  version. This is the guard that did not exist when v0.7.1 and v0.7.2 shipped
  claiming 0.7.0.
- PyInstaller is pinned (6.22.3) so a release cannot change build behaviour silently.
- `scripts/bump_version.py` is repo-relative instead of hardcoding one developer's
  checkout path.

### Tests

**658 passed**, 6 skipped. Notable new coverage: helper concurrency and cleanup,
strict sentinel parsing, end-to-end charge verification, the dead-gate removal, real
write-frame assertions replacing an assertion that could never fail
(`assert ... or True`), GUI refresh lifecycle and selection revert, sensor provider
fallbacks and the no-source path, SMBIOS type 22 decoding, and prohibitions on the
removed wattage claims returning.

### Still not implemented

Feature parity with Dell Power Manager remains incomplete and is scoped in
`docs/review/PARITY-PLAN.md`: Battery Extender (its "reduce CPU power" option is in
fact the Quiet thermal write this tool already performs), advanced charge schedule
writes, battery health via the firmware, and alerts. Active Acoustics Controller is
deliberately **not** implemented and is reported as unsupported: Dell never sends a
non-null AAC value and the semantics are undocumented, so a toggle would either be a
no-op or an unvalidatable firmware write.

## v0.7.4

### The thermal modes do not measurably do anything here

You said you were not sure they did anything. Tested properly this time, and you
were right.

The earlier evidence was an Intel DPTF `Power` field whose units were never
confirmed -- which is not evidence at all. The test that settles it needs no driver
and no units: **time a fixed amount of CPU work in each mode**. If a power limit
changed, the CPU could not sustain its clock and the same work would take longer.

Two runs, order varied, one thread, ~56 million iterations each:

| Mode | run 1 | run 2 |
|---|---|---|
| Balanced | 5.58 s / 5.54 s | 5.62 s |
| Ultra | 5.99 s | 5.61 s / 5.75 s |
| Quiet | 5.79 s | 5.62 s |

Everything lands within about 2-8%, and **the ranking flips between runs**: run 1
had Balanced fastest, run 2 had Ultra fastest. That is noise, not an effect.

So on this machine the firmware accepts the thermal mode, reads it back correctly,
and nothing measurable changes in CPU performance. If the setting does anything
here it is not throughput -- most plausibly the fan curve, which cannot be read on
this model at all.

### Corrected, again

The mode descriptions now say the firmware accepts the mode and that no
reproducible performance difference was measured. The claim that Quiet "limits
sustained CPU power" came from the DPTF proxy and did not survive this test; it is
gone, along with the wattage figures removed earlier.

### Tooling

`scripts/mode_benchmark.py` is kept so the measurement can be repeated rather than
taken on trust, and `scripts/bump_version.py` now fails loudly instead of silently
not bumping -- that bug is what made v0.7.1 and v0.7.2 report the wrong version.

### Tests

**506 passed**, 6 skipped.

## v0.7.3

### The published executables reported the wrong version

The v0.7.1 and v0.7.2 downloads say **0.7.0** in their title bar and from
`--version`, because the version bump never applied. The bump script replaced
`0.7.1` with `0.7.2`; the file still said `0.7.0`, there was nothing to
replace, and it wrote the file anyway without noticing.

A release whose `--version` disagrees with its own tag is worse than a wrong
number: it makes every bug report ambiguous about what was actually running. Both
files now say 0.7.3, and `tests/test_version.py` fails the suite if
`constants.APP_VERSION` and `pyproject.toml` ever disagree again.

### Tests

**506 passed**, 6 skipped.

## v0.7.0

### Real package power and PL1/PL2, from a provider that has a driver

A screenshot of HWMonitor on this same machine showed per-core temperatures,
package power (2.91 W) and the firmware power limits (**PL1 = PL2 = 46 W**,
PL4 = 129 W) -- readings this project had called unavailable.

That correction matters. HWMonitor gets them by loading a **kernel driver**
(``cpuz166``, running from ``C:\ProgramData\CPUID Software``) and executing
**RDMSR**, the ring-0 instruction that reads Intel's RAPL energy counters
(``MSR 0x606``), ``MSR_PKG_POWER_LIMIT`` (``MSR 0x610``) and the DTS temperature
registers. Windows gives user mode no way to do that. Every tool that shows watts
-- HWiNFO, LibreHardwareMonitor, ThrottleStop -- ships a driver for it.

The accurate statement was never "this machine has no sensors"; it was **"user
mode cannot read them without a driver"**. XPS Helper still does not ship one:
a kernel driver is a far larger privilege surface than a thermal-mode switch
needs. Instead it now reads from a monitor the user already runs:

| Provider | Interface | Status |
|---|---|---|
| OpenHardwareMonitor | ``root\OpenHardwareMonitor`` (WMI) | **new** |
| HWiNFO (Report to Registry) | ``HKLM\SOFTWARE\HWiNFO64\VSB`` (registry) | **new** |
| LibreHardwareMonitor | ``root\LibreHardwareMonitor`` (WMI) | legacy: older builds published it, current 0.9.x does not -- the read is kept, but it is not advertised |
| HWMonitor (CPUID) | none published | cannot be a source |

No web server, no HTTP, no extra service: the app reads those interfaces directly.
``xps-helper sensors`` adds package power and PL1/PL2 when a provider is running,
and ``doctor`` reports which providers are present.

### The HWiNFO reader fails closed

Its registry layout is written by software we do not control and could not be
verified on the machine this was developed on. The reader accepts both the
``Sensor<N>``/``Value<N>``/``ValueType<N>`` and ``Label<N>`` spellings, and returns
**nothing** when the shape is unexpected rather than guessing. A number that might
be the wrong sensor is worse than a blank field in a tool that changes firmware
settings.

### Why this answers the thermal-mode question

PL1/PL2 are exactly what a thermal mode would change if it changes a power limit.
Watching them move (or not) settles whether the modes do anything beyond fans --
something temperature alone could not decide.

### Tests

**491 passed**, 6 skipped. New tests cover both WMI providers, the registry reader
in both spellings, the fail-closed cases, and that PL1 is not confused with PL2.

## v0.6.4

### "The thermal modes don't seem to make any real difference"

Reported, so it was measured instead of argued about. Each mode was set, the
machine put under identical sustained CPU load, and the Intel DPTF zones sampled
(temperature and per-zone power) once the ramp was over.

Two independent runs:

| Mode | run 1: peak temp / power | run 2: steady temp / power |
|---|---|---|
| Quiet | 87 C / 477 | 81.0 C / 586 |
| Balanced | 87 C / 679 | -- |
| Cool | 90 C / 677 | -- |
| Ultra | 92 C / 669 | 84.3 C / 641 |

Both runs agree on the direction: **Quiet limits sustained CPU power** (roughly
10-30% less depending on the run) and runs a few degrees cooler; **Ultra runs
hottest and sustains the most power**. So the modes are real.

They are also **modest**, and invisible at idle -- which is exactly why they feel
like they do nothing. Three further reasons the effect is easy to miss on this
machine:

- The difference only appears under *sustained* load, after the ramp.
- Fan speed cannot be read at all here (no Dell Command | Monitor, no
  LibreHardwareMonitor), so the part of the effect that is audible is invisible
  to the app.
- A change takes effect over seconds, not instantly.

### Corrected: the wattage claims

The mode descriptions quoted "11 W sustained, 18 W boost" for Quiet and Cool, and
"no cap" for Balanced and Ultra. Those numbers came from documentation for *other*
XPS 13 models and were never measured on this hardware. They have been removed.

The descriptions now say what was measured (lower/highest sustained power) and the
caveat states plainly that the modes are real but modest, that nothing is visible
at idle, and that fan speed is unreadable here.

### Tests

**471 passed**, 6 skipped.

## v0.6.3

### A console window still appeared when changing the thermal mode

The window was gone for the app itself but not for thermal changes, because those
took a different route: ``read_thermal_mode`` and ``set_thermal_mode`` delegated to
the privileged helper whenever it was installed, **without first checking whether
the process was already elevated**. The packaged executable always is, so every
thermal click started the Scheduled Task -- and that task runs ``python.exe``, a
console program, so a Python console window opened each time.

The charge path has always had that check. The thermal path did not. Both now go
through one ``_should_use_helper()``, which answers: not while we are the
privileged child (recursion), not when already elevated (nothing to gain), only
when a helper is actually installed.

The helper child also detaches its own console with ``FreeConsole`` now, so it does
not flash a window on the source-install path either. Its output goes to the
request's captured-output files, never to the terminal, so nothing is lost.

Measured effect on a source run, which still uses the helper: a thermal change
went from about 8 s to **3.6 s**, because the round trip no longer pays for the
console.

### Tests

**471 passed**, 6 skipped.

## v0.6.2

### The black console window is gone

Launching the executable opened a second window -- the console Windows allocates
for a console-subsystem program -- and it sat behind the app showing Python log
lines.

It is now detached with ``FreeConsole`` the moment the window is about to open.
That is more precise than hiding the window: if this process owned the console (a
double-click) the console is destroyed; if a shell started it, the shell keeps its
console and only we let go. The earlier attempt used ``ShowWindow(SW_HIDE)``
guarded by ``GetConsoleProcessList``, a heuristic that answered wrong and left the
window up.

### On click latency -- the honest answer

Clicks still take several seconds, and the cause is **the firmware**, not the
application. Measured on an XPS 13 7390, inside an already-elevated process:

```
Get-CimClass                 0.13 s
read ONE BIOS attribute      3.28 s
```

Every charge or thermal change is at least one such round trip; Custom is three
writes because the thresholds and the mode must land together. Nothing in the
app can make the WMI BIOS provider answer faster.

What did get cheaper:

- The privileged child runs a dedicated ``internal-charge`` command instead of the
  public ``charge`` one, so it no longer probes every BIOS attribute before
  writing.
- The charge attribute name is tried from a known-good candidate first. Enumerating
  the attribute table to learn a name that is usually the first candidate is now a
  fallback, not the default.

Both are real savings on a slow provider, but neither touches the dominant cost.

### Tests

**471 passed**, 6 skipped.

## v0.6.1

### The charge buttons did nothing

Clicking any charge mode logged

```
WARNING xpshelper.gui.widgets: mode button callback failed:
'str' object has no attribute 'value'
```

and the setting was not applied.

`HelperWindow` defined `_select_charge_mode` **twice** -- one taking a string for
the buttons, one taking a `ChargeMode` for the tray menu. Python keeps the last
definition, so the buttons reached the enum-only version and it called `.value` on
a string. Both definitions were individually valid, the module compiled, and the
broken path only ran when someone clicked.

The same edit that duplicated that method also stripped the body from
`_select_profile`, leaving a docstring and nothing else -- which is not a syntax
error, just a method that silently does nothing. Both are repaired: one
`_select_charge_mode` accepts either a `ChargeMode` or its string value, and
`_select_profile` applies through the service again for machines that expose the
attribute.

### Tests

**471 passed**, 6 skipped. The new tests are structural, because the bug was
structural: they assert `HelperWindow` defines no method twice, that no method is
left with an empty body, and that `_select_charge_mode` accepts both the strings
the buttons pass and the enums the tray passes.

## v0.6.0

### Temperature sensors, found

The app said "No temperature sensors found" on a machine that plainly has them.
Working out where the readings live meant ruling out three sources that look
right and are not:

| Source | What it does here |
|---|---|
| `MSAcpi_ThermalZoneTemperature` | Answers **Not supported**. |
| `Win32_TemperatureProbe` (SMBIOS type 28) | Six probes -- one `CPU`, two `DIMM A`, three `SKIN` -- that **never carry a reading**. Type 28 describes a probe and has no current-value field, which is exactly why `CurrentReading` is null. |
| `root/dcim/sysman :: DCIM_NumericSensor` | Needs Dell Command \| Monitor, which is not installed. |

The source that works is **`root\wmi :: EsifDeviceInformation`**, published by the
"Intel(R) Dynamic Tuning Processor Participant" device. It exposes one entry per
Intel DPTF thermal zone with a temperature, a per-zone power and trip points. On
this laptop that is nine zones, of which eight report a value:

```
DPTF zone 7 (134 mW)   61.0 C
DPTF zone 8 (9 mW)     61.0 C
DPTF zone 6 (164 mW)   54.0 C
DPTF zone 4            41.0 C
DPTF zone 0            38.0 C
...
```

Two details that matter:

- **It returns nothing at all unless elevated** -- an empty set, not an error.
  That is why the sensors looked absent rather than inaccessible. The packaged
  executable is elevated by its manifest; a source run reaches it through the
  privileged helper, via the new `sensors --esif-only` child command.
- **The zones are unnamed.** The firmware gives an instance name and an index,
  not "CPU" or "SKIN"; the participant names live in the DPTF policy
  configuration, which is not exposed over WMI. They are labelled `DPTF zone N`
  rather than guessed at, and zones reporting 0 C -- the unused-zone sentinel --
  are dropped.

### Added

- `xps-helper sensors [--json]` lists every sensor, hottest first.
- `status` and `doctor` report the real readings instead of "unavailable".
- The "install Dell Command | Monitor" advice is gone. It was never the
  requirement; elevation was.

### Tests

**458 passed**, 6 skipped. New tests cover the zone parsing: hottest-first
ordering, the 0 C sentinel, power in the label, labelling by index, DPTF winning
over the ACPI fallback, and that the older sources are still queried for
machines that have them.

## v0.5.1

### The window was wrong about being elevated

Reported from the real thing: the executable prompted for administrator rights,
the prompt was accepted, and the window still said

```
administrator: NO -- BIOS and thermal writes will be refused.
```

The app *was* elevated. `is_elevated()` was returning False regardless, because
`GetCurrentProcess()` was called through ctypes without declaring its return
type. ctypes defaults that to a 32-bit `int`, which truncates the pseudo-handle;
`OpenProcessToken` then rejects the value and the function quietly answered
False.

The bug was invisible because the failed check is the safe-looking one, and
because it had a second consequence nobody had noticed: the app believed it was
unelevated on *every* run, so it always round-tripped privileged work through the
scheduled task even when it was already elevated. Fixed by declaring the Win32
signatures properly, with `IsUserAnAdmin` as a fallback if the token query cannot
be completed -- a failed query should not be reported as "not elevated".

Verified both ways: False from an ordinary shell, True through the privileged
helper, with the window showing `administrator: yes (settings can be changed)`.

### The log repeated itself every few seconds

`_apply_capabilities` runs on every status poll, and it logged all capability
notes each time. Six lines, every few seconds, burying everything else -- and
because the notes are facts about the hardware ("no fan sensors on this model")
they never changed, so the repetition implied a problem that was not there. They
are logged once now, and again only if the notes actually change.

### Tests

**446 passed**, 6 skipped. New regression tests assert `is_elevated()` agrees with
`IsUserAnAdmin`, that the Win32 declarations are present, and that a failed token
query falls back rather than claiming "not elevated".

## v0.5.0

### Administrator rights are baked into the executable

The packaged `xps-helper.exe` now carries a manifest requesting
`requireAdministrator`, so Windows elevates it at launch instead of the program
discovering halfway through a write that it is not allowed to.

Nearly everything this tool does needs elevation: setting the thermal mode over
ACPI-WMI, writing a BIOS attribute, and registering the privileged helper. The
previous design ran unelevated and delegated privileged work to a scheduled task,
which avoided repeat prompts but meant a first-time user met the requirement as a
failed write rather than as an up-front prompt.

Verified in the built binary:

```xml
<requestedExecutionLevel level="requireAdministrator" uiAccess="false"/>
```

The cost is stated plainly rather than buried: a UAC prompt now appears on **every**
launch. Running from an already-elevated shell does not re-prompt. The scheduled-task
helper is still supported for source installs and for anyone who prefers it, and the
app skips it when it is already elevated.

### It says which mode it is in

The window shows an explicit line under the header:

```
administrator: yes (settings can be changed)
administrator: NO -- BIOS and thermal writes will be refused. Restart the app and
accept the prompt.
```

Showing this beats assuming it: an unelevated process cannot write the thermal mode,
and a user staring at a disabled button deserves to know why. `doctor` says the same
in words, and now points at the manifest rather than telling people to find
`--elevate` first.

## v0.4.1

### One file to download, not a zip

The release asset is now **xps-helper.exe** -- a single self-contained file. The
previous asset was a zip of a 45 MB folder holding two executables and an
`_internal` directory, so using the program meant unzipping it first.

There is one executable now instead of two. Windows decides whether to allocate a
console when a process starts, and that cannot be changed afterwards, so a single
binary has to be a console program: a windowed one could never print CLI output.
`packaging/entry_app.py` therefore picks what to run from how it was started --
no arguments opens the window, any arguments run the CLI, and
`-m xpshelper.elevated_run` is still the privileged child the scheduled task
starts.

No arguments means the window, **unconditionally**. An earlier attempt tried to
tell a double-click from a shell launch with `GetConsoleProcessList`, which is the
usual trick and was not dependable here: it answered "shared console" even for
launches that did create their own, so the program printed help and closed instead
of opening. Being predictable beats being clever.

The tradeoff, recorded because it is real: a one-file build unpacks itself into a
temporary directory on **every** launch, so starting costs a few hundred
milliseconds more than the folder build did. For a settings app you open once and
leave running, that is a fair trade for not unzipping anything.

`packaging/xpshelper.spec`, `entry_cli.py` and `entry_gui.py` are removed; the
single-file spec supersedes them. `install-autostart.ps1` now takes one path
instead of two.

## v0.4.0

### One thermal control instead of two

The **Performance profile** group has been removed. It drove the same firmware
setting as **Thermal mode**, but through the `ThermalManagement` BIOS attribute,
which many models — including this XPS 13 7390 — do not expose at all. Keeping
both meant one row of buttons that worked and another that was permanently
greyed, with no way to tell which was which without reading the hint.

Thermal mode stays because it is the Dell ACPI-WMI interface, which is what Dell
Power Manager itself uses, and it is available on machines where the attribute is
not. On a model that does expose the attribute, the two were equivalent anyway;
on this one only the ACPI-WMI path exists.

### Thermal modes now say what they do, in watts

Selecting a mode describes it: the power limit, the fan behaviour, and what the
combination costs you. `xps-helper thermal` prints the whole table with the active
mode marked.

The wattages are **reported figures, not measurements**, and the text says so on
every line. The firmware does not expose per-mode power values: the USTT reply
carries a mode index and nothing else — no PL1, no PL2, no wattage anywhere in the
44-byte frame or the response. So the numbers come from ArchWiki's XPS 13 (9370)
page, which states:

> "Quiet" and "Cool Bottom" profiles limit CPU power to 11W (18W boost) and thus
> reduces overall system performance. "Balanced" and "Performance" profiles remove
> this limit.

That page also warns that *"thermal profile changes may not reliably alter the CPU
power limit"*, which is noted in the caveat rather than hidden — the firmware not
taking effect is a real behaviour, not a bug in this tool.

### Check for updates

`xps-helper update` and a **Check for updates** button ask GitHub for the newest
release and report it. It never installs anything: the asset is a zip of two
executables, and replacing a running Windows binary from inside itself is a good
way to leave a broken app behind, so the user is handed the release page instead.

Two details worth keeping:

- Version comparison is numeric per component, so `0.3.10` is correctly newer than
  `0.3.9`. Comparing those as strings says otherwise.
- "Could not check" is reported as a failure, never as "up to date". Conflating
  the two tells a user on a broken network that they are current.

### Tests

**443 passed**, 6 skipped. The removed profile group took its GUI tests with it;
the update checker added 24 covering version ordering, asset parsing, and the
guarantee that it never downloads or replaces anything.

## v0.3.1

Three fixes found by actually looking at the running window on the target machine
rather than at the tests. All three made the app appear broken when it was not.

### The Performance profile buttons were disabled with no explanation

Every Performance button was correctly greyed out — this model has no
`ThermalManagement` BIOS attribute — but the hint underneath read

```
Fans run slower and CPU power is capped (~11 W on XPS 13), so the machine is
near-silent but slower and can run warmer.
```

which is the *Quiet* profile description. Disabled controls with a description
beside them and nothing saying why just look broken.

Two methods wrote that one label and the later one won: `_apply_capabilities`
wrote the reason, then `_sync_from_service` loaded `profile = "Quiet"` from
settings and `_update_hints` overwrote the reason with its description. The
explanation now wins whenever the firmware has confirmed the attribute is absent,
while a machine that has it still shows the selected profile's description.

### Selecting a thermal mode did nothing

Reported as "ultra doesnt work" — it was not specific to Ultra. Three causes:

- **The thermal read never ran.** `__init__` called `_refresh_async()` and then
  `_refresh_thermal()` immediately, but both go through `_run_async`, which
  refuses to start while busy. The read was dropped, so no mode was ever
  highlighted. It is now chained off the first completed status refresh.
- **The click read the wrong thing.** `_on_thermal_mode_selected` took its target
  from `_thermal_var`, a leftover from when these were radio buttons, and a trace
  showed it acting on `''`. The target is passed explicitly now.
- **One worker slot served reads and writes.** The periodic status refresh holds
  the slot for ~8 s (capability probe) or ~5 s (thermal read), so a click landing
  during one was refused with "Still working on the previous request...". Reads now
  run on their own path; only writes claim the slot, and a refused write reverts
  the button instead of leaving it showing a mode that was not applied.

### CI had never passed, so no binary was ever published

The workflow runs the suite on `ubuntu-latest` as well as `windows-latest`, and
two tests asserted Windows-only behaviour. Because the packaging job declares
`needs: test`, **`build-exe` was skipped on every run** — the releases that exist
were built by hand. Both tests now assert the branch that actually applies per
platform.

## v0.3.0

Thermal-mode control, reverse-engineered from Dell and replicated in this
project's own code, plus a redrawn window. This is the first release where the
performance mode can actually be changed on a model whose BIOS exposes no
`ThermalManagement` attribute — an XPS 13 7390 2-in-1 among them.

### Two bugs that only existed in the packaged build

Neither was visible from a source checkout, which is where all the earlier testing
happened. Both made the shipped exe behave differently from the thing tested.

**The thermal helper could not start.** The child was launched as
``[sys.executable, "-c", snippet]``. In a frozen build ``sys.executable`` is
``xps-helper.exe``, not Python, so ``-c`` meant nothing and the snippet was parsed
as a subcommand name:

```
xps-helper: error: argument command: invalid choice: "import json, sys; ..."
```

Thermal control therefore worked from source and was broken in the exe. The child
is now a real hidden subcommand, ``internal-thermal``, and
``privileged.self_invocation()`` builds that argv in one place.

**The windowed build could not delegate at all.** ``xps-helper-gui.exe`` is built
with ``console=False`` and has no subcommands, so re-invoking *itself* for CLI work
produced

```
xps-helper-gui: error: unrecognized arguments: internal-thermal
```

and the thermal buttons in the window silently stopped working — the hint said
only "the privileged helper could not reach the thermal interface". A frozen build
now prefers the **console** executable beside it, which is what has the
subcommands.

### Portability

The helper stores an absolute path, so it breaks the moment the app moves — and on
another machine the registered path belongs to whoever installed it there. Three
fixes:

- ``self_invocation`` prefers the console build, so the GUI works from any location.
- ``is_installed`` now checks that the task's **target exists**, not merely that the
  task exists. A task pointing at a missing path reports as not installed instead
  of producing a bare timeout, and logs the exact reinstall command.
- ``helper`` reports the action that is *registered*, not the one that installing
  now would produce. Those differ as soon as the app is copied, and only the
  registered one decides whether the helper works.

The exe itself needs no Python and no Dell software: copy ``dist\xps-helper\\``
anywhere and run it. The single unavoidable step is ``helper --install``, because
creating a Scheduled Task at ``RunLevel Highest`` requires an administrator — that
is the one UAC prompt, and it cannot be pre-baked into a build.

``scripts/build_exe.ps1`` wraps the build: it runs the tests, builds, smoke-tests
the result, and drops a ``DO-NOT-RUN.txt`` in PyInstaller's scratch directory —
whose ``xps-helper.exe`` looks runnable but has no ``_internal\\`` beside it, and
fails with *"Failed to load Python DLL"*, which reads like a broken build rather
than the wrong file being run.

### The window redrawn in G-Helper's style

The GUI now uses the visual language of
[G-Helper](https://github.com/seerge/g-helper) — the same palette, the same flat
controls, and the same idea that **the active option owns its accent colour**, so
the window reads at a glance. Both projects are GPL-3.0, so the design is shared
legitimately; `CREDITS.md` records the debt.

What was taken is the *token set and control behaviour*, not code. G-Helper's
originals are C#/WinForms (`RForm`, `ControlHelper`, `RButton`) and this is
Python/tkinter, so nothing transfers literally:

- **Palette** — `RForm.InitColors`'s dark surface (`#1c1c1c`), button fills
  (`#2e2e2e` / `#242424`), borders and text colours, plus the light half.
- **Accents** — its `colorEco` green, `colorStandard` blue, `colorTurbo` red and
  `colorCustom` orange, mapped onto Dell's modes as a temperature ladder: green
  `Quiet`, cyan `Cool`, blue `Balanced`, red `Ultra`.
- **Flat controls** — buttons are flat with a 1px border and never beveled, group
  headings sit on a contrasting strip, hints are subdued.
- **Theme modes** — `dark`, `light`, or `windows` to follow the OS, the same
  setting names G-Helper uses. Default follows the OS.

Two implementation notes worth keeping:

- **`ttk` cannot do this.** ttk styling is bound to the platform theme, so "flat
  dark button with a coloured active state" is not expressible. The mode buttons
  are plain `tk` widgets drawing on a `Canvas`.
- **Text contrast is computed, not assumed.** G-Helper hardcodes white on an
  active button, which would put white on the light custom orange. The active
  foreground is chosen from the accent's luma instead.

The theme is read once at construction rather than switched live: restyling every
widget on the fly is what makes this kind of GUI fragile.

### Thermal modes work — reverse-engineered and replicated

**This is the feature the whole investigation was for.** XPS Helper can now read and
set the performance mode on this XPS 13 7390 2-in-1, through an interface the BIOS
attribute path never had.

```
$ xps-helper thermal
Current thermal mode : Balanced
Available            : Balanced, Cool, Quiet, Ultra

$ xps-helper thermal Quiet
Thermal mode applied: Quiet.

$ xps-helper thermal Ultra
Thermal mode applied: Ultra.
```

Verified by reading the firmware back after each write, and it runs with **no UAC
prompt** through the privileged helper.

#### The recovered frame

`SmbLib` defines `DA_CALL_STANDARD_INTERFACE` as a 44-byte
`LayoutKind.Sequential` struct. `SystemInterop.GetUsttInformation` and
`SetUsttInformation` fill it **identically apart from `cbArg1`**:

| offset | size | field | read | write |
|---|---|---|---|---|
| 0 | u16 | `Class` | 17 (`0x11`) | 17 |
| 2 | u16 | `Selector` | 19 (`0x13`) | 19 |
| 4 | u32 | `cbArg1` | **0** | **1** |
| 8 | u32 | `cbArg2` | 0 | **the mode** |
| 12 | u32 | `cbArg3`, `cbArg4` | 0 | 0 |
| 20 | u32 | `cbRes1` | `0xFFFFFFFD` | `0xFFFFFFFD` |
| 24 | u32 | `cbRes2..cbRes4`, `ArgAttrib` | 0 | 0 |
| 40 | u32 | `BLength` | 0 | 0 |

The struct is `BlockCopy`'d into a `byte[32768]` buffer (the descriptor's
`BufferLength`) and handed to `DataAbstractor.ExecuteDACommand(WmiDescriptor, Byte[]&)`.

#### The recovered response

`AcpiWmi.ThermalTables.Parse` decodes the reply at these offsets:

| offset | field | rule |
|---|---|---|
| 20 | `cbRes1` → `Error` | must be 0 |
| 24 | `cbRes2` byte 0 → `SupportedThermalModes` | bitmask, valid 0…15 |
| 28 | `cbRes3` byte 0 → `CurrentThermalMode` | valid 0…8 |
| 31 | `FanFailureMode` | — |

`ThermalTableModes` is a `[Flags]` enum: `Balanced = 1`, `Cool = 2`, `Quiet = 4`,
`Ultra = 8`. This machine reports `SupportedThermalModes = 0x0f` and
`CurrentThermalMode = 1` → **Balanced, with all four modes available**.

#### Three traps that cost the most time

- **`cbRes1` is a status output, not an input.** Dell pre-seeds `-3` and the firmware
  overwrites it with `0` on success. Dell's `ErrorEnum` maps `-3` to "unsupported",
  which makes it a usable oracle. Reading it as an input makes a working command look
  like a rejected one.
- **A write reply must not be decoded with the read layout.** A write response does
  not carry the supported/current fields, so parsing it that way reports a current
  mode of `0`. Confirmation has to come from a fresh read — which is also the only
  thing that actually proves the firmware took the value. This bug shipped into the
  first version of `set_thermal_mode` and reported *"wrote 4, firmware reports 0"*
  for a write that had in fact succeeded.
- **`BDat` cannot be `Put()`.** It has no key (*"Attempt to put an instance with no
  defined key"*); Dell passes it as a transient method parameter.
- **PowerShell cannot pass `Byte[]&`.** The binder wraps the array and throws
  *"Object of type 'System.Object[]' cannot be converted to type 'System.Byte[]&'"*,
  so the by-ref buffer had to be driven from C#.

#### Why the low-level attempt failed for so long

Calling `root\wmi :: BFn.DoBFn` directly only ever **echoed the header back**.
`MakeBiosCall` does not call WMI itself — it routes through
`DataAbstractor.ExecuteDACommand`, which reads the reply with `GetOutputBuffer`'s
**DSCI framing** (`[u32 length][payload][DSCI]…`). Bypassing that wrapper meant
talking to the transport instead of the data-access layer.

### Added

- `xps-helper thermal [MODE]` — read or set the performance mode. `--json` for
  machine-readable output.
- A **Thermal mode (Dell ACPI-WMI)** row of radio buttons in the GUI, separate from
  the BIOS-attribute Performance radios, shown because the two are different
  interfaces. Modes the firmware does not offer are disabled, and the current mode is
  selected from the firmware report rather than assumed.
- `xps-helper privileged-run -- <command>` — run any command through the privileged
  helper with no UAC prompt. This is what made the descriptor capture possible:
  `root\wmi :: WMI_Query` answers "Access denied" unelevated.
- `tools/IlDisasm.cs` — a full IL disassembler built on `System.Reflection.Emit`'s
  opcode table, with operand decoding, call-target and string resolution. The earlier
  constants-only reader could not answer *which opcode consumes which constant*,
  which is exactly what the frame reconstruction needed.
- `tools/da_driver`, `tools/validate_ustt` — C# drivers that exercise Dell's real
  `ExecuteDACommand` path and report the decoded tables.
- `tools/da_driver` revealed the frame is constructed with
  `stfld DA_CALL_STANDARD_INTERFACE::Class` and friends, not by writing raw offsets.

### Tests

**402 tests** (from 382), including byte-exact pins of the hardware-captured frame,
the response decode against the values read from this machine, mode-name resolution,
and GUI radio states for firmware reports that offer fewer modes than this one does.

## v0.2.1

### The real command path: `DataAbstractor.ExecuteDACommand`

`MakeBiosCall` does **not** call WMI directly. Recovered from its IL:

```
IsClassSupported(buffer[0])                       // re-read from the frame
if UseComponentService:  new ComponentService().ExecuteDACommand(ref buffer)
else:                    DataAbstractor.ExecuteDACommand(descriptor, ref buffer)
```

`ComponentService` is a COM+ `ServicedComponent` gated on `_clientAuthenticated`,
so the usable route is `DataAbstractor`. Its signatures, read by reflection:

```
DataAbstractor()                                     constructible
WmiDescriptor Initialize()                           DELL v1 buffer=32768
Boolean ExecuteDACommand(WmiDescriptor, Byte[]&)     the real path
Byte[]  GetOutputBuffer(Int32 bufferSize)            DSCI-framed payload extractor
Boolean IsClassSupported(Int32)
```

**The response format is DSCI-framed.** `GetOutputBuffer` builds
`[u32 length][payload][DSCI][payload][DSCI]…` and returns null when no `DSCI`
marker is present. That is why calling `root\wmi :: BFn.DoBFn` directly only ever
echoed: it bypasses this wrapper entirely.

Driving `ExecuteDACommand` with the recovered frame — `tools/validate_ustt/DaDriver.cs`
— now returns real data where the low-level call returned zeros:

```
returned : True   cbRes1 = 0x00000000          (accepted)
0000  11 00 13 00 ...                          Class=17 Selector=19
0018  0f 00 00 00 01                           cbRes2 = 15, cbRes3 = 1
```

`cbRes2 = 15` is the supported-DA-class count (independently measured earlier), and
it was zero on the direct `DoBFn` path. So the wrapper is genuinely executing.

**cbRes1 is a status output, not an input.** Dell pre-seeds `-3`; the firmware
overwrites offset 20 with `0` on success. Dell's `ErrorEnum` maps `-3` to
"unsupported", which makes it a usable **oracle**. Enumerating with it:

```
Class=17 accepted selectors : 3, 11, 19, 22
Class=10, Selector=19       : accepted
```

Remaining unknown: no `DSCI` payload comes back for the read, so the read command
still does not yield the thermal tables. Two obstacles were removed (the wrapper and
the framing); the command semantics are the last piece.

### PowerShell cannot pass `Byte[]&`

Invoking a by-ref array parameter through PowerShell reflection fails with
*"Object of type 'System.Object[]' cannot be converted to type 'System.Byte[]&'"* —
the binder wraps the array. `DaDriver.cs` therefore does it in C# with an explicit
`object?[]` and reads the mutated array back, which works first time.

### The USTT command frame: recovered (superseded detail)

The frame struct is fully recovered from SmbLib/SystemInterop IL —
`DA_CALL_STANDARD_INTERFACE`, 44 bytes, `LayoutKind.Sequential`:

| offset | size | field | value in Dell's read path |
|---|---|---|---|
| 0 | u16 | `Class` | 17 (`0x11`) |
| 2 | u16 | `Selector` | 19 (`0x13`) |
| 4 | u32 | `cbArg1` | 0 = read, 1 = write |
| 8 | u32 | `cbArg2` | the mode value |
| 12 | u32 | `cbArg3`, `cbArg4` | 0 |
| 20 | u32 | `cbRes1` | `0xFFFFFFFD` (−3) |
| 24 | u32 | `cbRes2..cbRes4`, `ArgAttrib` | 0 |
| 40 | u32 | `BLength` | 0 |

`GetUsttInformation` and `SetUsttInformation` are byte-for-byte identical apart from
`cbArg1` (0 vs 1) and `cbArg2`. The struct is `BlockCopy`'d into a
`byte[InterfaceBufferSize]` (32768) and handed to `MakeBiosCall`.

`tools/validate_ustt` builds that frame and calls `root\wmi :: BFn.DoBFn`
natively, so **the transport is proven end-to-end from our own code**:

```
header sent : 11 00 13 00 00000000 00000000 ... fd ff ff ff ...      (44 bytes)
DoBFn       : invoked successfully on ACPI\PNP0C14\0_0, returns Data.Bytes[32768]
```

**But the firmware does not act on the command.** It merely echoes the header back
and reports the request header values in the response:

- `cbRes1 = 0` → response `0:11 2:13` (2 non-zero bytes)
- `cbRes1 = 1` → `0:11 2:13 20:01`
- `cbRes1 = 0xFFFFFFFF` → `0:11 2:13 20:ff 21:ff 22:ff 23:ff`

So every field is being echoed, and no thermal data is returned. `BLength` is
validated (32768 makes the firmware reject the command outright), but varying it
does not produce a payload either.

Conclusion: the header is right but the **command encoding is not**. Reproducing it
needs the actual frame Dell sends, not further inference. Two capture attempts
failed for structural reasons worth recording:

- **Polling `BDat.Bytes` cannot work.** `BDat` has no persistent instances — it is
  a transient per-call object Dell creates and discards, so the buffer never exists
  outside a live `DoBFn`. A 90 s poll at 5 ms intervals collected 0 samples.
- **ETW records that the call happened but not its arguments.** The
  `Microsoft-Windows-WMI-Activity` trace below proves `BFn.DoBFn` is invoked and
  with which instance, but carries no method parameters.

What would settle it: a WMI method-argument interceptor (an `IWbemServices` proxy),
or a debugger breakpoint in `DAInterface.ExecuteDACommand` on the live buffer.

### Runtime proof of the transport (ETW)

Static analysis predicted the WMI interface; a live ETW capture of
`Microsoft-Windows-WMI-Activity` during a real thermal-mode change in Dell Power
Manager **confirms it exactly**:

```
25 ×  Start IWbemServices::ExecMethod - root\wmi :
        BFn.InstanceName="ACPI\PNP0C14\0_0"::DoBFn
46 ×  Start IWbemServices::ExecQuery - root\wmi : select * from WMI_Query
47 ×  Provider::CreateInstanceEnum - WMIProv : WMI_Query
21 ×  SELECT * FROM MSSmBios_RawSMBiosTables
```

So the call really is `root\wmi :: BFn.DoBFn` on instance `ACPI\PNP0C14\0_0`, with
`WMI_Query` supplying the descriptor — precisely the chain recovered from the CIL.
`scripts/trace_wmi_activity.ps1` starts and stops the trace;
`scripts/read_wmi_trace.ps1` decodes it.

One trap worth recording: `Microsoft-Windows-WMI-Activity` writes its payload under
`<UserData>` in a **typed element whose name varies by record kind**
(`Operation_New`, `Operation_Start`, …), not under `<EventData>`. A parser reading
only `EventData` reports zero operations and makes it look as though the trace
captured nothing.

### Ghidra installed and verified

REA's native and process providers were unavailable because no analysis engine was
present. Ghidra 12.1.4 with Temurin JDK 21 is now installed, and `rea doctor`
reports **all nine Ghidra checks healthy**, including the native decompiler and
headless launcher:

```
ghidra                    : healthy
ghidra-version            : 12.1.4
ghidra-headless           : ...support/analyzeHeadless.bat
ghidra-native_decompiler  : decompile.exe reports pe x86_64
ghidra-java               : 21.0.12.1; 64-bit; JDK
ghidra-native_authority   : Verified Windows native Job Object, private DACL
```

`JAVA_HOME` and `GHIDRA_INSTALL_DIR` are persisted at user scope. A headless
analysis of `DellInstrumentation.sys` completes (x86_64, 10 segments).

### Dell's WMI descriptor, fully recovered

Using [REA](https://github.com/morluto/rea) for canonical metadata, plus a focused
IL reader, the whole ACPI-WMI descriptor was recovered. `WmiDescriptor::Initialize`
in `SmbLib.dll` queries `root\wmi :: WMI_Query` for `InstanceName
ACPI\PNP0C14\0_0` and reads its `QDATA` and `Bytes`. The captured descriptor:

```
QDATA.Bytes[128] = 44 45 4c 4c 20 57 4d 49 | 01 00 00 00 | 00 80 00 00 | 01 00 00 00 ...
                   "D E L L   W M I"       version=1     0x8000=32768   function count=1

Dell's own parser:  Vendor=DELL  Signature=" WMI"  Version=1
                    BufferLength=32768  IsInitialized=True
```

So the interface buffer is **32768 bytes**, and the header is a 32-byte structure
(`"DELL WMI"`, version, buffer length, function count) followed by per-function
entries. That is the container the USTT command travels in.

**REA's native-boundary analysis settled an open architectural question:**

| Assembly | P/Invoke | Native modules |
|---|---|---|
| `SmbLib.dll` | **0** | **0** |
| `SystemInterop.dll` | 47 | setupapi, kernel32, powrprof, user32 |

`SmbLib` is pure managed code reaching WMI through `System.Management`, and
`SystemInterop`'s native surface is device enumeration, power-scheme and
`DeviceIoControl` APIs — **the thermal functions are absent from it**. Combined,
this proves the thermal transport is **ordinary managed WMI with no native
barrier**. The `ReadSwSmi` / `ReadCpuMmio32` exports belong to other Dell features,
as previously established.

### Added — `xps-helper privileged-run`

Runs any command through the installed privileged helper, so an
elevation-requiring diagnostic costs no UAC prompt:

```powershell
xps-helper privileged-run -- powershell -NoProfile -File .\scripts\capture_descriptor.ps1
```

Measured at 2.4 s with no prompt. This is what made the descriptor capture above
possible: `root\wmi :: WMI_Query` returns **"Access denied"** unelevated.

### What still blocks the thermal write

`SystemInterop.GetUsttInformation()` returns an all-default
`ThermalTables` (`IsFeatureSupported = False`, `CurrentThermalMode = None`) even
with an initialised descriptor, because `SystemInterop` reads its descriptor from
its own internal `DataAbstractor` rather than from one supplied by a caller.
Reproducing Dell's full object graph needs **runtime** evidence, which static
analysis cannot provide — REA states the same limitation in its own output: *"did
not load the assembly, resolve dependencies through a CLR, decompile C#, or execute
target code."* REA's `capture-process` would fit, but `rea doctor` reports no
analysis engine available (Hopper, Ghidra and IDA are all absent), and that
command targets native/process work rather than managed object-graph construction.

The write path therefore still fails closed rather than guessing.

### Tests

**382 tests**, including guards for the privileged-run passthrough.


### Added — Dell's second thermal interface, reverse-engineered

An XPS 13 7390 2-in-1 exposes **103 BIOS attributes and none is
`ThermalManagement`**, so the WMI-ACPI BIOS-attribute path cannot change the
thermal profile — yet Dell Power Manager can. Decompiling Dell Power Manager 3.9
established that this is a **separate interface**:

```
ThermalManagementProvider.SetThermalMode(mode)
  -> SystemInterop.SetUsttInformation(UInt32, Nullable<AAC>)
       -> MakeBiosCall(buffer)
            -> DAInterface.ExecuteDACommand
                 root/wmi :: BDat, instance ACPI\PNP0C14\0_0
                 set Bytes, get BFn, invoke DoBFn(), read Data
```

- `src/xpshelper/thermal.py` implements the **capability probe** (read-only) for
  this interface and records the transport constants.
- `tools/` carries the .NET IL reader used for the analysis, so the finding is
  reproducible rather than folklore. It decodes operand constants as well as call
  targets, which is what exposed the frame sizes and command IDs below.
- `scripts/probe_ustt.ps1`, `scripts/probe_dell_com.ps1`,
  `scripts/capture_ustt_buffer.ps1`, `scripts/dump_da_classes.ps1` and
  `scripts/check_thermal_support.ps1` capture the supporting experiments.

Frame details recovered by decompiling `SystemInterop`:

| Method | Constants (IL order) | Meaning |
|---|---|---|
| `GetUsttInformation` | `256, 0, 17, 19, -3, 0, 0, 0, 551026, 1, 256, 2` | 256-byte frame; command id `551026` = `0x000868B2` |
| `SetUsttInformation` | `0, 0, 17, 19, -3, 1, 4, 0, 1, 0, 0, 0, 0, 1` | 32-bit mode value written at **offset 4**, then `BlockCopy` into the frame |

The DA command selector `0xB2` (178) is visible in every SMBIOS `CallingInterface`
table (as `<class>/00B2`) and again in `BIOSIntf.dll` as `Type 0xB2 (178)`, which
ties the transport, the frame and the SMBIOS capability data together. The
`CDAToken` class in `BIOSIntf.dll` confirms the protocol model is
(class, selector, value).

The WMI contract is named explicitly in SmbLib's metadata, and the classes are
queryable by name:

```
root\wmi :: BFn    Active : Boolean, InstanceName : String
                   DoBFn(Data : BDat) -> Boolean
root\wmi :: BDat   Bytes : UInt8Array          <- the DA command buffer
```

Two traps found the hard way, both of which had been reporting the interface as
absent:

- **`__CLASS` enumeration fails on ACPI-WMI classes** (`Invalid class`), so
  `Get-CimInstance __CLASS` reports `root\wmi` as empty even though `BDat` and
  `BFn` are present. They must be queried **by name**, which is what Dell does.
  An earlier probe concluded "no Dell WMI classes exist" from this and was wrong.
- **`BFn` returns 0 instances unelevated** — the interface is privilege-gated just
  like the BIOS attributes, so an unelevated probe sees nothing.

Dell's protocol enums were then recovered from the same assembly, which replaces
guesswork with the actual constants:

| Enum | Values that matter |
|---|---|
| `CallingInterfaceClassValueEnum` | `DA_CLASS_00/01/04/08/17` — the classes the BIOS advertises |
| `SmbiosTableTypeEnum` | `CallingInterface = 218 (0xDA)`, `MiscellaneousBiosFlags = 177 (0xB1)` |
| `SmbiosTableHandleEnum` | `CallingInterface = 55808 (0xDA00)`, `MiscellaneousBiosFlags = 45312 (0xB100)` |
| `BatteryClassSelectEnum` | `SetDesktopBatteryMode = 16`, `GetDesktopBatteryMode = 17`, `GetBatteryInfoEx = 18`, `SetBatteryInfoEx = 19` |
| `ErrorEnum` | `0xFC` invalid interface buffer, `0xFA` too small, `0xFB` format error, `0xFF` interface error |

`0xDA00` explains an earlier mystery: the SMBIOS record marker `da fb` is the
CallingInterface table type in little-endian order, and the tables are emitted in
handle order — which is why a naive SMBIOS walk desynchronised and my first
hand-written parser produced confidently wrong results.

Two corrections to earlier assumptions, both evidence-based:

- Thermal is **not** a raw SMI/MMIO hack. The `ReadSwSmi` / `ReadCpuMmio32` /
  `ExecuteDACI` exports in `Dell.TechHub.NativeLibraryWrapper.dll` belong to
  Dell's diagnostics and DACI features. Thermal is an ordinary ACPI-WMI method
  call, and USTT is Intel DPTF's *User Selectable Thermal Tables* — the same
  mechanism Linux exposes as `INT3400/current_uuid`.
- Capability is declared in SMBIOS, and this machine declares it:
  `SmbiosTableMiscellaneousBiosFlags.AcpiWmiSupported = True`, with command
  classes `DA_CLASS_00/01/04/08/17`. An earlier read of `False` was an unparsed
  default object, not a real answer.

### Not enabled, deliberately

**Setting** a thermal mode is gated behind `USTT_LAYOUT_CONFIRMED`, because the
interface buffer's internal layout has not been confirmed on hardware. A wrong
byte pattern there goes into a firmware thermal controller and cannot be undone by
re-running the tool, so the write path fails closed with an explanation instead of
guessing. `read_thermal_mode()` refuses for the same reason rather than returning
a fabricated value. Dell Power Manager remains the supported route for thermal
profiles today.

### UAC, answered — and verified on hardware

Dell's privileged work runs in `Dell.CommandPowerManager.Service`, a COM+
component already running elevated; Dell's unelevated UI delegates to it over an
authenticated pipe (its own `UseComponentService` / `VerifyComponentServiceAccess`
path). That service object **instantiates unelevated**, which is why Dell never
prompts.

`xps-helper helper --install` implements the same shape without depending on
Dell's software: it registers a Scheduled Task at `RunLevel Highest` with **no
trigger**, and privileged actions are then started with `schtasks /run`, which
needs no prompt because the elevation decision was made once at registration.
`xps-helper helper` reports status and `--uninstall` removes it.

**Verified on the target XPS 13 7390 2-in-1** — four consecutive privileged writes
with no UAC prompt, each confirmed by reading the firmware back:

| Write | Result |
|---|---|
| Primarily AC Use | exit 0, 15.8 s, read back correctly |
| Custom 50–90 | exit 0, 15.8 s, read back correctly |
| Adaptive | exit 0, 15.8 s, read back correctly |
| Custom 50–90 (restored) | exit 0, read back correctly |

Measured, the single install prompt is a Windows boundary rather than a design
choice:

| Registration | Unelevated result |
|---|---|
| plain task (`schtasks /create`) | succeeds |
| `RunLevel Limited` | succeeds |
| **`RunLevel Highest`** | **"Access is denied."** |

There is no supported way to create a highest-privilege task silently; that is the
point of the boundary, and it is the only prompt.

### Four defects found by finally running it end to end

Each of these had been invisible to inspection and only appeared once the helper
was actually exercised:

- **Infinite recursion through the helper.** The privileged child ran the same
  high-level command, concluded it needed a privileged helper, and started another
  task — which started another child. The symptom was six hung processes and a
  180 s timeout with no useful error. Fixed with an explicit `XPSHELPER_
  PRIVILEGED_CHILD` marker, because relying on an elevation *check* is fragile: a
  failed token query reads as "not elevated" and lets the recursion through. A test
  deliberately makes `is_elevated()` lie to prove the marker alone stops it.
- **`S4U` logon cannot run the helper at all.** S4U does not load a user profile,
  so a venv's `python.exe` cannot bootstrap and the task fails with "file not
  found" (Last Result 2) before Python ever runs. Now uses `Interactive` logon, and
  the install **self-tests the task and unregisters itself** if the task cannot run
  its own command — registering a broken helper is worse than none, because it
  looks installed.
- **Validation ran before delegation.** The capability probe reads the firmware, and
  an unelevated process is refused ("this BIOS exposes no battery charge
  configuration attribute"), so the write aborted *before* reaching the helper that
  exists to do it elevated. Delegation now comes first.
- **The install script failed silently.** `$ErrorActionPreference = 'Stop'` with no
  `try/catch` meant a throwing cmdlet aborted it, and the user saw only
  `installed: False`. It is now wrapped, reports the principal and logon type, and
  the CLI reports the reason instead of a bare boolean.

### Test isolation

`tests/conftest.py` now disables the privileged helper by default. Installing it on
a developer machine made charge writes route through the task, silently bypassing
the in-process validation and firmware error paths several tests exist to check —
so four tests began failing for an environmental reason. Tests that exercise the
helper re-patch it themselves.

### Tests

**379 tests** (up from 325), including guards that the transport constants match
Dell's DA interface, that the capability probe is read-only, that the thermal write
path refuses rather than guessing, that the privileged request file fails closed on
missing/malformed/empty/stale input, that the helper task can never gain a trigger,
that the privileged child can never start another helper, that the install uses
Interactive logon and self-tests, and an end-to-end simulation of the helper
protocol.


First release validated against the real target machine — a **Dell XPS 13 7390
2-in-1, BIOS 1.35.0** — rather than only against canned output. That run found
three defects which between them meant **no BIOS setting could be changed on
that laptop at all**, plus a fourth that wedged the GUI.

### Fixed

- **Every write failed, and the failure was invisible.** `SetAttribute` declares
  `SecHandle`/`SecHndCount`/`SecType` *before* the outgoing `Status` parameter.
  The app omitted them when no BIOS password was set, and this firmware answers
  a call that omits `SecHandle` with `"Invalid parameter"` — an exception raised
  before any status code is returned. Because the exception was swallowed into
  the same field as a BIOS status, every write looked like a silent refusal.
  `SecHandle` is now always sent, zero-length when there is no password. Verified
  on hardware: `PrimaryBattChargeCfg` writes return `Status 0 (Success)` and read
  back correctly.

- **Custom charge thresholds did nothing.** Writing the combined cctk-style token
  `Custom:60-80` to `PrimaryBattChargeCfg` returns `Status 1 (Failed)` on this
  firmware and the mode does not change. What works is the bare `Custom` token
  plus the two integer attributes `CustomChargeStart` and `CustomChargeStop`.
  The backend now writes thresholds first and the mode last, so a partial failure
  cannot leave the machine in Custom mode with stale thresholds. Reading a Custom
  configuration likewise combines all three attributes.

- **Capability discovery found nothing, so every option showed as unsupported.**
  The Dell classes declare the allowed-values property as **`PossibleValue`**
  (singular, a `StringArray`). The app looked for `PossibleValues`, found no such
  property, and fell back to "show all documented modes" — which hid the
  firmware's real list. `PossibleValue` is now read first, with the plural as a
  fallback, and an integer attribute reports its `LowerBound`/`UpperBound` range
  instead of nothing. On the target machine this turned
  `charge modes: none` into the true
  `Adaptive, Standard, Express, PrimAcUse, Custom`.

- **"Your model predates WMI-ACPI support" was the wrong diagnosis.** On this
  laptop the namespace exists and the interface is present, but an unelevated
  process is refused with `"Access denied"` — a completely different fix. The
  probe now records `access_denied` and `namespace_exists` explicitly, and
  `doctor` reports *"the interface exists but Windows denied access; this needs
  administrator rights"* instead of sending people to look for a BIOS setting.

- **The GUI could permanently wedge itself.** `root.after()` raises
  `RuntimeError: main thread is not in main loop` when the main thread is not
  running Tk's loop. The worker thread's delivery call was wrapped in a bare
  `except: pass`, which left `_busy = True` forever, so after the first failure
  every later request was refused with *"Still working on the previous
  request..."* and the window never updated again. The failure is now logged and
  the busy flag cleared. A pending refresh callback is also cancelled on close,
  which stops a traceback from being printed after the window is destroyed.

- **`doctor` reported an absent thermal attribute as a warning.** When a BIOS has
  no `ThermalManagement` at all — as on the XPS 13 7390 2-in-1 — that is a
  firmware limitation, not something the user can fix, so it is now reported as
  information that says so.

- **The GUI offered thermal profiles the firmware does not have.** Found from a
  screenshot of the real window: all four thermal radio buttons were enabled and
  clickable, and choosing one produced a raw
  `Setting ThermalManagement=UltraPerformance failed: Failed (status 1)`, while
  the button stayed moved on a setting that had never taken effect. The
  capability rule was "only touch the buttons when the supported list is
  non-empty", so an *empty* list disabled nothing. The root cause was that
  `Capabilities` could not distinguish two different situations: an attribute
  that is **absent**, and one that is **present but did not report its allowed
  values**. It now records `supports_thermal` / `supports_charge` explicitly
  (`False` = absent, `None` = could not tell), so the GUI disables an absent
  feature and explains why in the hint, `profile --list` marks all four as
  unsettable with a reason, and a refused change puts the radio button back. The
  fail-open rule is preserved where it belongs: an unreadable value list still
  shows every documented mode.

- **Elevation reported success for a command that never ran.** Caught by checking
  the exit code rather than trusting the output. The elevated command was quoted
  onto a `cmd /c "..."` line; because the interpreter path contains spaces, cmd
  stripped the outer quotes, resolved the whole first token as a filename, failed
  with "The system cannot find the file specified" — and **exited 0**. A refused
  or impossible write therefore looked like a successful one. The command now
  travels in a JSON request file handed to the new `xpshelper.elevated_run`,
  which runs it via `subprocess` (no shell), writes stdout/stderr and the exit
  code to files, and writes the exit-code file **last** as the completion
  sentinel. Verified both ways: an impossible profile change now exits 1, and a
  successful one exits 0.

- **A cold start took ~20 seconds and the window sat "busy" throughout.**
  Enumerating `EnumerationAttribute` costs ~4.2 s on this firmware — it returns
  all 92 instances and `-Filter` does not avoid the walk — and the app enumerated
  it twice per start and re-probed on every periodic refresh. Custom charge
  thresholds are now taken from the snapshot already in hand instead of a second
  PowerShell launch, and the GUI re-probes only on its first refresh. A warm
  `status` went from 14.8 s to 1.6 s and the window settles in ~9 s.

### Added

- **`xps-helper --elevate <command>`** and a **Restart as administrator** button
  in the GUI. Writing a BIOS setting needs elevation, and telling the user to go
  and find an admin prompt is a poor answer; the app raises itself through the
  normal UAC prompt instead. Nothing is bypassed, the exact original argument
  vector is forwarded (`--config`, `--backend` and all), a dismissed prompt is
  reported as a decline, and **a write that cannot be confirmed is never reported
  as success**. Two Windows facts dictated the implementation, both established
  by experiment: `SEE_MASK_NOCLOSEPROCESS` is not honoured for the `runas` verb
  (no process handle is returned, so the elevated child is waited on via an
  exit-code sentinel it writes last), and an elevated process does not inherit
  the parent's stdout pipe (so its output is written to files that the parent
  then echoes).

- **`scripts/verify_hardware.ps1`** — prints what this machine's firmware really
  exposes: the namespace children, which provider answers, every attribute the
  app uses with its permitted values, the BIOS password state, and with
  `-TestWrite` an end-to-end write check that rewrites each attribute's current
  value to itself.

### Changed

- The legacy DCOM provider is no longer used for **writes**, only for reads.
  `Invoke-WmiMethod` binds positionally and cannot construct the `UInt8Array`
  that `SecHandle` requires, failing with *"Unable to cast object of type
  'System.Int32' to type 'System.Array'"*. Rather than ship a second write path
  that never worked, writes go through CIM only, and the script says why.
- `README.md` no longer claims thermal profiles as a working feature. On the
  tested model the firmware exposes 92 enumeration attributes and **none is a
  thermal profile**, so that feature cannot work there.

### Tests

**325 tests** (up from 266). New coverage includes the `PossibleValue` property
name, integer-bound ranges, access-denied versus missing-namespace reporting, the
three-attribute custom-charge write, partial-batch failure, the mandatory
security handle, cmd quoting of a BIOS password, relaunch-command construction
for frozen and source builds, and regression guards for the GUI busy-flag wedge,
the composite-backend unwrapping that hid the elevation prompt, the
attribute-absent versus value-list-unreadable distinction, and the elevated
runner's exit-code and sentinel behaviour (including a command that cannot start
at all).

The GUI capability tests use stand-in widgets rather than real Tk objects, so the
suite stays runnable on a machine with no display or a half-configured Tcl.

## v0.2.0

Fixes two problems reported from a real XPS 13 7390 2-in-1.

### Fixed
- **A PowerShell console window flashed on every refresh and every setting
  change.** The GUI is built without a console (`console=False`), so Windows
  allocated a new console window for each PowerShell child process the app
  spawns for WMI access. All PowerShell launches now pass `CREATE_NO_WINDOW` plus
  a hidden `STARTUPINFO`. This affected the GUI worst, but the CLI too.

- **"The BIOS did not expose BIOSAttributeInterface" on a machine that has it.**
  The probe queried only the modern CIM/WSMan provider (`Get-CimInstance`). Some
  Dell ACPI-WMI classes are reachable only over the legacy DCOM provider
  (`Get-WmiObject`) — which is exactly what Dell's own sample scripts use for
  `root\dcim\sysman\biosattributes`, and what community forks using CIM do not.
  Every read and write now tries CIM first and falls back to DCOM, recording the
  error from each attempt, and reports which provider answered.

### Added
- **`xps-helper diagnose-wmi`** — a deep WMI report: whether any ACPI-WMI
  (`PNP0C14`) devices exist at all, which namespaces and classes are present,
  each candidate interface probed through **both** providers with the exact
  exception text, and the current/possible values of the target attributes. The
  output is designed to be pasted into a bug report.
- **"Diagnose WMI" button** in the GUI, showing the same report without needing a
  terminal.
- `doctor` now points at `diagnose-wmi`, and distinguishes "interface missing"
  from "interface present but query denied" so the two don't require the same
  guesswork.

### Tests
266 tests (up from 244), including regression guards that the WMI scripts query
both providers and that PowerShell is launched with the console suppressed.

## v0.1.1

- Bumped CI actions to v7 (Node 24), removing Node 20 deprecation warnings.
- `doctor` distinguishes a permissions failure from a genuinely absent WMI-ACPI
  interface.

## v0.1.0

- Native Dell BIOS control over WMI-ACPI on Windows (`BIOSAttributeInterface`)
  and the kernel firmware-attributes class on Linux. No Dell software required.
- Dell Command | Configure supported as an optional fallback only.
- Thermal profiles, battery charge limits (including custom thresholds), battery
  status, temperatures, fan speeds, tray GUI, CLI, autostart, PyInstaller build.

