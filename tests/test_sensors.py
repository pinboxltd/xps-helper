"""Tests for temperature-source selection and for honest "no source" reporting.

What this machine actually does (verified elevated, 2026-12-09):

* ``root\\wmi :: EsifDeviceInformation`` is served by the generic WMI provider
  (class qualifier ``provider=WMIProv``) and returns **9 DPTF thermal zones**
  with live temperatures. Enumerating it **unelevated** is refused with
  ``Access denied``; a query that swallows errors renders that refusal as an
  empty set, which is what made the sensors look absent.
* ``MSAcpi_ThermalZoneTemperature`` answers **Not supported**, and the PDH
  thermal-zone counter set has no instances.
* The SMBIOS temperature probes (``Win32_TemperatureProbe``) exist but never
  carry a reading: SMBIOS type 28 has no current-value field.
* Dell Command | Monitor is **one optional** provider, not a requirement.

The regression to guard against is not "which query string", it is the honesty
of the result: the cascade must try the sources in a documented order and the
empty result must be explained without blaming elevation when the read already
was elevated.
"""

from __future__ import annotations

import base64
import json
import threading
import types

import pytest

from xpshelper import vendorsensors as vs
from xpshelper.backends import wmi
from xpshelper.backends.wmi import (
    RawTelemetry,
    WmiTelemetryBackend,
    battery_from_telemetry,
    battery_health_note,
    no_temperature_source_note,
    parse_smbios_type22,
    parse_telemetry_json,
    portable_battery_from_telemetry,
    temperatures_from_telemetry,
)
from xpshelper.model import TemperatureReading


def _zone(temperature, power=0):
    return {
        "InstanceName": "PCI\\VEN_8086&DEV_8A03&SUBSYS_08B01028&REV_03\\3&11583659&0&20_0",
        "Temperature": temperature,
        "Power": power,
        "Ac0TripPoint": 67,
        "Ac1TripPoint": 55,
        "CrtTripPoint": 0,
        "Active": True,
    }


def _lhm(name="CPU Package", value=51.0, sensor_type="Temperature"):
    return {"Name": name, "SensorType": sensor_type, "Value": value, "Parent": "/intelcpu/0"}


def _hwinfo_sensor(name="CPU Package", value=47.0, kind=vs.KIND_TEMPERATURE):
    return vs.VendorSensor(name=name, value=value, kind=kind, provider="hwinfo")


# ---------------------------------------------------------------------------
# Intel DPTF zone parsing (the source that works here)
# ---------------------------------------------------------------------------
def test_dptf_zones_are_read_when_present():
    raw = RawTelemetry(esif_zones=[_zone(35), _zone(27), _zone(54, power=131)])
    readings = temperatures_from_telemetry(raw)
    assert len(readings) == 3
    assert all(r.source == "wmi:dptf" for r in readings)


def test_readings_are_sorted_hottest_first():
    """The first reading is what the UI shows as "the" temperature."""
    raw = RawTelemetry(esif_zones=[_zone(27), _zone(54, power=131), _zone(35)])
    readings = temperatures_from_telemetry(raw)
    assert [r.celsius for r in readings] == [54, 35, 27]


def test_zero_degree_zones_are_dropped():
    """0 C is the firmware's unused-zone sentinel, not a reading.

    This machine reports nine zones of which one is always 0; showing it would
    put a false 0 C sensor in front of the user.
    """
    raw = RawTelemetry(esif_zones=[_zone(0), _zone(35), _zone(0), _zone(50)])
    readings = temperatures_from_telemetry(raw)
    assert [r.celsius for r in readings] == [50, 35]


def test_power_appears_in_the_label_when_reported():
    """Power domains identify themselves; the rest are unnamed by the firmware."""
    raw = RawTelemetry(esif_zones=[_zone(54, power=131), _zone(35)])
    readings = temperatures_from_telemetry(raw)
    assert "131 mW" in readings[0].name
    assert "mW" not in readings[1].name


def test_zones_are_labelled_by_index_not_invented_names():
    """The firmware gives an index, not "CPU" or "SKIN".

    Guessing a name would be worse than an honest index: the DPTF participant
    names live in the policy configuration, which is not exposed over WMI.
    """
    raw = RawTelemetry(esif_zones=[_zone(35), _zone(40)])
    readings = temperatures_from_telemetry(raw)
    assert readings[0].name == "DPTF zone 1"
    assert readings[1].name == "DPTF zone 0"


def test_a_missing_temperature_field_is_skipped():
    raw = RawTelemetry(esif_zones=[{"InstanceName": "x", "Power": 5}, _zone(35)])
    readings = temperatures_from_telemetry(raw)
    assert len(readings) == 1


