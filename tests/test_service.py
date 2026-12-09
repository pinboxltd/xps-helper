"""Service-layer tests: persistence, write verification, degradation."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from xpshelper.backends.base import NullControlBackend
from xpshelper.backends.mock import MockBackend
from xpshelper.errors import ValidationError, XpsHelperError
from xpshelper.model import (
    Capabilities,
    ChargeConfig,
    ChargeMode,
    ThermalProfile,
)
from xpshelper.service import ConfigStore, Settings, XpsHelper, describe_charge_mismatch


class SilentFailureControl:
    """Accepts writes but always reports something else.

    Simulates the real-world case where Dell's firmware declines a write (for
    example a profile change while a Thunderbolt dock is attached) without
    returning an error code.
    """

    name = "stub"

    def __init__(
        self,
        actual_profile: ThermalProfile | None = ThermalProfile.OPTIMIZED,
        actual_charge: ChargeConfig | None = None,
    ) -> None:
        self.actual_profile = actual_profile
        self.actual_charge = actual_charge or ChargeConfig(mode=ChargeMode.ADAPTIVE)
        self.writes: list[tuple[str, str]] = []

    def probe(self) -> Capabilities:
        return Capabilities(
            control_backend=self.name,
            thermal_profiles=tuple(ThermalProfile),
            charge_modes=tuple(ChargeMode),
        )

    def read_profile(self):
        return self.actual_profile

    def read_charge_config(self):
        return self.actual_charge

    def set_profile(self, profile) -> None:
        self.writes.append(("profile", profile.value))

    def set_charge_config(self, config) -> None:
        self.writes.append(("charge", config.token))


# ---------------------------------------------------------------------------
# Write verification -- a write is not successful until it is read back.
# ---------------------------------------------------------------------------
def test_silent_profile_failure_is_detected(tmp_store):
    control = SilentFailureControl(actual_profile=ThermalProfile.OPTIMIZED)
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="did not take effect"):
        service.set_profile(ThermalProfile.QUIET)
    assert control.writes == [("profile", "Quiet")]


def test_silent_charge_failure_is_detected(tmp_store):
    control = SilentFailureControl(actual_charge=ChargeConfig(mode=ChargeMode.ADAPTIVE))
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="did not take effect"):
        service.set_charge(ChargeMode.STANDARD)


def test_threshold_mismatch_is_detected(tmp_store):
    control = SilentFailureControl(
        actual_charge=ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=60)
    )
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="Thresholds did not stick"):
        service.set_charge(ChargeMode.CUSTOM, start=60, stop=80)


def test_verification_can_be_skipped(tmp_store):
    control = SilentFailureControl(actual_profile=ThermalProfile.OPTIMIZED)
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)
    service.set_profile(ThermalProfile.QUIET, verify=False)
    assert control.writes == [("profile", "Quiet")]


# ---------------------------------------------------------------------------
# Charge verification: the read-back rule is one shared rule, and an
# unreadable value is a failure rather than a pass.
# ---------------------------------------------------------------------------
def test_charge_mismatch_rule_matches_mode():
    assert (
        describe_charge_mismatch(
            ChargeConfig(mode=ChargeMode.STANDARD), ChargeConfig(mode=ChargeMode.ADAPTIVE)
        )
        is not None
    )


def test_charge_mismatch_rule_matches_thresholds():
    message = describe_charge_mismatch(
        ChargeConfig(mode=ChargeMode.CUSTOM, start=60, stop=80),
        ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=60),
    )
    assert message is not None
    assert "Thresholds did not stick" in message


def test_charge_mismatch_rule_accepts_an_exact_match():
    config = ChargeConfig(mode=ChargeMode.CUSTOM, start=60, stop=80)
    assert describe_charge_mismatch(config, config) is None
    assert (
        describe_charge_mismatch(ChargeConfig(mode=ChargeMode.STANDARD), ChargeConfig(mode=ChargeMode.STANDARD))
        is None
    )


def test_charge_mismatch_rule_treats_a_missing_readback_as_failure():
    message = describe_charge_mismatch(ChargeConfig(mode=ChargeMode.STANDARD), None)
    assert message is not None
    assert "could not be verified" in message


class UnreadableChargeControl(SilentFailureControl):
    """Accepts the write but cannot report the value back."""

    def read_charge_config(self):
        return None


def test_a_charge_write_without_a_readback_is_not_reported_as_success(tmp_store):
    """Silence is not consent: no observation means no confirmed write."""
    control = UnreadableChargeControl()
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="could not be verified"):
        service.set_charge(ChargeMode.STANDARD)
    assert control.writes == [("charge", "Standard")]


class RaisingReadChargeControl(SilentFailureControl):
    def read_charge_config(self):
        raise OSError("firmware read refused")


def test_a_failing_readback_is_not_reported_as_success(tmp_store):
    control = RaisingReadChargeControl()
    service = XpsHelper(control=control, telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="reading it back failed"):
        service.set_charge(ChargeMode.STANDARD)


# ---------------------------------------------------------------------------
# Helper charge writes are verified by the child, unconditionally.
# ---------------------------------------------------------------------------
def _route_charge_writes_through_the_helper(monkeypatch, handler):
    """Make the privileged helper look installed and this process unelevated."""
    from xpshelper import privileged as priv

    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)
    monkeypatch.setattr(priv, "run_via_helper", handler)


def test_helper_charge_write_never_disables_verification(monkeypatch, tmp_store):
    """The helper path must never pass --no-verify to the child.

    This is the regression guard for the shipped defect: the append made the
    child exit 0 without reading the attribute back, while the parent reported
    success and saved the setting.
    """
    from xpshelper import privileged as priv

    captured: dict = {}

    def fake_helper(command, **_kwargs):
        captured["command"] = list(command)
        return priv.HelperResult(exit_code=0)

    _route_charge_writes_through_the_helper(monkeypatch, fake_helper)
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    service.set_charge(ChargeMode.CUSTOM, start=60, stop=80)

    command = captured["command"]
    assert "internal-charge" in command, command
    assert "--no-verify" not in command, command
    assert command[command.index("internal-charge") + 1] == "Custom"
    assert "60" in command and "80" in command
    # Persisted only after the child reported a verified success.
    assert ConfigStore(tmp_store.path).load().charge_mode == "Custom"


def test_helper_charge_write_verifies_even_when_the_public_flag_says_skip(monkeypatch, tmp_store):
    """``--no-verify`` is an in-process opt-out; the child still verifies.

    The parent cannot read firmware unelevated, so honouring the flag on the
    helper path would restore exactly the false-success bug.
    """
    from xpshelper import privileged as priv

    captured: dict = {}

    def fake_helper(command, **_kwargs):
        captured["command"] = list(command)
        return priv.HelperResult(exit_code=0)

    _route_charge_writes_through_the_helper(monkeypatch, fake_helper)
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    service.set_charge(ChargeMode.STANDARD, verify=False)

    assert "--no-verify" not in captured["command"], captured["command"]


def test_helper_charge_verification_failure_is_not_success_and_is_not_persisted(
    monkeypatch, tmp_store
):
    from xpshelper import privileged as priv

    def fake_helper(command, **_kwargs):
        return priv.HelperResult(
            exit_code=1,
            stderr=(
                "error: The firmware reported Standard after we asked for Adaptive. "
                "The change did not take effect."
            ),
        )

    _route_charge_writes_through_the_helper(monkeypatch, fake_helper)
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)

    with pytest.raises(XpsHelperError, match="did not take effect"):
        service.set_charge(ChargeMode.ADAPTIVE)
    # A failed/unverified helper write must not be saved as the user's setting.
    assert ConfigStore(tmp_store.path).load().charge_mode is None


# ---------------------------------------------------------------------------
# Unsupported values are rejected before touching the firmware.
# ---------------------------------------------------------------------------
def test_unsupported_profile_rejected_without_writing(tmp_store):
    control = MockBackend(profiles=(ThermalProfile.OPTIMIZED, ThermalProfile.QUIET))
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)

    with pytest.raises(ValidationError, match="not supported"):
        service.set_profile(ThermalProfile.ULTRA_PERFORMANCE)
    assert control.write_log == []


def test_unsupported_charge_mode_rejected_without_writing(tmp_store):
    control = MockBackend(modes=(ChargeMode.STANDARD, ChargeMode.ADAPTIVE))
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)

    with pytest.raises(ValidationError, match="not supported"):
        service.set_charge(ChargeMode.CUSTOM, start=60, stop=80)
    assert control.write_log == []


def test_unknown_profile_name_is_a_validation_error(tmp_store, mock_service):
    with pytest.raises(ValidationError, match="Unknown thermal profile"):
        mock_service.set_profile("ludicrous")


def test_custom_without_thresholds_is_a_validation_error(mock_service):
    with pytest.raises(ValidationError, match="needs both"):
        mock_service.set_charge("custom")


def test_charge_accepts_full_token_string(tmp_store):
    control = MockBackend()
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)
    applied = service.set_charge("custom:65-85")
    assert applied == ChargeConfig(mode=ChargeMode.CUSTOM, start=65, stop=85)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def test_set_profile_persists(tmp_store):
    control = MockBackend()
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)
    service.set_profile(ThermalProfile.COOL)

    reloaded = ConfigStore(tmp_store.path).load()
    assert reloaded.profile == "Cool"


def test_set_charge_persists_thresholds(tmp_store):
    control = MockBackend()
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)
    service.set_charge(ChargeMode.CUSTOM, start=60, stop=80)

    reloaded = ConfigStore(tmp_store.path).load()
    assert reloaded.charge_mode == "Custom"
    assert reloaded.charge_start == 60
    assert reloaded.charge_stop == 80
    assert reloaded.as_charge_config() == ChargeConfig(
        mode=ChargeMode.CUSTOM, start=60, stop=80
    )


def test_mock_state_follows_saved_settings_across_processes(tmp_path):
    """`--backend mock` must not look broken between CLI invocations.

    The mock's state is in memory, so a fresh process would otherwise report the
    default profile right after the user set a different one.
    """
    store_path = tmp_path / "config.json"

    first = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=ConfigStore(store_path))
    first.set_profile(ThermalProfile.QUIET)
    first.set_charge(ChargeMode.CUSTOM, start=60, stop=80)

    second = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=ConfigStore(store_path))
    assert second.control.read_profile() is ThermalProfile.QUIET
    assert second.control.read_charge_config() == ChargeConfig(
        mode=ChargeMode.CUSTOM, start=60, stop=80
    )


def test_apply_saved_respects_flags(tmp_store):
    control = MockBackend()
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)
    service.update_settings(
        profile="Quiet",
        charge_mode="PrimAcUse",
        apply_profile_on_startup=True,
        apply_charge_on_startup=False,
    )
    control.write_log.clear()

    messages = service.apply_saved()

    assert any("Quiet" in message for message in messages)
    assert control.write_log == [("ThermalManagement", "Quiet")]


def test_apply_saved_with_nothing_configured(mock_service):
    assert mock_service.apply_saved() == []


def test_update_settings_rejects_unknown_key(mock_service):
    with pytest.raises(ValidationError, match="Unknown setting"):
        mock_service.update_settings(nonsense=1)


# ---------------------------------------------------------------------------
# Settings robustness
# ---------------------------------------------------------------------------
def test_settings_tolerates_unknown_and_wrong_typed_fields():
    settings = Settings.from_dict(
        {"profile": "Quiet", "future_option": True, "refresh_seconds": "not-a-number"}
    )
    # Unknown keys are ignored rather than crashing on an older/newer config.
    assert settings.profile == "Quiet"
    assert not hasattr(settings, "future_option")


def test_settings_clamps_absurd_refresh_interval():
    assert Settings.from_dict({"refresh_seconds": 0}).refresh_seconds == 1
    assert Settings.from_dict({"refresh_seconds": -5}).refresh_seconds == 1


def test_invalid_stored_charge_config_is_ignored():
    settings = Settings.from_dict({"charge_mode": "Custom", "charge_start": 10, "charge_stop": 20})
    assert settings.as_charge_config() is None


def test_unknown_stored_charge_mode_is_ignored():
    settings = Settings.from_dict({"charge_mode": "Bogus"})
    assert settings.as_charge_config() is None


def test_config_store_handles_corrupt_json(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{ this is not json", encoding="utf-8")
    assert ConfigStore(path).load() == Settings()


def test_config_store_handles_missing_file(tmp_path):
    assert ConfigStore(tmp_path / "nope.json").load() == Settings()


def test_config_store_round_trip(tmp_path):
    path = tmp_path / "config.json"
    store = ConfigStore(path)
    store.save(Settings(profile="Cool", refresh_seconds=7))

    assert json.loads(path.read_text(encoding="utf-8"))["profile"] == "Cool"
    assert ConfigStore(path).load().refresh_seconds == 7


# ---------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------
def test_null_control_backend_gives_actionable_error(tmp_store):
    service = XpsHelper(
        control=NullControlBackend("cctk is not installed."),
        telemetry=MockBackend(),
        store=tmp_store,
    )
    with pytest.raises(XpsHelperError, match="cctk is not installed"):
        service.set_profile(ThermalProfile.QUIET)


def test_status_still_works_without_control(tmp_store):
    service = XpsHelper(
        control=NullControlBackend("no cctk"),
        telemetry=MockBackend(),
        store=tmp_store,
    )
    status = service.status()
    assert status.battery is not None
    assert status.profile is None
    assert status.cpu_temperature is not None


def test_power_state_reports_plugged_and_percent(tmp_store):
    control = MockBackend(plugged_in=False, battery_percent=42)
    service = XpsHelper(control=control, telemetry=control, store=tmp_store)
    assert service.power_state() == (False, 42)


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------
def test_capabilities_include_telemetry_availability(mock_service):
    caps = mock_service.capabilities(refresh=True)
    assert caps.battery_readable
    assert caps.temperatures_readable
    assert caps.fans_readable
    assert caps.control_backend == "mock"


def test_capabilities_reflect_missing_telemetry(tmp_store):
    control = MockBackend()
    telemetry = MockBackend(battery=False, temperatures=False, fans=False)
    service = XpsHelper(control=control, telemetry=telemetry, store=tmp_store)
    caps = service.capabilities(refresh=True)
    assert not caps.battery_readable
    assert not caps.temperatures_readable
    assert not caps.fans_readable

# ---------------------------------------------------------------------------
# Performance caches: capabilities, the charge read, and their invalidation.
#
# A status poll must be cheap. The two documented exceptions are a TTL-bounded
# charge read and an explicit capability re-probe; both are pinned here so a
# future edit cannot quietly put a 12-14 s call back on the poll path.
# ---------------------------------------------------------------------------
def _wait_until(predicate, timeout: float = 5.0) -> None:
    """Wait for a background thread to reach a state, or fail the test."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not reached before the timeout")


