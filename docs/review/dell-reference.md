# Dell reference behaviour: what `SetThermalMode` really does end-to-end

Audit of **Dell Command | Power Manager 3.9.0.11** on the real XPS 13 7390 2-in-1,
read from Dell's own .NET assemblies. Companion document for the review of
`xps-helper`'s USTT thermal write.

* Assemblies analysed (all `Version=3.9.0.11`):
  `ObjLib.dll`, `SystemInterop.dll`, `SmbLib.dll`, `Utilities.dll`, `Alerts.dll`,
  `ComponentService.dll`, `PolicySetup.exe`, `NotifyService.exe`,
  `BatteryExtenderUtil.exe` from `C:\Program Files\Dell\CommandPowerManager`.
* Method: IL disassembly with `ildis.exe` plus .NET reflection
  (`Assembly.Load(File.ReadAllBytes(...))` → `GetTypes/GetMembers/GetValue`).
* **Read-only analysis.** Nothing was written, no firmware call was made, no machine
  setting was changed.

Every claim below is labelled:

* **PROVEN** – taken directly from IL or reflection output reproduced here.
* **INFERRED** – taken from Dell's own *simulation model* of the BIOS interface
  (`SmbLib` `Simulation.Bios.BiosSimulation`). This is Dell's model of the firmware,
  not the firmware itself.
* **UNKNOWN** – cannot be established from the assemblies.

---

## 0. The one-paragraph answer (for the aac question)

`aac` is `AACvalue`, an optional `Nullable<UInt32>` on
`SystemInterop.SetUsttInformation(UInt32 newValue, Nullable<UInt32> AACvalue)`
(**PROVEN**). "AAC" is Dell's **Active Acoustic Control** and the value is a
*thermal-mode bitmask* (which of Balanced/Cool/Quiet/Ultra get AAC enabled)
(**INFERRED** from Dell's BIOS simulation). When `AACvalue` is absent Dell packs
`cbArg2 = mode` (upper three bytes zero); when present it packs
`cbArg2 = mode | (aac << 8)`. **In this installation no code ever passes a non-null
AAC to a USTT write** — the only real-hardware writer, `PolicySetup.exe`, passes
`default(Nullable<UInt32>)` (**PROVEN**), and the provider's `get_AACMode()` returns
`NotSupported` outside simulation mode (**PROVEN**). Therefore our frame (mode in
`cbArg2`, `aac` omitted) is **byte-for-byte identical to Dell's own write**, and the
missing `aac` cannot explain "succeeds but no effect" **relative to Dell**. It is
still possible in principle that *firmware* wants AAC on some model, but that is not
observable in managed code and Dell's own tool would fail there too (**UNKNOWN**).

---

## 1. Where the code lives (assembly / type map)

| Assembly | Relevant types | Role |
|---|---|---|
| `ObjLib.dll` | `Dell.CommandPowerManager.Objects.ThermalManagementProvider` | The thermal API object Dell's UI/tools call |
| `ObjLib.dll` | `Dell.CommandPowerManager.Objects.ThermalModes`, `AACModeOptions` | Surface-facing enums |
| `SystemInterop.dll` | `...SystemCalls.SystemInterop` | Builds the DA command, calls the BIOS |
| `SmbLib.dll` | `...AcpiWmi.ThermalTables`, `ThermalTableModes`, `FanFailureModes`, `ErrorEnum`, `DA_CALL_STANDARD_INTERFACE`, `...Wmi.WmiDescriptor`, `...DataAbstraction.DataAbstractor` | Wire structs, response parser, WMI transport |
| `SmbLib.dll` | `...Simulation.Bios.BiosSimulation`, `SystemThermalManagement` | Dell's *simulator* of the same BIOS interface |
| `Alerts.dll` / `ObjLib.dll` | `Dell.CommandPowerManager.Common.RegistryPath+Policy` | Policy registry paths |
| `PolicySetup.exe` | `...Tools.PolicySetup.App.ProcessThermalManagementPolicies` | **The only caller that writes the thermal mode in this install** |
| `NotifyService.exe`, `BatteryExtenderUtil.exe`, `Clarity.dll` | – | No thermal-USTT code at all (verified: `SetThermalMode`/`SetUsttInformation`/`AAC` occurrences = none in IL) |

Reflection on `Clarity.dll` shows it is a generic WPF control library
(`Dell.Clarity.Controls.*`); there is no interactive Power Manager UI in this
installation. The thermal reference writer is the policy tool (`PolicySetup.exe`)
and the exported `ObjLib` object.

Exact signatures (**PROVEN**, reflection):

```
Dell.CommandPowerManager.Objects.ThermalManagementProvider::SetThermalMode
    Void SetThermalMode(Dell.CommandPowerManager.Objects.ThermalModes,
                        System.Nullable`1[System.UInt32])