# ---------------------------------------------------------------------------
# Fallback ordering: EsifDeviceInformation first, then third-party providers
# ---------------------------------------------------------------------------
def test_dptf_is_tried_before_every_other_provider():
    raw = RawTelemetry(
        esif_zones=[_zone(54)],
        lhm_sensors=[_lhm()],
        dcim_sensors=[{"ElementName": "CPU Temperature", "CurrentReading": 58.0,
                       "BaseUnits": "Degrees C"}],
        acpi_thermal=[{"CurrentTemperature": 3132}],
    )
    readings = temperatures_from_telemetry(raw, hwinfo=[_hwinfo_sensor()])
    assert [r.source for r in readings] == ["wmi:dptf"]


def test_libre_hardware_monitor_is_the_second_tier():
    raw = RawTelemetry(
        lhm_sensors=[_lhm(value=61.5)],
        acpi_thermal=[{"CurrentTemperature": 3132}],
    )
    readings = temperatures_from_telemetry(raw, hwinfo=[_hwinfo_sensor()])
    assert [r.source for r in readings] == ["wmi:lhm"]
    assert readings[0].celsius == 61.5


def test_open_hardware_monitor_is_used_when_lhm_is_absent():
    raw = RawTelemetry(ohm_sensors=[_lhm(name="CPU Package", value=55.0)])
    readings = temperatures_from_telemetry(raw, hwinfo=[_hwinfo_sensor()])
    assert [r.source for r in readings] == ["wmi:ohm"]


def test_dell_command_monitor_beats_hwinfo_but_loses_to_lhm():
    dcim = [{"ElementName": "CPU Temperature", "CurrentReading": 58.0,
             "BaseUnits": "Degrees C"}]
    both = RawTelemetry(dcim_sensors=dcim, lhm_sensors=[_lhm()])
    assert [r.source for r in temperatures_from_telemetry(
        both, hwinfo=[_hwinfo_sensor()])] == ["wmi:lhm"]
    only_dcim = RawTelemetry(dcim_sensors=dcim)
    assert [r.source for r in temperatures_from_telemetry(
        only_dcim, hwinfo=[_hwinfo_sensor()])] == ["wmi:dcim"]


def test_hwinfo_registry_is_the_last_fallback_before_acpi():
    raw = RawTelemetry(acpi_thermal=[{"CurrentTemperature": 3132}])
    readings = temperatures_from_telemetry(raw, hwinfo=[_hwinfo_sensor("CPU Package", 47.0)])
    assert [r.source for r in readings] == ["hwinfo"]
    assert readings[0].name == "CPU Package"
    assert readings[0].celsius == 47.0


def test_a_source_that_is_present_but_empty_falls_through():
    """A class existing is not a reading; the cascade needs an actual value."""
    raw = RawTelemetry(
        esif_zones=[_zone(0)],  # sentinel only, no usable reading
        lhm_sensors=[_lhm(value=44.0)],
    )
    readings = temperatures_from_telemetry(raw, hwinfo=[])
    assert [r.source for r in readings] == ["wmi:lhm"]


def test_hwinfo_nonsense_values_fall_through_to_acpi():
    raw = RawTelemetry(acpi_thermal=[{"CurrentTemperature": 3132}])
    readings = temperatures_from_telemetry(raw, hwinfo=[_hwinfo_sensor(value=-273.0)])
    assert [r.source for r in readings] == ["wmi:acpi"]


def test_hwinfo_registry_is_not_read_when_an_earlier_source_wins(monkeypatch):
    """No point paying registry I/O once a WMI provider has answered."""
    calls: list[int] = []

    def fake_hwinfo():
        calls.append(1)
        return [_hwinfo_sensor()]

    monkeypatch.setattr(vs, "hwinfo_temperature_sensors", fake_hwinfo)
    readings = temperatures_from_telemetry(RawTelemetry(esif_zones=[_zone(45)]))
    assert readings
    assert calls == []


def test_hwinfo_registry_is_read_lazily_when_nothing_else_answers(monkeypatch):
    monkeypatch.setattr(
        vs, "hwinfo_temperature_sensors", lambda: [_hwinfo_sensor("CPU Package", 47.0)]
    )
    readings = temperatures_from_telemetry(RawTelemetry())
    assert [r.source for r in readings] == ["hwinfo"]


def test_a_broken_hwinfo_reader_does_not_break_the_cascade(monkeypatch):
    def boom():
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(vs, "hwinfo_temperature_sensors", boom)
    readings = temperatures_from_telemetry(
        RawTelemetry(acpi_thermal=[{"CurrentTemperature": 3132}])
    )
    assert [r.source for r in readings] == ["wmi:acpi"]


