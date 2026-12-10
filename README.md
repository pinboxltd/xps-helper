# XPS Helper

Thermal profile and battery charge control for Dell XPS laptops on Windows 11, in
the spirit of [G-Helper](https://github.com/seerge/g-helper).

Built for a **Dell XPS 13 7390 2-in-1**. **No Dell software is required** — no
Power Manager, no Command | Configure, no Command | Monitor.

```
$ xps-helper status
XPS Helper 0.9.3  --  XPS 13 7390 2-in-1
backends: control=wmi-bios, telemetry=wmi

Thermal profile : (unavailable)
Charge          : Custom: charge from 50% up to 90%
Battery         : 94%, on AC, health 90.4% of design
Temperature     : DPTF zone 7 (205 mW) 74.0 C  (DPTF zone 8 (9 mW) 74C, ...)
```

`Thermal profile` is unavailable on this model because its BIOS has no
`ThermalManagement` attribute; the thermal mode lives behind a different interface
and is set with `xps-helper thermal` (see below). Temperatures come from the Intel
DPTF zones, which report real values on this unit when the read is elevated.

---

## How it works without Dell software

Dell's BIOS exposes a management interface over **ACPI-WMI** (the `PNP0C14`
device) on machines built from roughly 2018 onward. Dell's own name for it is
*Agentless Client Manageability* — "agentless" meaning the firmware provides it
and nothing needs to be installed.

On Windows it appears as ordinary WMI classes:

| Operation | WMI |
|---|---|
| Read settings | `root\dcim\sysman\biosattributes` → `EnumerationAttribute` (`AttributeName`, `CurrentValue`, `PossibleValues`) |
| Write settings | same namespace → `BIOSAttributeInterface` → `SetAttribute` |
| BIOS password state | `root\dcim\sysman\wmisecurity` → `PasswordObject` |

XPS Helper talks to that directly over PowerShell. WMI exposes the same class
through two stacks — modern CIM (`Get-CimInstance`) and legacy DCOM
(`Get-WmiObject`) — and **some machines only answer on one of them**, so the app
tries CIM first and falls back to DCOM, and tells you which one worked. The same interface is
available on Linux as `/sys/class/firmware-attributes/dell-wmi-sysman/`, which is
also implemented.

`cctk` (Dell Command | Configure) is still supported **as an optional fallback**
if you already happen to have it, but it is never required and never downloaded.

One honest nuance: when Dell Power Manager happens to be installed, the
**capability report** may load Dell's own `SmbLib` to parse the SMBIOS
calling-interface tables. That improves the report; it is not needed to read or
write anything, and without it the app says "unknown" where it would otherwise
say "supported", instead of guessing.

The attribute *values* are identical to cctk's, because they are the same BIOS
attributes: `Optimized` / `Quiet` / `Cool` / `UltraPerformance`, and
`Standard` / `Express` / `PrimAcUse` / `Adaptive` / `Custom:60-80`.

---

## Verification status — read this before trusting it

**Verified on real hardware.** The Windows WMI-ACPI path has been exercised
against a **Dell XPS 13 7390 2-in-1, BIOS 1.35.0**, which is the machine this
project targets. What that run established:

- The firmware does expose `root\dcim\sysman\biosattributes`, and it answers over
  the **CIM** provider.
- **92** enumeration attributes, **9** integer attributes and **2** string
  attributes are readable.
- **Battery charge control works end to end.** Writing `PrimaryBattChargeCfg` was
  confirmed by reading the value back after a real change, and the firmware
  reported these permitted values, exactly the tokens the app sends:
  `Adaptive | Standard | Express | PrimAcUse | Custom`.
- **Custom charge thresholds work**, but not the way cctk suggests: the combined
  `Custom:60-80` token is *rejected* (status 1, Failed) by this firmware. The
  bare `Custom` token plus the two integer attributes `CustomChargeStart` and
  `CustomChargeStop` all return status 0. The app does it that way.
- **`ThermalManagement` does not exist on this model.** Of the 92 enumeration
  attributes, none is a thermal profile. Thermal-profile switching **through the
  BIOS-attribute path** is therefore **not available on an XPS 13 7390 2-in-1** —
  that is a firmware limitation, not a bug in this app, and `doctor` says so
  explicitly. This model does have Dell's separate ACPI-WMI USTT thermal interface,
  which the app uses instead (see the section below).
- **Every write needs administrator rights**, even though reads do not. An
  unelevated process is refused with "Access denied" while the namespace itself
  is plainly present.