Dell.CommandPowerManager.SystemCalls.SystemInterop::SetUsttInformation
    Dell.CommandPowerManager.AcpiWmi.ErrorEnum
    SetUsttInformation(UInt32 newValue, System.Nullable`1[System.UInt32] AACvalue)
      param newValue : System.UInt32
      param AACvalue : System.Nullable`1[System.UInt32]
```

`ThermalModes` and `AcpiWmi.ThermalTableModes` are `[Flags]` enums with underlying
type `UInt32` (reflection: `FlagsAttribute=True underlying=UInt32`), hence the
`UInt32` first parameter.

---

## 2. Q1 — What exactly is `aac`?

### 2.1 Type and wire packing (PROVEN)

IL of `SystemInterop.SetUsttInformation` (complete, from `ildis.exe
SystemInterop.dll SystemInterop SetUsttInformation`):

```
IL_0028: ldloca.s       1 -> IL_002b
IL_002a: ldc.i4.s       -3
IL_002c: stfld          DA_CALL_STANDARD_INTERFACE::cbRes1
IL_0031: ldloca.s       1 -> IL_0034
IL_0033: ldc.i4.1
IL_0034: stfld          DA_CALL_STANDARD_INTERFACE::cbArg1      // 1 = write
IL_0039: ldarga.s       2 -> IL_003d
IL_003b: call           ?::get_HasValue
IL_0040: brtrue.s       10 -> IL_004c
IL_0042: ldloca.s       1 -> IL_0045
IL_0044: ldarg.1
IL_0045: stfld          DA_CALL_STANDARD_INTERFACE::cbArg2      // aac == null: cbArg2 = mode
IL_004a: br.s           39 -> IL_0073
IL_004c: ldc.i4.4
IL_004d: newarr         Byte
IL_0052: dup
IL_0053: ldc.i4.0
IL_0054: ldarg.1
IL_0055: conv.u1
IL_0056: stelem.i1                                              // byte0 = (byte)mode
IL_0057: dup
IL_0058: ldc.i4.1
IL_0059: ldarga.s       2 -> IL_005d
IL_005b: call           ?::get_Value
IL_0060: conv.u1
IL_0061: stelem.i1                                              // byte1 = (byte)aac.Value
IL_0062: stloc.s        4 -> IL_0068
IL_0064: ldloca.s       1 -> IL_0067
IL_0066: ldloc.s        4 -> IL_006c
IL_0068: ldc.i4.0
IL_0069: call           BitConverter::ToInt32
IL_006e: stfld          DA_CALL_STANDARD_INTERFACE::cbArg2
IL_0073: ldarg.0
IL_0074: call           get_InterfaceBufferSize
IL_0079: newarr         Byte
IL_007e: stloc.2
...
IL_0092: ldarg.0
IL_0093: ldloca.s       2 -> IL_0097
IL_0095: call           MakeBiosCall
IL_009a: ldloc.2
IL_009b: ldc.i4.0
IL_009c: call           <generic method>                        // bytes -> DA_CALL_STANDARD_INTERFACE
IL_00a1: stloc.1
IL_00a2: ldloc.1
IL_00a3: ldfld          DA_CALL_STANDARD_INTERFACE::cbRes1
IL_00a8: brfalse.s      39 -> IL_00d1
IL_00aa: ldloc.1
IL_00ab: ldfld          DA_CALL_STANDARD_INTERFACE::cbRes1
IL_00b0: stloc.0                                                // return cbRes1
IL_00b1: ldstr          "Error setting USTT information ({0})"
```

So (PROVEN):

* `aac == null` → `cbArg2 = (UInt32)mode` — bytes `[mode, 0, 0, 0]`.
* `aac == 0` (non-null) → bytes `[mode, 0, 0, 0]` — **identical wire bytes** to null.
* `aac == n` → bytes `[mode, n, 0, 0]` (little-endian `cbArg2 = mode | n<<8`).
* Return value = `cbRes1`; `0` = success, anything else = error code.
* A write does **not** parse the reply as a `ThermalTables`; only `cbRes1` is read.

Consequence for the review: `None` and `Some(0)` are indistinguishable on the wire;
the only thing that could matter is a **non-zero** `aac`. Our implementation's
`build_ustt_request(..., aac=None)` accepts the parameter but never writes it into
the frame (`src/xpshelper/thermal.py`, frame is `Word,Word,I...` with `mode_index`
at `cbArg2`), which matches Dell's null-`aac` path exactly.

### 2.2 What AAC means (PROVEN naming, INFERRED bitmask semantics)

PROVEN — the name is expanded by the same assemblies:

* `ObjLib` `Dell.CommandPowerManager.Objects.Simulation.ThermalManagementConfig` has
  `Int32 <ActiveAcousticControl>k__BackingField`, property
  `get_ActiveAcousticControlCode()` returning `AACModeOptions`, and
  `set_ActiveAcousticControlCode(AACModeOptions)`.
* `ThermalManagementProvider.get_AACMode()` returns `get_ActiveAcousticControlCode()`
  (**PROVEN** by IL: same call chain).
* `RegistryPath+Policy+ThermalManagementSetting` enum:
  `Disabled = 0, Mode = 1, ActiveAcousticControl = 2` (**PROVEN**).
* `SmbLib` `Simulation.Bios.SystemThermalManagement` has `AAC_Optimized`,
  `AAC_Cool`, `AAC_Quiet`, `AAC_Performance`, `AAC_*_Enabled`,
  `SupportedAACModes`, `IndividualAACModeConfigurationSupported`.

So **AAC = Active Acoustic Control** (a per-mode acoustic/fan-noise configuration,
not the thermal mode itself).

INFERRED — what the byte means. Dell's own BIOS simulator decodes `cbArg2` as
`byte0 = mode`, `byte1 = aac`, and treats the aac byte as a **`ThermalMode` bitmask**
(`SmbLib`, `BiosSimulation.SetThermalMode`):

```
IL_0011: ldloc.0
IL_0012: ldfld          cbArg2
IL_0017: call           BitConverter::GetBytes
IL_001c: dup
IL_001d: ldc.i4.0
IL_001e: ldelem.u1
IL_001f: stloc.1                       // loc1 = cbArg2 byte0 = requested mode
IL_0020: ldc.i4.1
IL_0021: ldelem.u1
IL_0022: stloc.2                       // loc2 = cbArg2 byte1 = requested aac mask
...
IL_0035: ldarg.0
IL_0036: ldfld          _biosSimulationData
IL_003b: ldfld          SystemThermalManagementConfig
IL_0040: callvirt       get_SupportedThermalModes
IL_0045: box            Simulation.Bios.ThermalMode
IL_004a: ldloc.1
IL_004b: box            Simulation.Bios.ThermalMode
IL_0050: call           Enum::HasFlag
IL_0055: brfalse.s      17 -> IL_0068
IL_0057: ... CurrentThermalMode = loc1        // apply the mode
IL_0068: ...
IL_0073: callvirt       get_SupportedAACModes
IL_0078: box            Simulation.Bios.ThermalMode
IL_007d: ldloc.2
IL_007e: box            Simulation.Bios.ThermalMode
IL_0083: call           Enum::HasFlag
IL_0088: brfalse.s      88 -> IL_00e2
IL_008a: ... set_AAC_Cool_Enabled(    (loc2 & 2) > 0 )
IL_00a0: ... set_AAC_Optimized_Enabled( (loc2 & 1) > 0 )
IL_00b6: ... set_AAC_Performance_Enabled( (loc2 & 8) > 0 )
IL_00cc: ... set_AAC_Quiet_Enabled(   (loc2 & 4) > 0 )
IL_00ef: ldarg.0
IL_00f0: call           UpdateBiosDataFile
```

Interpretation: aac is *the set of thermal modes for which Active Acoustic Control
should be enabled* (bit 1 = Optimized/Balanced, 2 = Cool, 4 = Quiet, 8 = Performance).
`aac = 0` is not a valid member of the "supported AAC modes" mask, so **null/0 means
"AAC untouched", not "AAC off for everything"** — per Dell's model.

**UNKNOWN:** whether the real XPS 13 7390 BIOS interprets byte 1 exactly this way.
The simulation is Dell's model, not the ACPI-WMI firmware; confirming it needs the
Dell programmer's reference or live tracing.

### 2.3 Where does `ThermalManagementProvider.GetUSTTInformation` get AAC from?

**Nowhere — it does not.** (PROVEN)

`GetUSTTInformation` reads a `ThermalTables` and stores it in `_thermalTables`:

```
IL_0000: newobj         SystemInterop::.ctor
IL_0005: stloc.0
IL_0006: ldarg.0
IL_0007: ldloc.0
IL_0008: callvirt       SystemInterop::GetUsttInformation
IL_000d: stfld          _thermalTables
```

`SystemInterop.GetUsttInformation` builds a read (`Class=17, Selector=19,
cbArg1=0, cbRes1=-3, cbArg2=0`), makes the BIOS call and returns
`new ThermalTables(replyBuffer)` (**PROVEN**, IL at `SystemInterop.GetUsttInformation`
IL_0000..IL_0075).

`ThermalTables.Parse` never touches the AAC fields — see §4.3; they keep their
constructor defaults (`AACSupported=false`, `AACSupportedThermalModes=None`,
`AACUSTTSpecificThermalModes=None`, `AACGlobalEnabled=null`, `isAACGlobal=null`;
**PROVEN** by reflection over a fresh `new ThermalTables()`).

Therefore, for real hardware in 3.9.0.11:
`get_AACSupportedThermalModes()` is always `0`, and `get_AACMode()` is always
`NotSupported` — because `get_AACMode` only implements the simulation branch
(**PROVEN**, complete IL):

```
===== ThermalManagementProvider::get_AACMode =====
  IL_0000: ldc.i4.0                         // return value = AACModeOptions.NotSupported
  IL_0001: stloc.0
  IL_0002: ldarg.0
  IL_0003: call           get_SimMode
  IL_0008: brfalse.s      46 -> IL_0038    // NOT simulation -> return 0
  IL_000a: ... sim config: _simCfgData.ThermalManagement.get_ActiveAcousticControlCode()
  IL_0038: ldloc.0
  IL_0039: ret
```

The setter is equally simulation-only (complete IL: outside simulation it falls
through to plain `ret` with no BIOS call):

```
===== ThermalManagementProvider::set_AACMode =====
  IL_0000: ldarg.0
  IL_0001: call           get_SimMode
  IL_0006: brfalse.s      68 -> IL_004c    // NOT simulation -> IL_004c: ret (no-op)
  IL_0008: ... _simCfgData.ThermalManagement.set_ActiveAcousticControlCode(arg1); SaveToFile
  IL_004c: ret
```

### 2.4 Who passes a non-null AAC? (PROVEN: nobody)

I disassembled every managed Dell assembly here and grepped the full IL for
`SetThermalMode` / `SetUsttInformation`. Complete caller inventory:

| Caller (type::method) | Call | `aac` value |
|---|---|---|
| `PolicySetup.App::ProcessThermalManagementPolicies` (IL_003f..IL_004a) | `ThermalManagementProvider::SetThermalMode(policyValue, default(Nullable<UInt32>))` | **null** |
| `PolicySetup.App::ProcessThermalManagementPolicies` (IL_00bf..IL_00cb) | `ThermalManagementProvider::SetThermalMode(Optimized=1, default(Nullable<UInt32>))` | **null** |
| `ObjLib Objects.ReduceCPUPowerSetting::SetSystemValue` (IL_0032..IL_0042) | `SystemInterop::SetUsttInformation(value, default(Nullable<UInt32>))` — direct, bypasses the provider | **null** |
| `ThermalManagementProvider::SetThermalMode` itself | forwards `arg2` | whatever caller gave |

Relevant PolicySetup IL (first call site, complete method quoted in §6.1):

```
IL_003f: ldloc.0
IL_0040: ldloc.1                       // policy thermal mode (ThermalModes)
IL_0041: ldloca.s       3 -> IL_0046
IL_0043: initobj        TypeSpecification           // default(Nullable<UInt32>)
IL_0049: ldloc.3
IL_004a: callvirt       ThermalManagementProvider::SetThermalMode   // aac = null
```

The `ReduceCPUPowerSetting` call site (a separate real-hardware USTT write, for the
"Reduce CPU power" setting) also passes `default(Nullable<UInt32>)`:

```
IL_0032: ldarg.0
IL_0033: ldfld          _dcpmSysData
IL_0038: ldarg.1
IL_0039: ldloca.s       3 -> IL_003e
IL_003b: initobj        TypeSpecification
IL_0041: ldloc.3
IL_0042: callvirt       SystemInterop::SetUsttInformation
```

Other observations (**PROVEN**):

* `ThermalManagementProvider.SetThermalMode` has **no caller at all** inside the
  installed managed assemblies. It is an exported API surface (`ObjLib`, COM/`.tlb`)
  for Dell's UI, which is not installed here. So the only shipping real-hardware
  writers in this install are the two PolicySetup paths and `ReduceCPUPowerSetting`.
* `NotifyService.exe` and `BatteryExtenderUtil.exe` contain no thermal/USTT calls.
* The two PolicySetup calls that *do* touch AAC are `set_AACMode(...)` — which is a
  simulation-only no-op (§2.3) — and they are guarded by
  `get_AACMode() != NotSupported`, which is false on real hardware. Dead code on
  real hardware.

### 2.5 Is AAC required for the mode to take effect?

* In Dell's own model: **no**. The simulator applies the mode purely from `byte0`
  (`if SupportedThermalModes.HasFlag(mode) → CurrentThermalMode = mode`), and only
  then, independently, updates the AAC flags if `SupportedAACModes.HasFlag(aac)`
  (**INFERRED**, IL in §2.2).
* In Dell's own real-hardware code: **it is never sent**, so if firmware required a
  non-zero AAC, Dell Command | Power Manager 3.9.0.11 could not change the thermal
  mode on this machine at all. It demonstrably does (the tool is the reference
  implementation), which is strong indirect evidence that a zero/absent AAC does not
  block mode application.
* **UNKNOWN:** firmware-level requirement on other models / other BIOS versions.

---

## 3. Q2 — Thermal mode enum values (PROVEN, reflection)

Three different enums exist; they must not be conflated.

| Enum (assembly) | Members |
|---|---|
| `Dell.CommandPowerManager.AcpiWmi.ThermalTableModes` (`SmbLib`) — `[Flags]`, `UInt32` | `None = 0`, `Balanced = 1`, `Cool = 2`, `Quiet = 4`, `Ultra = 8` |
| `Dell.CommandPowerManager.Objects.ThermalModes` (`ObjLib`) — `[Flags]`, `UInt32` | `None = 0`, `Optimized = 1`, `Cool = 2`, `Quiet = 4`, `Ultra = 8` |
| `Dell.CommandPowerManager.Simulation.Bios.ThermalMode` (`SmbLib`, simulation only) — `[Flags]` | `None = 0`, `Optimized = 1`, `Cool = 2`, `Quiet = 4`, `Performance = 8` |

Note `AcpiWmi` calls mode 1 **Balanced**, `Objects` calls the same bit **Optimized**.
There is no "UltraPerformance" member; bit 8 is `Ultra` / `Performance`.

**No `0x10` bit exists.** The code enforces that:

* `ThermalTables.ALL_THERMAL_TABLES_SUPPORTED = 15` (reflection), i.e. only bits
  0–3 are legal in the supported mask.
* `ThermalTables.Parse` validates the *supported* byte as `0 <= b <= 15`, else sets
  `Error = 252 (InvalidInterfaceBuffer)`:

```
IL_0060: ldloc.1
IL_0061: ldc.i4.0
IL_0062: ldelem.u1
IL_0063: ldc.i4.0
IL_0064: blt.un.s       18 -> IL_0078
IL_0066: ldloc.1
IL_0067: ldc.i4.0
IL_0068: ldelem.u1
IL_0069: ldc.i4.s       15
IL_006b: bgt.un.s       11 -> IL_0078
IL_006d: ldarg.0
IL_006e: ldloc.1
IL_006f: ldc.i4.0
IL_0070: ldelem.u1
IL_0071: call           set_SupportedThermalModes
```

* The *current* byte is validated as `0 <= b <= 8`, else `Error = 252`; the range is
  loose (3/5/6/7 pass) but only 0/1/2/4/8 are enum members:

```
IL_0099: ldloc.2
IL_009a: ldc.i4.0
IL_009b: ldelem.u1
IL_009c: ldc.i4.8
IL_009d: bgt.un.s       11 -> IL_00aa
IL_009f: ldarg.0
IL_00a0: ldloc.2
IL_00a1: ldc.i4.0
IL_00a2: ldelem.u1
IL_00a3: call           set_CurrentThermalMode
IL_00aa: ldarg.0
IL_00ab: ldc.i4         252
IL_00b0: call           set_Error
```

So a supported mask containing `0x10` would make Dell report
`InvalidInterfaceBuffer`, not a valid mode. Our `THERMAL_MODES` dict
(`balanced 0x1, cool 0x2, quiet 0x4, ultra 0x8`) matches exactly.

---

## 4. Q3 — `ThermalTables.Parse`: the exact response layout

### 4.1 The interface struct (PROVEN, reflection + `Marshal.OffsetOf`)

`Dell.CommandPowerManager.AcpiWmi.DA_CALL_STANDARD_INTERFACE` (`SmbLib`), 12 fields,
44 bytes, sequential/little-endian:

| Offset | Size | Field |
|---|---|---|
| 0 | 2 | `Class` (UInt16) |
| 2 | 2 | `Selector` (UInt16) |
| 4 | 4 | `cbArg1` |
| 8 | 4 | `cbArg2` |
| 12 | 4 | `cbArg3` |
| 16 | 4 | `cbArg4` |
| **20** | 4 | **`cbRes1`** |
| **24** | 4 | **`cbRes2`** |
| **28** | 4 | **`cbRes3`** |
| 32 | 4 | `cbRes4` |
| 36 | 4 | `ArgAttrib` |
| 40 | 4 | `BLength` |

For USTT: `Class = 17 (DA_CLASS_17)`, `Selector = 19`, `cbArg1 = 1` (write) or `0`
(read), `cbRes1` pre-seeded `-3 (0xFFFFFFFD)`, everything else zero.
`CallingInterfaceClassValueEnum` (`SmbLib`) confirms `DA_CLASS_08 = 8`,
`DA_CLASS_17 = 17` (PROVEN).

### 4.2 Parse logic (PROVEN, complete IL quoted in parts)

`ThermalTables.Parse(byte[] buffer)`:

1. `Initialize()` first — resets `Error = Unknown (256)`, all fields to defaults
   (PROVEN, `ThermalTables.Initialize` IL: `set_Error(256)`, `set_SupportedThermalModes(0)`,
   `set_CurrentThermalMode(0)`, `set_AACUSTTSpecificThermalModes(0)`, `set_AACSupported(false)`,
   `set_AACSupportedThermalModes(0)`, `set_isAACGlobal(null)`, `set_AACGlobalEnabled(null)`,
   `set_FanFailureMode(0)`, `set_RawBufferData(null)`).
2. `buffer == null` → `Error = 253 (NullInterfaceBuffer)`, return.
3. `buffer.Length < 36` → `Error = 252 (InvalidInterfaceBuffer)`, return.
   (`MINIMUM_THERMAL_TABLES_BUFFER_SIZE = 36`, reflection.) Note: 36, **not** 44 —
   the parser only needs bytes up to offset 35.
4. Copy the buffer into a `DA_CALL_STANDARD_INTERFACE`, then
   `Error = cbRes1` (offset **20**).
5. If `Error == 0`:
   * `byte[] b2 = BitConverter.GetBytes(cbRes2)` (offset **24**); if non-empty and
     `b2[0]` in `0..15` → `SupportedThermalModes = b2[0]`, else `Error = 252`.
   * `byte[] b3 = BitConverter.GetBytes(cbRes3)` (offset **28**); if non-empty:
     `b3[0]` in `0..8` → `CurrentThermalMode = b3[0]`, else `Error = 252`;
     then unconditionally `FanFailureMode = b3[3]` (**offset 31**, no validation).
6. No other bytes are read.

Quoted IL for the read of the response struct and `cbRes1`:

```
IL_0028: ldarg.0
IL_0029: ldarg.1
IL_002a: call           set_RawBufferData
IL_002f: ldarg.0
IL_0030: call           get_RawBufferData
IL_0035: ldc.i4.0
IL_0036: call           <generic method>            // buffer -> DA_CALL_STANDARD_INTERFACE
IL_003b: stloc.0
IL_003c: ldarg.0
IL_003d: ldloc.0
IL_003e: ldfld          cbRes1
IL_0043: call           set_Error
IL_0048: ldarg.0
IL_0049: call           get_Error
IL_004e: brtrue.s       110 -> IL_00be          // any error -> stop parsing
```

Quoted IL for the fan byte:

```
IL_00b5: ldarg.0
IL_00b6: ldloc.2
IL_00b7: ldc.i4.3
IL_00b8: ldelem.u1
IL_00b9: call           set_FanFailureMode
IL_00be: ret
```

### 4.3 Mapping to our implementation (all four offsets confirmed)

| Our constant (`src/xpshelper/thermal.py`) | Offset | Dell field | Dell meaning | Verdict |
|---|---|---|---|---|
| `OFFSET_STATUS = 20` | 20 | `cbRes1` | status/error; 0 = success | **correct**, but Dell also *presets* it to `-3` and treats any non-zero as error |
| `OFFSET_SUPPORTED_MODES = 24` | 24 | `cbRes2`, **byte 0 only** | supported-mode bitmask, valid `0..15` | **correct** |
| `OFFSET_CURRENT_MODE = 28` | 28 | `cbRes3`, **byte 0 only** | current mode, valid `0..8` | **correct** |
| `OFFSET_FAN_FAILURE = 31` | 31 | `cbRes3`, **byte 3** | `FanFailureModes` (`None=0, Catastrophic=1, Minimal=2`); unvalidated | **correct** |

Dell readers we are *not* using (and Dell itself ignores in `Parse`):

* `cbRes2` bytes 1–3 → offsets **25–27**
* `cbRes3` bytes 1–2 → offsets **29–30**
* `cbRes4` (offset 32), `ArgAttrib` (36), `BLength` (40)
* all `cbArg*` fields.

INFERRED annotation — Dell's own simulator fills those ignored bytes, which tells us
what they are *supposed* to mean (`BiosSimulation.GetThermalInformation` IL):

```
// cbRes2 (offset 24): 4 bytes
b[0] = SupportedThermalModes
b[1] = SupportedAACModes                      // offset 25
// -> cbRes2 = BitConverter.ToUInt32(b, 0)

// cbRes3 (offset 28): 4 bytes
b[0] = CurrentThermalMode
b[1] = IndividualAACModeConfigurationSupported // offset 29
b[2] = CurrentAACMode                          // offset 30
b[3] = CurrentFanFailureMode                   // offset 31
// -> cbRes3 = BitConverter.ToUInt32(b, 0)
```

So per Dell's model the USTT reply *does* carry AAC state at offsets 25, 29 and 30 —
but **3.9.0.11's parser ignores all three**, which is why the public object can never
report AAC on real hardware. **UNKNOWN:** whether real firmware actually fills these
bytes; this is simulation-only evidence and would need live verification (read-only
read of the buffer would settle it without writing anything).

---

## 5. Q4 — What happens after the write: `Initialize()` / `GetUSTTInformation`

### 5.1 `SetThermalMode` (PROVEN, complete IL)

```
===== ThermalManagementProvider::SetThermalMode =====
  IL_0000: ldarg.0
  IL_0001: call           get_SimMode
  IL_0006: brfalse.s      68 -> IL_004c                 // real hardware path below
  ... simulation: _simCfgData.ThermalManagement.set_ThermalSetting(arg1); SaveToFile ...
  IL_004c: nop
  IL_004d: newobj         SystemInterop::.ctor
  IL_0052: ldarg.1                                      // ThermalModes -> UInt32
  IL_0053: ldarg.2                                      // aac
  IL_0054: callvirt       SystemInterop::SetUsttInformation
  IL_0059: stloc.2
  IL_005a: ldloc.2
  IL_005b: brfalse.s      27 -> IL_0078                 // 0 = success
  IL_005d: ldstr          "Unable to set thermal mode value {0}"
  IL_0062: ldloc.2
  IL_0063: box            ErrorEnum
  IL_0068: call           String::Format
  IL_006d: ldc.i4.1
  IL_006e: ldstr          "OBJLIB-TMP7"
  IL_0073: call           Logger::TryWriteLogText       // LOG ONLY, no throw
  IL_0078: ldarg.0
  IL_0079: call           Initialize
  IL_007e: leave.s        20 -> IL_0094
  IL_0080: stloc.3
  IL_0081: ldstr          "Failed to set thermal mode."
  IL_0086: ldloc.3
  IL_0087: ldstr          "OBJLIB-TMP6"
  IL_008c: ldc.i4.1
  IL_008d: call           Logger::TryWriteLogText
  IL_0092: rethrow                                      // exceptions only
  IL_0094: ret
```

Key points:

* **It is `void`.** A non-zero BIOS status is only logged; the caller cannot tell.
* No read-back, no verification, no retry, no reboot hint, no event raised, no
  registry write, no policy check.
* Exceptions from the transport propagate (and are logged).

### 5.2 `Initialize()` (PROVEN, complete IL)

```
===== ThermalManagementProvider::Initialize =====
  IL_0000: ldarg.0
  IL_0001: ldnull
  IL_0002: stfld          _thermalTables
  IL_0007: ret
```

It is literally *"drop the cache"* and nothing else.

### 5.3 `GetUSTTInformation` (PROVEN, complete IL)

```
IL_0000: newobj         SystemInterop::.ctor
IL_0005: stloc.0
IL_0006: ldarg.0
IL_0007: ldloc.0
IL_0008: callvirt       SystemInterop::GetUsttInformation
IL_000d: stfld          _thermalTables
IL_0012: ldarg.0
IL_0013: ldfld          _thermalTables
IL_0018: brfalse.s      56 -> IL_0052
IL_001a: ldarg.0
IL_001b: ldfld          _thermalTables
IL_0020: callvirt       ThermalTables::get_Error
IL_0025: brfalse.s      43 -> IL_0052
IL_0027: ldstr          "An error was encountered while retrieving USTT information: {0}"
...
IL_004c: ldarg.0
IL_004d: call           Initialize                     // -> returns null on error
IL_0052: leave.s        26 -> IL_006e
IL_0054: stloc.1
IL_0055: ldstr          "An exception was thrown while retrieving USTT information."
...
IL_0066: ldarg.0
IL_0067: call           Initialize
IL_006c: leave.s        0 -> IL_006e
IL_006e: ldarg.0
IL_006f: ldfld          _thermalTables
IL_0074: ret
```

So:

* **Every read is live** — a new `SystemInterop`, a new BIOS call. The `_thermalTables`
  field is not used as a cache across calls (nothing reads it except this method), so
  `Initialize()` after a write has **no observable effect on later reads**; mode
  getters re-read anyway.
* On `Error != 0` it logs and returns **null** (not a `ThermalTables` with the error).
  Mode getters then return `ThermalModes.None` and log `"No thermal mode currently set
  on the system"` (`get_CurrentThermalMode` IL, level-2 log).
* On exception it logs and returns **null** — reads never throw.
* Nothing after a write waits for, re-reads or verifies the new mode.

**Conclusion for Q4:** Dell's reference write is fire-and-forget. It cannot detect
"accepted but not applied", and it has no notion of a reboot hint, retry or change
event. If the team's implementation reads back after writing (it does, in
`set_thermal_mode`) it is *stricter* than Dell, not different.

