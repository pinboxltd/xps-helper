# XPS Helper — Dell feature parity: implementation assessment

**Status:** research only. Nothing was implemented, enabled or changed.
**Scope:** five Dell Power Manager features the app does not cover
(Battery Extender, Active Acoustics Controller, advanced charge schedule /
peak shift, battery health, alerts), plus a short list of other exposable settings.
**Machine:** Dell XPS 13 7390 2-in-1, BIOS 1.35.0, Windows 11.
**Dell software present:** Dell Command | Power Manager 3.9.0.11 components in
`C:\Program Files\Dell\CommandPowerManager` (service `Dell.CommandPowerManager.Service`
stopped/manual; `dcpm-notify` = `NotifyService.exe` stopped/manual) plus Store app
DellInc.DellPowerManager 3.14.40.0 (not inspected; the Program Files assemblies are
the only ones with readable IL here).
**Method:** IL disassembly (`ildis.exe`), .NET reflection, and **read-only** live
queries (registry, WMI/CIM, Dell's own read-only interop calls, raw ACPI-WMI `DoBFn`
reads through the privileged helper). No firmware write, no service start/stop, no
power-scheme change, no Battery Extender activation.

Every claim below is labelled:

* **PROVEN** — reproduced from IL/reflection output or a live read-only query.
* **INFERRED** — reasoned from Dell's own model or partial evidence; confirmation step given.
* **UNKNOWN** — cannot be established with the evidence available.

Line numbers in `src/xpshelper` are from the working tree at the time of writing
(version 0.8.0; other agents are editing it concurrently). Treat them as "where to look",
not as stable anchors.

---

## 0. Verdict and ranked shortlist

| # | Feature | Interface on this machine | Effort | Risk | Recommendation |
|---|---|---|---|---|---|
| 1 | Battery health / design capacity | **Yes** (firmware health read + SMBIOS type 22) | **S** | Low (read-only) | **Build first** — fixes a shipped gap |
| 2 | Peak Shift (read-only status) | **Yes** (proven, status 0) | **S** | Low | Build as a read-out; do not write yet |
| 3 | Battery Extender — subset (Reduce CPU, brightness, mute) | **Yes** for each sub-setting | **M** | Medium | Build second, clearly labelled; no radios |
| 4 | Advanced charge schedule (write) | Read path exists; write path needs SMBIOS token + config writes | **M/L** | Medium-high | Research more; do not ship yet |
| 5 | Active Acoustics Controller (AAC) | **No evidence of support**, and no managed writer ever exists | — | High if written | **Report unsupported**; never write the byte |
| 6 | Alerts / notifications | Background notification subsystem, not a settings surface | — | — | **Out of scope**; do not build |

**Highest-value next feature: battery health + design capacity (effort S).**
It is the only gap that can be closed completely, safely and cheaply, it fixes a
capability the README already advertises, and two independent sources agree on the
answer on this machine (firmware says 90 %, capacity ratio says 90.4 %). The
highest-value *Dell-parity* feature is Battery Extender, but see §1.6: its
"Reduce CPU power" component turns out to be the Quiet thermal mode we already
write, and the remaining toggles are intrusive with no measured benefit.

---

## 1. Battery Extender

### 1.1 What the settings are and where they live

**PROVEN** — registry (`HKLM\SOFTWARE\Dell\CommandPowerManager\BatteryExtender\<name>`),
each setting has `IsSelected` (REG_SZ) and, for sliders, `UserValue` (REG_SZ).
Observed on this machine:

| Setting | `IsSelected` | `UserValue` |
|---|---|---|
| ScreenBrightness | True | 20 |
| KeyboardIllumination | True | 0 |
| ReduceCPUPower | True | (absent → default 4) |
| MuteSound | True | (absent → default 1) |
| DisableBluetooth | True | (absent → default 1) |
| DisableWLAN | **False** | (absent → default 1) |
| DisableWWAN | True | (absent → default 1) |
| DisableWiGig | True | (absent → default 1) |

The defaults come from each setting class's constructor IL
(`BatteryExtenderSettingGeneric<T>` subclasses, `ObjLib.dll`): e.g.
`ReduceCPUPowerSetting::.ctor` stores `_defaultUserValue = 4`,
`ScreenBrightnessSetting` has a slider and stores the DC power-scheme value,
`MuteSoundSetting::.ctor` stores `_defaultUserValue = 1`.

**PROVEN** — the on/off lifecycle is `BatteryExtenderProvider`
(`ObjLib.dll`), not a driver:

* `TurnOnBatteryExtender` sets `IsActive = true`, then for each of the eight settings
  calls `CacheAndSetSystemValueIfIsSelected`, then
  `SetAndStartBatteryExtenderService`.
* `TurnOffBatteryExtender` calls `RestoreSystemValueIfIsSelected` for the same eight
  settings, in the same order, then `StopAndSetBatteryExtenderService`.
* `BatteryExtenderSettingGeneric<T>.CacheAndSetSystemValueIfIsSelected` is:
  `if (!GetIsSupported) return; if (!IsSelected) return; CacheSystemValue(); SetSystemValue(UserValue);`
  (IL: `get_IsSupported`; `get_IsSelected`; `CacheSystemValue`; `get_UserValue`;
  `SetSystemValue`). `RestoreSystemValueIfIsSelected` is the mirror image.