- **Temperatures come from Intel DPTF.** `root\wmi :: EsifDeviceInformation`
  reports nine thermal zones on this unit, eight of which carry a value (the ninth
  is an unused sentinel). That class refuses an unelevated read with "Access
  denied", so the app reads it elevated and must not treat a refusal as "no
  sensors" -- an earlier version made exactly that mistake. The zones are also not
  always populated: after one month-long uptime they returned nothing, and a reboot
  restored them. Fan RPM, skin temperature and package power are unreadable on this
  unit by any means available without a kernel driver.

A four-agent review in December 2026 re-checked all of the above against Dell's
own assemblies, the hardware, and the code. It found the firmware work correct but
several honesty defects in the app — a non-concurrency-safe helper, charge writes
reported as applied without read-back, disproven wattage claims still shipped, and a
test whose assertion could never fail. Those are fixed, and the reports (including
the benchmark that disproved the thermal-mode claims) are in
[`docs/review/`](docs/review/). If you only read one, read
[REVIEW-SUMMARY.md](docs/review/REVIEW-SUMMARY.md).

**Off-hardware**, the full test suite covers firmware token
tables, Dell's threshold rules, WMI JSON interpretation, `PossibleValue`
capability derivation, the `SetAttribute` status-code table (0=Success,
2=Invalid, 3=Access Denied, 4=Not Supported), the Linux sysfs read/write path
against a faked sysfs tree, persistence, write verification, elevation plumbing
and exit codes, and the GUI's capability-driven control states.

To re-check any of this on your own machine:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\verify_hardware.ps1 -TestWrite
xps-helper doctor
```

`verify_hardware.ps1` prints the raw firmware values, so a wrong assumption in
the Python can be corrected from real output instead of guesswork. `-TestWrite`
additionally exercises the write path by rewriting each attribute's *current*
value to itself, so nothing changes.

---

## Administrator rights

Reading status never needs elevation. **Changing a BIOS setting always does.**
On the target machine the firmware refuses unelevated access outright, so the
app can raise itself rather than telling you to go and find an admin prompt:

```powershell
xps-helper --elevate charge custom --start 60 --stop 80
xps-helper --elevate doctor
```

Windows shows its normal UAC prompt; nothing is bypassed, and the command is
never run elevated silently. If you dismiss the prompt the app says so and reports
that **nothing was changed**, rather than claiming a write it cannot confirm.

The better option for repeated use is to register the helper **once** (one UAC
prompt) and never see a prompt again:

```powershell
xps-helper helper --install --force
```

The window says which path it is using: *administrator: yes*, or *administrator:
no -- changes will be made through the installed privileged helper (no UAC
prompt)*. It only offers an elevation banner when there is no helper and the
firmware is refusing access.

---

## Dell's thermal-mode interface (why profiles need a second path)

On an XPS 13 7390 2-in-1 the BIOS attribute interface exposes 103 attributes and
**none of them is `ThermalManagement`** — so `xps-helper profile quiet` cannot
work through the ordinary path, and the raw write returns status 1. Yet Dell
Power Manager does change the thermal mode on this exact machine.

That is a *second, different interface*. It was recovered by decompiling Dell
Power Manager 3.9 (the IL reader is in [`tools/`](tools); the resulting analysis
lives in [`src/xpshelper/thermal.py`](src/xpshelper/thermal.py)). The call chain is:

```
ThermalManagementProvider.SetThermalMode(mode)
  -> SystemInterop.SetUsttInformation(UInt32 mode, Nullable<AAC> aac)
       -> InterfaceBufferSize   (WmiDescriptor.BufferLength)
       -> MakeBiosCall(buffer)
            -> DataAbstractor.ExecuteDACommand(buffer)
                 -> DAInterface.ExecuteDACommand
                      namespace root/wmi, class BDat
                      instance  ACPI\PNP0C14\0_0
                      set       Bytes = <interface buffer>
                      get       BFn
                      invoke    DoBFn()
                      read      Data -> back into the buffer
```

Three things worth knowing:

1. **It is not a raw SMI hack.** The neighbouring `ReadSwSmi` / `ReadCpuMmio32` /
   `ExecuteDACI` exports in `Dell.TechHub.NativeLibraryWrapper.dll` belong to
   Dell's diagnostics and DACI features. Thermal goes through an ordinary
   **ACPI-WMI method invocation**.
2. **USTT is Intel's mechanism, not a Dell invention.** *User Selectable Thermal
   Tables* is Intel DPTF's thermal-policy selector — the same thing Linux exposes
   as `/sys/bus/platform/devices/INT3400/current_uuid`.
3. **Capability is declared in SMBIOS**, and this machine declares it:

   ```
   SmbiosTableMiscellaneousBiosFlags.AcpiWmiSupported = True
   supported command classes: DA_CLASS_00, 01, 04, 08, 17
   ```

   Read with `xps-helper`'s own probe or `scripts/probe_ustt.ps1`.

### The exact interface, recovered

SmbLib names every part of the WMI contract, and the classes are queryable:

```
root\wmi ::  BFn          Active : Boolean, InstanceName : String
                          DoBFn(Data : BDat) -> Boolean
