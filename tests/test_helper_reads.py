"""Tests for the helper-backed read paths added after the review.

Two user-visible gaps were closed here:

* The status panel said charge was "unavailable" whenever the process was
  unelevated, even with a privileged helper installed that can read it. The charge
  configuration is now fetched through a hidden ``internal-charge-read`` child.
* The capability report said "charge modes: none" / "custom thresholds: no" in the
  same situation, which reads as "this machine cannot do it" rather than "the
  direct probe cannot see it".

These tests pin the behaviour, including the fail-closed cases: a helper that
returns garbage must leave the status blank rather than invent a configuration.
"""

from __future__ import annotations

import json

import pytest

from xpshelper import cli
from xpshelper.model import ChargeConfig, ChargeMode
from xpshelper.service import make_service


class _Result:
    def __init__(self, ok: bool, stdout: str = "", stderr: str = "") -> None:
        self.ok = ok
        self.exit_code = 0 if ok else 1
        self.stdout = stdout
        self.stderr = stderr


# ---------------------------------------------------------------------------
# The hidden child command
# ---------------------------------------------------------------------------
def test_internal_charge_read_prints_the_firmware_configuration(capsys, monkeypatch):
    service = make_service("mock")
    expected = ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=90)
    monkeypatch.setattr(service.control, "read_charge_config", lambda: expected)

    assert cli._cmd_internal_charge_read(_Args(), service) == cli.EXIT_OK

    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["mode"] == "Custom"
    assert payload["start"] == 50
    assert payload["stop"] == 90
    assert "50%" in payload["describe"]


def test_internal_charge_read_fails_when_the_firmware_will_not_report(capsys, monkeypatch):
    service = make_service("mock")
    monkeypatch.setattr(service.control, "read_charge_config", lambda: None)

    assert cli._cmd_internal_charge_read(_Args(), service) == cli.EXIT_ERROR
    assert "did not report" in capsys.readouterr().err


def test_internal_charge_read_fails_when_the_read_raises(capsys, monkeypatch):
    service = make_service("mock")

    def boom():
        raise RuntimeError("Access denied")

    monkeypatch.setattr(service.control, "read_charge_config", boom)

    assert cli._cmd_internal_charge_read(_Args(), service) == cli.EXIT_ERROR
    assert "Access denied" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Status fill-in through the helper
# ---------------------------------------------------------------------------
def test_status_fills_charge_from_the_helper_when_the_direct_read_is_blank(monkeypatch):
    service = make_service("mock")
    # The direct path cannot read the attribute unelevated.
    monkeypatch.setattr(service.control, "read_charge_config", lambda: None)
    monkeypatch.setattr(service, "_should_use_helper", lambda: True)
    expected = ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=90)
    monkeypatch.setattr(service, "_read_charge_via_helper", lambda: expected)

    status = service.status()

    assert status.charge is expected
    # The "could not read it" warning must go, since we did read it.
    assert not any("charge" in warning.lower() for warning in status.warnings)


def test_status_keeps_the_direct_value_when_it_is_readable(monkeypatch):
    service = make_service("mock")
    direct = ChargeConfig(mode=ChargeMode.ADAPTIVE, start=None, stop=None)
    monkeypatch.setattr(service.control, "read_charge_config", lambda: direct)
    called = {"helper": False}

    def fail_if_called():
        called["helper"] = True
        return None

    monkeypatch.setattr(service, "_should_use_helper", lambda: True)
    monkeypatch.setattr(service, "_read_charge_via_helper", fail_if_called)

    status = service.status()

    assert status.charge is direct
    assert called["helper"] is False, "helper round trip not needed when readable"


@pytest.mark.parametrize(
    "stdout",
    [
        "",                              # no output at all
        "not json",                      # unparseable
        '{"mode": "NotAMode"}',          # unknown mode
        '{"start": 50, "stop": 90}',     # no mode
    ],
)
def test_helper_charge_read_fails_closed_on_bad_output(monkeypatch, stdout):
    service = make_service("mock")

    class FakePriv:
        @staticmethod
        def self_invocation(args):
            return list(args)

        @staticmethod
        def run_via_helper(argv):
            return _Result(True, stdout=stdout)

    import xpshelper.privileged as real_priv

    monkeypatch.setattr(real_priv, "self_invocation", FakePriv.self_invocation)
    monkeypatch.setattr(real_priv, "run_via_helper", FakePriv.run_via_helper)

    assert service._read_charge_via_helper() is None


def test_helper_charge_read_reports_a_failed_child(monkeypatch):
    service = make_service("mock")
    import xpshelper.privileged as real_priv

    monkeypatch.setattr(real_priv, "self_invocation", lambda args: list(args))
    monkeypatch.setattr(
        real_priv, "run_via_helper", lambda argv: _Result(False, stderr="boom")
    )

    assert service._read_charge_via_helper() is None


# ---------------------------------------------------------------------------
# Capability wording
# ---------------------------------------------------------------------------
def test_writes_go_through_helper_is_false_when_elevated(monkeypatch):
    import xpshelper.elevate as real_elevate
    import xpshelper.privileged as real_priv

    monkeypatch.setattr(real_elevate, "is_elevated", lambda: True)
    monkeypatch.setattr(real_priv, "is_installed", lambda task_name=None: True)

    assert cli._writes_go_through_helper() is False


def test_writes_go_through_helper_is_true_when_installed_and_unelevated(monkeypatch):
    import xpshelper.elevate as real_elevate
    import xpshelper.privileged as real_priv

    monkeypatch.setattr(real_elevate, "is_elevated", lambda: False)
    monkeypatch.setattr(real_priv, "is_privileged_child", lambda: False)
    monkeypatch.setattr(real_priv, "is_installed", lambda task_name=None: True)

    assert cli._writes_go_through_helper() is True


def test_writes_go_through_helper_never_raises(monkeypatch):
    import xpshelper.elevate as real_elevate

    def boom():
        raise OSError("no token")

    monkeypatch.setattr(real_elevate, "is_elevated", boom)
    assert cli._writes_go_through_helper() is False


class _Args:
    """Minimal argparse result for handlers that ignore options."""

    json = False