def _counting_capability_probe(monkeypatch):
    """Wrap probe_capabilities so tests can count actual probes."""
    from xpshelper import service as service_mod

    real_probe = service_mod.probe_capabilities
    calls: list[int] = []

    def counting(control, telemetry):
        calls.append(1)
        return real_probe(control, telemetry)

    monkeypatch.setattr(service_mod, "probe_capabilities", counting)
    return calls


def test_status_reuses_the_capability_report_after_the_first_call(monkeypatch, tmp_store):
    """The poll path must never enumerate every BIOS attribute again."""
    calls = _counting_capability_probe(monkeypatch)
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)

    first = service.status()
    assert len(calls) == 1, "the first status still needs a capability report"

    caps = first.capabilities
    for _ in range(3):
        status = service.status()
        assert status.capabilities is caps
    assert len(calls) == 1, "cached capabilities were re-probed on a poll"


def test_capabilities_are_only_reprobed_on_explicit_request(monkeypatch, tmp_store):
    calls = _counting_capability_probe(monkeypatch)
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)

    service.status()
    assert len(calls) == 1

    service.status(refresh_caps=True)  # the one explicit opt-in
    assert len(calls) == 2

    service.status()
    assert len(calls) == 2


def _blank_direct_charge_and_count_helper_reads(monkeypatch, service, value):
    """Make the direct charge read blank and record helper charge reads.

    ``value`` may be a callable so a test can change what the helper returns
    between reads.
    """
    monkeypatch.setattr(service.control, "read_charge_config", lambda: None)
    monkeypatch.setattr(service, "_should_use_helper", lambda: True)
    reads: list[float | None] = []

    def fake_read(*, lock_wait=None):
        reads.append(lock_wait)
        return value() if callable(value) else value

    monkeypatch.setattr(service, "_read_charge_via_helper", fake_read)
    return reads