root\wmi ::  BDat         Bytes : UInt8Array        <- the DA command buffer
             instance     ACPI\PNP0C14\0_0
```

The constants SmbLib uses, recovered from its metadata:

```
WMI_SCOPE                        NAMESPACE_ROOT_WMI
WMI_CLASS_NAME_BDAT              WMI_CLASS_NAME_BFN
WMI_BFN_METHOD_DOBFN             WMI_ACPI_INSTANCE
WMI_PROPERTY_NAME_BYTES          WMI_PROPERTY_NAME_DATA / _QDATA
WMI_PROPERTY_NAME_INSTANCENAME   WMI_PROPERTY_NAME_SIZE / _SMBIOSDATA
WMI_QUERY_GET_ALL_RAW_SMBIOS_TABLES
```

Frame sizes and command IDs, from `SystemInterop`'s IL:

| Method | Constants | Meaning |
|---|---|---|
| `GetUsttInformation` | `256, …, 551026, 1, 256, 2` | 256-byte frame; command `0x000868B2` |
| `SetUsttInformation` | `…, 1, 4, 0, 1, …` | 32-bit mode value at **offset 4**, then `BlockCopy` |

Two traps worth recording, because both looked like "the feature does not exist":

- **`__CLASS` enumeration fails on ACPI-WMI classes** (`Invalid class`), so
  `Get-CimInstance __CLASS` reports `root\wmi` as empty even though `BDat` and
  `BFn` are present. They must be queried **by name**, which is what Dell does.
- **`BFn` returns 0 instances unelevated.** The interface is privilege-gated in
  the same way as the BIOS attributes, so an unelevated probe sees nothing.

### Why the helper needs exactly one prompt

Measured on the target machine:

| Registration | Unelevated result |
|---|---|
| plain task (`schtasks /create`) | succeeds |
| `RunLevel Limited` | succeeds |
| **`RunLevel Highest`** | **"Access is denied."** |

So the single install prompt is a Windows boundary, not a design choice — and it
is the *only* prompt. Everything afterwards runs through the registered task with
no UAC at all. There is no supported way to create a highest-privilege task
silently; that is the point of the boundary.

### Status — thermal modes are stored, effect unconfirmed

Capability probing works and is read-only, and **setting a mode works**: the mode is
written to firmware, read back, and survives 60 s idle and sleep/resume. The
interface buffer's layout is not a guess — it was recovered from Dell's own IL and
then confirmed against this machine's firmware byte for byte.

```powershell
xps-helper thermal            # read the current mode
xps-helper thermal Quiet      # set it
xps-helper thermal --json
```

On an XPS 13 7390 2-in-1 this reports `Balanced, Cool, Quiet, Ultra`. A write is
confirmed by reading the mode index back out of firmware; that read-back proves the
index was **stored**, not that the firmware or fan controller **acted** on it. It
runs with **no UAC prompt** through the privileged helper.

The recovered frame is a 44-byte `DA_CALL_STANDARD_INTERFACE`: `Class = 17`,
`Selector = 19`, `cbArg1` 0 for a read and 1 for a write, `cbArg2` the mode, and
`cbRes1` pre-seeded with `-3` as a status field the firmware clears on success. The
reply is decoded at offsets 20 (status), 24 (supported-mode bitmask), 28 (current
mode) and 31 (fan failure). `ThermalTableModes` is a `[Flags]` enum —
`Balanced = 1`, `Cool = 2`, `Quiet = 4`, `Ultra = 8`.

Dell's `SetUsttInformation` also takes a `Nullable<AAC>` (Active Acoustic Control),
but every caller in Dell's own installation passes null, and with null the request
bytes are identical to ours. This tool sends no AAC byte — that is not a missing
step.

### Does changing the thermal mode do anything?

On this XPS 13 7390 2-in-1, the honest answer is: **the mode is stored, but no CPU
effect was measurable, and some possible effects cannot be measured here at all.**

What was measured: a paired ABBA benchmark — each mode run back-to-back in both
orders, all 8 logical CPUs, 9 pairs — found a mean Quiet-minus-Ultra throughput
difference of **+0.23 %** (SD 3.85 %, 95 % CI **[-2.72 %, +3.19 %]**), with 4 of 9
pairs favouring Quiet. That is indistinguishable from noise, and it excludes any
tens-of-percent power-limit effect. Run-to-run variance on this machine is 16–46 %,
so single benchmark runs prove nothing either way (an earlier single-threaded,
6-second benchmark was too weak to support any conclusion).

What was **not** measured: fan RPM, skin temperature and package power are all
unreadable on this unit, so a fan-only or thermal effect would be invisible to this
test. Dell's own UI says the modes adjust both **processor and cooling-fan speed**,
and that Cool and Quiet may mean **reduced performance**. This tool can therefore
say the mode was stored and read back; it cannot say the firmware acted on it.

Dell Power Manager still works and remains a fine alternative; the difference is that
XPS Helper now does it too, and does it in its own code rather than by driving Dell's
binaries.

### Setting up on a machine that has never run this

The executable is self-contained — copy `dist\xps-helper.exe` anywhere and it
runs, with no Python and no Dell software installed. Two things need doing once:

```powershell
# 1. Check what this machine supports (no elevation, changes nothing).
xps-helper.exe doctor