* `SetAndStartBatteryExtenderService` → `SystemInterop.ModifyBatteryExtenderService`:
  sets the **`dcpm-notify`** service start type to Automatic (registry `Start`
  under `HKLM\SYSTEM\CurrentControlSet\Services\dcpm-notify`), then starts it with
  argument `DCPMCall`. `StopAndSetBatteryExtenderService` stops it.
  **PROVEN** by IL (`DataAbstractor.ModifyBatteryExtenderService` uses the literal
  `"dcpm-notify"` and `ServiceController.Start("DCPMCall")`). On this machine the
  service exists (`ImagePath = NotifyService.exe`, `ObjectName = LocalSystem`,
  `Start = 3` manual, currently Stopped) — so the lifecycle is installable/runnable.
* On/off state is read through `SystemInterop.GetBatteryExtenderIsOn`
  → `DataAbstractor.GetBatteryExtenderIsOn` (registry-backed; the value is not under
  the key listed above, so it is stored elsewhere by the service — **UNKNOWN** exact
  value path, not needed for an implementation).
* `AllowBEonAC` is a registry-backed option: `SystemInterop.GetAllowBEonAC` reads a
  value described by Dell's own error string "allow battery extender on AC power",
  and `BatteryExtenderProvider` exposes `IsPowerAdapterConnected` / `AllowBEonAC`.

### 1.2 How each setting is actually applied (the important part)

All mechanism claims below are **PROVEN** from IL in `ObjLib.dll` / `SystemInterop.dll`.

| Setting | Mechanism | Evidence |
|---|---|---|
| **ScreenBrightness** | **Windows power scheme**, DC value only. `ScreenBrightnessManager` P/Invokes `PowerWriteDCValueIndex` / `PowerReadDCValueIndex` with subgroup `7516b95f-f776-4464-8c53-06167f40cc99` (SUB_VIDEO) and setting `aded5e82-b909-4619-9949-f5d71dac0bcb` (display brightness); caches the old DC index and the old active scheme GUID, restores both on turn-off. | `ScreenBrightnessSetting.GetSystemValue` calls `ScreenBrightnessManager.GetCurrentPowerActiveSchemeDCValue`; `SetSystemValueOutsideOfPreviewMode` calls `SetPowerSchemeDCValue`; `ApplyCachedSystemValueToCachedPowerScheme` restores. GUIDs read by reflection. Current machine DC/AC value = `0x64` (100 %). |
| **KeyboardIllumination** | **SMBIOS token write** on the open path (`AssertSmbiosToken`) with a 5-entry token table (levels 0/25/50/75/100); read via Dell DA class **4**, selector **11**, subcommand 1. | `KeyboardIlluminationSetting.SetSystemValue` → `SetKeyboardIllumination(code)`; IL of `SystemInterop.SetKeyboardIllumination` builds a 5×`UInt32` table via `RuntimeHelpers.InitializeArray` and calls `AssertSmbiosToken`. Live read: status 0, `CurrentMode = 1` (`AlwaysOff`), triggers 7. |
| **ReduceCPUPower** | **USTT thermal-mode write.** `ReduceCPUPowerSetting.SetSystemValue(int)` calls `SystemInterop.SetUsttInformation(value, default(Nullable<UInt32>))` — the *same* class 17/selector 19 write XPS Helper already implements. `GetSystemValue` reads `ThermalTables.CurrentThermalMode`; `CacheSystemValue` stores the old mode and turn-off restores it. Default user value is **4 = Quiet** (`ThermalTableModes.Quiet`). | Full IL of `GetIsSupported`, `GetSystemValue`, `SetSystemValue`, `GetUSTTInformation`, `.ctor` (quoted in §1.7). |
| **MuteSound** | **Windows Core Audio** (`IMMDeviceEnumerator` + `IAudioEndpointVolume.SetMute/GetMute`, multimedia role). Caches current mute state. | `MuteSoundSetting.GetSystemValue/SetSystemValue` call `AudioDeviceManager.GetVolumeMuteState/SetVolumeMuteState`; `SystemInterop.BatteryExtender.AudioDeviceManager` IL and COM interfaces. |
| **DisableBluetooth / WLAN / WWAN / WiGig** | Firmware **DA class 17, selector 11** write; `cbArg1` bytes = `[1, deviceId, disableFlag]` (deviceId 2=BT, 1=WLAN, 3=WWAN, 5=WiGig); read the same selector with `cbArg1 = 0`. | `Disable*Setting.SetSystemValue` → `SystemInterop.DisableWifiDevice(id, value)`; `GetSystemValue` → `GetWifiConfiguration`. Live read: status 0, info word `0x0001034D` = WLAN + Bluetooth installed, hardware switch on, no "disabled" bits; WiGig/WWAN not installed. **But see next row.** |
| ⚠ **The three/four radio toggles are dead in Dell's own 3.9 provider** | `DisableBluetoothSetting.GetIsSupported`, `DisableWLANSetting.GetIsSupported`, `DisableWWANSetting.GetIsSupported`, `DisableWiGigSetting.GetIsSupported` are all hard-coded `ldc.i4.0; ret` — **always false**. Because the apply path gates on `GetIsSupported`, Dell's own provider would **skip** them even though `IsSelected=True` in the registry. | IL of each `GetIsSupported` (all return constant 0). This is worth knowing before treating the registry `True` values as required parity. |

