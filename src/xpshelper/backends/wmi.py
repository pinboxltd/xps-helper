"""Windows telemetry backend (battery, temperatures, fan speeds) via WMI.

Design choice
-------------
All WMI reads happen in **one** PowerShell invocation that emits a single JSON
document. Spawning PowerShell costs a few hundred milliseconds, and a naive
implementation would do that once per sensor class per refresh; batching keeps a
full status refresh to one spawn.

This also means there is no ``pywin32`` dependency: stock Python plus the
PowerShell that ships with Windows is enough. The parsing is pure and unit
tested against canned JSON, because that is the part that can be verified
off-hardware.

Battery health
--------------
``health_percent`` is **design-relative**::

    health_percent = FullChargedCapacity / DesignedCapacity * 100

The numerator comes from ``root\\wmi :: BatteryFullChargedCapacity`` (or
``Win32_Battery.FullChargeCapacity`` when that class is populated). The
denominator is tried from three sources, in this order, because no single one
exists everywhere:

1. ``Win32_Battery.DesignCapacity`` -- often empty on Dell firmware;
2. ``root\\wmi :: BatteryStaticData.DesignedCapacity`` -- the direct class, but
   it answers "Generic failure" on this XPS 13 7390 even when elevated;
3. **SMBIOS Type 22 (Portable Battery)** read from
   ``root\\wmi :: MSSmBios_RawSMBiosTables`` (readable unelevated). The design
   capacity is ``DesignCapacity * DesignCapacityMultiplier`` on SMBIOS 2.2+;
   this machine stores ``4998 * 10 = 49 980 mWh``, and
   ``45167 / 49980 = 90.4 %`` agrees with Dell Power Manager's 90 %.

The raw SMBIOS table is passed through as base64 and decoded in Python, so the
structure parser is unit-tested off-hardware instead of living in an untestable
PowerShell blob. A missing design capacity is never invented: the health figure
stays ``None`` and :func:`battery_health_note` names every source tried and what
it answered.
"""

from __future__ import annotations

import base64
import json
import logging
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..model import BatteryStatus, FanReading, TemperatureReading
from ..procutil import hidden_process_kwargs, powershell_argv

log = logging.getLogger(__name__)

#: Every section is wrapped in its own try/catch so one missing namespace
#: (e.g. no Dell Command | Monitor, so no root/dcim/sysman) degrades to an empty
#: list instead of failing the whole refresh.
#:
#: The sections are kept as separate fragments rather than one literal: a process
#: pays for a full probe exactly once, then builds each later refresh from only
#: the sections that actually answered on this machine (see
#: :meth:`WmiTelemetryBackend.refresh`). A machine with no LibreHardwareMonitor,
#: no OpenHardwareMonitor and no Dell Command | Monitor therefore stops asking
#: WMI for those classes after the first call instead of paying for the failed
#: namespace lookups on every poll.
_SCRIPT_PRELUDE = r"""
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$out = [ordered]@{}
"""

_BATTERY_SECTION = r"""
$out.battery = @()
try {
  $out.battery = @(Get-CimInstance -Namespace 'root/cimv2' -ClassName 'Win32_Battery' |
    Select-Object Name, EstimatedChargeRemaining, BatteryStatus, DesignCapacity, FullChargeCapacity)
} catch { }
"""

_BATTERY_STATIC_SECTION = r"""
$out.battery_static = @()
$out.battery_static_error = $null
try {
  $out.battery_static = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'BatteryStaticData' -ErrorAction Stop |
    Select-Object InstanceName, DesignedCapacity, DeviceName)
} catch { $out.battery_static_error = "$($_.Exception.Message)" }
"""

_BATTERY_FULL_SECTION = r"""
$out.battery_full = @()
$out.battery_full_error = $null
try {
  $out.battery_full = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'BatteryFullChargedCapacity' -ErrorAction Stop |
    Select-Object InstanceName, FullChargedCapacity)
} catch { $out.battery_full_error = "$($_.Exception.Message)" }
"""

# SMBIOS Type 22 (Portable Battery) carries the design capacity on machines
# where root/wmi :: BatteryStaticData answers "Generic failure" (the XPS 13
# 7390 does). The raw table is readable unelevated; it is handed to Python as
# base64 so the structure decode below is unit-tested rather than trusted as an
# opaque PowerShell blob.
_SMBIOS_SECTION = r"""
$out.smbios_raw = $null
$out.smbios_error = $null
try {
  $smbios = Get-CimInstance -Namespace 'root/wmi' -ClassName 'MSSmBios_RawSMBiosTables' -ErrorAction Stop
  $smbios_bytes = [byte[]]$smbios.SMBiosData
  if ($smbios_bytes -and $smbios_bytes.Length -gt 0) {
    $out.smbios_raw = [Convert]::ToBase64String($smbios_bytes)
  } else {
    $out.smbios_error = 'MSSmBios_RawSMBiosTables returned no SMBIOS data'
  }
} catch { $out.smbios_error = "$($_.Exception.Message)" }
"""

_DCIM_SECTION = r"""
$out.dcim_sensors = @()
try {
  $out.dcim_sensors = @(Get-CimInstance -Namespace 'root/dcim/sysman' -ClassName 'DCIM_NumericSensor' |
    Select-Object DeviceID, ElementName, SensorType, CurrentReading, BaseUnits)
} catch { }
"""

_LHM_SECTION = r"""
$out.lhm_sensors = @()
try {
  $out.lhm_sensors = @(Get-CimInstance -Namespace 'root/LibreHardwareMonitor' -ClassName 'Sensor' |
    Select-Object Name, SensorType, Value, Identifier, Parent)
} catch { }
"""

# OpenHardwareMonitor publishes the same Sensor shape. Both need their own app
# running; whichever is present supplies real package temperature and power that
# this firmware does not expose.
_OHM_SECTION = r"""
$out.ohm_sensors = @()
try {
  $out.ohm_sensors = @(Get-CimInstance -Namespace 'root/OpenHardwareMonitor' -ClassName 'Sensor' |
    Select-Object Name, SensorType, Value, Identifier, Parent)
} catch { }
"""

# Error text is captured rather than discarded: "the class answered but had no
# data" and "the read was refused" are different facts, and the user-facing
# message has to be able to say which one happened. Without -ErrorAction Stop a
# refused read (Access denied unelevated) degrades to an empty list and looks
# exactly like an unpopulated class.
_ACPI_SECTION = r"""
$out.acpi_thermal = @()
$out.acpi_error = $null
try {
  $out.acpi_thermal = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'MSAcpi_ThermalZoneTemperature' -ErrorAction Stop |
    Select-Object InstanceName, CurrentTemperature)
} catch { $out.acpi_error = "$($_.Exception.Message)" }
"""