---

## 6. Q5 — Policy / read-only / AAC / failure semantics

### 6.1 Policy registry paths (PROVEN, reflection over `Alerts.dll`/`ObjLib.dll`)

`Dell.CommandPowerManager.Common.RegistryPath+Policy` string constants:

| Name | Value |
|---|---|
| `ThermalManagementFeatureEnablementGroup` | `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\TMFeatureEnablementGroup` |
| `ThermalManagementSettingsEnablementGroup` | `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\TMSettingsGroup` |
| `TMPolicyVersion` | `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\TMPolicyVersion` |
| `ThermalSettingValueFormat` | `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\TM{0}` |
| `ThermalManagementSettingFormat` | `HKLM\SOFTWARE\Policies\Dell\CommandPowerManager\TMMode{0}` |
| `ThermalManagementPolicyWasSetup` | `HKLM\Software\Dell\CommandPowerManager\ThermalManagementPolicyWasSetup` |

Enums:

* `RegistryPath+Policy+ThermalModes`: `Balanced = 1, Cool = 2, Quiet = 3, Ultra = 4`
  (this is **policy numbering**, not the wire bitmask).
* `RegistryPath+Policy+ThermalManagementSetting`: `Disabled = 0, Mode = 1,
  ActiveAcousticControl = 2`.