# ---------------------------------------------------------------------------
# ACPI and the truly-empty case
# ---------------------------------------------------------------------------
def test_acpi_still_works_when_dptf_is_absent():
    """Older machines have no DPTF; the ACPI path must keep working."""
    raw = RawTelemetry(esif_zones=[], acpi_thermal=[{"CurrentTemperature": 3132}])
    readings = temperatures_from_telemetry(raw, hwinfo=[])
    assert len(readings) == 1
    assert readings[0].source == "wmi:acpi"
    assert readings[0].celsius == pytest.approx(3132 / 10.0 - 273.15, abs=0.01)


def test_no_sources_yields_no_readings_rather_than_an_error():
    readings = temperatures_from_telemetry(RawTelemetry(), hwinfo=[])
    assert readings == []


# ---------------------------------------------------------------------------
# The probe script: query the source, and keep the error text
# ---------------------------------------------------------------------------
def test_the_probe_script_asks_for_the_dptf_class():
    """The query must exist, or the source silently disappears again."""
    from xpshelper.backends.wmi import TELEMETRY_SCRIPT

    assert "EsifDeviceInformation" in TELEMETRY_SCRIPT
    assert "esif_zones" in TELEMETRY_SCRIPT


def test_the_probe_script_still_asks_for_the_older_sources():
    """DPTF is the one that works here, not the only one supported."""
    from xpshelper.backends.wmi import TELEMETRY_SCRIPT

    for source in ("MSAcpi_ThermalZoneTemperature", "DCIM_NumericSensor", "LibreHardwareMonitor"):
        assert source in TELEMETRY_SCRIPT, source


def test_the_probe_script_keeps_the_failure_text_for_each_read():
    """An empty list and an Access-denied refusal must stay distinguishable."""
    from xpshelper.backends.wmi import TELEMETRY_SCRIPT

    assert "esif_error" in TELEMETRY_SCRIPT
    assert "acpi_error" in TELEMETRY_SCRIPT
    # -ErrorAction Stop is what makes the catch block see the refusal at all.
    assert "-ErrorAction Stop" in TELEMETRY_SCRIPT


def test_parse_keeps_the_esif_error_text():
    raw = parse_telemetry_json(
        json.dumps({"esif_zones": [], "esif_error": "Access denied"})
    )
    assert raw.esif_error == "Access denied"
    assert raw.esif_zones == []


def test_parse_keeps_the_acpi_error_text():
    raw = parse_telemetry_json(json.dumps({"acpi_error": "Not supported"}))
    assert raw.acpi_error == "Not supported"


def test_parse_without_error_fields_has_no_error():
    raw = parse_telemetry_json(json.dumps({"esif_zones": [_zone(40)]}))
    assert raw.esif_error is None
    assert raw.acpi_error is None


# ---------------------------------------------------------------------------
# Honest "no source" reporting
# ---------------------------------------------------------------------------
def _backend_with(monkeypatch, raw: RawTelemetry) -> WmiTelemetryBackend:
    """A Windows-looking backend that serves canned telemetry."""
    backend = WmiTelemetryBackend()
    backend._cache = raw
    monkeypatch.setattr(wmi, "sys", types.SimpleNamespace(platform="win32"))
    # Never touch the real registry from a test.
    monkeypatch.setattr(vs, "hwinfo_temperature_sensors", lambda: [])
    return backend


def test_no_source_note_names_every_provider(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: False)
    note = no_temperature_source_note(RawTelemetry())
    assert "No temperature source is available on this machine" in note
    for provider in (
        "EsifDeviceInformation",
        "LibreHardwareMonitor",
        "OpenHardwareMonitor",
        "DCIM_NumericSensor",
        "HWiNFO",
        "MSAcpi_ThermalZoneTemperature",
    ):
        assert provider in note, provider


def test_elevated_no_source_note_does_not_blame_elevation(monkeypatch):
    """The old message told an already-elevated user to run as administrator."""
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    note = no_temperature_source_note(RawTelemetry())
    assert "No temperature source is available on this machine" in note
    assert "access rights are not the cause" in note
    assert "needs administrator rights" not in note
    assert "run as administrator" not in note.lower()


def test_unelevated_no_source_note_mentions_access_denied_without_promising_fix(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: False)
    note = no_temperature_source_note(RawTelemetry(esif_error="Access denied"))
    assert "Access denied" in note
    assert "elevated read may help" in note
    assert "It is not a guarantee" in note


def test_elevated_but_access_denied_is_reported_as_suspect(monkeypatch):
    """If a privileged read is refused, do not claim privileges are the answer."""
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    note = no_temperature_source_note(RawTelemetry(esif_error="Access denied"))
    assert "even though this process reports being elevated" in note
    assert "access rights are not the cause" not in note