# Intel DPTF thermal zones. On this class of machine MSAcpi_ThermalZoneTemperature
# answers "Not supported", while EsifDeviceInformation -- a dynamic class served
# by the generic WMI provider for the "Intel(R) Dynamic Tuning Processor
# Participant" -- carries real temperatures and per-zone power. It is *one*
# source among several: it is tried first because it is the platform's own
# sensor feed, while the rest are optional third-party providers.
_ESIF_SECTION = r"""
$out.esif_zones = @()
$out.esif_error = $null
try {
  $out.esif_zones = @(Get-CimInstance -Namespace 'root/wmi' -ClassName 'EsifDeviceInformation' -ErrorAction Stop |
    Select-Object InstanceName, Temperature, Power, Ac0TripPoint, Ac1TripPoint, CrtTripPoint, Active)
} catch { $out.esif_error = "$($_.Exception.Message)" }
"""

_SCRIPT_FOOTER = r"""
$out | ConvertTo-Json -Compress -Depth 4
"""

#: Volatile sections: re-read on every refresh, but only for the providers that
#: actually answered the one-off probe. Everything absent at probe time is never
#: queried again for the lifetime of the process.
_VOLATILE_SECTIONS: dict[str, str] = {
    "dcim_sensors": _DCIM_SECTION,
    "lhm_sensors": _LHM_SECTION,
    "ohm_sensors": _OHM_SECTION,
    "acpi_thermal": _ACPI_SECTION,
    "esif_zones": _ESIF_SECTION,
}

#: The full probe. Its first use tells the backend which providers exist; later
#: refreshes are assembled from the sections that answered (plus the volatile
#: battery fields when the native power-status read is unavailable).
TELEMETRY_SCRIPT = (
    _SCRIPT_PRELUDE
    + _BATTERY_SECTION
    + _BATTERY_STATIC_SECTION
    + _BATTERY_FULL_SECTION
    + _SMBIOS_SECTION
    + _DCIM_SECTION
    + _LHM_SECTION
    + _OHM_SECTION
    + _ACPI_SECTION
    + _ESIF_SECTION
    + _SCRIPT_FOOTER
)


@dataclass
class RawTelemetry:
    """Decoded JSON sections, before interpretation."""

    battery: list[dict[str, Any]] = field(default_factory=list)
    battery_static: list[dict[str, Any]] = field(default_factory=list)
    battery_full: list[dict[str, Any]] = field(default_factory=list)
    dcim_sensors: list[dict[str, Any]] = field(default_factory=list)
    lhm_sensors: list[dict[str, Any]] = field(default_factory=list)
    #: OpenHardwareMonitor rows, same shape as lhm_sensors.
    ohm_sensors: list[dict[str, Any]] = field(default_factory=list)
    acpi_thermal: list[dict[str, Any]] = field(default_factory=list)
    #: Intel DPTF thermal zones from ``root\wmi :: EsifDeviceInformation``.
    esif_zones: list[dict[str, Any]] = field(default_factory=list)
    #: Why the DPTF read produced nothing, when it failed (e.g. ``Access
    #: denied`` unelevated). ``None`` means the query itself succeeded.
    esif_error: str | None = None
    #: Why the ACPI thermal-zone read produced nothing, when it failed.
    acpi_error: str | None = None
    #: Base64 of ``MSSmBios_RawSMBiosTables.SMBiosData``, or ``None`` when the
    #: raw table could not be read. Decoded by :func:`parse_smbios_type22`.
    smbios_raw: str | None = None
    #: Why the raw SMBIOS table read produced nothing, when it failed.
    smbios_error: str | None = None
    #: Why the BatteryStaticData read produced nothing, when it failed. Kept so
    #: a missing design capacity can name the exact error instead of vanishing.
    battery_static_error: str | None = None
    #: Why the BatteryFullChargedCapacity read produced nothing, when it failed.
    battery_full_error: str | None = None


def _as_list(value: Any) -> list[dict[str, Any]]:
    """PowerShell emits an object rather than an array for single results."""
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# ---------------------------------------------------------------------------
# SMBIOS Type 22 (Portable Battery)
# ---------------------------------------------------------------------------
#: SMBIOS structure type for the Portable Battery record.
SMBIOS_TYPE_PORTABLE_BATTERY = 22

#: Offsets inside the formatted area of a Type 22 structure.
_SMBIOS_BATTERY_OFFSETS = {
    "manufacturer": 0x05,
    "manufacture_date": 0x06,
    "serial_number": 0x07,
    "device_name": 0x08,
    "design_capacity": 0x0A,
    "design_voltage": 0x0C,
    "design_capacity_multiplier": 0x15,
}


@dataclass(frozen=True)
class PortableBattery:
    """What SMBIOS Type 22 reports about the battery installed in the machine.

    ``design_capacity_mwh`` is ``DesignCapacity * DesignCapacityMultiplier``
    (SMBIOS 2.2 and later). On this XPS 13 7390 the firmware stores
    ``DesignCapacity = 4998`` and ``DesignCapacityMultiplier = 10``, giving
    49 980 mWh; the ratio against the firmware's full-charge capacity
    (45 167 / 49 980 = 90.4 %) is what confirms that reading of the fields.
    """

    design_capacity_mwh: int | None = None
    design_voltage_mv: int | None = None
    design_capacity_multiplier: int | None = None
    manufacturer: str | None = None
    serial_number: str | None = None
    device_name: str | None = None
    manufacture_date: str | None = None


def _u16(blob: bytes | bytearray, offset: int) -> int | None:
    """Little-endian unsigned 16-bit field, or None when it is out of range."""
    if offset < 0 or offset + 1 >= len(blob):
        return None
    return int(blob[offset]) | (int(blob[offset + 1]) << 8)


def _smbios_strings(data: bytes, start: int) -> list[str]:
    """Read the string-set that follows one SMBIOS formatted area.

    Strings are NUL-terminated and the set ends with an extra NUL (a double NUL
    after the last string). A malformed/truncated set is read up to the point
    it stops making sense rather than raising: SMBIOS is firmware data, not
    something this app controls.
    """
    strings: list[str] = []
    cursor = start
    while cursor < len(data):
        end = data.find(b"\x00", cursor)
        if end < 0 or end == cursor:
            break  # unterminated, or the double-NUL terminator
        strings.append(data[cursor:end].decode("ascii", errors="replace"))
        cursor = end + 1
    return strings


def _portable_battery_from_structure(
    structure: bytes, strings: list[str]
) -> PortableBattery | None:
    raw_capacity = _u16(structure, _SMBIOS_BATTERY_OFFSETS["design_capacity"])
    if not raw_capacity:
        return None

    multiplier: int | None = None
    multiplier_offset = _SMBIOS_BATTERY_OFFSETS["design_capacity_multiplier"]
    if len(structure) > multiplier_offset:
        multiplier = int(structure[multiplier_offset]) or None

    # SMBIOS 2.2+ expresses design capacity as DesignCapacity x
    # DesignCapacityMultiplier; versions before that stored mWh directly, which
    # the absent/zero multiplier handles.
    design_capacity_mwh = raw_capacity * (multiplier or 1)

    def text(field: str) -> str | None:
        offset = _SMBIOS_BATTERY_OFFSETS[field]
        if len(structure) <= offset:
            return None
        index = int(structure[offset])
        if not 1 <= index <= len(strings):
            return None
        value = strings[index - 1].strip()
        return value or None

    return PortableBattery(
        design_capacity_mwh=design_capacity_mwh,
        design_voltage_mv=_u16(structure, _SMBIOS_BATTERY_OFFSETS["design_voltage"])
        or None,
        design_capacity_multiplier=multiplier,
        manufacturer=text("manufacturer"),
        serial_number=text("serial_number"),
        device_name=text("device_name"),
        manufacture_date=text("manufacture_date"),
    )