# 2. Register the privileged helper. THIS IS THE ONE UAC PROMPT.
xps-helper.exe helper --install
```

Step 2 is what makes every later action prompt-free. It cannot be pre-baked into
the build, because it means creating a Scheduled Task at `RunLevel Highest`, and
Windows requires an administrator to do that. One prompt, then never again.

If you move or rename the folder afterwards, the registered task still points at
the old path and privileged actions stop working. Re-run:

```powershell
xps-helper.exe helper --install --force
```

`xps-helper.exe helper` reports what the task is *actually* registered to run and
warns when that path has gone missing, rather than claiming everything is fine.

The task is registered with the windowless **pythonw.exe** where one exists, so a
privileged operation allocates no console window. That matters: with python.exe
Windows creates a black console for every privileged call, and no Python code can
undo that before it appears.

### Doing it without a UAC prompt

Worth recording, because it is the answer to "why does Dell never prompt?":
Dell's privileged work runs in **`Dell.CommandPowerManager.Service`**, a COM+
component that is *already running elevated*. Dell's unelevated UI delegates to it
over an authenticated pipe — its own code has a `UseComponentService` switch and
`VerifyComponentServiceAccess()` for exactly this. That service object
**instantiates unelevated**, which is why Dell shows no prompt.

XPS Helper does the same thing itself, without depending on Dell's software:

```powershell
xps-helper helper --install     # ONE UAC prompt, ever
xps-helper helper               # status: is it installed?
xps-helper helper --uninstall
```

There is also a general escape hatch, which is how the descriptor capture below was
done. Some things are simply unreadable without elevation — Dell's
`root\wmi :: WMI_Query` answers **"Access denied"** otherwise — and re-launching
elevated per probe would mean a prompt each time:

```powershell
xps-helper privileged-run -- powershell -NoProfile -File .\scripts\capture_descriptor.ps1
```

Measured at 2.4 s with no prompt.

`--install` registers a Scheduled Task (``RunLevel Highest``, **no trigger** — it
exists to be started, never to run on its own). After that, privileged actions are
triggered with `schtasks /run`, which needs **no prompt**: the elevation decision
was made once, at registration time. A Scheduled Task rather than a Startup
shortcut precisely because a shortcut cannot elevate silently.

**Verified on an XPS 13 7390 2-in-1**: four consecutive privileged charge writes
with no UAC prompt, each confirmed by reading the firmware back.

Two constraints worth knowing:

- **`RunLevel Highest` requires admin.** Plain tasks and `RunLevel Limited`
  register unelevated; `Highest` returns "Access is denied". So the single install
  prompt is a Windows security boundary, not a design choice — and there is no
  supported way around it.
- **The task must use `Interactive` logon, not `S4U`.** S4U does not load a user
  profile, so a virtualenv's `python.exe` cannot bootstrap and the task fails with
  "file not found" before Python runs. The installer therefore **self-tests the
  task and removes it** if the task cannot run its own command, because a helper
  that looks installed but cannot run is worse than none.

The privileged child takes its work from a per-user request file rather than a
command-line argument, because a task action is a fixed command line. That file is
validated on arrival and **refused if missing, malformed, empty, or older than
120 seconds**, and the child removes it once read. The request also sets an explicit
`XPSHELPER_PRIVILEGED_CHILD` marker: without it the child would decide it needed a
helper of its own and start another task, recursively.

Once installed, a charge change made in the GUI or CLI is routed through the helper
automatically, so it stops prompting. Routing is skipped when the process is already
privileged (detected by that marker, not by an elevation check, which can fail and
silently report "not elevated"), and when no helper is installed nothing changes.

---

## Features

| G-Helper concept | XPS Helper | Notes |
|---|---|---|
| Thermal modes | ⚠️ Stored, effect unconfirmed | Dell's separate ACPI-WMI USTT interface sets and reads back Balanced / Cool / Quiet / Ultra on an XPS 13 7390 2-in-1. No CPU-throughput effect was measurable there, and Dell's `ThermalManagement` BIOS attribute does not exist on that model. See [Does changing the thermal mode do anything?](#does-changing-the-thermal-mode-do-anything) |
| Battery charge limit | ✅ Standard / Express Charge / Primarily AC Use / Adaptive / Custom | Verified writing and reading back on real hardware. Custom takes a start/stop range, e.g. 60–80% |
| Battery health & status | ✅ | Percent, AC state, health %, time remaining |
| Temperature monitoring | ✅ | Intel DPTF zones (`root\wmi :: EsifDeviceInformation`): nine on the test unit, eight with values. Needs elevation, because the class refuses an unelevated read. LibreHardwareMonitor, OpenHardwareMonitor, HWiNFO and Dell Command \| Monitor are used as extra sources when present |
| Fan speed | ❌ | No fan sensor is readable on this unit through any source available without a kernel driver. Manual fan control is impossible either way |
| Tray icon with quick switching | ✅ | Icon colour reflects the active profile |
| CLI + scripting | ✅ | Every GUI action has a CLI equivalent, plus `--elevate` |
| Fan curves / manual fan speed | ❌ | The fan is owned by the EC/BIOS on an XPS 13 |
| TDP sliders, GPU/MUX modes, RGB | ❌ | Not exposed on this hardware |

### Honest limitations

- **Thermal profiles may not exist on your model.** Check with `xps-helper
  doctor` (or `capabilities`). On an XPS 13 7390 2-in-1 the BIOS exposes 92
  enumeration attributes and none of them is a thermal profile, so this feature
  cannot work there. The app reports that as a firmware limitation instead of
  failing cryptically.
- **Changing any setting needs administrator rights.** Install the privileged
  helper once (`xps-helper helper --install`) and nothing prompts afterwards; from
  the CLI you can also use `--elevate` for a one-off prompt.
- **Manual fan control is not possible.** The fan is EC-controlled on an XPS 13.
- **TDP cannot be set directly.** The thermal modes are the only power-related knob
  this tool offers where the firmware exposes it; on the test unit they had no
  measurable CPU-throughput effect, and no power-limit effect was observed.
- **Undervolting is not offered.** Blocked by microcode on updated BIOSes.
- **If your BIOS lacks the WMI-ACPI interface**, XPS Helper still monitors the
  machine but cannot change settings. `doctor` will say so explicitly rather than
  failing cryptically.

---

## Requirements

- **Windows 11** (Windows 10 should work; untested).
- Either the **prebuilt .exe** (no Python needed — see Releases), or **Python 3.9+**.
- Administrator rights to *change* settings. Reading does not need them.

Temperatures need no extra software on a Dell laptop: the Intel DPTF zones are part
of the firmware interface. These are optional extra sources, used automatically when
running, and **none of them is Dell software you have to install**:

- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** or **OpenHardwareMonitor** — package temperature, power and fan RPM over WMI.
- **HWiNFO** with *Report to Registry* enabled — read from `HKLM\SOFTWARE\HWiNFO64\VSB`.
- **Dell Command | Monitor** — optional; one more probe source, not a requirement.
- **pystray + Pillow** — tray icon. Without them the app runs as a normal window.

---

## Install

### Option A — prebuilt .exe (recommended)

Download **`xps-helper.exe`** from the repository's **Releases** page. That is the
whole download: one file, no folder, no zip to unpack. It is built by GitHub
Actions on a Windows runner, so no Python is needed on your machine.

> **It asks for administrator rights, every time you launch it.** That is baked
> into the executable's manifest, not something you have to arrange. Changing the
> thermal mode, writing a BIOS attribute and registering the privileged helper all
> require elevation, so the program asks up front and then works.

- **Double-click** it for the window: a compact 600 x 400 popup that opens above
  the tray in the bottom-right corner, like G-Helper, and hides back to the tray
  when closed.
- **Run it with arguments** for the command line:

  ```powershell
  .\xps-helper.exe --help
  .\xps-helper.exe thermal Quiet
  ```

Because of the manifest, each launch shows a UAC prompt. Running the same command
from an already-elevated shell does not prompt again. If you would rather not see
the prompt at all, install the privileged helper once and use the source install,
which runs unelevated and delegates.

A one-file build unpacks itself to a temporary directory on each launch, so the
first start takes a moment longer than a folder build would. That is the trade for
not having to unzip anything.

### Option B — run from source

```powershell
pip install -e ".[gui]"
xps-helper doctor
```

Without installing:

```powershell
$env:PYTHONPATH = "src"
python -m xpshelper doctor
```

### Option C — build the .exe yourself

```powershell
powershell -File scripts/build_exe.ps1            # tests, build, smoke-test
powershell -File scripts/build_exe.ps1 -Clean     # also wipe build/ and dist/
```

Or drive PyInstaller directly:

```powershell
pip install pyinstaller
pyinstaller packaging/xpshelper_onefile.spec --noconfirm
```

Either way the output is a single file: **`dist\xps-helper.exe`**.

> **Do not run anything under `build\`.** That directory holds PyInstaller's
> scratch artefacts. In a one-file build they are not the program, and running
> them fails with *"Failed to load Python DLL"*, which looks like a broken build
> but only means the wrong file was run. The build script leaves a
> `DO-NOT-RUN.txt` there for this reason.

---

## Quick start

```powershell
# 1. What does this machine actually support?
xps-helper doctor