def test_charge_read_is_cached_within_the_ttl(monkeypatch, tmp_store):
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    expected = ChargeConfig(mode=ChargeMode.CUSTOM, start=50, stop=90)
    reads = _blank_direct_charge_and_count_helper_reads(monkeypatch, service, expected)
    clock = [1000.0]
    monkeypatch.setattr(service, "_now", lambda: clock[0])

    assert service.status().charge == expected
    clock[0] += service._charge_cache_ttl - 1
    assert service.status().charge == expected
    assert service.status().charge == expected
    assert reads == [None], "the helper must be read once per TTL, not per poll"


def test_charge_cache_refreshes_in_the_background_after_the_ttl(monkeypatch, tmp_store):
    """An expired cache must not hold the poll for a ~12 s helper round trip."""
    old = ChargeConfig(mode=ChargeMode.ADAPTIVE)
    new = ChargeConfig(mode=ChargeMode.STANDARD)
    state = {"value": old}
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    reads = _blank_direct_charge_and_count_helper_reads(
        monkeypatch, service, lambda: state["value"]
    )
    clock = [1000.0]
    monkeypatch.setattr(service, "_now", lambda: clock[0])

    service.status()  # caches the old value
    assert reads == [None]

    clock[0] += service._charge_cache_ttl + 1
    state["value"] = new
    status = service.status()

    # The poll gets the last known value immediately ...
    assert status.charge == old
    # ... and the refresh happens on a background thread with zero lock wait so
    # it can never queue ahead of a user's write.
    _wait_until(lambda: not service._charge_refreshing)
    assert reads == [None, 0.0]

    assert service.status().charge == new