def parse_smbios_type22(data: bytes | bytearray | None) -> PortableBattery | None:
    """Find and decode the first SMBIOS Type 22 structure in a raw table.

    ``data`` is ``root\\wmi :: MSSmBios_RawSMBiosTables.SMBiosData`` verbatim.
    Returns ``None`` when the table is empty/truncated or has no usable Type 22
    record -- callers must treat that as "no design capacity", never as zero.
    """
    if not data:
        return None
    blob = bytes(data)
    offset = 0
    while offset + 4 <= len(blob):
        structure_type = blob[offset]
        length = blob[offset + 1]
        if length < 4 or offset + length > len(blob):
            break
        if structure_type == SMBIOS_TYPE_PORTABLE_BATTERY:
            strings = _smbios_strings(blob, offset + length)
            return _portable_battery_from_structure(
                blob[offset:offset + length], strings
            )
        # Skip the formatted area and then its NUL-terminated string set. A
        # structure with no strings still ends with the double NUL.
        end = offset + length
        while end + 1 < len(blob) and not (blob[end] == 0 and blob[end + 1] == 0):
            end += 1
        if end + 1 >= len(blob):
            break
        offset = end + 2
    return None


def portable_battery_from_telemetry(raw: RawTelemetry) -> PortableBattery | None:
    """Decode the raw SMBIOS section; ``None`` when it is absent or unusable."""
    if not raw.smbios_raw:
        return None
    try:
        data = base64.b64decode(raw.smbios_raw, validate=False)
    except (TypeError, ValueError):
        log.debug("could not decode the raw SMBIOS table", exc_info=True)
        return None
    return parse_smbios_type22(data)


def parse_telemetry_json(payload: str) -> RawTelemetry:
    """Decode the PowerShell JSON document into :class:`RawTelemetry`."""
    payload = (payload or "").strip()
    if not payload:
        return RawTelemetry()
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        log.warning("could not decode WMI telemetry JSON")
        return RawTelemetry()
    if not isinstance(data, dict):
        return RawTelemetry()
    return RawTelemetry(
        battery=_as_list(data.get("battery")),
        battery_static=_as_list(data.get("battery_static")),
        battery_full=_as_list(data.get("battery_full")),
        dcim_sensors=_as_list(data.get("dcim_sensors")),
        lhm_sensors=_as_list(data.get("lhm_sensors")),
        ohm_sensors=_as_list(data.get("ohm_sensors")),
        acpi_thermal=_as_list(data.get("acpi_thermal")),
        esif_zones=_as_list(data.get("esif_zones")),
        esif_error=_str(data.get("esif_error")),
        acpi_error=_str(data.get("acpi_error")),
        smbios_raw=_str(data.get("smbios_raw")),
        smbios_error=_str(data.get("smbios_error")),
        battery_static_error=_str(data.get("battery_static_error")),
        battery_full_error=_str(data.get("battery_full_error")),
    )


# ---------------------------------------------------------------------------
# Volatile battery fields: the OS's own power-status API
# ---------------------------------------------------------------------------
#
# The fields that change on every poll are only the charge percentage, whether
# AC is connected and whether the battery is charging. Asking PowerShell/WMI for
# them costs a process spawn plus a CIM query -- measured at ~2.5 s on the test
# laptop, which is more than the whole status-poll budget. Windows exposes the
# same three facts through ``GetSystemPowerStatus``, a kernel32 call that costs
# microseconds and is what the taskbar's own battery indicator uses.
#
# The static battery data (design capacity, full-charge capacity, model name)
# cannot be read this way; it is probed through WMI once per process and cached.
# If the native call is unavailable for any reason, the code falls back to the
# WMI battery section unchanged -- it never invents a percentage.


@dataclass(frozen=True)
class NativePowerStatus:
    """The volatile battery state from ``GetSystemPowerStatus``."""

    percent: int | None
    plugged_in: bool | None
    charging: bool | None
    #: False when the OS reports there is no system battery at all (a desktop).
    has_battery: bool = True


#: ``GetSystemPowerStatus`` constants (winbase.h).
_BATTERY_FLAG_NO_BATTERY = 128
_BATTERY_FLAG_UNKNOWN = 255
_BATTERY_FLAG_CHARGING = 8
_AC_LINE_UNKNOWN = 255
_BATTERY_PERCENT_UNKNOWN = 255