# 2. Current state.
xps-helper status

# 3. Thermal mode (Dell ACPI-WMI) -- stored in firmware; measurable effect unconfirmed.
xps-helper thermal            # read, and describe what is and is not known per mode
xps-helper thermal Quiet      # set

# 4. Cap charging at 80% to extend battery lifespan.
xps-helper charge primarily-ac

# ...or pick your own range.
xps-helper charge custom --start 60 --stop 80

# 5. Tray app.
xps-helper gui
```

Run as **Administrator** if you intend to change settings, or install the privileged
helper once (`xps-helper helper --install`) and nothing will prompt again.

---

## CLI reference

```
xps-helper [--backend auto|native|cctk|mock|null] [--config PATH] [--elevate] [-v] <command>
```

| Command | Purpose |
|---|---|
| `status [--json] [--watch] [--interval N]` | Profile, charge setting, battery, temperature, fans |
| `thermal [mode] [--json]` | Get or set the **Dell ACPI-WMI** thermal mode, with per-mode detail |
| `profile [name] [--list] [--json] [--no-verify]` | Same setting over the `ThermalManagement` BIOS attribute, where it exists |
| `update [--json]` | Check GitHub for a newer release |
| `charge [mode] [--start N] [--stop N] [--list] [--json]` | Get or set the charge configuration |
| `doctor [--json] [--no-raw]` | Diagnose which features work on this machine |
| `capabilities [--json]` | What the BIOS reports as supported |
| `diagnose-wmi [--json]` | Deep report: which Dell WMI interfaces exist, probed via both providers |
| `sensors [--json]` | Every temperature reading, with its source, hottest first |
| `helper [--install\|--uninstall\|--force] [--json]` | Manage the no-prompt privileged helper |
| `privileged-run -- <cmd>` | Run a command elevated, with no prompt |
| `settings [...]` | View/change persisted settings |
| `apply` | Re-apply saved settings now |
| `gui [--no-tray]` | Launch the tray GUI |

`--elevate` can go before or after the command and re-runs it with administrator
rights. It is the only way to change a setting on a machine where the firmware
gates writes behind elevation (which is the case on the XPS 13 7390 2-in-1).

Profile aliases: `quiet`/`silent`, `cool`, `optimized`/`balanced`,
`ultra-performance`/`performance`/`turbo`.
Charge aliases: `standard`, `express`, `primarily-ac`, `adaptive`, `custom`.

**Backends:** `native` = the firmware interface (default), `cctk` = Dell's CLI if
installed, `mock` = simulated XPS 7390 for demos on any machine, `null` = disable.

**Exit codes:** `0` success · `1` runtime failure · `2` usage error ·
`3` BIOS password required or rejected.

---

## GUI

```powershell
xps-helper gui
```

The window is a **600 x 400** popup laid out like G-Helper, anchored **10 px from
the bottom-right corner of the working area** so it appears above the notification
area. It is not centred and it is not a full settings dialog:

```
Performance Mode   Balanced · Cool · Quiet · Ultra
Charge Mode        Standard · Express · Primarily AC · Adaptive · Custom
Battery Limit      ──────────●──────────   [100 %]   [Start 50 %]
Footer             Reset · Apply saved · Extra… · Quit
```

- **Clicking anything gives feedback in the same frame** — the control goes into a
  pending state and the message line says *Applying Quiet…* before any work
  starts. The label is only marked selected once the firmware reports it back; a
  failed write reverts and says why.
- Clicks are **queued, not dropped**, if another write is in flight, and a status
  poll can never take the write slot or repaint over a pending state.
- **Advanced settings live in an Extra… window**: start-with-Windows, reapply on
  power change, the Doctor report, WMI diagnosis, the BIOS password prompt, the
  update check, the version and the privilege/write-path line. G-Helper keeps its
  own advanced options in a separate form for the same reason.
- Closing the window hides it to the tray; **Quit** in the tray menu exits. The
  tray icon changes colour with the active mode.
- Unsupported options are disabled from a live probe, with a hint that says why,
  rather than a button that can only fail.
- The **first launch** spends about half a minute probing the BIOS in the
  background while the window is already usable; later refreshes are cache-only.
- The window polls every **12 s** and re-reads the thermal mode about once a
  minute, so a change made in Dell Power Manager is picked up without hammering
  the firmware.

### Why changes take a few seconds

Reading or writing a Dell BIOS attribute costs seconds of firmware time — measured
at roughly 3 s per WMI call, with a charge write plus its read-back verification
taking about 20 s end to end. Nothing in the app can make the firmware answer
faster; what it can do, and now does, is show you immediately that the click was
accepted. Status polling, by contrast, is cache-backed and takes about a
millisecond, which is what makes the window feel responsive.

---

## Autostart

```powershell
# elevated PowerShell
.\packaging\install-autostart.ps1 -GuiPath .\dist\xps-helper.exe