Path helpers (PROVEN IL, `ObjLib RegistryPath+Policy`):

```
===== Policy::ThermalManagementValuePath =====
  IL_0000: ldsfld         ThermalSettingValueFormat          // "...\TM{0}"
  IL_0005: ldarg.0
  IL_0006: box            ThermalManagementSetting
  IL_000b: call           String::Format
  IL_0010: ret

===== Policy::ThermalSettingValuePath =====
  IL_0000: ldsfld         ThermalManagementSettingFormat    // "...\TMMode{0}"
  IL_0005: ldarg.0
  IL_0006: box            ThermalModes
  IL_000b: call           String::Format
  IL_0010: ret
```

⇒ `ThermalManagementValuePath(Mode=1)` = `...\TM1` (policy thermal mode),
`ThermalManagementValuePath(ActiveAcousticControl=2)` = `...\TM2` (policy AAC),
`ThermalSettingValuePath(Balanced|Cool|Quiet|Ultra)` = `...\TMMode1..TMMode4`
(per-mode availability).

`PolicyVersion` (`ObjLib`): `LEGACY = 0`, `NOTSUPPORTED = 1`, `VERSION1X = 2`.
`PolicyUtils.GetPolicyVersion` reads `TMPolicyVersion` and matches regex
`^1\.[0-9]{1}\.[0-9]{1}$` → `VERSION1X`, else `NOTSUPPORTED` (**PROVEN**, IL).