def test_unreadable_charge_is_cached_and_stays_honest(monkeypatch, tmp_store):
    """A failed read is cached too, so a broken helper cannot cost 12 s a poll."""
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    reads = _blank_direct_charge_and_count_helper_reads(monkeypatch, service, None)
    clock = [1000.0]
    monkeypatch.setattr(service, "_now", lambda: clock[0])

    first = service.status()
    assert first.charge is None, "an unreadable value is never invented"
    assert service.status().charge is None
    assert reads == [None]


def test_refresh_charge_forces_a_read_and_updates_the_cache(monkeypatch, tmp_store):
    old = ChargeConfig(mode=ChargeMode.ADAPTIVE)
    new = ChargeConfig(mode=ChargeMode.STANDARD)
    state = {"value": old}
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    reads = _blank_direct_charge_and_count_helper_reads(
        monkeypatch, service, lambda: state["value"]
    )
    clock = [1000.0]
    monkeypatch.setattr(service, "_now", lambda: clock[0])
    service.status()
    assert reads == [None]

    state["value"] = new
    assert service.refresh_charge() == new  # ignores the TTL
    assert len(reads) == 2
    assert service.status().charge == new

    service.invalidate_charge_cache()
    service.status()
    assert len(reads) == 3, "invalidate_charge_cache forces the next poll to re-read"


def test_a_verified_charge_write_updates_the_cache_without_another_read(monkeypatch, tmp_store):
    """After a write, the verified target is the cache: no 12 s read is needed."""
    from xpshelper import privileged as priv

    _route_charge_writes_through_the_helper(
        monkeypatch, lambda command, **_kwargs: priv.HelperResult(exit_code=0)
    )
    service = XpsHelper(control=MockBackend(), telemetry=MockBackend(), store=tmp_store)
    old = ChargeConfig(mode=ChargeMode.ADAPTIVE)
    reads = _blank_direct_charge_and_count_helper_reads(monkeypatch, service, old)
    clock = [1000.0]
    monkeypatch.setattr(service, "_now", lambda: clock[0])

    assert service.status().charge == old
    assert len(reads) == 1

    target = service.set_charge(ChargeMode.STANDARD)

    assert service.status().charge == target
    assert len(reads) == 1, "the verified write refreshed the cache by itself"
