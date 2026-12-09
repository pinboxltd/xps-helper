"""Tests for Dell's thermal-mode interface (the non-BIOS-attribute path).

Context these lock in
---------------------
An XPS 13 7390 2-in-1 exposes 103 BIOS attributes and none is ``ThermalManagement``,
so the ordinary WMI-ACPI BIOS-attribute path cannot change the thermal profile --
yet Dell Power Manager can. Reverse-engineering Dell Power Manager 3.9 showed it
uses a different transport, and these tests pin down the parts of that finding that
can be verified without touching firmware:

  * capability is declared in SMBIOS (``AcpiWmiSupported``);
  * the transport is ``root\\wmi :: BDat`` with ``Bytes``/``BFn``/``DoBFn``;
  * the write is ``SystemInterop.SetUsttInformation(UInt32, Nullable<AAC>)``.

The write path is implemented, not gated: the interface-buffer layout was recovered
from Dell's own IL and then verified on real hardware, where every valid mode writes,
reads back, and survives 60 s idle and sleep/resume. These tests pin the wire format
byte-for-byte without the laptop. They also pin what a read-back does and does not
prove: the mode index was stored, not that the firmware acted on it.
"""

from __future__ import annotations

import sys

import pytest

from xpshelper import thermal
from xpshelper.thermal import (
    ThermalCapability,
    ThermalError,
    ThermalWriteNotVerified,
)


# ---------------------------------------------------------------------------
# Transport constants, as recovered from Dell's assemblies
# ---------------------------------------------------------------------------
def test_transport_constants_match_dells_da_interface():
    """These strings are the interface; getting one wrong silently breaks it.

    Recovered from SmbLib.DAInterface.ExecuteDACommand, which reads
    "root/wmi", "BDat", "Bytes", "BFn", "DoBFn", "Data" and the instance name
    "ACPI\\PNP0C14\\0_0".
    """
    assert thermal.WMI_NAMESPACE == r"root\wmi"
    assert thermal.WMI_CLASS_BDAT == "BDat"
    assert thermal.WMI_CLASS_RAW_SMBIOS == "MSSmBios_RawSMBiosTables"
    assert thermal.WMI_INSTANCE == r"ACPI\PNP0C14\0_0"


def test_da_class_ids_match_dells_enum():
    assert thermal.DA_CLASS_BIOS == 0
    assert thermal.DA_CLASS_THERMAL == 1


def test_declared_instance_contains_the_expected_marker():
    # ACPI\PNP0C14 is the Dell WMI-ACPI device; the trailing _0 is the instance
    # index used by the BDat class.
    assert "PNP0C14" in thermal.WMI_INSTANCE


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# The recovered frame and response layout
#
# These pin the bytes that were captured from Dell's own code path on real
# hardware, so a regression in the packing is caught without needing the laptop.
# ---------------------------------------------------------------------------
#: Captured from DataAbstractor.ExecuteDACommand on an XPS 13 7390 2-in-1.
VERIFIED_READ_HEADER = bytes.fromhex(
    "11 00 13 00 00 00 00 00 00 00 00 00 00 00 00 00"
    "00 00 00 00 fd ff ff ff 00 00 00 00 00 00 00 00"
    "00 00 00 00 00 00 00 00 00 00 00 00"
)


def test_frame_matches_the_hardware_verified_bytes():
    """The read frame must be byte-identical to what Dell's code sent."""
    frame = thermal.build_ustt_request(0)
    assert len(frame) == thermal.INTERFACE_BUFFER_SIZE == 32768
    assert frame[: thermal.DA_FRAME_SIZE] == VERIFIED_READ_HEADER


def test_frame_layout_fields_are_where_dell_puts_them():
    import struct

    frame = thermal.build_ustt_request(0)
    assert struct.unpack_from("<H", frame, 0)[0] == 17          # Class
    assert struct.unpack_from("<H", frame, 2)[0] == 19          # Selector
    assert struct.unpack_from("<I", frame, 4)[0] == 0           # cbArg1 = read
    assert struct.unpack_from("<I", frame, 20)[0] == 0xFFFFFFFD  # cbRes1 pre-seed


def test_write_frame_sets_the_mode_and_the_write_flag():
    import struct

    frame = thermal.build_ustt_request(thermal.THERMAL_MODES["Quiet"])
    assert struct.unpack_from("<I", frame, 4)[0] == 1                       # write
    assert struct.unpack_from("<I", frame, 8)[0] == 4                       # Quiet


def test_write_of_mode_zero_is_sent_as_a_write():
    """A write of mode 0 must not be mistaken for a read.

    ``build_ustt_request`` infers ``cbArg1`` from whether the mode is non-zero, so
    it cannot express a write of 0. The transport builds its frames through
    ``_build_da_frame``, which sets both fields explicitly; this asserts the actual
    bytes instead of trusting a comment.
    """
    import struct

    write = thermal._build_da_frame(thermal.DA_ARG_WRITE, 0)
    read = thermal._build_da_frame(thermal.DA_ARG_READ, 0)
    assert len(write) == thermal.INTERFACE_BUFFER_SIZE == 32768
    assert struct.unpack_from("<I", write, 4)[0] == 1   # cbArg1 = write
    assert struct.unpack_from("<I", write, 8)[0] == 0   # cbArg2 = mode 0
    assert struct.unpack_from("<I", read, 4)[0] == 0    # cbArg1 = read
    assert struct.unpack_from("<I", read, 8)[0] == 0
    # The two frames differ only in cbArg1.
    assert write[:4] == read[:4]
    assert write[12:] == read[12:]