### 6.2 `ThermalModePolicyValue` (PROVEN)

Getter (IL quoted in §Q5 evidence run) returns `_policyThermalMode` cached; if unset:

* `LEGACY (0)` → read `ThermalManagementValuePath(Mode=1)` (`TM1`) with default `0`.
* `VERSION1X (2)` → only if `IsPolicyGroupEnabled(TMSettingsGroup)`, read `TM1`.
* `NOTSUPPORTED (1)` → stays `0`.
* Read exception → log `"Unable to read policy value"` and return the cached value.

`0` means "no thermal-mode policy". The value is typed `ThermalModes` and is compared
with `SupportedThermalModes.HasFlag(...)` before being written
(`PolicySetup` IL_002c..IL_003d), so on this path it must be in **wire-bitmask space**
(1/2/4/8), not policy numbering.

### 6.3 `ToPolicyThermalMode` (PROVEN, complete IL)

```
IL_0000: ldarg.1
IL_0001: ldc.i4.1
IL_0002: sub
IL_0003: switch         switch[4]        // 1->1, 2->2, 4->3
...
IL_0018: ldarg.1
IL_0019: ldc.i4.8
IL_001a: beq.s          8 -> IL_0024     // 8 -> 4
IL_001c: br.s           8 -> IL_0026
IL_001e: ldc.i4.1
IL_001f: ret
IL_0020: ldc.i4.2
IL_0021: ret
IL_0022: ldc.i4.3
IL_0023: ret
IL_0024: ldc.i4.4
IL_0025: ret
IL_0026: ldstr          "{0}"
IL_002b: ldarg.1
IL_002c: box            ThermalModes
IL_0031: call           String::Format
IL_0036: newobj         InvalidOperationException::.ctor
IL_003b: throw
```

Mapping: `Optimized/Balanced(1)→1, Cool(2)→2, Quiet(4)→3, Ultra(8)→4`; any other
value (including `None=0` and combinations) throws `InvalidOperationException`.

### 6.4 `AvailableThermalModes` / `IsThermalFeatureDisabled` (PROVEN)

`AvailableThermalModes()` builds the list of modes the UI may offer:

1. If `ThermalModePolicyValue != 0` and it is in `SupportedThermalModes`, start with
   the policy mode; otherwise, if `CurrentThermalMode != 0`, start with the current
   mode.
2. For each `ThermalModes` value `m != 0` in enum order: skip if already listed, skip
   if `!SupportedThermalModes.HasFlag(m)`, else map via `ToPolicyThermalMode(m)` and
   read `ThermalSettingValuePath(policyMode)` with default `0`;
   **if the read value `== 1`, the mode is *excluded* from the list**, otherwise added
   (IL_00b7..IL_00fd: `ReadRegistryValue(path, 0, _UseInterop); ldc.i4.1; ceq;
   brtrue -> skip add`). `ToPolicyThermalMode` throwing (i.e. `None`) → mode added
   (the `catch { add }` at IL_00a3..IL_00ac).

`IsThermalFeatureDisabled(bool)` = `new ThermalManagementProvider().AvailableThermalModes().Count == 0`
(PROVEN, IL).

### 6.5 `IsThermalModeReadOnly` (PROVEN)

* If policy version `LEGACY` and cache empty → `_isThermalModeReadOnly = (ThermalModePolicyValue > 0)`.
* If policy version `VERSION1X` and `IsPolicyGroupEnabled(TMSettingsGroup)` and cache
  empty → same computation.
* Always: if cache still empty → `false`; return `cached.HasValue && cached == true`
  (IL: `GetValueOrDefault`/`ceq` then `and` with `get_HasValue`).