**Consequence for "Reduce CPU power":** it is **not** a separate processor power limit,
PL1/PL2/turbo setting or Windows power-scheme tweak. It is exactly the Quiet thermal
mode write (`cbArg2 = 4`, `aac = null`) that `xps-helper thermal quiet` already sends.
The existing review already established that the thermal modes produce **no measurable
CPU-throughput difference on this chassis** (paired ABBA test, 95 % CI −2.7…+3.2 %).
So Battery Extender's "Reduce CPU power" adds orchestration (write Quiet on battery,
restore on AC/off), not a new power-control primitive. This corrects the review
synthesis's framing of it as "a real CPU-power control that users of Dell's software
have and we do not" — on this machine it is the control we already have, under a
different label.

### 1.3 The "only works on battery" restriction

* **PROVEN:** there is an `AllowBEonAC` option (`SystemInterop.GetAllowBEonAC`,
  registry-backed, Dell's own error string "allow battery extender on AC power") and
  the provider exposes `IsPowerAdapterConnected`; the provider has
  `StartPowerStatusWatch` / `Watch_OnPowerStatusChanged`.
* **PROVEN:** the turn-on path we disassembled (`TurnOnOrOffBatteryExtenderMode`,
  `TurnOnOrOffBatteryExtenderWorker`, `TurnOnBatteryExtender`) contains **no explicit
  "on AC → refuse" branch**. The refusal/auto-off must therefore live in the UI
  (`BatteryExtenderUtil.exe`) or in the power-status watcher.
* **INFERRED:** the advertised rule is enforced by the watcher/UI, not by the setting
  apply code; `AllowBEonAC` overrides it.
  *What would confirm:* disassemble `BatteryExtenderProvider.Watch_OnPowerStatusChanged`
  and the `BatteryExtenderUtil` resource strings, or trace a real turn-on while on AC
  (not done: that would have activated Battery Extender, which this review forbids).

### 1.4 Does the interface exist on this machine?

Yes, for everything except the radio toggles being supported in Dell's own path:

* power-scheme brightness read/write: yes (`powercfg` current DC = 100, GUIDs exist).
* Core Audio endpoint mute: standard Windows component, present.
* keyboard illumination: read proven (DA 4/11 status 0); write path is a SMBIOS token
  write (the transport exists — `AssertSmbiosToken` is the same SMBIOS-token interface
  used for charge feature enabling; whether the specific token is accepted on this
  BIOS is **UNKNOWN** until tested, and testing is a firmware write).
* Reduce CPU: USTT read/write proven (current mode = Ultra = 8; writes accepted).
* radios: read proven, but Dell's provider marks them unsupported.

### 1.5 How XPS Helper would implement it (recommended shape)

Do **not** reuse Dell's service or registry. Implement a self-contained
"Battery Extender" mode:

1. Config file (toml/json) with the toggle set, defaulting to the safe subset.
2. `battery-extender on|off|status` CLI + GUI toggle. Refuse to turn on when on AC
   unless `--allow-ac` (mirrors `AllowBEonAC`), with a message quoting the reason.
3. On enable, snapshot current values and persist the snapshot **before** applying
   anything (crash-recovery file), then apply in a fixed order:
   * Reduce CPU → `thermal.set_thermal_mode("quiet")` (existing, read-back verified).
   * Brightness → set DC display brightness to the configured percentage via
     `PowerWriteDCValueIndex`, read back and remember the previous DC value.
   * Mute → Core Audio `SetMute(1)` and remember the previous state.
   * (Optional, later) keyboard illumination → SMBIOS token write; treat as a
     separate opt-in because it is a firmware write with no read-back contract.
4. On disable / AC plug-in / app exit, restore the snapshot; reconcile a stale
   snapshot at next start (offer "restore now / discard").
5. Do **not** disable radios and do **not** start/stop `dcpm-notify`.

A cheaper first step is Reduce-CPU-only: it is literally a preset that calls the
existing thermal write and restores the previous mode — **S** effort. The full safe
subset is **M**.

### 1.6 Risk and effort

* **Risk: medium** for the subset. Brightness 20 % and mute are immediately
  user-visible; Quiet has no measured CPU effect but may change fan behaviour; a
  crash can leave the machine dimmed/muted/Quiet until restored.
* **Risk: high** for radio disabling (write-only, disruptive, Dell's own path says
  unsupported) and for keyboard illumination (SMBIOS token write, unverified token on
  this BIOS). Do not ship either initially.
* **Effort:** S (Reduce CPU only) / M (brightness + mute + restore/watchdog) /
  L (full Dell-equivalent including service and radio toggles — not recommended).

### 1.7 Key IL evidence (ReduceCPUPowerSetting)

```text
===== ReduceCPUPowerSetting::SetSystemValue =====
  IL_0031: nop
  IL_0032: ldarg.0
  IL_0033: ldfld          _dcpmSysData
  IL_0038: ldarg.1
  IL_0039: ldloca.s       3 -> IL_003e
  IL_003b: initobj        TypeSpecification        // default(Nullable<UInt32>)
  IL_0041: ldloc.3
  IL_0042: callvirt       SystemInterop::SetUsttInformation   // <-- the USTT write
  ...
===== ReduceCPUPowerSetting::GetSystemValue =====
  IL_0034: call           GetUSTTInformation
  ...
  IL_003f: ldloc.3
  IL_0040: callvirt       ThermalTables::get_CurrentThermalMode
  IL_0045: stind.i4
===== ReduceCPUPowerSetting::.ctor =====
  IL_0008: ldc.i4.4        // SettingsType = ReduceCPUPower
  IL_0045: ldc.i4.1        // _defaultIsSelected = true
  IL_0046: ldc.i4.4        // _defaultUserValue = 4 = ThermalTableModes.Quiet
```

---

## 2. Active Acoustics Controller (AAC)

### 2.1 What Dell actually does

* **PROVEN:** `SystemInterop.SetUsttInformation(UInt32 newValue, Nullable<UInt32> AACvalue)`
  packs a non-null AAC into byte 1 of `cbArg2` (`cbArg2 = mode | (aac << 8)`, LE); a
  null AAC gives `cbArg2 = mode`. The existing review confirms this byte-for-byte
  (`docs/review/dell-reference.md` §2.1).
* **PROVEN:** every managed caller in the installation passes null — `PolicySetup.exe`
  (policy thermal), `ReduceCPUPowerSetting`, and `ThermalManagementProvider.SetThermalMode`
  has no caller at all. `get_AACMode`/`set_AACMode` are simulation-only
  (`AACModeOptions.NotSupported` on real hardware; setter returns without a BIOS call).
  `ThermalTables.Parse` never reads the AAC reply fields (offsets 25, 29, 30).
* **INFERRED (Dell's simulator, not firmware):** AAC is a per-thermal-mode bitmask
  (1=Optimized, 2=Cool, 4=Quiet, 8=Performance); `aac = 0` means "untouched", not
  "off". Real-hardware semantics are **UNKNOWN**.

### 2.2 Can it be reached on THIS machine? — read-only measurement

The one safe test the previous review recommended was performed: a raw USTT **read**
(no write) was sent through the elevated helper and the reply was dumped.

```
status_u32=0  cbRes2_u32=15  cbRes3_u32=8
bytes20_39 = 00 00 00 00  0F 00 00 00  08 00 00 00  00 00 00 00  00 00 00 00
              (cbRes1)     (offset24)   (offset28)   (offset32)
```

Interpreted with Dell's simulator layout (`docs/review/dell-reference.md` §4.3):

| Offset | Dell simulator field | Value on this machine |
|---|---|---|
| 20 | status | **0** (success) |
| 24 | supported thermal modes | `0x0F` (all four) |
| **25** | **supported AAC modes** | **0x00** |
| 28 | current thermal mode | `0x08` (Ultra) |
| **29** | **individual AAC config supported** | **0x00** |
| **30** | **current AAC mode** | **0x00** |
| 31 | fan failure mode | 0 |

**INFERRED:** all three AAC-bearing bytes are zero, i.e. the firmware reports no AAC
support. The byte meanings on real hardware come from Dell's *simulator*, not the ACPI
spec, so this is evidence, not proof. **What would confirm:** Dell's ACPI-WMI
programmer's reference or a live trace of Dell's own UI changing AAC (not possible:
the interactive UI is not installed here, and Dell's own hardware code never does it).

### 2.3 Recommendation

**Do not expose an AAC toggle and do not write unknown bytes to firmware.** The chain
of evidence is:

1. No managed Dell caller ever sends a non-zero AAC (PROVEN).
2. Dell's provider treats AAC as unsupported on real hardware (PROVEN, simulation-only).
3. The real firmware reply reports zero AAC support on this unit (measured, INFERRED
   layout).
4. The wire semantics of the byte are not documented outside the simulator (UNKNOWN).

A user-facing toggle would therefore be either a no-op or an unvalidated firmware
write with no way to read back or verify it — exactly the kind of guess this project is
trying not to ship. Report it as unsupported, with the reason.

* **Interface present:** no evidence; treat as **absent**.
* **Risk:** high if written (unknown fan/acoustic side effects, cannot verify).
* **Effort:** none to build; **S** to add a read-only diagnostic note to
  `capabilities`/`doctor` ("AAC: not supported by this unit — reply offsets 25/29/30
  are zero; Dell never writes it either").

---

## 3. Advanced charge schedule / peak shift

These are **two different Dell features**. The previous review grouped them; the
evidence separates them.

### 3.1 Advanced charge (per-day schedule)

**PROVEN** — Dell's model and interfaces (`ObjLib.dll` / `SmbLib.dll`):

* `AdvancedChargeProvider` exposes `Monday`…`Sunday` × `AdvancedChargeSetting`
  (`IsEnabled`, `StartOfDayTime`, `EndOfDayTime`) plus feature-enablement / DOW policy.
* The firmware payload is `AcpiWmi.AdvancedChargeMode` with per-day
  `BeginningOfDay` / `WorkPeriod`, in `DA_CALL_ADVANCED_CHARGE_CONFIGURATION`
  (`BSize`, `Version`, then 7 × [BoD, WorkPeriod, reserved1, reserved2]).
* **Read:** `SystemInterop.GetBatteryProperty(battery#)` sends class **8**, selector
  **18**, command **3**, `cbArg2 = 44` (offset of the output area),
  `ArgAttrib = 256` (`ARG_ATTRIB_CBARG2_ADDRESS_BYTE`), `BLength = 36`, and with
  `GetOutputBuffer(BLength)` pre-initialised to `BSize = BLength-4` followed by the
  repeating ASCII signature `"DSCI"` (IL of `SystemInterop.GetOutputBuffer`).
* **Write:** `SetBatteryAdvancedChargeMode(AdvancedChargeMode)` sends class **8**,
  selector **19**, command 0, `ChargeMode = 7 (AdvancedCharge)`, `cbArg3` = address of
  the config blob, `ArgAttrib = 0x10000`, `BLength = sizeof(config)` (IL quoted in
  `docs/review/dell-reference.md` §7.1).
* **Feature-enable** is separate: `EnableAdvancedChargingMode(bool)` writes **SMBIOS
  tokens 884 (off) / 885 (on)** via `AssertSmbiosToken` (PROVEN).

**Live status on this machine:**

* BIOS attribute `AdvBatteryChargeCfg = Disabled`, possible values `Disabled, Enabled`
  (from `hardware-verify.txt`; also confirmed present by the current capability probe).
* `BatteryProperty` read through Dell's own interop (with the component-service
  bypass — see §3.4) returned **`Error = NoError`**, `CurrentChargingMode = Custom`,
  `SupportsAdvancedChargingMode = True`, `SupportsCustomChargingMode = True`,
  `AllowableStart/Stop = 50/100`, `Granularity = 5`, `Location = Primary`, and a parsed
  `AdvancedChargeMode` with `Size = 32`, `Version = "01.00"`.
  So the **read interface is genuinely usable on this machine**.
* Our own from-scratch reconstruction of the frame returned `-6
  (InterfaceBufferTooSmall)` with a zeroed output area and `-1 (InterfaceError)` once
  the `"DSCI"` output area was supplied. **INFERRED:** the remaining mismatch is in how
  the property/advanced-charge frame is laid out by `MakeBiosCall` (the exact bytes Dell
  sends were not captured); this must be resolved before writing a reader from scratch.
  *What would confirm:* replicate `MakeBiosCall` byte-for-byte for class 8 (or capture
  the outgoing `BDat` buffer) and compare with the frame above.

### 3.2 Peak Shift (separate feature)

**PROVEN:** `SystemInterop.GetPeakShiftInformation` / `SetPeakShiftInformation` and
`AcpiWmi.PeakShift` (Version, `PeakShiftEnabled`, `BatteryThreshold`,
`LowerThreshold`, `UpperThreshold`, per-day `StartTime`/`EndTime`/`ChargeTime`).
Read frame: class **8**, selector **18**, `cbArg1 = 4`, `cbArg2 = 44`,
`ArgAttrib = 256`, `BLength = 36`, with the same `"DSCI"` output-buffer convention.

**Measured read-only on this machine (PROVEN):** status **0**; header reports
`Enabled = False`, `BatteryThreshold = 15`, `LowerThreshold = 15`,
`UpperThreshold = 100`; the returned config is `BSize = 32`, `Version = "01.00"`,
seven daily entries (start/end/charge bytes all `0x26`, i.e. a default/idle schedule).
So **Peak Shift is supported and readable on this machine**, and a read-only status
display is feasible today. Writing it would use `SetPeakShiftInformation` (class 8,
selector 19, `DA_CALL_PEAK_SHIFT_SET_HEADER`, not implemented in the app) — same
firmware-write risk class as charge modes, but with a known read-back, so it is
*tractable* later.

### 3.3 Our capability probe is wrong — this is a defect

`src/xpshelper/backends/wmi_bios.py:731-732`:

```python
adv = find_attribute(entries, (ADV_CHARGE_ATTRIBUTE,))
caps.supports_advanced_schedule = adv is not None
```

`src/xpshelper/cli.py:780` then prints `advanced schedule : yes`.

That is a **mislabel and an overstatement**:

1. `AdvBatteryChargeCfg` is only the **enable/disable token** (`Disabled, Enabled`); it
   says nothing about whether the per-day schedule can be read or written. The schedule
   data lives in the class-8 advanced-charge config, which the probe never touches.
2. The probe result is **not stable**: elevated it can say `yes`; unelevated the
   attributes are unreadable and the same machine prints `no` (observed: current tree
   printed `advanced schedule : no` unelevated, while `hardware-verify.txt` shows the
   attribute present when elevated). A capability that flips with elevation without
   saying so is misleading.
3. There is **no read or write path** in the code (no CLI command, no GUI control); the
   only users are `cli.py:780` and the backend flag. So "yes" advertises a capability
   the product does not have.
4. The presence of the attribute is **not sufficient** in general: an attribute may be
   present while the firmware property/schedule command is unsupported, and vice versa.
   Reporting `yes` from a weak proxy will eventually be wrong on some machine.

**Fix (S effort):** report two separate facts, or drop the claim:

* `advanced charge enable (`AdvBatteryChargeCfg`): present/enabled/disabled` — real and
  readable from the BIOS attribute; and
* `advanced charge schedule: not implemented` (until a read+write+read-back path exists),
  with `peak shift: supported, read-only` once a read-out is added.

At minimum, change `supports_advanced_schedule` to mean "the schedule interface has
been probed and a read/write path exists", not "an attribute exists", and make the CLI
say `advanced schedule : not implemented` on every machine until then.

### 3.4 Implementation sketch, risk, effort

* **Read-only status (advanced charge + peak shift):** feasible; peak shift read is
  proven end-to-end today. Effort **S/M** (one DA frame builder + parsers; must be
  serialised through the helper because `BFn` needs elevation). Risk **low**.
* **Write (advanced charge enable):** requires SMBIOS token writes 884/885 plus a
  class-8 config write, plus policy/registry bookkeeping. SMBIOS token writes are a
  different, riskier transport than anything the app currently exposes, and there is no
  existing safety harness for them. Effort **M/L**; risk **medium-high** (wrong token
  write / interrupted write on firmware state).
* **Write (peak shift):** class-8 config write with a read-back path; tractable but
  still a firmware write and needs the same verification discipline. Effort **M**.
* **Recommendation:** do not ship scheduling writes yet. First land the read-out
  (peak shift + advanced charge status) and the capability-reporting fix; then, only if
  the lead wants scheduling, build the read-back-verified config writer behind an
  explicit experimental flag.

---

## 4. Battery health / extended battery care

### 4.1 Why our health reads null

`src/xpshelper/backends/wmi.py:204-215` computes
`health = full / design * 100`, taking `full` from
`root\wmi :: BatteryFullChargedCapacity` and `design` from
`root\wmi :: BatteryStaticData.DesignedCapacity`. On this machine:

* `BatteryFullChargedCapacity` → `FullChargedCapacity = 45167` (PROVEN, live).
* `BatteryStaticData` → **WMI "Generic failure"** (class not usable on this machine,
  even elevated) → `design` is null → `health_percent: null` (matches the review).
* `Win32_Battery.DesignCapacity` / `FullChargeCapacity` are also empty (PROVEN).

So the **health formula is right; the design-capacity source is wrong for this model**.

### 4.2 What Dell reads

**PROVEN** — two independent Dell paths, both verified read-only on this machine:

1. **Firmware battery health** — `SystemInterop.GetBatteryHealthInformation(battery#)`
   sends class **8**, selector = battery number (1), and parses the 44-byte
   `DA_CALL_BATTERY_INFORMATION_HEADER`: `cbRes1` status @20, `BatteryStatus` @24,
   `ACLineStatus` @25, `Options` @26, `PermanentFailure` @27,
   `ChargeRemaining %` @28, `BatteryFlag` @29, `HealthInformation` @30,
   `HealthPercent` @31 (offsets from the struct fields and `BatteryHealth.Parse` IL).
   Direct read-only call on this machine returned status 0 with
   `charge ≈ 87 %`, `HealthInformation = 3 (Normal)`, **`HealthAsPercentage = 90`**.
   Calling Dell's own method returned `NoError`, `HealthPct = 90`, `HealthInfo = Normal`.
2. **SMBIOS type 22 (Portable Battery)** — Dell parses it in
   `SmbLib.SmbiosTables.SmbiosTablePortableBattery`
   (`DesignCapacity`, `DesignVoltage`, `DesignCapacityMultiplier`, plus manufacturer,
   serial, manufacture date, chemistry, PPID). Live parse of
   `root\wmi :: MSSmBios_RawSMBiosTables` (readable **unelevated**) on this machine:
   `DesignCapacity = 4998`, `DesignVoltage = 7600 mV`, `DesignCapacityMultiplier = 10`
   → design capacity **49 980 mWh**; with `FullChargedCapacity = 45 167 mWh` that is
   **90.4 % health**, matching the firmware's 90 %. (Multiplier semantics per SMBIOS:
   design capacity = `DesignCapacity × DesignCapacityMultiplier` in mWh here; the
   ratio check confirms the interpretation.)

### 4.3 How XPS Helper would implement it

* Parse SMBIOS type 22 with Dell's own parser (the capability-probe PowerShell already
  loads `SmbLib.dll` and `SmbiosTableParser`): design capacity + manufacturer/serial/
  PPID/chemistry/manufacture date. This works **unelevated**.
* When elevated/helper is available, read firmware health directly (class 8, selector
  battery number) for `HealthAsPercentage`, `BatteryStatus`, `ACLineStatus`,
  `HealthInformation` — the authoritative Dell number.
* `status`/GUI/JSON: `design_capacity_mwh`, `health_percent`, and a `health_source`
  field (`firmware` / `capacity-ratio`), never silently mixing the two.
* Keep the existing `FullChargedCapacity` fallback for full capacity.
* "Extended battery care" as a feature is already covered by charge modes
  (`Primarily AC Use` / `Custom` thresholds); the health display is the missing part.
  Do not invent cycle count: SMBIOS type 22 on this machine does not expose one and
  neither does the installed Dell App's battery info.

* **Interface present:** yes (firmware health read works; SMBIOS type 22 works).
* **Risk:** **low** — read-only.
* **Effort:** **S** (SMBIOS parser + status field wiring + GUI label; optional firmware
  health behind elevation).

This also makes the README/product-review claim true again: on this machine the app
*says* it reports health but currently cannot.

---

## 5. Alerts / notifications

**What Dell has (PROVEN from `Alerts.dll`/`ObjLib.dll` reflection):**

* `AlertsProvider` with `IsAlertOn`, `GetAlertUserSetting`, `SetAlertUserSetting`,
  `GetAlertPolicySetting`, `IsAlertReadOnly`, `CheckIfAlertNeedsToBeDisplayed`,
  `RestoreDefaultAlertSetting`.
* Per-user settings under `HKCU\Software\Dell\CommandPowerManager\Alerts\<name>`;
  policy groups under `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\`:
  `AdapterAlertsGroup`, `BatteryAlertsGroup`, `DockAlertsGroup`, `ThermalAlertsGroup`,
  `OtherAlertsGroup`.
* `AlertType` has 54 members covering adapter/charging, battery health, dock/firmware/
  USB-C/Thunderbolt, fan failures, turbo mode, etc.
* The delivery component is `dcpm-notify` (`NotifyService.exe`, LocalSystem), the same
  service Battery Extender starts.

**On this machine:** no policy groups are set; HKCU contains only UI expander state
(`HKCU\Software\Dell\CommandPowerManager\UI\Alerts\Expand*`); `dcpm-notify` is stopped.

**Honest answer: this is out of scope for a settings tool.** It is an event-driven
notification subsystem: a LocalSystem service watching battery/adapter/dock/WMI events
and raising tray notifications, gated by per-user and policy settings. Reimplementing
it means a resident service, hardware event subscriptions, dock-firmware messaging and
a notification policy editor — a product area in its own right, not a setting. XPS
Helper's tray notifications after a charge write are a different, much smaller feature.
**Recommendation: do not build.** Optionally document one sentence in the README that
alerts are intentionally out of scope (if the lead wants parity messaging to be
complete).

---

## 6. Other Dell settings that could realistically be exposed

Ranked by value/effort on this machine:

1. **Battery detail block** — from SMBIOS type 22 (unelevated): manufacturer, serial
   number, piece-part number, chemistry, manufacture date, design voltage, design
   capacity. Cheap, read-only, closes the "system/battery information is thin" gap.
2. **Firmware health/status** — health %, battery status, AC line status, charge time
   remaining (class 8 selector battery#; elevated). Same work as §4.
3. **Peak Shift status read-out** — proven read; show enabled/thresholds/daily windows
   even if writing stays disabled.
4. **Charge capability limits** — firmware reports allowable custom range
   `50..100` with granularity `5` (`BatteryProperty`); use it to validate/annotate the
   custom-threshold UI instead of hardcoded rules.
5. **Keyboard backlight level** — read is proven (`AlwaysOff` now); a standalone
   brightness slider is possible via the SMBIOS token write, but it is a firmware write
   with unverified tokens on this BIOS — medium risk, defer.
6. **Fan-failure status** — USTT reply offset 31 (`FanFailureModes`) is already parsed
   by `thermal.py`; surface it in status/doctor. Trivial, read-only.
7. **Battery Extender "allow on AC"** — only meaningful if Battery Extender is built.
8. **Not recommended:** legacy SMBIOS-token hardware toggles exposed by
   `SystemInterop` (`EnableCamera`, `EnableMicrophone`, `EnableAmbientLightSensor`,
   `EnableESataPorts`, `EnableSwitchableGraphics`, `UseOneProcessorCore`, …). They are
   old-platform features, not part of the modern Power Manager UX, and are raw firmware
   writes with no read-back contract. Stay away.

---

## 7. Capability-reporting defects found

| # | Defect | Evidence | Severity | Fix |
|---|---|---|---|---|
| D1 | **"advanced schedule: yes" is a false capability claim.** The probe equates presence of the `AdvBatteryChargeCfg` BIOS attribute (an enable/disable token) with schedule support; there is no schedule read/write path, and the report flips between `yes` and `no` with elevation. | `backends/wmi_bios.py:731-732`, `cli.py:780`; `AdvBatteryChargeCfg` possible values `Disabled, Enabled`; current unelevated run prints `no` while elevated attribute is present. | P1 (misleading capability) | Reword to `advanced charge enable: …` + `advanced schedule: not implemented`; only claim what a code path can do. |
| D2 | **Battery health is advertised but reported null on this machine.** The app reads `BatteryStaticData.DesignedCapacity`, which is unusable here; health could be obtained from SMBIOS type 22 + `FullChargedCapacity` (90.4 %) and firmware (90 %). | `backends/wmi.py:204-215`; live `BatteryStaticData` "Generic failure"; `FullChargedCapacity = 45167`; SMBIOS type 22 design capacity 49 980 mWh. | P2 (feature gap / README overclaim, already flagged in product review) | Implement §4; S effort. |
| D3 | **Battery Extender registry state is misleading.** `IsSelected=True` for Bluetooth/WWAN/WiGig does not mean Dell applies them: their `GetIsSupported` overrides return constant `false` in the installed 3.9 provider, so Dell's own apply path skips them. Any future implementation must not treat the registry as a requirements list. | IL of `DisableBluetoothSetting/WLAN/WWAN/WiGig.GetIsSupported` (`ldc.i4.0; ret`). | P2 (research note; prevents wrong scope) | Document in this plan; if BE is built, exclude radios deliberately. |
| D4 | (Context, not new) The 0.7.4 review already found the thermal-effect claims and the "~11 W" text; §1.2 adds that "Reduce CPU power" is the Quiet mode write, so Battery Extender does not provide a second CPU-power mechanism. | IL above + `docs/review/REVIEW-SUMMARY.md`. | — | Do not market BE as a new CPU cap. |

---

## 8. Recommended order of work

1. **Battery health + design capacity (S, low risk)** — SMBIOS type 22 + firmware health
   read; surface in `status`/GUI/JSON; fixes D2.
2. **Fix the advanced-schedule capability claim (S, low risk)** — D1; no new feature.
3. **Peak Shift / advanced-charge read-only status (S/M, low risk)** — proven read paths;
   show values, keep writing disabled/experimental.
4. **Battery Extender, safe subset (M, medium risk)** — Reduce CPU (reuse thermal write),
   DC brightness, mute; snapshot/restore + crash recovery; **no radios, no Dell service**.
   Label the CPU part honestly: it is the Quiet thermal mode, already available.
5. **Advanced charge / peak shift writing (M/L, medium-high risk)** — only after the class-8
   frame is byte-for-byte validated against Dell's `MakeBiosCall` and a read-back/restore
   design exists. SMBIOS tokens 884/885 are a new risk class; prototype behind a flag.
6. **AAC** — report unsupported (§2); do not build; never write unknown bytes.
7. **Alerts** — out of scope; do not build.

---

## Appendix A — evidence commands (all read-only) and raw results

```powershell
# Battery Extender registry (read-only)
reg query "HKLM\SOFTWARE\Dell\CommandPowerManager\BatteryExtender" /s
# -> IsSelected/UserValue per setting, as tabulated in §1.1

# Service used by the Battery Extender lifecycle
reg query "HKLM\SYSTEM\CurrentControlSet\Services\dcpm-notify"
# -> ImagePath NotifyService.exe, ObjectName LocalSystem, Start 0x3 (manual), currently Stopped

# IL evidence (disassembler)
$dis = 'C:\Users\Stark-Laptop\AppData\Local\Temp\xpshlp-dis\bin\Debug\net7.0\ildis.exe'
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' ReduceCPUPowerSetting SetSystemValue
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' BatteryExtenderProvider TurnOnBatteryExtender
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' ScreenBrightnessSetting SetSystemValueOutsideOfPreviewMode
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' 'DisableWLANSetting' GetIsSupported
& $dis 'C:\Program Files\Dell\CommandPowerManager\SystemInterop.dll' SystemInterop GetKeyboardIlluminationCurrentState
& $dis 'C:\Program Files\Dell\CommandPowerManager\SystemInterop.dll' SystemInterop GetBatteryProperty
& $dis 'C:\Program Files\Dell\CommandPowerManager\SystemInterop.dll' SystemInterop GetBatteryHealthInformation
& $dis 'C:\Program Files\Dell\CommandPowerManager\SmbLib.dll' BatteryHealth Parse
& $dis 'C:\Program Files\Dell\CommandPowerManager\SmbLib.dll' PeakShift Parse

# Raw USTT read (elevated helper; read-only) — AAC evidence and mode state
#   class 17, selector 19, cbArg1=0, cbRes1=0xFFFFFFFD, buffer 32768
#   reply bytes 20..39: 00 00 00 00 0F 00 00 00 08 00 00 00 00 00 00 00 00 00 00 00

# Battery telemetry (unelevated, read-only)
Get-CimInstance -Namespace root/wmi -ClassName BatteryFullChargedCapacity   # 45167
Get-CimInstance -ClassName Win32_Battery                                    # 86 %, no design capacity
# SMBIOS type 22 from root/wmi MSSmBios_RawSMBiosTables:
#   handle 5632, DesignCapacity=4998, DesignVoltage=7600, DesignCapacityMultiplier=10
#   -> 49 980 mWh design; 45167/49980 = 90.4 %

# Dell interop reads (elevated helper; read-only; _useService=false to use the
# MSSmBios/WMI raw-SMBIOS path, because the ComponentService path fails to
# initialise SMBIOS tables in this stand-alone context):
#   GetBatteryHealthInformation(1)  -> NoError, HealthPct=90, HealthInfo=Normal
#   GetBatteryProperty(1)           -> NoError, AdvancedChargeMode.Size=32, Version=01.00,
#                                      SupportsAdvancedChargingMode=True, limits 50/100/5
#   GetPeakShiftInformation()       -> NoError, Enabled=False, thresholds 15/15/100

# Peak shift direct read (read-only; class 8 sel 18 cbArg1=4, output buffer BSize/"DSCI")
#   status=0, config BSize=32, Version=01.00, seven daily entries 0x26,0x26,0x26,0x00
```

## Appendix B — inference register (what is proven vs not)

| Claim | Status | Confirmation needed |
|---|---|---|
| Reduce CPU power = USTT write of mode 4 (Quiet), cached/restored | PROVEN (IL) | none |
| Screen brightness = Windows power-scheme DC index; DC currently 100 % | PROVEN (IL + `powercfg`) | none |
| Keyboard illumination = SMBIOS token write; read works; current mode AlwaysOff | Read PROVEN; write INFERRED from IL | live token write test (a firmware write; not done) |
| Radio disable = DA 17/11 write, but Dell's settings are hard-coded unsupported | PROVEN (IL) | none |
| Battery Extender "only on battery" is enforced outside the provider turn-on path | INFERRED | disassemble `Watch_OnPowerStatusChanged` / UI resources, or trace a live turn-on |
| AAC is unsupported on this unit | INFERRED from simulator layout + measured zero bytes | Dell ACPI-WMI spec / live trace |
| Advanced charge read interface works on this machine | PROVEN via Dell's own interop read (NoError) | exact frame capture for a from-scratch reader |
| Peak shift read interface works | PROVEN (status 0, decoded config) | none for reading; write not tested |
| Battery health 90 %, design 49 980 mWh | PROVEN (two independent sources agree) | none |
| Alerts are a service/event subsystem, not a setting | PROVEN (IL/reflection) | none |

*No firmware settings were written, no Battery Extender was enabled, no power scheme was
changed, and no service was started or stopped during this research. All live queries
were reads; the machine state observed was left untouched (thermal Ultra, charge Custom,
battery ~86 %, AC connected, health 90 %).*