# also re-apply saved settings on unlock
.\packaging\install-autostart.ps1 -GuiPath .\dist\xps-helper.exe -ApplyOnUnlock

.\packaging\install-autostart.ps1 -Uninstall
```

A scheduled task is used instead of a Startup shortcut because writing BIOS
settings needs administrator rights, and a shortcut cannot elevate silently.

---

## BIOS passwords

If your BIOS has an administrator password, the firmware denies writes with
status `3` (Access Denied). XPS Helper reports that as "password required" and
offers two ways to supply it:

- **GUI** — the *BIOS password* field. Held in memory for the session, never
  written to disk.
- **CLI/scripts** — the `XPSHELPER_BIOS_PWD` environment variable.

The password is JSON-encoded, base64-wrapped, and decoded inside PowerShell, so
it never appears as a PowerShell string literal and cannot break out into the
command text. There is a test for that.

---

## Configuration

`%APPDATA%\xps-helper\config.json`:

```json
{
  "profile": "Quiet",
  "charge_mode": "Custom",
  "charge_start": 60,
  "charge_stop": 80,
  "refresh_seconds": 5,
  "apply_profile_on_startup": false,
  "reapply_on_power_change": false
}
```

Written atomically; a corrupt or hand-edited file falls back to defaults instead
of blocking startup.

`refresh_seconds` is the CLI/`status --watch` interval. The window enforces a floor
of **12 s** for its own polling, and re-reads the thermal mode about once a minute,
because a firmware read costs seconds on this hardware.

---

## How it is built

```
              CLI (argparse)          GUI (tkinter + optional pystray)
                     \                     /
                      \                   /
                       XpsHelper service layer
                 (persistence, write verification, capability probe)
                              |
                    CompositeControlBackend
             (first backend that can actually control wins)
                    /                    \
        WmiBiosBackend              LinuxSysmanBackend
      (Windows, WMI-ACPI)        (Linux, firmware-attributes)
                    \                    /
                     CctkBackend (optional fallback)

        TelemetryBackend: WMI (Windows) | sysfs+psutil (Linux) | mock