So **read-only ≡ "a thermal-mode policy is set" (`TM1 > 0`)**. It is a *presentation/
policy gate*: the interactive UI would grey out the mode control, and `PolicySetup`
uses it to decide whether to apply the policy value (see §6.6).

**`SetThermalMode` itself never consults `IsThermalModeReadOnly` (or
`AvailableThermalModes`, or `IsThermalFeatureDisabled`).** A read-only state therefore
does **not** prevent a programmatic write from reaching firmware; it only signals
callers.

### 6.6 `PolicySetup.ProcessThermalManagementPolicies` (PROVEN, complete IL)

This is the whole thermal policy application path (quoted in full in the evidence run;
condensed):

```
IL_0000: ldc.i4.8                       // PowerManagerFeatures.ThermalManagement = 8
IL_0001: ldc.i4.0
IL_0002: call  MainProvider::IsFeatureEnabled
IL_0007: brfalse IL_0090                // feature disabled by policy -> else-branch
IL_000c: provider = MainProvider::GetThermalManagementProvider()
IL_0013: if (provider.IsThermalModeReadOnly) {
IL_001b:     policyValue = provider.ThermalModePolicyValue
IL_0023:     supported   = provider.SupportedThermalModes
IL_0029:     if (policyValue != 0 && supported.HasFlag(policyValue))
IL_003f:         provider.SetThermalMode(policyValue, default(Nullable<UInt32>))   // aac = null
IL_004f: }
IL_004f: if (provider.IsAACReadOnly) {
IL_005a:     aac = provider.AACPolicyValue          // Nullable<Boolean>
IL_0064:     if (aac.HasValue)
IL_006b:         if (provider.AACMode != AACModeOptions.NotSupported)            // never true on HW
IL_0073:             provider.set_AACMode(aac.Value == 0 ? Disabled(2) : Enabled(1))
IL_00e2: }
...
IL_0090: // policy says feature disabled/deselected:
IL_0090: provider2 = MainProvider::GetThermalManagementProvider()
IL_0098: supported = provider2.SupportedThermalModes
IL_00a1: if (supported.HasFlag(Optimized/Balanced(1)) && provider2.CurrentThermalMode != 1)
IL_00bf:     provider2.SetThermalMode(1, default(Nullable<UInt32>))              // aac = null
IL_00d0: if (provider2.AACMode == Enabled(1))                                    // never true on HW
IL_00da:     provider2.set_AACMode(Disabled(2))
IL_00fa: ret
```

Note `PowerManagerFeatures.ThermalManagement = 8` (**PROVEN** enum reflection:
`NotSupported=0, BatteryInformation=1, PeakShift=2, AdvancedCharge=4,
ThermalManagement=8, BatteryExtender=16, Alerts=32`).

### 6.7 `AACMode` and `FailureMode` (PROVEN)

* `AACModeOptions`: `NotSupported = 0`, `Enabled = 1`, `Disabled = 2` (not `[Flags]`,
  underlying `Int32`).
* `get_AACMode`/`set_AACMode`: simulation-only (see §2.3) — on real hardware
  `NotSupported` / no-op.
* `FailureMode` (bool) = `ThermalTables.FanFailureMode != FanFailureModes.None`
  (`None=0, Catastrophic=1, Minimal=2`). IL: reads USTT, `if (fanMode != 0) return true; else false`.
* So `AACMode`/`FailureMode` are *read-side status*, not write gates.

### 6.8 Can a policy/read-only state make a write "succeed but not apply"?

In the managed reference: **no**. There is no branch that skips or filters the BIOS
write based on policy or read-only state. The ways Dell's own write can *return
success without the firmware having applied anything* are:

1. **`InterfaceBufferSize <= 0`** → `SetUsttInformation` returns `0` (success!) before
   any BIOS call. PROVEN:

```
===== SystemInterop::SetUsttInformation (head) =====
  IL_0000: ldc.i4.0
  IL_0001: stloc.0                 // result = 0
  IL_0002: ldarg.0
  IL_0003: call           get_InterfaceBufferSize
  IL_0008: ldc.i4.0
  IL_0009: ble            IL_00d1  // buffer size <= 0 -> return 0 without any BIOS call
```

   `InterfaceBufferSize` is `-1` when the WMI descriptor could not be initialised
   (`DataAbstractor.Initialize()` failure → `set_InterfaceBufferSize(-1)`, PROVEN IL).
   This is a genuine "silent success" path — but it is an *environment* failure (no
   WMI access), and reads would fail the same way.
2. **Unsupported DA class.** `MakeBiosCall` checks the SMBIOS calling-interface class
   bitmap first; if class 17 is not advertised it logs and **returns without calling
   the BIOS** (PROVEN):

```
===== SystemInterop::MakeBiosCall =====
  IL_007f: ldarg.0
  IL_0080: ldarg.1
  IL_0081: ldind.ref
  IL_0082: ldc.i4.0
  IL_0083: ldelem.u1
  IL_0084: call           IsClassSupported
  IL_0089: brtrue.s       31 -> IL_00aa
  IL_008b: ldstr          "The calling interface does not support class "
  ...
  IL_00a9: ret                       // silent no-op
```

   In this case `cbRes1` keeps its `-3` seed, so `SetUsttInformation` returns
   `0xFFFFFFFD (InterfaceNotExecuted)` — an **error**, not a false success. But note
   point 3.
3. **`MakeBiosCall` ignores the transport's own return value.**
   `DataAbstractor.ExecuteDACommand(WmiDescriptor, ref byte[])` returns a `Boolean`
   (reflection) and `MakeBiosCall` discards it — `callvirt DataAbstractor::ExecuteDACommand; pop`
   (PROVEN). So a *non-throwing* transport failure is invisible except through `cbRes1`.
   If firmware leaves the buffer untouched, `cbRes1` stays `-3` → error; if a transport
   glitch zeroed the buffer, it would look like success.
4. `SetThermalMode` logs but never throws on a non-zero result, so **any** caller that
   ignores logs sees a failed write as success.

Class-support check details (PROVEN): `SystemInterop.IsClassSupported(byte)` looks up
SMBIOS table handle `55808` and calls `SmbiosTableCallingInterface.IsClassSupported`,
which bit-tests the table's `SupportedCommands`:

```
IL_0000: ldc.i4.1
IL_0001: ldarg.1
IL_0002: ldc.i4.s       31
IL_0004: and
IL_0005: shl
IL_0006: stloc.0
IL_0007: ldarg.0
IL_0008: ldfld          SupportedCommands
IL_000d: conv.u8
IL_000e: ldloc.0
IL_000f: conv.i8
IL_0010: and
IL_0011: ldloc.0
IL_0012: conv.i8
IL_0013: ceq
IL_0015: ret
```

i.e. `1 << (class & 31)` must be set in `SupportedCommands` from the SMBIOS
Calling-Interface table.

---

## 7. Q6 — Dell's own charge-control write (reference for comparison)

### 7.1 Charge-mode write: `SetBatteryChargingMode` (PROVEN)

Provider: `ObjLib` `Dell.CommandPowerManager.Objects.BatteryInfo::SaveBatteryChargeMode`
(PROVEN: `ildis` call-site is inside that method; it calls
`SystemInterop::SetBatteryCustomChargingMode` for custom and
`SystemInterop::SetBatteryChargingMode` for the fixed modes, and on a non-zero result
throws `Exception("BIOS call failed.")` with `Data` entries `ErrorCode`,
`ChargeMode`, `Start`, `Stop`).

IL of the fixed-mode write:

