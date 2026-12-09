"""CLI tests: argument handling, exit codes, and JSON output."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from xpshelper import constants as C
from xpshelper.backends.mock import MockBackend
from xpshelper.cli import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    _cmd_internal_charge,
    _cmd_sensors,
    _cmd_thermal,
    main,
)
from xpshelper.model import ChargeConfig, ChargeMode
from xpshelper.service import XpsHelper


@pytest.fixture
def cfg(tmp_path: Path) -> str:
    return str(tmp_path / "config.json")


def run(*args: str) -> int:
    return main(list(args))


# ---------------------------------------------------------------------------
# Argument handling
# ---------------------------------------------------------------------------
def test_global_flags_before_subcommand(cfg, capsys):
    """Regression test for an argparse aliasing bug.

    ``set_defaults()`` mutates the shared Action objects created by
    ``parents=[...]``, so ``--backend mock`` given before the subcommand used to
    be silently reset to "auto".
    """
    assert run("--backend", "mock", "--config", cfg, "capabilities") == EXIT_OK
    assert "control backend   : mock" in capsys.readouterr().out


def test_global_flags_after_subcommand(cfg, capsys):
    assert run("capabilities", "--backend", "mock", "--config", cfg) == EXIT_OK
    assert "control backend   : mock" in capsys.readouterr().out


def test_missing_command_prints_help(cfg, capsys):
    assert run("--config", cfg) == EXIT_USAGE
    assert "usage:" in capsys.readouterr().out.lower()


def test_version_flag_exits_zero(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run("--version")
    assert excinfo.value.code == 0
    assert C.APP_VERSION in capsys.readouterr().out


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def test_status_reports_mock_state(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "status") == EXIT_OK
    out = capsys.readouterr().out
    assert "Thermal profile : Optimized" in out
    assert "Battery" in out
    assert "CPU Package" in out


def test_status_json_is_parseable(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "status", "--json") == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"] == "Optimized"
    assert payload["battery"]["percent"] == 76
    assert payload["capabilities"]["control_backend"] == "mock"
    assert payload["temperatures"]


# ---------------------------------------------------------------------------
# profile
# ---------------------------------------------------------------------------
def test_profile_list(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile") == EXIT_OK
    out = capsys.readouterr().out
    assert "UltraPerformance" in out
    assert "* = active" in out


def test_profile_set_and_persist(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile", "quiet") == EXIT_OK
    assert "Quiet" in capsys.readouterr().out

    # A fresh process must see the change (mock seeded from saved settings).
    assert run("--backend", "mock", "--config", cfg, "status", "--json") == EXIT_OK
    assert json.loads(capsys.readouterr().out)["profile"] == "Quiet"


def test_profile_accepts_friendly_alias(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile", "ultra-performance") == EXIT_OK
    capsys.readouterr()  # discard the human-readable output
    assert run("--backend", "mock", "--config", cfg, "status", "--json") == EXIT_OK
    assert json.loads(capsys.readouterr().out)["profile"] == "UltraPerformance"


def test_profile_unknown_name_fails(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile", "ludicrous") == EXIT_ERROR
    assert "Unknown thermal profile" in capsys.readouterr().err


def test_profile_json_output(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile", "cool", "--json") == EXIT_OK
    assert json.loads(capsys.readouterr().out)["applied"] == "Cool"


# ---------------------------------------------------------------------------
# charge
# ---------------------------------------------------------------------------
def test_charge_custom_thresholds(cfg, capsys):
    assert (
        run("--backend", "mock", "--config", cfg, "charge", "custom", "--start", "60", "--stop", "80")
        == EXIT_OK
    )
    assert "60%" in capsys.readouterr().out

    assert run("--backend", "mock", "--config", cfg, "status", "--json") == EXIT_OK
    charge = json.loads(capsys.readouterr().out)["charge"]
    assert charge == {"mode": "Custom", "start": 60, "stop": 80, "token": "Custom:60-80"}


def test_charge_primarily_ac_alias(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "charge", "primarily-ac") == EXIT_OK
    assert "Primarily AC Use" in capsys.readouterr().out


def test_charge_custom_without_thresholds_fails(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "charge", "custom") == EXIT_ERROR
    assert "needs both" in capsys.readouterr().err


def test_charge_out_of_range_threshold_fails(cfg, capsys):
    code = run(
        "--backend", "mock", "--config", cfg, "charge", "custom", "--start", "40", "--stop", "80"
    )
    assert code == EXIT_ERROR
    assert "50-95" in capsys.readouterr().err


def test_charge_list(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "charge") == EXIT_OK
    out = capsys.readouterr().out
    assert "PrimAcUse" in out
    assert "Express Charge" in out


# ---------------------------------------------------------------------------
# doctor / capabilities
# ---------------------------------------------------------------------------
def test_doctor_on_mock_succeeds(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "doctor") == EXIT_OK
    out = capsys.readouterr().out
    assert "doctor report" in out
    assert "Verdict" in out


def test_doctor_json_has_checks(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "doctor", "--json") == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["checks"]
    assert payload["worst_status"] in {"ok", "warn", "info"}


def test_doctor_without_control_backend_fails(cfg, capsys):
    assert run("--backend", "null", "--config", cfg, "doctor") == EXIT_ERROR
    assert "Verdict" in capsys.readouterr().out


def test_capabilities_json(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "capabilities", "--json") == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["thermal_profiles"] == [
        "Optimized",
        "Quiet",
        "Cool",
        "UltraPerformance",
    ]
    assert payload["supports_custom_thresholds"] is True


# ---------------------------------------------------------------------------
# settings / apply
# ---------------------------------------------------------------------------
def test_settings_update_and_show(cfg, capsys):
    assert (
        run("--backend", "mock", "--config", cfg, "settings", "--refresh-seconds", "9")
        == EXIT_OK
    )
    assert "refresh_seconds          : 9" in capsys.readouterr().out


def test_settings_boolean_flag_pair(cfg, capsys):
    assert (
        run(
            "--backend", "mock", "--config", cfg,
            "settings", "--apply-profile-on-startup",
        )
        == EXIT_OK
    )
    capsys.readouterr()  # discard the human-readable output
    payload = json.loads(
        run_json(capsys, "--backend", "mock", "--config", cfg, "settings", "--json")
    )
    assert payload["apply_profile_on_startup"] is True


def test_apply_reports_nothing_to_do(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "apply") == EXIT_OK
    assert "Nothing to apply" in capsys.readouterr().out


def test_apply_uses_saved_settings(cfg, capsys):
    run("--backend", "mock", "--config", cfg, "profile", "quiet")
    run("--backend", "mock", "--config", cfg, "settings", "--apply-profile-on-startup")
    capsys.readouterr()

    assert run("--backend", "mock", "--config", cfg, "apply") == EXIT_OK
    assert "Applied thermal profile: Quiet" in capsys.readouterr().out


def run_json(capsys, *args: str) -> str:
    assert main(list(args)) == EXIT_OK
    return capsys.readouterr().out


# ---------------------------------------------------------------------------
# The privileged child's charge command: write, read back, verdict.
# ---------------------------------------------------------------------------
def _mock_service(tmp_store) -> XpsHelper:
    return XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)


class _SilentChargeFailure:
    """Accept a charge write but always report a different configuration."""

    name = "stub"

    def __init__(self, actual: ChargeConfig) -> None:
        self.actual = actual
        self.writes: list[ChargeConfig] = []

    def set_charge_config(self, config: ChargeConfig) -> None:
        self.writes.append(config)

    def read_charge_config(self) -> ChargeConfig | None:
        return self.actual


def test_internal_charge_reads_back_and_prints_the_observed_value(tmp_store, capsys):
    """A helper charge write must be observed, not assumed.

    The parent cannot read firmware unelevated, so this child's read-back is the
    only verification the write ever gets.
    """
    service = _mock_service(tmp_store)
    config = ChargeConfig(mode=ChargeMode.CUSTOM, start=60, stop=80)

    assert _cmd_internal_charge(argparse.Namespace(mode="custom", start=60, stop=80), service) == EXIT_OK

    output = capsys.readouterr().out
    assert "observed:" in output
    assert "Custom: charge from 60% up to 80%" in output
    assert "verified:" in output
    assert service.control.read_charge_config() == config


def test_internal_charge_exits_nonzero_when_the_readback_mismatches(tmp_store, capsys):
    """Writing without the firmware changing must fail, not report success."""
    control = _SilentChargeFailure(ChargeConfig(mode=ChargeMode.ADAPTIVE))
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    code = _cmd_internal_charge(argparse.Namespace(mode="standard", start=None, stop=None), service)

    assert code == EXIT_ERROR
    captured = capsys.readouterr()
    assert "observed:" in captured.out
    assert "Adaptive" in captured.out
    assert "did not take effect" in captured.err
    assert control.writes == [ChargeConfig(mode=ChargeMode.STANDARD)]


def test_internal_charge_exits_nonzero_when_thresholds_do_not_stick(tmp_store, capsys):
    control = _SilentChargeFailure(ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=60))
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    code = _cmd_internal_charge(
        argparse.Namespace(mode="custom", start=60, stop=80), service
    )

    assert code == EXIT_ERROR
    captured = capsys.readouterr()
    assert "observed:" in captured.out
    assert "50% up to 60%" in captured.out
    assert "Thresholds did not stick" in captured.err


def test_internal_charge_exits_nonzero_when_nothing_can_be_read_back(tmp_store, capsys):
    """An unreadable value is unverified, which is a failure -- never a pass."""

    class Unreadable(_SilentChargeFailure):
        def read_charge_config(self):
            return None

    service = XpsHelper(control=Unreadable(ChargeConfig(mode=ChargeMode.ADAPTIVE)),
                        telemetry=MockBackend(), store=tmp_store)

    code = _cmd_internal_charge(argparse.Namespace(mode="standard", start=None, stop=None), service)

    assert code == EXIT_ERROR
    captured = capsys.readouterr()
    assert "unreadable" in captured.out
    assert "could not be verified" in captured.err


def test_internal_charge_rejects_an_unknown_mode(tmp_store, capsys):
    service = _mock_service(tmp_store)
    code = _cmd_internal_charge(argparse.Namespace(mode="ludicrous", start=None, stop=None), service)
    assert code == EXIT_USAGE
    assert "unknown charge mode" in capsys.readouterr().err


def test_internal_charge_rejects_a_custom_mode_without_thresholds(tmp_store, capsys):
    service = _mock_service(tmp_store)
    code = _cmd_internal_charge(argparse.Namespace(mode="custom", start=None, stop=None), service)
    assert code == EXIT_USAGE
    assert "requires both" in capsys.readouterr().err


def test_internal_charge_parser_no_longer_accepts_no_verify():
    """The child verifies unconditionally; a skip flag there would be a trap."""
    from xpshelper.cli import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["internal-charge", "Standard", "--no-verify"])


def test_public_no_verify_help_names_the_helper_exception(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run("charge", "--help")
    assert excinfo.value.code == 0
    # argparse wraps help text, so compare on collapsed whitespace.
    help_text = " ".join(capsys.readouterr().out.split())
    assert "always verified by the helper" in help_text


# ---------------------------------------------------------------------------
# Honest CLI text
# ---------------------------------------------------------------------------
def test_status_does_not_claim_a_disproven_cpu_power_cap(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "status") == EXIT_OK
    output = capsys.readouterr().out
    assert "CPU power capped" not in output
    assert "11 W" not in output
    assert "~11" not in output


def test_profile_set_reports_a_verified_write_without_a_power_claim(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "profile", "quiet") == EXIT_OK
    output = capsys.readouterr().out
    assert "read back from the firmware" in output
    assert "11 W" not in output
    assert "caps sustained" not in output
    assert "CPU power cap" not in output


class _FakeThermalTables:
    current_mode = 4
    current_mode_name = "Quiet"


class _FakeThermalService:
    def set_thermal_mode(self, mode):
        return _FakeThermalTables()

    def read_thermal_mode(self):
        return _FakeThermalTables()


def test_thermal_set_says_stored_not_applied(capsys):
    """A read-back proves the index was STORED, not that firmware ACTED on it."""
    assert _cmd_thermal(argparse.Namespace(mode="Quiet", json=False), _FakeThermalService()) == EXIT_OK
    output = capsys.readouterr().out
    assert "stored and read back" in output
    assert "effect unconfirmed" in output
    assert "Thermal mode applied" not in output


def test_capabilities_does_not_claim_thermal_writes_are_absent(cfg, capsys):
    assert run("--backend", "mock", "--config", cfg, "capabilities") == EXIT_OK
    output = capsys.readouterr().out
    assert "does not write it yet" not in output


def test_capabilities_survives_a_failed_thermal_probe(monkeypatch, cfg, capsys):
    """A failed thermal probe must be logged, not crash the command.

    The probe raises on any platform without PowerShell (Linux CI), and the
    except path used an undefined ``log`` name -- a NameError that the normal
    Windows run could not reach.
    """
    import xpshelper.thermal as thermal_mod

    def boom(*args, **kwargs):
        raise thermal_mod.ThermalError("no PowerShell here")

    monkeypatch.setattr(thermal_mod, "probe", boom)
    assert run("--backend", "mock", "--config", cfg, "capabilities") == EXIT_OK
    assert "control backend" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# sensors
# ---------------------------------------------------------------------------
def test_sensors_says_plainly_when_no_temperature_source_exists(cfg, capsys):
    """Elevation is one possible cause, not the only one -- and not the usual one."""
    assert run("--backend", "null", "--config", cfg, "sensors") == EXIT_OK
    output = capsys.readouterr().out
    assert "No temperature source is available" in output
    assert "not necessarily an elevation problem" in output
    assert "administrator rights" not in output


def test_sensors_json_stays_a_stable_empty_shape(cfg, capsys):
    assert run("--backend", "null", "--config", cfg, "sensors", "--json") == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"sensors": []}


def test_esif_only_refreshes_telemetry_exactly_once(monkeypatch, capsys):
    """Regression guard for the double refresh.

    ``refresh()`` does not populate the cache, so calling it and then
    ``_snapshot()`` ran two full PowerShell telemetry queries per invocation.
    """
    import xpshelper.backends.wmi as wmi
    from xpshelper.backends.wmi import RawTelemetry

    calls = {"refresh": 0}

    class FakeWmiTelemetry:
        def __init__(self) -> None:
            self._cache = None

        def refresh(self):
            calls["refresh"] += 1
            return RawTelemetry(esif_zones=[{"InstanceName": "zone", "Temperature": 40}])

        def _snapshot(self):
            if self._cache is None:
                self._cache = self.refresh()
            return self._cache

    monkeypatch.setattr(wmi, "WmiTelemetryBackend", FakeWmiTelemetry)
    assert _cmd_sensors(argparse.Namespace(esif_only=True, json=False), None) == EXIT_OK

    assert calls["refresh"] == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["esif_zones"][0]["Temperature"] == 40