```

Four decisions worth knowing:

1. **Capabilities are probed, never assumed.** The BIOS reports `PossibleValues`
   per attribute; the app reads that, so it shows what your machine can really
   do. If the text cannot be parsed it **fails open** — showing all documented
   values and saying why — because under-reporting would silently hide a working
   feature.

2. **A write is not successful until it is read back.** Dell's firmware declines
   some writes without returning an error (a profile change while a Thunderbolt
   dock is attached, for example). Reporting success there would leave you
   believing a setting changed when it did not.

3. **Monitoring never raises.** If one sensor fails, the rest of the status still
   displays, with a warning.

4. **Expensive things are cached, not repeated.** The capability probe (every BIOS
   attribute, about 28 s) runs once; provider availability is discovered once;
   static battery data is cached for the process; charge state and DPTF
   temperatures have a 60 s TTL with a background refresh. That is why a status
   poll costs about a millisecond instead of half a minute, and why the window no
   longer holds the write path hostage while it polls.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `doctor` says the BIOS interface is present but "Windows denied access to it" | The app is not elevated; the firmware refuses unelevated writes **and** attribute reads | Install the helper once (`xps-helper helper --install`) so changes need no prompt, or run `xps-helper --elevate <command>` |
| `doctor` says the BIOS did not expose `BIOSAttributeInterface` **and** the namespace is missing | Machine predates WMI-ACPI, or the interface is disabled in BIOS setup | Run `xps-helper diagnose-wmi` (or the GUI's **Diagnose WMI** button) and open an issue with the report |
| `Thermal profiles: This BIOS does not list ThermalManagement` | This model has no thermal-profile attribute at all | Not fixable in software. Charge control is unaffected. Confirmed on an XPS 13 7390 2-in-1, BIOS 1.35.0 |
| Writing a charge mode changes nothing, or reports a failure | Older builds sent `Custom:60-80` as one token, which this firmware rejects | Fixed in v0.2.1: Custom writes `CustomChargeStart`/`CustomChargeStop` and then the bare `Custom` token |
| A black console window flashes on every change | Up to v0.9.2 the privileged task ran `python.exe`, a console program | Fixed in v0.9.3. Re-register the task once with `xps-helper helper --install --force` |
| "password required" / status 3 | BIOS administrator password is set | Enter it in the GUI, or set `XPSHELPER_BIOS_PWD` |
| "The firmware reported X after we asked for Y" | The write was silently declined | Detach a Thunderbolt dock and retry |
| No temperature shown | The Intel DPTF class refuses unelevated reads, and it is not always populated | It needs elevation (the helper or an elevated launch). If `doctor` says the read was refused, that is access, not absence; if it reports the class empty, a reboot has restored it on this unit |
| No fan speed shown | No Dell Command \| Monitor installed | Optional. Manual fan control is impossible regardless |
| Tray icon missing | pystray/Pillow not installed | `pip install -e ".[gui]"`, or just use the window |

Logs: `%APPDATA%\xps-helper\xps-helper.log`, and stderr with `-v`.

---

## Development

```bash
python -m pytest          # the full test suite, no hardware required
```

The suite runs against the mock backend, canned Dell output, and a faked sysfs
tree, so it works on any OS — the canned payload shapes mirror what a real
XPS 13 7390 2-in-1 running BIOS 1.35.0 actually returns.

```
src/xpshelper/
  model.py          enums holding Dell's exact firmware tokens; threshold rules
  constants.py      WMI namespaces, attribute names, status codes, cctk paths
  service.py        persistence, write-with-verification, status assembly
  doctor.py         self-diagnosing capability report
  elevate.py        re-launching the app with administrator rights (Windows UAC)
  privileged.py     the no-prompt helper: registers a Scheduled Task and shuttles
                    one request at a time through it, with a cross-process lock
  elevated_run.py   the entry point the elevated child runs (JSON request in,
                    stdout/stderr/exit-code files out)
  thermal.py        Dell's non-BIOS-attribute thermal interface (capability probe;
                    write frame recovered from Dell's IL and verified on this unit)
  cli.py            argparse front end
  backends/
    wmi_bios.py     Windows: native WMI-ACPI BIOS attributes  <- primary
    linux_sysman.py Linux: kernel firmware-attributes sysfs   <- primary
    cctk.py         optional fallback via Dell Command | Configure
    composite.py    picks the first backend that can control
    wmi.py          telemetry: battery, temps, fans
    linux.py        telemetry: sysfs + psutil
    mock.py         simulated XPS 7390
  gui/
    app.py          the window: panels, click handling, poll/write arbitration
    widgets.py      G-Helper-style rounded cards, sliders, section headers
    theme.py        G-Helper's palette (dark/light) and design tokens
```

Everything hardware-specific sits behind the `ControlBackend` /
`TelemetryBackend` protocols, which is what makes it testable without a Dell.

`scripts/verify_hardware.ps1` is the opposite of those tests: it inspects the
real firmware and prints the raw values, so an assumption baked into the Python
can be corrected from evidence.

---

## Credits and license

The Windows WMI interface details, the Linux sysfs layout, and the attribute
token values come from Dell's documentation and from open-source projects. See
[CREDITS.md](CREDITS.md).

**GPL-3.0-or-later** — see [LICENSE](LICENSE).

Not affiliated with or endorsed by Dell. BIOS settings are changed through the
firmware's own documented interface. Use at your own risk.