```
===== SystemInterop::SetBatteryChargingMode =====
  // validate battery number 1..16 else 0xFE (InvalidBatteryNumber)
  // validate mode in {StandardCharge(1), ExpressCharge(2), PredominatelyAcUse(3), Auto(4)}
  //   else 0xFB (ChargingModeNotSupported)
  IL_0030: ldloca.s       1 -> IL_0033
  IL_0032: initobj        DA_CALL_CHARGE_MODE_HEADER
  IL_003a: ldc.i4.8
  IL_003b: stfld          DA_CALL_CHARGE_MODE_HEADER::Class          // DA_CLASS_08
  IL_0042: ldc.i4.s       19
  IL_0044: stfld          DA_CALL_CHARGE_MODE_HEADER::Selector
  IL_004b: ldc.i4.0
  IL_004c: stfld          DA_CALL_CHARGE_MODE_HEADER::Command         // 0 = charge mode
  IL_0053: ldarg.2
  IL_0054: conv.u1
  IL_0055: stfld          DA_CALL_CHARGE_MODE_HEADER::BatteryNumber
  IL_005c: ldarg.1
  IL_005d: stfld          DA_CALL_CHARGE_MODE_HEADER::ChargeMode      // BatteryChargingModeEnum
  IL_0064: ldc.i4.s       -3
  IL_0066: stfld          DA_CALL_CHARGE_MODE_HEADER::cbRes1
  ... buffer = new byte[InterfaceBufferSize]; struct -> bytes; BlockCopy; MakeBiosCall(buffer)
  IL_009a: ldloc.1
  IL_009b: ldfld          DA_CALL_CHARGE_MODE_HEADER::cbRes1
  IL_00a0: stloc.0                                                   // return cbRes1
```

`DA_CALL_CHARGE_MODE_HEADER` (PROVEN reflection, 44 bytes like the USTT struct):
`Class@0(2) Selector@2(2) Command@4(1) BatteryNumber@5(1) cbArg1Reserved1@6
cbArg1Reserved2@7 ChargeMode@8(1) StartChargingLimit@9(1) StopChargingLimit@10(1)
cbArg2@11(1) cbArg3@12(4) cbArg4@16(4) cbRes1@20(4) cbRes2@24(4)
ActualStartChargingLimit@28(1) ActualStopChargingLimit@29(1) ... cbRes4@32
ArgAttrib@36 BLength@40`.

Mode enum `BatteryChargingModeEnum`: `Reserved=0, StandardCharge=1, ExpressCharge=2,
PredominatelyAcUse=3, Auto=4, Custom=5, PermanentLongLife=6, AdvancedCharge=7,
Unknown=255` (PROVEN).

Custom mode (`SetBatteryCustomChargingMode`, PROVEN IL): same class/selector/command,
`ChargeMode = 5`, `StartChargingLimit`/`StopChargingLimit` from `ref` args, and after
the call the firmware **read-back** fields `ActualStartChargingLimit` /
`ActualStopChargingLimit` are copied back into the caller's `ref` arguments
(“read back what firmware actually accepted”, unlike the USTT path which does not).

Advanced charge (`SetBatteryAdvancedChargeMode`, PROVEN IL): `Class=8, Selector=19,
Command=0, ChargeMode=7`; `cbArg3` = address of a `DA_CALL_ADVANCED_CHARGE_CONFIGURATION`
blob appended after the header; `ArgAttrib = 0x10000` (`ARG_ATTRIB_CBARG3_ADDRESS_BYTE`,
SystemInterop const `ARG_ATTRIB_CBARG3_ADDRESS_BYTE = 65536`); `BLength = Marshal.SizeOf(
DA_CALL_ADVANCED_CHARGE_CONFIGURATION)`; it validates
`InterfaceBufferSize >= sizeof(header)+sizeof(config)` else returns `-6`
(`InterfaceBufferTooSmall`). Enabling the *feature* separately uses a **SMBIOS token
write**: `EnableAdvancedChargingMode(bool)` → `AssertSmbiosToken(884)` for off /
`AssertSmbiosToken(885)` for on (PROVEN IL).

### 7.2 Attribute/class summary for comparison

| Aspect | Dell's charge write | Dell's thermal write |
|---|---|---|
| Transport | DA command via `MakeBiosCall` (ACPI-WMI `BFn`/`DoBFn`) | same |
| DA class | **8** (`DA_CLASS_08`) | **17** (`DA_CLASS_17`) |
| Selector | **19** | **19** |
| Discriminator | `Command = 0` (charge mode) | `cbArg1 = 1` (write) / `0` (read) |
| Payload | `ChargeMode`, start/stop limits | `cbArg2` = mode (+ optional AAC byte) |
| ArgAttrib/BLength | usually 0; `0x10000` + size for advanced-charge struct | always 0 |
| Status | `cbRes1` preseeded `-3`; 0 = success; caller **throws** on non-zero | `cbRes1`; caller **logs only** |
| Read-back | custom mode copies back actual limits | none |

Repo observation (read-only, not a Dell claim): `xps-helper`'s charge path
(`src/xpshelper/backends/wmi_bios.py`) writes the **BIOS-attribute interface**
(`SetAttribute` on `PrimaryBattChargeCfg` / `AdvBatteryChargeCfg`), i.e. a different
Dell transport from the DA class-8 command above. That is a known design split (the
XPS 13 7390 exposes charge through attributes but not thermal), not a defect of the
USTT work; noted only so no one assumes charge validation implies USTT frame symmetry.

---

## 8. Does our write match Dell's? (field-by-field)

Dell (`SystemInterop.SetUsttInformation` with `aac == null`) vs
`src/xpshelper/thermal.py::build_ustt_request`:

| Field | Dell (PROVEN) | `xps-helper` | Verdict |
|---|---|---|---|
| Struct size | `DA_CALL_STANDARD_INTERFACE` = 44 bytes | `DA_FRAME_SIZE = 44` | match |
| `Class @0` | 17 | 17 | match |
| `Selector @2` | 19 | 19 | match |
| `cbArg1 @4` | 1 = write, 0 = read | 1 / 0 | match |
| `cbArg2 @8` | `mode` (aac null) | `mode_index` (1/2/4/8) | **match** (byte-identical; aac byte 0) |
| `cbArg3 @12` | 0 | 0 | match |
| `cbArg4 @16` | 0 | 0 | match |
| `cbRes1 @20` | `-3` = `0xFFFFFFFD` | `0xFFFFFFFD` | match |
| `cbRes2..4 @24..32` | 0 | 0 | match |
| `ArgAttrib @36` | 0 | 0 | match |
| `BLength @40` | 0 | 0 | match |
| Buffer length | `InterfaceBufferSize` = firmware-declared `WmiDescriptor.BufferLength`, stringently checked (`MakeBiosCall` throws if `buffer.Length != InterfaceBufferSize`) | hardcoded `INTERFACE_BUFFER_SIZE = 32768` + padding | **difference to verify** |
| Pre-check class support | yes — SMBIOS calling-interface bitmap; silently skips if class 17 absent | no pre-check (sends unconditionally) | difference (benign if class supported) |
| Reply handling | reads `cbRes1` only; never parses write reply as tables | parses status @20 from write reply; raises on non-zero | stricter |
| Post-write verify | none | read-back required | stricter |
| `aac` | always null in shipping code | parameter exists but unused → identical bytes | match |

Buffer-length nuance (PROVEN): `WmiDescriptor.Initialize` obtains the descriptor from
the WMI class `WMI_Query` instance `ACPI\PNP0C14\0_0`, validates vendor `"DELL"`,
signature `" WMI"` (4-byte fields), then sets `BufferLength = WmiInterfaceBufferLength`
from the descriptor struct and requires it `> 0`; `MINIMUM_INTERFACE_BUFFER_SIZE = 36`
and `MINIMUM_THERMAL_TABLES_BUFFER_SIZE = 36` (reflection). The 32768 in our code
should be compared to the descriptor value on the machine (a read-only
`WmiDescriptor.BufferLength` observation); if it differs, Dell would throw on the
frame-length check while we would still send 32768 bytes.

### Could the missing `aac` explain "succeeds but no effect"?

**No, not on Dell's own reference evidence:**