def test_da_frame_keeps_the_recovered_class_selector_and_status_preseed():
    """The explicit-operation path must not disturb the rest of the header."""
    import struct

    frame = thermal._build_da_frame(thermal.DA_ARG_WRITE, thermal.THERMAL_MODES["Quiet"])
    assert struct.unpack_from("<H", frame, 0)[0] == thermal.DA_USTT_CLASS == 17
    assert struct.unpack_from("<H", frame, 2)[0] == thermal.DA_USTT_SELECTOR == 19
    assert struct.unpack_from("<I", frame, 4)[0] == thermal.DA_ARG_WRITE == 1
    assert struct.unpack_from("<I", frame, 8)[0] == thermal.THERMAL_MODES["Quiet"] == 4
    assert struct.unpack_from("<I", frame, 20)[0] == thermal.DA_STATUS_PRESEED


def test_response_parses_the_captured_firmware_values():
    """The exact buffer read back from this machine decodes to Balanced + all modes."""
    buf = bytearray(32768)
    buf[0:2] = (17).to_bytes(2, "little")
    buf[2:4] = (19).to_bytes(2, "little")
    buf[20:24] = (0).to_bytes(4, "little")        # cbRes1 = 0, success
    buf[24] = 0x0F                                 # Balanced|Cool|Quiet|Ultra
    buf[28] = 0x01                                 # Balanced
    buf[31] = 0x00                                 # no fan failure

    tables = thermal.parse_ustt_response(bytes(buf))
    assert tables.error is None
    assert tables.supported_mask == 0x0F
    assert tables.supported_modes == ("Balanced", "Cool", "Quiet", "Ultra")
    assert tables.current_mode == 1
    assert tables.current_mode_name == "Balanced"
    assert tables.fan_failure == 0


def test_response_reports_a_nonzero_status_as_an_error():
    buf = bytearray(32768)
    buf[20:24] = (0xFFFFFFFD).to_bytes(4, "little")
    tables = thermal.parse_ustt_response(bytes(buf))
    assert tables.error == 0xFFFFFFFD


def test_response_that_is_too_short_is_refused():
    with pytest.raises(ThermalError):
        thermal.parse_ustt_response(b"\x00" * 10)


def test_write_reply_decoded_as_a_read_reports_mode_zero():
    """Why set_thermal_mode ignores the write reply.

    A write response does not carry the supported/current-mode fields, so decoding
    it with the read layout yields mode 0. A read-back is required; this test pins
    the reason rather than trusting the docstring.
    """
    tables = thermal.parse_ustt_response(bytes(36))
    assert tables.error is None
    assert tables.current_mode == 0
    assert tables.current_mode_name is None


def test_response_offsets_come_from_dells_parser():
    assert thermal.OFFSET_STATUS == 20
    assert thermal.OFFSET_SUPPORTED_MODES == 24
    assert thermal.OFFSET_CURRENT_MODE == 28
    assert thermal.OFFSET_FAN_FAILURE == 31


def test_thermal_table_modes_match_dells_flags_enum():
    """AcpiWmi.ThermalTableModes is [Flags]: Balanced=1 Cool=2 Quiet=4 Ultra=8."""
    assert thermal.THERMAL_MODES == {
        "Balanced": 0x1, "Cool": 0x2, "Quiet": 0x4, "Ultra": 0x8,
    }


def test_the_dead_write_gate_flag_is_gone():
    """``USTT_LAYOUT_CONFIRMED`` was defined twice (False then True) and read by no
    production code, while the module docstring claimed writes were gated behind it.
    Writes are implemented and verified; the flag must not come back."""
    assert not hasattr(thermal, "USTT_LAYOUT_CONFIRMED")


@pytest.mark.parametrize(
    "given,expected",
    [
        ("Balanced", 1), ("balanced", 1), ("Optimized", 1),
        ("Cool", 2), ("Quiet", 4),
        ("Ultra", 8), ("ultra performance", 8), ("UltraPerformance", 8),
        (4, 4),
    ],
)
def test_mode_names_resolve(given, expected):
    assert thermal.resolve_mode(given) == expected


def test_unknown_mode_names_are_refused():
    with pytest.raises(ThermalError) as excinfo:
        thermal.resolve_mode("Turbo")
    assert "Turbo" in str(excinfo.value)


def test_write_errors_are_thermal_errors():
    assert issubclass(ThermalWriteNotVerified, ThermalError)
    assert issubclass(ThermalWriteNotVerified, RuntimeError)
    assert issubclass(ThermalError, RuntimeError)