def _read_native_power_status() -> NativePowerStatus | None:
    """Charge percentage / AC / charging from the OS, or ``None`` if unavailable.

    Read-only, no subprocess, and deliberately guarded: this module is imported
    and tested on Linux, where ``ctypes.WinDLL`` does not exist. A failure here
    is never fatal -- the caller falls back to the WMI battery section.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _SystemPowerStatus(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", wintypes.BYTE),
                ("BatteryFlag", wintypes.BYTE),
                ("BatteryLifePercent", wintypes.BYTE),
                ("SystemStatusFlag", wintypes.BYTE),
                ("BatteryLifeTime", wintypes.DWORD),
                ("BatteryFullLifeTime", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        getter = kernel32.GetSystemPowerStatus
        getter.argtypes = [ctypes.POINTER(_SystemPowerStatus)]
        getter.restype = wintypes.BOOL
        status = _SystemPowerStatus()
        if not getter(ctypes.byref(status)):
            log.debug("GetSystemPowerStatus failed; falling back to WMI for battery state")
            return None

        flag = int(status.BatteryFlag)
        if flag == _BATTERY_FLAG_NO_BATTERY:
            # A desktop, or the OS refuses to say: do not claim a battery.
            return NativePowerStatus(
                percent=None, plugged_in=None, charging=None, has_battery=False
            )
        if flag == _BATTERY_FLAG_UNKNOWN:
            return None
        percent = int(status.BatteryLifePercent)
        ac_line = int(status.ACLineStatus)
        plugged_in = None if ac_line == _AC_LINE_UNKNOWN else bool(ac_line)
        return NativePowerStatus(
            percent=None if percent == _BATTERY_PERCENT_UNKNOWN else percent,
            plugged_in=plugged_in,
            charging=bool(flag & _BATTERY_FLAG_CHARGING),
        )
    except Exception:  # noqa: BLE001 - optional acceleration, never fatal
        log.debug("native power-status read unavailable", exc_info=True)
        return None


def _native_battery_row(status: NativePowerStatus) -> dict[str, Any]:
    """Express the native read in the shape the WMI battery row uses.

    ``battery_from_telemetry`` already understands ``Win32_Battery`` semantics
    (``BatteryStatus`` codes 1/2/6 and ``EstimatedChargeRemaining``), so mapping
    the native flags onto that shape keeps one interpretation path and one set of
    documented rules instead of a second, subtly different one.
    """
    row: dict[str, Any] = {}
    if status.percent is not None:
        row["EstimatedChargeRemaining"] = status.percent
    if status.plugged_in is None:
        return row
    if status.charging and status.plugged_in:
        row["BatteryStatus"] = 6  # charging
    elif status.plugged_in:
        row["BatteryStatus"] = 2  # on AC, not charging
    else:
        row["BatteryStatus"] = 1  # discharging
    return row


# Win32_Battery.BatteryStatus: 1 = discharging, 2 = on AC, 3-5 = charging states,
# 6-9 = charging, 11 = partially charged. Treat >= 2 as "external power present".
_CHARGING_CODES = {6, 7, 8, 9, 11}

#: Design-capacity sources, in the order they are tried, for the provenance
#: note and for the "why is health null" explanation. Dell's firmware commonly
#: leaves Win32_Battery empty; BatteryStaticData is the direct WMI class but is
#: unusable on this model; SMBIOS Type 22 is the source that works here.
DESIGN_CAPACITY_SOURCES = (
    "Win32_Battery.DesignCapacity",
    r"root\wmi :: BatteryStaticData.DesignedCapacity",
    r"SMBIOS Type 22 (Portable Battery) via root\wmi :: MSSmBios_RawSMBiosTables",
)

#: Full-charge-capacity sources, in the order they are tried.
FULL_CAPACITY_SOURCES = (
    "Win32_Battery.FullChargeCapacity",
    r"root\wmi :: BatteryFullChargedCapacity",
)


def _design_capacity(raw: RawTelemetry) -> tuple[int | None, str | None]:
    """Design capacity in mWh and the source it came from, or ``(None, None)``.

    Tried in :data:`DESIGN_CAPACITY_SOURCES` order. The value is never
    synthesised: a source that reports 0 or nothing is skipped.
    """
    entry = raw.battery[0] if raw.battery else {}
    design = _int(entry.get("DesignCapacity"))
    if design and design > 0:
        return design, DESIGN_CAPACITY_SOURCES[0]

    # Dell usually reports 0 in Win32_Battery, so root/wmi is tried next.
    if raw.battery_static:
        design = _int(raw.battery_static[0].get("DesignedCapacity"))
        if design and design > 0:
            return design, DESIGN_CAPACITY_SOURCES[1]

    # The class above answers "Generic failure" on the XPS 13 7390, even
    # elevated; SMBIOS Type 22 is readable unelevated and carries the same
    # number (49 980 mWh here).
    battery = portable_battery_from_telemetry(raw)
    if battery is not None and battery.design_capacity_mwh:
        return battery.design_capacity_mwh, DESIGN_CAPACITY_SOURCES[2]
    return None, None


def _full_capacity(raw: RawTelemetry) -> tuple[int | None, str | None]:
    """Full-charge capacity in mWh and the source it came from."""
    entry = raw.battery[0] if raw.battery else {}
    full = _int(entry.get("FullChargeCapacity"))
    if full and full > 0:
        return full, FULL_CAPACITY_SOURCES[0]
    if raw.battery_full:
        full = _int(raw.battery_full[0].get("FullChargedCapacity"))
        if full and full > 0:
            return full, FULL_CAPACITY_SOURCES[1]
    return None, None


def battery_from_telemetry(raw: RawTelemetry, *, source: str = "wmi") -> BatteryStatus | None:
    """Interpret the battery sections into a single :class:`BatteryStatus`.

    ``health_percent`` is design-relative and uses the documented formula
    ``full-charge capacity / design capacity * 100``. Both sides can come from
    different sources -- see :data:`DESIGN_CAPACITY_SOURCES` and
    :data:`FULL_CAPACITY_SOURCES` -- and the resulting source is described by
    :func:`battery_health_note`. When no design capacity is readable the health
    figure stays ``None`` rather than being guessed.
    """
    if not (raw.battery or raw.battery_static or raw.battery_full or raw.smbios_raw):
        return None

    entry = raw.battery[0] if raw.battery else {}
    percent = _int(entry.get("EstimatedChargeRemaining"))
    status_code = _int(entry.get("BatteryStatus"))
    plugged_in = None if status_code is None else status_code >= 2
    charging = None if status_code is None else status_code in _CHARGING_CODES

    design, _design_source = _design_capacity(raw)
    full, _full_source = _full_capacity(raw)

    health = None
    if design and full and design > 0:
        health = round(full / design * 100, 1)

    return BatteryStatus(
        percent=percent,
        plugged_in=plugged_in,
        charging=charging,
        health_percent=health,
        design_capacity_mwh=design or None,
        full_capacity_mwh=full or None,
        source=source,
    )


def _design_capacity_attempts(raw: RawTelemetry) -> str:
    """What each design-capacity source answered, for the "health is null" note."""
    entry = raw.battery[0] if raw.battery else {}
    win32_design = _int(entry.get("DesignCapacity"))
    win32_text = f"{win32_design} mWh" if win32_design else "empty"

    if raw.battery_static_error:
        static_text = f"failed: {raw.battery_static_error}"
    elif raw.battery_static:
        value = _int(raw.battery_static[0].get("DesignedCapacity"))
        static_text = f"{value} mWh" if value else "reported no design capacity"
    else:
        static_text = "returned no instance"

    smbios = portable_battery_from_telemetry(raw)
    if raw.smbios_error:
        smbios_text = f"failed: {raw.smbios_error}"
    elif not raw.smbios_raw:
        smbios_text = "returned no SMBIOS data"
    elif smbios is None:
        smbios_text = "no Type 22 (Portable Battery) structure found"
    else:
        smbios_text = f"{smbios.design_capacity_mwh} mWh"

    return (
        f"{DESIGN_CAPACITY_SOURCES[0]} ({win32_text}); "
        f"{DESIGN_CAPACITY_SOURCES[1]} ({static_text}); "
        f"{DESIGN_CAPACITY_SOURCES[2]} ({smbios_text})"
    )


def battery_health_note(raw: RawTelemetry) -> str | None:
    """Provenance for the health figure, or the reason it is unavailable.

    Health is a ratio, so the figure is meaningless without saying what it is a
    ratio of. This note names both capacities, the formula, and the exact source
    of each. When no design capacity could be read it names every source tried
    and what it answered -- a silent ``None`` is not an explanation.

    Returns ``None`` when the telemetry contains no battery information at all
    (a desktop), so the caller keeps its existing "no battery" message.
    """
    if not (raw.battery or raw.battery_static or raw.battery_full or raw.smbios_raw):
        return None

    design, design_source = _design_capacity(raw)
    full, full_source = _full_capacity(raw)
    if design and full:
        health = round(full / design * 100, 1)
        return (
            f"Battery health {health}% is design-relative: full-charge capacity "
            f"/ design capacity ({full} / {design} mWh). Design capacity from "
            f"{design_source}; full-charge capacity from {full_source}."
        )

    parts = ["Battery health is unavailable: no usable design capacity was found."]
    if full:
        parts.append(f"Full-charge capacity is {full} mWh ({full_source}).")
    else:
        parts.append("Full-charge capacity could not be read either.")
    parts.append(f"Sources tried: {_design_capacity_attempts(raw)}.")
    return " ".join(parts)


def _dcim_is_fan(entry: dict[str, Any]) -> bool:
    name = str(entry.get("ElementName") or "").lower()
    units = str(entry.get("BaseUnits") or "").lower()
    return name.startswith("fan") or units in {"rpm", "revolutions per minute"}


def fans_from_telemetry(raw: RawTelemetry) -> list[FanReading]:
    """Fan RPM from Dell Command | Monitor's DCIM_NumericSensor class.

    Read-only by design: on an XPS 13 the fan is owned by the EC/BIOS, and the
    SMI-based manual fan control that works on Alienware/G-series requires a
    signed kernel driver we deliberately do not ship.
    """
    fans: list[FanReading] = []
    for entry in raw.dcim_sensors:
        if not _dcim_is_fan(entry):
            continue
        rpm = _int(entry.get("CurrentReading"))
        if rpm is None:
            continue
        fans.append(
            FanReading(
                name=str(entry.get("ElementName") or entry.get("DeviceID") or "Fan"),
                rpm=rpm,
                source="wmi:dcim",
            )
        )
    return fans


#: Every provider the temperature cascade can use, in the order it tries them.
#: The no-source message spells these out so the user can see what was attempted
#: instead of being told to "run as administrator" on a machine that cannot help.
#: Dell Command | Monitor is listed as optional on purpose: it is one provider
#: among several, not a requirement.
TEMPERATURE_PROVIDERS = (
    r"Intel DPTF thermal zones (root\wmi :: EsifDeviceInformation)",
    "LibreHardwareMonitor (root/LibreHardwareMonitor :: Sensor)",
    "OpenHardwareMonitor (root/OpenHardwareMonitor :: Sensor)",
    r"Dell Command | Monitor, optional (root/dcim/sysman :: DCIM_NumericSensor)",
    r"HWiNFO registry report, optional (HKLM\SOFTWARE\HWiNFO64\VSB)",
    r"ACPI thermal zone (root\wmi :: MSAcpi_ThermalZoneTemperature)",
)


def _monitor_temperatures(entries: Iterable[dict[str, Any]], source: str) -> list[TemperatureReading]:
    """Normalise LibreHardwareMonitor / OpenHardwareMonitor ``Sensor`` rows.

    Average and max rows are skipped: they duplicate the per-core readings and
    would crowd out the package temperature that the UI shows first.
    """
    readings: list[TemperatureReading] = []
    for entry in entries:
        if str(entry.get("SensorType") or "").lower() != "temperature":
            continue
        value = _float(entry.get("Value"))
        if value is None:
            continue
        name = str(entry.get("Name") or "Sensor")
        if "average" in name.lower() or "max" in name.lower():
            continue
        readings.append(TemperatureReading(name=name, celsius=value, source=source))
    return readings


def _dcim_temperatures(entries: Iterable[dict[str, Any]]) -> list[TemperatureReading]:
    """Temperature probes reported by Dell Command | Monitor, if installed."""
    readings: list[TemperatureReading] = []
    for entry in entries:
        if _dcim_is_fan(entry):
            continue
        name = str(entry.get("ElementName") or "")
        units = str(entry.get("BaseUnits") or "").lower()
        sensor_type = str(entry.get("SensorType") or "").lower()
        looks_like_temp = (
            "temp" in name.lower()
            or "temp" in sensor_type
            or units in {"degrees c", "degree c", "c", "celsius"}
        )
        if not looks_like_temp:
            continue
        value = _float(entry.get("CurrentReading"))
        if value is None:
            continue
        readings.append(
            TemperatureReading(name=name or "Temperature probe", celsius=value, source="wmi:dcim")
        )
    return readings


def _dptf_temperatures(entries: Iterable[dict[str, Any]]) -> list[TemperatureReading]:
    """Intel DPTF thermal zones, hottest first.

    This is the platform's own sensor feed on an XPS 13 7390: the firmware gives
    one entry per DPTF thermal zone, each with a temperature and sometimes a
    per-zone power. Zones are *not named* -- the firmware gives an instance name
    and an index, not "CPU" or "SKIN" -- so they are labelled by index rather
    than guessed at. Zones reporting 0 C are unused and are dropped; 0 is a
    sentinel, not a reading.
    """
    zones: list[TemperatureReading] = []
    for index, entry in enumerate(entries):
        celsius = _float(entry.get("Temperature"))
        if celsius is None or celsius <= 0:
            continue
        power = _float(entry.get("Power"))
        label = f"DPTF zone {index}"
        if power:
            label += f" ({power:.0f} mW)"
        zones.append(TemperatureReading(name=label, celsius=celsius, source="wmi:dptf"))
    # Hottest first: the first reading is what the UI shows as "the"
    # temperature, and on this machine that is the CPU-side zone.
    zones.sort(key=lambda reading: reading.celsius, reverse=True)
    return zones


def _hwinfo_entries(entries: Iterable[Any] | None) -> Iterable[Any]:
    """Resolve the HWiNFO rows, reading the registry only when needed.

    ``entries`` is injected by tests; ``None`` means "read HWiNFO's registry
    report now". That read happens here, at the bottom of the cascade, so a
    machine whose first source works never touches the registry at all.
    """
    if entries is not None:
        return entries
    try:
        from ..vendorsensors import hwinfo_temperature_sensors

        return hwinfo_temperature_sensors()
    except Exception as exc:  # noqa: BLE001 - optional source, never fatal
        log.debug("HWiNFO temperature fallback failed: %s", exc)
        return ()


def _hwinfo_temperatures(entries: Iterable[Any]) -> list[TemperatureReading]:
    """Turn HWiNFO's registry rows into temperature readings.

    ``entries`` are :class:`xpshelper.vendorsensors.VendorSensor` objects. Only
    temperature rows in a physically plausible range are kept, so a mis-parsed
    registry row cannot surface as a reading.
    """
    readings: list[TemperatureReading] = []
    for entry in entries:
        if getattr(entry, "kind", None) != "temperature":
            continue
        value = _float(getattr(entry, "value", None))
        if value is None or not (-20.0 <= value <= 150.0):
            continue
        name = str(getattr(entry, "name", "") or "HWiNFO sensor")
        readings.append(TemperatureReading(name=name, celsius=value, source="hwinfo"))
    return readings


def _acpi_temperatures(entries: Iterable[dict[str, Any]]) -> list[TemperatureReading]:
    """The ACPI thermal zone, reported in tenths of a degree Kelvin."""
    readings: list[TemperatureReading] = []
    for entry in entries:
        raw_value = _float(entry.get("CurrentTemperature"))
        if raw_value is None:
            continue
        celsius = raw_value / 10.0 - 273.15
        if -20 <= celsius <= 150:  # discard nonsense readings
            readings.append(
                TemperatureReading(name="ACPI thermal zone", celsius=celsius, source="wmi:acpi")
            )
    return readings


def temperatures_from_telemetry(
    raw: RawTelemetry,
    *,
    hwinfo: Iterable[Any] | None = None,
) -> list[TemperatureReading]:
    """Temperatures from the first provider that yields a reading.

    Providers are tried in a fixed order and the first one with data wins, so a
    machine never shows the same sensor twice from two different stacks:

      1. Intel DPTF thermal zones (``root\\wmi :: EsifDeviceInformation``).
      2. LibreHardwareMonitor, then OpenHardwareMonitor (WMI ``Sensor``).
      3. Dell Command | Monitor probes (``DCIM_NumericSensor``), if installed.
      4. HWiNFO's registry report, if the user enabled "Report to Registry".
      5. ACPI thermal zone -- coarse, and "Not supported" on this class of
         machine, but the one source that can exist on older machines.

    ``hwinfo`` is test injection for step 4. Leaving it as ``None`` reads
    HWiNFO's registry only if steps 1-3 all came back empty.

    An empty list is a legitimate answer: it means no provider had a reading.
    :func:`no_temperature_source_note` turns that into an honest explanation.
    """
    readings = _dptf_temperatures(raw.esif_zones)
    if readings:
        return readings

    readings = _monitor_temperatures(raw.lhm_sensors, "wmi:lhm")
    if readings:
        return readings

    readings = _monitor_temperatures(raw.ohm_sensors, "wmi:ohm")
    if readings:
        return readings

    readings = _dcim_temperatures(raw.dcim_sensors)
    if readings:
        return readings

    readings = _hwinfo_temperatures(_hwinfo_entries(hwinfo))
    if readings:
        return readings

    return _acpi_temperatures(raw.acpi_thermal)


def _elevated_now() -> bool | None:
    """Whether this process is elevated, or ``None`` when that is unknown."""
    try:
        from ..elevate import is_elevated

        return bool(is_elevated())
    except Exception:  # noqa: BLE001 - a diagnostic note must never fail
        log.debug("could not determine whether this process is elevated", exc_info=True)
        return None


def no_temperature_source_note(raw: RawTelemetry) -> str:
    """Plain-language explanation used when every provider came back empty.

    It names every provider that was tried and separates the two failure modes
    that used to be conflated in one misleading message: a provider answering
    with no data (a platform limitation, common on this class of machine) and a
    read refused for lack of privileges. Blaming elevation when the process is
    already elevated is explicitly avoided.
    """
    parts = [
        "No temperature source is available on this machine. Tried: "
        + "; ".join(TEMPERATURE_PROVIDERS)
        + "."
    ]
    if raw.esif_error:
        parts.append(f"The Intel DPTF read answered: {raw.esif_error}.")
    if raw.acpi_error:
        parts.append(f"The ACPI thermal-zone read answered: {raw.acpi_error}.")
    elevated = _elevated_now()
    if elevated is True:
        if raw.esif_error and "access denied" in raw.esif_error.lower():
            parts.append(
                "The Intel DPTF read still answered 'Access denied' even though "
                "this process reports being elevated; a refused read is not the "
                "normal failure mode when elevated, so that result is suspect."
            )
        else:
            parts.append(
                "This process is elevated, so access rights are not the cause: the "
                "providers above returned no reading. That is a platform limitation, "
                "not a configuration mistake."
            )
    elif elevated is False:
        if raw.esif_error and "access denied" in raw.esif_error.lower():
            parts.append(
                "This process is not elevated and the Intel DPTF class refused the "
                "read with 'Access denied', so an elevated read may help. It is not "
                "a guarantee: on this platform the DPTF class can also return no "
                "zones when read elevated."
            )
        else:
            parts.append(
                "This process is not elevated. The Intel DPTF class needs "
                "administrator rights, so an elevated read may help, but the other "
                "providers can also simply have no reading."
            )
    parts.append(
        "Dell Command | Monitor is one optional provider, not a requirement: "
        "any of the providers above is enough on its own."
    )
    return " ".join(parts)


@dataclass
class _StaticBatteryData:
    """Battery facts that do not change while the process runs.

    Cached for the process lifetime so a poll never re-queries them: design
    capacity, full-charge capacity, model name and the raw SMBIOS table (which
    carries the design capacity on this firmware). Only the charge percentage,
    AC state and charging flag are re-read per poll.
    """

    #: Static keys from the Win32_Battery row (Name, DesignCapacity, FullChargeCapacity).
    battery_row: dict[str, Any] = field(default_factory=dict)
    battery_static: list[dict[str, Any]] = field(default_factory=list)
    battery_full: list[dict[str, Any]] = field(default_factory=list)
    smbios_raw: str | None = None
    battery_static_error: str | None = None
    battery_full_error: str | None = None
    smbios_error: str | None = None


def _static_battery_row(raw: RawTelemetry) -> dict[str, Any]:
    """The genuinely static fields of the Win32_Battery row, if reported.

    DesignCapacity is 0 on Dell firmware far more often than it is useful, and a
    zero must never displace a value another source supplied, so only real values
    are kept.
    """
    row: dict[str, Any] = {}
    if raw.battery:
        entry = raw.battery[0]
        for key in ("Name", "DesignCapacity", "FullChargeCapacity"):
            value = entry.get(key)
            if value not in (None, "", 0):
                row[key] = value
    return row


class WmiTelemetryBackend:
    """Reads battery, temperatures and fan speeds on Windows."""

    name = "wmi"

    #: How long an elevation-gated DPTF zone read is reused before a background
    #: refresh is started. The helper round trip costs several seconds on the
    #: test laptop, so it must not sit on the status-poll path: a minute-old
    #: temperature is far more useful than a worker that is busy for eight
    #: seconds right after the user clicked something.
    ESIF_TTL_SECONDS = 60.0

    #: Upper bound for the privileged ESIF read, so a hung helper cannot outlive
    #: the caller's patience even though the helper's own default is 180 s.
    ESIF_TIMEOUT_SECONDS = 30.0

    def __init__(self, *, timeout: int = 25, esif_ttl: float | None = None) -> None:
        self.timeout = timeout
        #: Set when the last refresh failed, so `doctor` can explain why.
        self.last_error: str | None = None
        self._cache: RawTelemetry | None = None
        # Provider availability probe: one full query per process, then only the
        # sections that answered are queried again.
        self._probed = False
        #: Set when the one-off probe failed outright (no PowerShell, a hang, a
        #: broken WMI service). Retrying a broken probe on every poll would pay
        #: its timeout every poll; last_error keeps the explanation instead.
        self._wmi_disabled = False
        self._live_sections: tuple[str, ...] = ()
        self._static = _StaticBatteryData()
        self._probe_context: RawTelemetry | None = None
        #: The last snapshot's volatile battery fields came from the native API.
        self._native_used = False
        # DPTF/ESIF cache (see ``ESIF_TTL_SECONDS``).
        self._esif_ttl = self.ESIF_TTL_SECONDS if esif_ttl is None else float(esif_ttl)
        self._esif_supported: bool | None = None
        self._esif_zones: list[dict[str, Any]] | None = None
        self._esif_error: str | None = None
        self._esif_at = 0.0
        self._esif_thread: threading.Thread | None = None
        self._esif_lock = threading.Lock()

    @property
    def available(self) -> bool:
        return sys.platform == "win32"

    def _now(self) -> float:
        """Monotonic clock. A method so tests can advance it deterministically."""
        return time.monotonic()

    # -- refresh ----------------------------------------------------------
    def refresh(self) -> RawTelemetry:
        """Read the current telemetry in **at most one** PowerShell call.

        The first call of a process runs the full probe script and remembers
        which providers answered; later calls query only those providers, and
        only for volatile values -- static battery data is cached for the
        process lifetime. When nothing volatile needs WMI (this laptop, where
        the only live temperature source is elevation-gated), no PowerShell is
        spawned at all and a warm refresh is effectively free.
        """
        if not self.available:
            self.last_error = "WMI telemetry is only available on Windows."
            return RawTelemetry()

        native = _read_native_power_status()

        if not self._probed:
            raw = self._run_script(TELEMETRY_SCRIPT, label="provider probe")
            if raw is None:
                # No PowerShell, a hang, or a broken WMI service. Do not pay for
                # the probe again on every poll: the failure is recorded in
                # last_error, and the native fields still work where available.
                self._probed = True
                self._wmi_disabled = True
                return RawTelemetry()
            self._overlay_native_battery(raw, native)
            self._record_probe(raw)
            return raw

        script = self._refresh_script(native)
        if script is None:
            raw = RawTelemetry()
            self.last_error = None
        else:
            raw = self._run_script(script, label="telemetry refresh") or RawTelemetry()
        self._merge_static(raw)
        self._overlay_native_battery(raw, native)
        return raw

    def _run_script(self, script: str, *, label: str) -> RawTelemetry | None:
        """Run one PowerShell script and decode it, or record why it failed."""
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                powershell_argv(script),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                errors="replace",
                **hidden_process_kwargs(),
            )
        except FileNotFoundError:
            self.last_error = "PowerShell was not found on PATH."
            return None
        except subprocess.TimeoutExpired:
            self.last_error = f"WMI {label} timed out after {self.timeout}s."
            return None

        if proc.returncode != 0 and not (proc.stdout or "").strip():
            self.last_error = f"PowerShell exited {proc.returncode}: {(proc.stderr or '').strip()[:400]}"
            return None

        self.last_error = None
        return parse_telemetry_json(proc.stdout)

    def _refresh_script(self, native: NativePowerStatus | None) -> str | None:
        """The one PowerShell script for a warm refresh, or ``None`` for none.

        Only volatile battery fields (when the native API did not answer) and the
        providers that answered the probe are included. Static battery classes --
        design capacity, full-charge capacity, raw SMBIOS -- are never queried
        again: they do not change while the process runs.
        """
        sections: list[str] = []
        if self._wmi_disabled:
            return None
        if native is None:
            sections.append(_BATTERY_SECTION)
        for name, fragment in _VOLATILE_SECTIONS.items():
            if name in self._live_sections:
                sections.append(fragment)
        if not sections:
            return None
        return _SCRIPT_PRELUDE + "".join(sections) + _SCRIPT_FOOTER

    def _record_probe(self, raw: RawTelemetry) -> None:
        """Remember which providers answered, and cache the static battery data."""
        self._probe_context = raw
        self._live_sections = tuple(
            name for name in _VOLATILE_SECTIONS if getattr(raw, name)
        )
        self._static = _StaticBatteryData(
            battery_row=_static_battery_row(raw),
            battery_static=list(raw.battery_static),
            battery_full=list(raw.battery_full),
            smbios_raw=raw.smbios_raw,
            battery_static_error=raw.battery_static_error,
            battery_full_error=raw.battery_full_error,
            smbios_error=raw.smbios_error,
        )
        self._probed = True

    def _merge_static(self, raw: RawTelemetry) -> None:
        """Re-attach the probe's static battery data to a volatile refresh."""
        static = self._static
        if static.battery_static:
            raw.battery_static = list(static.battery_static)
        if static.battery_full:
            raw.battery_full = list(static.battery_full)
        if static.smbios_raw:
            raw.smbios_raw = static.smbios_raw
        # Error texts from the probe are evidence, not noise: keep them so a
        # "why is health null" note can still name the source that failed. A
        # live section's own fresh error wins over the recorded one.
        raw.battery_static_error = raw.battery_static_error or static.battery_static_error
        raw.battery_full_error = raw.battery_full_error or static.battery_full_error
        raw.smbios_error = raw.smbios_error or static.smbios_error
        if self._probe_context is not None:
            raw.esif_error = raw.esif_error or self._probe_context.esif_error
            raw.acpi_error = raw.acpi_error or self._probe_context.acpi_error
        if raw.battery and static.battery_row:
            entry = raw.battery[0]
            for key, value in static.battery_row.items():
                if entry.get(key) in (None, "", 0):
                    entry[key] = value

    def _overlay_native_battery(
        self, raw: RawTelemetry, native: NativePowerStatus | None
    ) -> None:
        """Use the OS's live charge/AC/charging values on top of cached statics."""
        self._native_used = native is not None and native.has_battery
        if not self._native_used or native is None:
            return
        row = dict(self._static.battery_row)
        row.update(_native_battery_row(native))
        if raw.battery:
            for key in ("Name", "DesignCapacity", "FullChargeCapacity"):
                value = raw.battery[0].get(key)
                if value not in (None, "", 0):
                    row.setdefault(key, value)
        raw.battery = [row]

    # -- elevation-gated DPTF thermal zones --------------------------------
    def _esif_helper_available(self) -> bool:
        """Whether the privileged DPTF read applies, decided once per process."""
        if self._esif_supported is not None:
            return self._esif_supported
        supported = False
        if sys.platform == "win32":
            try:
                from ..elevate import is_elevated
                from .. import privileged as priv

                if not priv.is_privileged_child() and not is_elevated():
                    supported = bool(priv.is_installed())
            except Exception as exc:  # noqa: BLE001 - never break a read
                log.debug(
                    "could not determine whether the helper can read DPTF: %s", exc
                )
                supported = False
        self._esif_supported = supported
        return supported

    def _esif_zones_cached(self) -> list[dict[str, Any]]:
        """DPTF zones from the helper, refreshed at most once per TTL.

        On this class of machine ``EsifDeviceInformation`` is refused unelevated
        and only the privileged helper can read it. That round trip costs seconds,
        so it must not sit on the status-poll path: the first read happens during
        the one-off capability probe, later polls are served from the cache, and
        an expired cache is refreshed on a background thread. A failed attempt is
        retried on the next TTL, never on every poll.
        """
        if not self._esif_helper_available():
            return []
        with self._esif_lock:
            zones = self._esif_zones
            first = zones is None
            stale = (not first) and (self._now() - self._esif_at) >= self._esif_ttl
            thread = self._esif_thread
            refreshing = thread is not None and thread.is_alive()
        if first:
            self._fetch_esif(background=False)
        elif stale and not refreshing:
            self._start_esif_refresh()
        with self._esif_lock:
            return list(self._esif_zones or [])

    def _start_esif_refresh(self) -> None:
        """Refresh the DPTF cache without blocking the caller."""
        with self._esif_lock:
            if self._esif_thread is not None and self._esif_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._fetch_esif,
                kwargs={"background": True},
                name="xpshelper-esif",
                daemon=True,
            )
            self._esif_thread = thread
        thread.start()

    def _fetch_esif(self, *, background: bool = False) -> None:
        """Read the DPTF zones through the privileged helper. Never raises.

        ``background`` refreshes give the helper lock zero wait time: if the user
        is doing a real write through the helper, a poll's sensor refresh must be
        dropped rather than queued ahead of (or behind) work the user asked for.
        """
        zones: list[dict[str, Any]] = []
        error: str | None = None
        try:
            from .. import privileged as priv

            result = priv.run_via_helper(
                priv.self_invocation(["sensors", "--json", "--esif-only"]),
                timeout=self.ESIF_TIMEOUT_SECONDS,
                lock_wait=0.0 if background else None,
            )
            if not result.ok:
                error = (result.stderr or result.stdout or "the helper failed").strip()[:200]
            else:
                payload = None
                for line in reversed((result.stdout or "").splitlines()):
                    if line.lstrip().startswith("{"):
                        payload = line
                        break
                if payload is None:
                    error = "the helper returned no result"
                else:
                    raw_zones = json.loads(payload).get("esif_zones")
                    if not isinstance(raw_zones, list):
                        error = "the helper returned no esif_zones list"
                    else:
                        zones = [zone for zone in raw_zones if isinstance(zone, dict)]
        except Exception as exc:  # noqa: BLE001 - sensors must never break status
            log.debug("ESIF read through the privileged helper failed: %s", exc)
            error = str(exc)[:200]
        with self._esif_lock:
            if error is None:
                self._esif_zones = zones
                self._esif_error = None
            else:
                if self._esif_zones is None:
                    self._esif_zones = []
                self._esif_error = error
                log.debug("ESIF helper read failed: %s", error)
            self._esif_at = self._now()

    # -- cached reads ------------------------------------------------------
    def _snapshot(self) -> RawTelemetry:
        if self._cache is None:
            self._cache = self.refresh()
        return self._cache

    def invalidate(self) -> None:
        """Drop the volatile snapshot so the next read refreshes it.

        Static battery data, the provider probe and the DPTF cache deliberately
        survive: re-reading those on every poll is exactly the cost this cache
        exists to remove. Use :meth:`reset` to drop everything.
        """
        self._cache = None

    def reset(self) -> None:
        """Drop every cache, including the provider probe and static battery data.

        Used by an explicit capability re-probe: providers can appear after the
        process starts (for example the user launches LibreHardwareMonitor), and
        an explicit refresh is allowed to pay for re-discovery.
        """
        self._cache = None
        self._probed = False
        self._wmi_disabled = False
        self._live_sections = ()
        self._static = _StaticBatteryData()
        self._probe_context = None
        self._native_used = False
        self._esif_supported = None
        with self._esif_lock:
            self._esif_zones = None
            self._esif_error = None
            self._esif_at = 0.0

    def read_battery(self) -> BatteryStatus | None:
        raw = self._snapshot()
        source = "win32" if self._native_used else "wmi"
        return battery_from_telemetry(raw, source=source)

    def read_temperatures(self) -> list[TemperatureReading]:
        raw = self._snapshot()
        if not raw.esif_zones:
            # Prefer the DPTF provider even when the zones come from the helper
            # rather than the direct query: same class, same interpretation. The
            # snapshot itself is left untouched, so it does not freeze the helper
            # cache -- the TTL belongs to ``_esif_zones_cached``.
            dptf = _dptf_temperatures(self._esif_zones_cached())
            if dptf:
                return dptf
        return temperatures_from_telemetry(raw)

    def read_vendor_sensors(self) -> list[Any]:
        """Sensors published by LibreHardwareMonitor, OpenHardwareMonitor or HWiNFO.

        These are the only route to real package power and the PL1/PL2 power
        limits on this machine: reading those means executing RDMSR, which needs a
        kernel driver that this project deliberately does not ship. An empty list
        is the normal answer when none of those programs is running.
        """
        from ..vendorsensors import hwinfo_sensors, sensors_from_wmi_entries

        raw = self._snapshot()
        collected: list[Any] = []
        collected.extend(sensors_from_wmi_entries(raw.lhm_sensors, "lhm"))
        collected.extend(sensors_from_wmi_entries(raw.ohm_sensors, "ohm"))
        collected.extend(hwinfo_sensors())
        return collected

    def read_fans(self) -> list[FanReading]:
        return fans_from_telemetry(self._snapshot())

    def describe(self) -> list[str]:
        notes: list[str] = []
        if not self.available:
            notes.append("WMI telemetry unavailable (not running on Windows).")
            return notes
        raw = self._snapshot()
        if self.last_error:
            notes.append(f"WMI read problem: {self.last_error}")
        if not (raw.battery or raw.battery_static or raw.battery_full or raw.smbios_raw):
            notes.append("No battery information was returned by WMI.")
        else:
            # Health is a ratio, and a bare "null" has no explanation. State the
            # formula and the source when it is available, or every source that
            # was tried and what it answered when it is not.
            health_note = battery_health_note(raw)
            if health_note:
                notes.append(health_note)
        if not self.read_temperatures():
            note_raw = raw
            if self._esif_error and not raw.esif_error:
                # The helper's own failure is evidence too; name it rather than
                # silently reporting the direct read's answer only.
                note_raw = RawTelemetry(
                    acpi_error=raw.acpi_error, esif_error=self._esif_error
                )
            notes.append(no_temperature_source_note(note_raw))
        if not any(_dcim_is_fan(e) for e in raw.dcim_sensors):
            notes.append(
                "No fan sensors were reported by any provider. Dell Command | "
                "Monitor's DCIM_NumericSensor is one optional source; manual fan "
                "control is not supported on the XPS 13."
            )
        return notes