1. Dell's write is identical to ours on the wire (`aac` byte = 0) — **PROVEN**.
2. Dell's own policy tool never passes AAC, so Dell's shipping behaviour on this
   machine is exactly our behaviour — **PROVEN**.
3. In Dell's BIOS model, AAC is applied *independently* of the mode; the mode applies
   from byte0 regardless of AAC — **INFERRED**.
4. Dell's write cannot detect "accepted but not applied" either: it does not read
   back; it only logs a non-zero status — **PROVEN**.

The mechanisms that *can* make Dell's (and our) write report success without applying
are environment/transport issues (§6.8), not AAC: `InterfaceBufferSize <= 0` (silent
success, no BIOS call), a transport that zeroes the status, or a firmware that accepts
and stores a mode but does not change behaviour (outside protocol visibility). If our
read-back confirms the firmware reports the new mode, the protocol did what Dell's
does; whether fan/thermal *behaviour* changes is not observable through USTT on this
model (the repo's own measurements found no CPU-throughput difference between modes,
and no fan RPM source exists).

The one testable AAC hypothesis left: read offsets **25 (supported AAC modes)**,
**29 (individual AAC config supported)** and **30 (current AAC mode)** from the raw
USTT reply before/after a mode change. Dell's parser ignores them, so Dell itself
never checks; if real firmware fills them, they would tell us whether AAC is
supported/active on this machine. **UNKNOWN** until measured (read-only read; no
write needed).

---

## 9. Explicit UNKNOWNs

1. **Firmware semantics of `cbArg2` byte 1 (AAC).** Managed code proves Dell's packing
   and that it is never sent; it cannot prove what the XPS 13 7390 BIOS does with a
   non-zero value. Needs Dell's ACPI-WMI spec or tracing.
2. **Whether the real USTT response fills offsets 25/29/30** with the AAC values the
   simulator describes. Simulation-model only.
3. **Exact `WmiDescriptor.BufferLength` on this machine.** Runtime value from SMBIOS
   `WMI_Query`; not statically derivable. Our hardcoded 32768 should be compared.
4. **Who writes the policy registry values** (`TM0`/`TM1`/`TM2`, `TMMode1..4`,
   `TMPolicyVersion`). `PolicySetup.exe` only *reads/applies* policy; the writer is
   the ADMX/Group-Policy tooling that is not part of this installation. The reader
   treats `TM1` as `ThermalModes` bit flags (it is `HasFlag`-tested against the
   supported mask and passed to `SetThermalMode` unchanged).
5. **Persistence / re-application of the thermal mode.** No installed managed
   component re-applies it automatically: `NotifyService.exe` has no thermal code,
   `PolicySetup.exe` only applies when run. Whether the BIOS persists USTT across
   reboot/AC/DC is a firmware property, not visible in these assemblies.
6. **The interactive Power Manager UI** (the thing users normally click) is not
   installed here; only `PolicySetup.exe` (admin tool) and the `ObjLib` API. Its
   extra gating (if any) cannot be inspected from these files.

---

## Appendix A — Evidence commands (reproducible, read-only)

```powershell
# IL of the write / read
& $dis 'C:\Program Files\Dell\CommandPowerManager\SystemInterop.dll' SystemInterop SetUsttInformation
& $dis 'C:\Program Files\Dell\CommandPowerManager\SystemInterop.dll' SystemInterop GetUsttInformation

# The provider's write and post-write behaviour
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' ThermalManagementProvider SetThermalMode
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' ThermalManagementProvider Initialize
& $dis 'C:\Program Files\Dell\CommandPowerManager\ObjLib.dll' ThermalManagementProvider GetUSTTInformation

# Response parser
& $dis 'C:\Program Files\Dell\CommandPowerManager\SmbLib.dll' ThermalTables Parse

# Enums / struct layouts (reflection)
[System.Reflection.Assembly]::Load([IO.File]::ReadAllBytes('...\SmbLib.dll')).GetType(
  'Dell.CommandPowerManager.AcpiWmi.DA_CALL_STANDARD_INTERFACE')  # Marshal.OffsetOf per field

# Caller inventory (dump whole assembly IL, grep SetThermalMode/SetUsttInformation)
& $dis 'C:\Program Files\Dell\CommandPowerManager\PolicySetup.exe'
```

`$dis = 'C:\Users\Stark-Laptop\AppData\Local\Temp\xpshlp-dis\bin\Debug\net7.0\ildis.exe'`.
Note: `ildis` type/method filters are exact simple names; nested types appear as
`Policy::...`; generic instantiations are printed as `<generic method>`.

## Appendix B — Key enum / constant values (all PROVEN by reflection)

```
ObjLib  Objects.ThermalModes          [Flags] UInt32 : None0 Optimized1 Cool2 Quiet4 Ultra8
SmbLib  AcpiWmi.ThermalTableModes     [Flags] UInt32 : None0 Balanced1 Cool2 Quiet4 Ultra8
SmbLib  Simulation.Bios.ThermalMode   [Flags] UInt32 : None0 Optimized1 Cool2 Quiet4 Performance8
ObjLib  Objects.AACModeOptions        Int32         : NotSupported0 Enabled1 Disabled2
SmbLib  AcpiWmi.FanFailureModes       UInt32        : None0 Catastrophic1 Minimal2
ObjLib  Objects.PowerManagerFeatures  : NotSupported0 BatteryInformation1 PeakShift2
                                        AdvancedCharge4 ThermalManagement8 BatteryExtender16 Alerts32
Alerts  RegistryPath.Policy.ThermalModes : Balanced1 Cool2 Quiet3 Ultra4
Alerts  RegistryPath.Policy.ThermalManagementSetting : Disabled0 Mode1 ActiveAcousticControl2
ObjLib  Objects.PolicyVersion : LEGACY0 NOTSUPPORTED1 VERSION1X2
SmbLib  AcpiWmi.ErrorEnum : NoError0 InvalidService1 ChargingModeNotSupported251 InvalidInterfaceBuffer252
                            NullInterfaceBuffer253 InvalidBatteryNumber254 MemoryAllocationError255
                            Unknown256 SmbiosTokenNotFound257
                            InterfaceBufferTooSmall=0xFFFFFFFA InterfaceBufferFormatError=0xFFFFFFFB
                            InterfaceNotExecuted=0xFFFFFFFD InterfaceFunctionNotSupported=0xFFFFFFFE
                            InterfaceError=0xFFFFFFFF
SmbLib  WmiDescriptor : MINIMUM_INTERFACE_BUFFER_SIZE=36 WMI_ACPI_INSTANCE='ACPI\PNP0C14\0_0'
                        WMI_CLASS_NAME_WMI_QUERY='WMI_Query' QDATA='QDATA' vendor='DELL' signature=' WMI'
SmbLib  ThermalTables : MINIMUM_THERMAL_TABLES_BUFFER_SIZE=36 ALL_THERMAL_TABLES_SUPPORTED=15
                        AAC_CONFIGURATION_TYPE_GLOBAL=0 AAC_CONFIGURATION_TYPE_USTT_MODE_SPECIFIC=1
                        AAC_CONFIGURATION_TYPE_GLOBAL_DISABLED=0 AAC_CONFIGURATION_TYPE_GLOBAL_ENABLED=1
SystemInterop : USTT_GET_THERMAL_INFORMATION=0 USTT_SET_THERMAL_INFORMATION=1 USTT_SELECTOR_VALUE=19
                ARG_ATTRIB_CBARG1_ADDRESS_BYTE=1 ARG_ATTRIB_CBARG2_ADDRESS_BYTE=256
                ARG_ATTRIB_CBARG3_ADDRESS_BYTE=65536 ARG_ATTRIB_CBARG4_ADDRESS_BYTE=16777216
                PROTOCOL_VERSION=1 MIN_COMSERVICE_PROTOCOL_VERSION=1
```