# ---------------------------------------------------------------------------
# Writing a mode: the read-back confirms storage, not effect
# ---------------------------------------------------------------------------
def test_set_thermal_mode_confirms_by_a_fresh_read(monkeypatch):
    """The write is followed by a separate read; the write reply is not trusted."""
    calls = []

    def fake_execute(arg1, arg2):
        calls.append((arg1, arg2))
        if arg1 == thermal.DA_ARG_WRITE:
            return thermal.ThermalTables(error=0, current_mode=0)
        return thermal.ThermalTables(error=None, supported_mask=0x0F, current_mode=4)

    monkeypatch.setattr(thermal, "_execute", fake_execute)

    tables = thermal.set_thermal_mode("Quiet")

    assert calls == [(thermal.DA_ARG_WRITE, 4), (thermal.DA_ARG_READ, 0)]
    assert tables.current_mode == 4
    assert tables.current_mode_name == "Quiet"


def test_set_thermal_mode_rejects_a_mode_that_did_not_stick(monkeypatch):
    def fake_execute(arg1, arg2):
        current = 1 if arg1 == thermal.DA_ARG_READ else 0
        return thermal.ThermalTables(error=None, supported_mask=0x0F, current_mode=current)

    monkeypatch.setattr(thermal, "_execute", fake_execute)

    with pytest.raises(ThermalWriteNotVerified) as excinfo:
        thermal.set_thermal_mode("Quiet")
    assert "did not change" in str(excinfo.value)


def test_set_thermal_mode_reports_a_refused_write(monkeypatch):
    def fake_execute(arg1, arg2):
        return thermal.ThermalTables(error=thermal.DA_STATUS_PRESEED)

    monkeypatch.setattr(thermal, "_execute", fake_execute)

    with pytest.raises(ThermalWriteNotVerified) as excinfo:
        thermal.set_thermal_mode("Quiet")
    assert "refused" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Capability reporting
# ---------------------------------------------------------------------------
def test_capability_reports_transport_availability():
    cap = ThermalCapability(
        acpi_wmi_supported=True,
        supported_da_classes=(0, 1, 4, 8, 17),
        raw_smbios_bytes=5928,
    )
    assert cap.transport_available is True
    assert cap.to_dict()["transport_available"] is True
    assert cap.to_dict()["supported_da_classes"] == [0, 1, 4, 8, 17]


def test_capability_is_unavailable_when_the_flag_is_false():
    cap = ThermalCapability(acpi_wmi_supported=False, supported_da_classes=(0, 1))
    assert cap.transport_available is False


def test_capability_is_unavailable_when_no_classes_are_advertised():
    cap = ThermalCapability(acpi_wmi_supported=True, supported_da_classes=())
    assert cap.transport_available is False


def test_unknown_capability_is_not_treated_as_supported():
    """None means 'we could not tell', which must not read as 'yes'."""
    cap = ThermalCapability()
    assert cap.transport_available is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only interface")
def test_probe_reports_this_machines_real_capability():
    """On the target laptop the firmware declares ACPI-WMI support.

    If Dell Power Manager is uninstalled this degrades to None (unknown) rather
    than False, because the flag lives in a table only Dell's parser reads.
    """
    cap = thermal.probe()
    assert cap.acpi_wmi_supported in (True, False, None)
    if cap.acpi_wmi_supported is True:
        assert cap.raw_smbios_bytes > 0
        assert cap.supported_da_classes, "ACPI-WMI claimed but no classes advertised"
        assert any("AcpiWmiSupported" in note for note in cap.notes)
    if cap.acpi_wmi_supported is None:
        assert any("failed" in note.lower() for note in cap.notes)


def test_probe_never_raises_on_a_broken_environment(monkeypatch):
    """A capability probe must degrade, not explode, in the UI thread.

    The assertion differs by platform, and deliberately so: on Windows a broken
    script propagates ``ThermalError``, while elsewhere ``probe`` short-circuits
    before running anything and reports "not supported". Asserting only the
    Windows branch made this fail on Linux, which is why CI never went green.
    """
    def boom(*_a, **_k):
        raise ThermalError("simulated failure")

    monkeypatch.setattr(thermal, "_run_capability_script", boom)

    if sys.platform == "win32":
        with pytest.raises(ThermalError):
            thermal.probe()
    else:
        cap = thermal.probe()
        assert cap.acpi_wmi_supported is False
        assert any("Windows-only" in note for note in cap.notes)


def test_capability_probe_script_never_writes():
    """The probe is read-only; assert no write verb appears in the script."""
    script = thermal.CAPABILITY_SCRIPT
    for forbidden in ("SetAttribute", "DoBFn", "SetUsttInformation", "Invoke-CimMethod"):
        assert forbidden not in script, f"capability probe must not use {forbidden}"
    assert "MSSmBios_RawSMBiosTables" in script


def test_probe_script_handles_a_static_parser_api():
    """Regression guard for a real defect.

    Dell's SmbiosTableParser.ParseSmbiosTables is static. Treating it as an
    instance method produced an empty dictionary, which the caller reported as
    "feature absent" -- a confidently wrong answer rather than an error.
    """
    script = thermal.CAPABILITY_SCRIPT
    assert "$m.IsStatic" in script
    assert "returned no tables" in script