def test_no_source_note_never_claims_dell_command_monitor_is_required(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    note = no_temperature_source_note(RawTelemetry())
    assert "optional provider, not a requirement" in note


def test_describe_reports_an_honest_empty_state_when_elevated(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    backend = _backend_with(monkeypatch, RawTelemetry(esif_error=None))
    text = " ".join(backend.describe())
    assert "No temperature source is available on this machine" in text
    assert "access rights are not the cause" in text
    assert "This needs administrator rights" not in text


def test_describe_does_not_ask_for_dell_command_monitor(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    backend = _backend_with(monkeypatch, RawTelemetry(esif_zones=[_zone(41)]))
    text = " ".join(backend.describe())
    assert "optional" in text
    assert "requires" not in text.lower()


def test_temperature_readings_carry_their_source():
    reading = TemperatureReading(name="DPTF zone 0", celsius=35.0, source="wmi:dptf")
    assert reading.source == "wmi:dptf"


# ---------------------------------------------------------------------------
# Battery health: design capacity from SMBIOS Type 22
# ---------------------------------------------------------------------------
#: The Type 22 record this XPS 13 7390's firmware actually returns (verified
#: from MSSmBios_RawSMBiosTables on the machine): DesignCapacity = 4998,
#: DesignVoltage = 7600 mV, DesignCapacityMultiplier = 10 -> 49 980 mWh.
_PORTABLE_BATTERY_STRINGS = [
    "Sys. Battery Bay",
    "SMP",
    "08/11/2020",
    "0223",
    "DELL NN6M885",
]


def _smbios_structure(stype: int, payload: bytes, strings: list[str]) -> bytes:
    """One raw SMBIOS structure: header, formatted area, NUL string-set."""
    header = bytes([stype, 4 + len(payload), 0x00, 0x00])
    string_set = b"".join(s.encode("ascii") + b"\x00" for s in strings) + b"\x00"
    return header + payload + string_set


def _portable_battery_payload(*, multiplier: int = 10, capacity: int = 4998) -> bytes:
    # Offsets are relative to the start of the structure; index 0 is the type,
    # 1 the length, 2-3 the handle, so the payload starts at offset 4.
    return bytes(
        [
            1,  # 0x04 location
            2,  # 0x05 manufacturer (string index)
            3,  # 0x06 manufacture date (string index)
            4,  # 0x07 serial number (string index)
            5,  # 0x08 device name (string index)
            6,  # 0x09 device chemistry (6 = Lithium-ion)
            capacity & 0xFF,  # 0x0A design capacity, little-endian
            (capacity >> 8) & 0xFF,
            0xB0,  # 0x0C design voltage = 7600 mV
            0x1D,
            0,  # 0x0E SBDS version number (string index)
            11,  # 0x0F maximum error in battery data
            0x23,  # 0x10 SBDS serial number
            0x02,
            0x0B,  # 0x12 SBDS manufacture date
            0x51,
            0,  # 0x14 SBDS device chemistry (string index)
            multiplier,  # 0x15 design capacity multiplier
            1,  # 0x16 OEM-specific
            8,
            0,
            0,
        ]
    )


def _smbios_table(*, multiplier: int = 10, capacity: int = 4998) -> bytes:
    """A plausible raw SMBIOS table with a Type 22 record after other records."""
    # A Type 0 (BIOS Information) record first, so the parser has to walk past
    # an unrelated structure to find the battery.
    bios = _smbios_structure(0, bytes(18), ["Vendor", "1.0"])
    battery = _smbios_structure(
        22,
        _portable_battery_payload(multiplier=multiplier, capacity=capacity),
        _PORTABLE_BATTERY_STRINGS,
    )
    return bios + battery


def test_smbios_type22_design_capacity_uses_the_multiplier():
    """49 980 mWh is 4998 x 10 -- the value that gives the 90.4 % health here."""
    battery = parse_smbios_type22(_smbios_table())
    assert battery is not None
    assert battery.design_capacity_mwh == 49980
    assert battery.design_capacity_multiplier == 10
    assert battery.design_voltage_mv == 7600


def test_smbios_type22_also_reports_identity_strings():
    battery = parse_smbios_type22(_smbios_table())
    assert battery is not None
    assert battery.manufacturer == "SMP"
    assert battery.serial_number == "0223"
    assert battery.device_name == "DELL NN6M885"
    assert battery.manufacture_date == "08/11/2020"


def test_smbios_type22_without_multiplier_is_mwh_directly():
    """SMBIOS 2.1 stored mWh directly; a zero/absent multiplier means that."""
    battery = parse_smbios_type22(_smbios_table(multiplier=0))
    assert battery is not None
    assert battery.design_capacity_mwh == 4998


def test_smbios_table_without_type22_is_not_an_error():
    assert parse_smbios_type22(_smbios_structure(0, bytes(18), ["Vendor", "1.0"])) is None


@pytest.mark.parametrize("data", [b"", b"\x00", b"\x16", b"\x16\x1a\x00", b"garbage"])
def test_malformed_smbios_table_returns_none(data):
    """Firmware data must never crash the telemetry read."""
    assert parse_smbios_type22(data) is None


def test_truncated_type22_record_returns_none():
    # Header says 26 bytes but only 6 were returned.
    assert parse_smbios_type22(bytes([22, 26, 0, 0, 1, 2])) is None


def test_smbios_type22_with_out_of_range_string_index_does_not_crash():
    payload = bytearray(_portable_battery_payload())
    payload[1] = 99  # manufacturer string index does not exist
    battery = parse_smbios_type22(
        _smbios_structure(22, bytes(payload), _PORTABLE_BATTERY_STRINGS)
    )
    assert battery is not None
    assert battery.design_capacity_mwh == 49980
    assert battery.manufacturer is None


def test_raw_smbios_section_is_decoded_from_base64():
    raw = RawTelemetry(smbios_raw=base64.b64encode(_smbios_table()).decode("ascii"))
    battery = portable_battery_from_telemetry(raw)
    assert battery is not None
    assert battery.design_capacity_mwh == 49980


def test_broken_base64_smbios_section_is_ignored():
    raw = RawTelemetry(smbios_raw="abcde")  # length 5 is not valid base64
    assert portable_battery_from_telemetry(raw) is None


# ---------------------------------------------------------------------------
# Battery health: source selection and the design-relative formula
# ---------------------------------------------------------------------------
def _health_telemetry(smbios_table: bytes | None = _smbios_table(), **sections):
    payload = {
        "battery": [
            {
                "EstimatedChargeRemaining": 85,
                "BatteryStatus": 2,
                "DesignCapacity": None,
                "FullChargeCapacity": None,
            }
        ],
        "battery_static": [],
        "battery_static_error": "Generic failure",
        "battery_full": [{"InstanceName": "ACPI\\PNP0C0A\\1_0", "FullChargedCapacity": 45167}],
        **sections,
    }
    if smbios_table is not None:
        payload["smbios_raw"] = base64.b64encode(smbios_table).decode("ascii")
    return parse_telemetry_json(json.dumps(payload))


def test_health_falls_through_to_smbios_when_battery_static_is_unusable():
    """The real defect: BatteryStaticData says "Generic failure" even elevated.

    The design capacity is still available from SMBIOS Type 22, so health must
    be computed from 45167 / 49980 = 90.4 % rather than silently staying null.
    """
    battery = battery_from_telemetry(_health_telemetry())
    assert battery is not None
    assert battery.design_capacity_mwh == 49980
    assert battery.full_capacity_mwh == 45167
    assert battery.health_percent == 90.4


def test_battery_static_design_capacity_still_wins_when_it_works():
    """Do not replace a working direct WMI read with the SMBIOS fallback."""
    raw = _health_telemetry(battery_static=[{"DesignedCapacity": 52000}])
    battery = battery_from_telemetry(raw)
    assert battery.design_capacity_mwh == 52000
    assert battery.health_percent == 86.9


def test_win32_design_capacity_wins_over_both_wmi_fallbacks():
    raw = _health_telemetry(
        battery=[
            {
                "EstimatedChargeRemaining": 85,
                "BatteryStatus": 2,
                "DesignCapacity": 50000,
                "FullChargeCapacity": 45167,
            }
        ]
    )
    battery = battery_from_telemetry(raw)
    assert battery.design_capacity_mwh == 50000
    assert battery.full_capacity_mwh == 45167
    assert battery.health_percent == 90.3


def test_health_stays_null_when_no_design_source_works():
    battery = battery_from_telemetry(_health_telemetry(smbios_table=None))
    assert battery is not None
    assert battery.health_percent is None
    assert battery.design_capacity_mwh is None


def test_health_is_not_computed_without_full_charge_capacity():
    raw = parse_telemetry_json(
        json.dumps(
            {
                "battery": [{"EstimatedChargeRemaining": 85, "BatteryStatus": 2}],
                "smbios_raw": base64.b64encode(_smbios_table()).decode("ascii"),
            }
        )
    )
    battery = battery_from_telemetry(raw)
    assert battery is not None
    assert battery.design_capacity_mwh == 49980
    assert battery.health_percent is None


# ---------------------------------------------------------------------------
# Battery health: provenance and the "why is it null" explanation
# ---------------------------------------------------------------------------
def test_health_note_states_the_design_relative_formula_and_source():
    note = battery_health_note(_health_telemetry())
    assert note is not None
    assert "design-relative" in note
    assert "90.4%" in note
    assert "45167 / 49980 mWh" in note
    assert "SMBIOS Type 22" in note
    assert "BatteryFullChargedCapacity" in note


def test_health_note_names_every_source_and_error_when_unavailable():
    """A null must be explained, not silent: name the sources and their errors."""
    raw = _health_telemetry(smbios_table=None)
    note = battery_health_note(raw)
    assert note is not None
    assert "unavailable" in note
    assert "no usable design capacity" in note
    assert "Win32_Battery.DesignCapacity" in note
    assert "BatteryStaticData" in note
    assert "Generic failure" in note
    assert "SMBIOS Type 22" in note
    assert "returned no SMBIOS data" in note
    assert "45167 mWh" in note  # the full-charge side that was readable


def test_health_note_is_none_when_there_is_no_battery_at_all():
    assert battery_health_note(RawTelemetry()) is None


def test_describe_explains_missing_design_capacity(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    backend = _backend_with(monkeypatch, _health_telemetry(smbios_table=None))
    text = " ".join(backend.describe())
    assert "Battery health is unavailable" in text
    assert "Generic failure" in text
    assert "SMBIOS Type 22" in text


def test_describe_reports_the_design_relative_health_source(monkeypatch):
    monkeypatch.setattr(wmi, "_elevated_now", lambda: True)
    backend = _backend_with(monkeypatch, _health_telemetry())
    text = " ".join(backend.describe())
    assert "Battery health 90.4% is design-relative" in text
    assert "SMBIOS Type 22" in text


# ---------------------------------------------------------------------------
# The SMBIOS read itself must exist in the probe script
# ---------------------------------------------------------------------------
def test_probe_script_reads_raw_smbios_for_design_capacity():
    from xpshelper.backends.wmi import TELEMETRY_SCRIPT

    assert "MSSmBios_RawSMBiosTables" in TELEMETRY_SCRIPT
    assert "smbios_raw" in TELEMETRY_SCRIPT
    # The failure text is kept so the "why is it null" note can be exact.
    assert "smbios_error" in TELEMETRY_SCRIPT
    assert "battery_static_error" in TELEMETRY_SCRIPT


def test_parse_keeps_the_smbios_and_battery_error_text():
    raw = parse_telemetry_json(
        json.dumps(
            {
                "smbios_raw": "AQID",
                "smbios_error": None,
                "battery_static_error": "Generic failure",
                "battery_full_error": "Access denied",
            }
        )
    )
    assert raw.smbios_raw == "AQID"
    assert raw.smbios_error is None
    assert raw.battery_static_error == "Generic failure"
    assert raw.battery_full_error == "Access denied"


def test_status_text_explains_why_health_is_unavailable():
    """`status` must not silently omit health; it names the sources tried."""
    from xpshelper import cli
    from xpshelper.model import BatteryStatus, Capabilities, SystemStatus

    caps = Capabilities(
        control_backend="wmi-bios",
        notes=[
            "Battery health is unavailable: no usable design capacity was found. "
            "Sources tried: Win32_Battery.DesignCapacity (empty); "
            "root\\wmi :: BatteryStaticData.DesignedCapacity (failed: Generic "
            "failure); SMBIOS Type 22 (returned no SMBIOS data)."
        ],
    )
    status = SystemStatus(
        battery=BatteryStatus(percent=50, plugged_in=False, health_percent=None),
        capabilities=caps,
    )

    class _Service:
        def describe_backend(self) -> str:
            return "wmi-bios / wmi"

    text = cli._render_status(_Service(), status)
    assert "Battery health  : unavailable -- no usable design capacity" in text
    assert "BatteryStaticData" in text
    assert "Generic failure" in text
    assert "SMBIOS Type 22" in text


# ---------------------------------------------------------------------------
# Performance caches: one provider probe, static battery data, native battery
# fields, and a TTL cache for the elevation-gated DPTF zones.
#
# These tests pin the properties that make a warm status() poll cheap; without
# them it is far too easy to reintroduce a full WMI query (or a helper round
# trip) on the hot path while everything still *works*.
# ---------------------------------------------------------------------------
class _CompletedProc:
    """Stand-in for subprocess.CompletedProcess."""

    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


def _windows_backend(monkeypatch, *, native=None) -> WmiTelemetryBackend:
    """A Windows-looking WMI backend whose reads are all faked.

    ``native`` is the (frozen) result of the native power-status read; the
    default ``None`` means "native API unavailable", which forces the WMI battery
    section into the refresh script (the portable fallback).
    """
    monkeypatch.setattr(wmi, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(wmi, "_read_native_power_status", lambda: native)
    return WmiTelemetryBackend()


def _fake_powershell(monkeypatch, outputs) -> list[str]:
    """Replace PowerShell with a scripted response queue; return run scripts."""
    scripts: list[str] = []
    queue = list(outputs)

    def fake_run(argv, **_kwargs):
        scripts.append(argv[-1])
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return _CompletedProc(stdout=item)

    monkeypatch.setattr(wmi.subprocess, "run", fake_run)
    return scripts


_BATTERY_ROW = {
    "Name": "DELL NN6M885",
    "EstimatedChargeRemaining": 55,
    "BatteryStatus": 1,
    "DesignCapacity": 0,
    "FullChargeCapacity": 0,
}


def test_absent_providers_are_not_queried_after_the_probe(monkeypatch):
    """A provider that answered nothing once must never be queried again."""
    backend = _windows_backend(monkeypatch)
    scripts = _fake_powershell(
        monkeypatch,
        [
            json.dumps(
                {
                    "battery": [_BATTERY_ROW],
                    "battery_full": [{"FullChargedCapacity": 45167}],
                    "acpi_thermal": [{"CurrentTemperature": 3132}],
                }
            ),
            json.dumps(
                {
                    "battery": [_BATTERY_ROW],
                    "acpi_thermal": [{"CurrentTemperature": 3142}],
                }
            ),
        ],
    )

    backend.refresh()
    backend.refresh()

    assert len(scripts) == 2
    warm = scripts[1]
    # Absent at probe time: never asked again.
    for absent in (
        "DCIM_NumericSensor",
        "LibreHardwareMonitor",
        "OpenHardwareMonitor",
        "EsifDeviceInformation",
        "BatteryStaticData",
        "BatteryFullChargedCapacity",
        "MSSmBios_RawSMBiosTables",
    ):
        assert absent not in warm, absent
    # The provider that did answer is read on every refresh.
    assert "MSAcpi_ThermalZoneTemperature" in warm
    assert "Win32_Battery" in warm  # native status unavailable in this test


def test_static_battery_data_is_cached_for_the_process_lifetime(monkeypatch):
    """Design/full capacity are probed once, not on every poll."""
    backend = _windows_backend(monkeypatch)
    scripts = _fake_powershell(
        monkeypatch,
        [
            json.dumps(
                {
                    "battery": [_BATTERY_ROW],
                    "battery_static": [{"DesignedCapacity": 50000}],
                    "battery_full": [{"FullChargedCapacity": 45167}],
                }
            ),
            json.dumps({"battery": [{**_BATTERY_ROW, "EstimatedChargeRemaining": 54}]}),
        ],
    )

    backend.refresh()
    backend.read_battery()  # second refresh, from the warm script
    warm = scripts[1]
    assert "BatteryStaticData" not in warm
    assert "BatteryFullChargedCapacity" not in warm
    assert "MSSmBios_RawSMBiosTables" not in warm

    # The statics still feed the health calculation after the probe.
    battery = backend.read_battery()
    assert battery.design_capacity_mwh == 50000
    assert battery.full_capacity_mwh == 45167
    assert battery.health_percent == 90.3
    assert battery.percent == 54


def test_native_power_status_removes_powershell_from_the_poll_path(monkeypatch):
    """The live percent/AC/charging fields come from the OS, not a subprocess."""
    native = wmi.NativePowerStatus(percent=78, plugged_in=False, charging=False)
    backend = _windows_backend(monkeypatch, native=native)
    scripts = _fake_powershell(
        monkeypatch,
        [
            json.dumps(
                {
                    "battery": [_BATTERY_ROW],
                    "battery_full": [{"FullChargedCapacity": 45167}],
                }
            )
        ],
    )

    backend.refresh()
    backend.read_battery()
    backend.read_battery()
    backend.read_temperatures()

    # Exactly one PowerShell call: the probe. No live provider answered and the
    # battery fields are native, so warm refreshes need no subprocess at all.
    assert len(scripts) == 1
    battery = backend.read_battery()
    assert battery.percent == 78  # fresh native value, not the probe's 55
    assert battery.plugged_in is False
    assert battery.charging is False
    assert battery.full_capacity_mwh == 45167  # cached static data survives
    assert battery.source == "win32"


def test_native_power_status_is_still_interpreted_as_a_battery(monkeypatch):
    native = wmi.NativePowerStatus(percent=90, plugged_in=True, charging=True)
    backend = _windows_backend(monkeypatch, native=native)
    _fake_powershell(monkeypatch, [json.dumps({"battery": [_BATTERY_ROW]})])

    battery = backend.read_battery()

    assert battery.percent == 90
    assert battery.plugged_in is True
    assert battery.charging is True


def test_a_no_battery_machine_never_reports_a_battery(monkeypatch):
    """BatteryFlag 128 means "no system battery": honest None, not a fake 0%."""
    native = wmi.NativePowerStatus(
        percent=None, plugged_in=None, charging=None, has_battery=False
    )
    backend = _windows_backend(monkeypatch, native=native)
    _fake_powershell(monkeypatch, [json.dumps({})])

    assert backend.read_battery() is None


def test_probe_failure_is_recorded_and_not_retried_every_poll(monkeypatch):
    """A hung probe costs its timeout once, not once per poll."""
    import subprocess as real_subprocess

    backend = _windows_backend(monkeypatch)
    scripts = _fake_powershell(
        monkeypatch,
        [real_subprocess.TimeoutExpired(cmd="powershell", timeout=25)],
    )

    assert backend.refresh().battery == []
    assert "timed out" in (backend.last_error or "")
    assert backend.refresh().battery == []
    assert len(scripts) == 1, "the failed probe must not be repeated"


def test_reset_reprobes_providers(monkeypatch):
    """An explicit reset (used after an explicit capability refresh) rediscovers."""
    backend = _windows_backend(monkeypatch)
    scripts = _fake_powershell(
        monkeypatch,
        [json.dumps({"battery": [_BATTERY_ROW]}), json.dumps({"battery": [_BATTERY_ROW]})],
    )

    backend.refresh()
    backend.invalidate()
    assert len(scripts) == 1  # invalidate keeps the provider probe
    backend.reset()
    backend.refresh()
    assert len(scripts) == 2  # reset re-runs the full probe


def _esif_backend(monkeypatch):
    backend = _windows_backend(monkeypatch)
    monkeypatch.setattr(backend, "_esif_helper_available", lambda: True)
    clock = [1000.0]
    monkeypatch.setattr(backend, "_now", lambda: clock[0])
    calls: list[bool] = []

    def fake_fetch(*, background: bool = False) -> None:
        calls.append(background)
        with backend._esif_lock:
            backend._esif_zones = [{"InstanceName": "z", "Temperature": 55, "Power": 120}]
            backend._esif_error = None
            backend._esif_at = backend._now()

    monkeypatch.setattr(backend, "_fetch_esif", fake_fetch)
    return backend, calls, clock


def test_dptf_zones_are_read_once_then_served_from_the_cache(monkeypatch):
    """The elevation-gated helper read must not happen on every status poll."""
    backend, calls, clock = _esif_backend(monkeypatch)

    first = backend.read_temperatures()
    assert [t.celsius for t in first] == [55.0]
    assert calls == [False], "the first (startup) read is synchronous"

    clock[0] += 5  # still inside the TTL
    assert [t.celsius for t in backend.read_temperatures()] == [55.0]
    assert calls == [False]


def test_stale_dptf_cache_returns_the_last_value_and_refreshes_in_background(monkeypatch):
    """An expired cache must never block the poll on the helper round trip."""
    backend, calls, clock = _esif_backend(monkeypatch)
    backend.read_temperatures()
    assert calls == [False]

    release = threading.Event()

    def blocking_fetch(*, background: bool = False) -> None:
        # Prove the caller did not wait: the background read is held here until
        # the test says so, after it has already checked the returned value.
        if background:
            release.wait(timeout=5)
        calls.append(background)
        with backend._esif_lock:
            backend._esif_zones = [{"InstanceName": "z", "Temperature": 61}]
            backend._esif_at = backend._now()

    monkeypatch.setattr(backend, "_fetch_esif", blocking_fetch)
    clock[0] += backend._esif_ttl + 1
    readings = backend.read_temperatures()

    # The caller gets the previous zones immediately...
    assert [t.celsius for t in readings] == [55.0]
    assert calls == [False], "the refresh must not run on the caller's thread"

    # ...and the refresh finishes later on its own thread.
    release.set()
    thread = backend._esif_thread
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert calls == [False, True]
    assert [t.celsius for t in backend.read_temperatures()] == [61.0]


def test_esif_helper_failure_is_cached_not_retried_every_poll(monkeypatch):
    backend, calls, clock = _esif_backend(monkeypatch)
    failure = RuntimeError("helper unavailable")

    def fake_fetch(*, background: bool = False) -> None:
        calls.append(background)
        with backend._esif_lock:
            if backend._esif_zones is None:
                backend._esif_zones = []
            backend._esif_error = str(failure)
            backend._esif_at = backend._now()

    monkeypatch.setattr(backend, "_fetch_esif", fake_fetch)
    assert backend.read_temperatures() == []
    assert backend.read_temperatures() == []
    assert calls == [False]
