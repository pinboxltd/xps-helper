"""Service layer: persistence, apply-with-verification, and status assembly.

The rule this module enforces: **a write is not considered successful until it
has been read back**. Dell's firmware silently declines some writes (a profile
change while a Thunderbolt dock is attached, for instance), and reporting
success in that case is worse than failing, because the user walks away
believing their fan noise or charge limit changed.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import constants as C
from .backends import ControlBackend, TelemetryBackend, build_backends, probe_capabilities
from .backends.base import NullControlBackend, NullTelemetryBackend, collect_status
from .errors import ValidationError, XpsHelperError
from .model import (
    ChargeConfig,
    ChargeMode,
    SystemStatus,
    ThermalProfile,
)
from . import platform as platform_info

log = logging.getLogger(__name__)

#: How long a charge-configuration read is reused before a background refresh.
#:
#: The privileged-helper round trip costs about 12 s on the test laptop, so it
#: cannot be paid on every status poll (the GUI polled every 5 s, which meant it
#: was effectively always busy -- the cause of the "click does nothing" lag).
#: The value only changes when this app writes it (``set_charge`` refreshes the
#: cache immediately) or when the user changes it in the BIOS, so a minute of
#: staleness is a good trade for a responsive UI. An explicit force is available
#: through :meth:`XpsHelper.refresh_charge`.
CHARGE_CACHE_TTL_SECONDS = 60.0


@dataclass
class Settings:
    """User settings persisted between runs."""

    version: int = 1
    profile: str | None = None
    charge_mode: str | None = None
    charge_start: int | None = None
    charge_stop: int | None = None
    refresh_seconds: int = 5
    apply_profile_on_startup: bool = False
    apply_charge_on_startup: bool = False
    reapply_on_power_change: bool = False
    #: GUI theme: "dark", "light", or "windows" to follow the OS. None means
    #: "windows", which is the least surprising default for a first run.
    theme: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        """Build settings from untrusted JSON, coercing or discarding junk.

        A settings file can be hand-edited, truncated by a crash, or written by
        a different version of the app. Loading it must never raise: an
        exception here would stop the app from starting at all, which is a much
        worse outcome than ignoring a bad value. Unknown keys are dropped, and
        anything of the wrong type falls back to its default.
        """
        raw = {k: v for k, v in (data or {}).items() if k in cls.__dataclass_fields__}

        def optional_str(value: Any) -> str | None:
            return value.strip() if isinstance(value, str) and value.strip() else None

        def as_int(value: Any, default: int | None) -> int | None:
            if isinstance(value, bool):  # bool is an int subclass; reject it
                return default
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value)
            if isinstance(value, str):
                try:
                    return int(value.strip())
                except ValueError:
                    return default
            return default

        version = as_int(raw.get("version"), 1) or 1
        refresh = as_int(raw.get("refresh_seconds"), 5)
        extra = raw.get("extra")

        return cls(
            version=max(1, version),
            profile=optional_str(raw.get("profile")),
            charge_mode=optional_str(raw.get("charge_mode")),
            charge_start=as_int(raw.get("charge_start"), None),
            charge_stop=as_int(raw.get("charge_stop"), None),
            refresh_seconds=max(1, refresh if refresh is not None else 5),
            apply_profile_on_startup=raw.get("apply_profile_on_startup") is True,
            apply_charge_on_startup=raw.get("apply_charge_on_startup") is True,
            reapply_on_power_change=raw.get("reapply_on_power_change") is True,
            extra=extra if isinstance(extra, dict) else {},
        )

    def as_charge_config(self) -> ChargeConfig | None:
        """Reconstruct a ChargeConfig, or None if the stored one is unusable."""
        if not self.charge_mode:
            return None
        mode = ChargeMode.from_token(self.charge_mode)
        if mode is None:
            return None
        try:
            return ChargeConfig(
                mode=mode,
                start=self.charge_start if mode.needs_thresholds else None,
                stop=self.charge_stop if mode.needs_thresholds else None,
            )
        except ValidationError:
            log.warning("stored charge settings are invalid; ignoring them")
            return None

    def as_profile(self) -> ThermalProfile | None:
        if not self.profile:
            return None
        return ThermalProfile.from_token(self.profile)


class ConfigStore:
    """JSON file store with atomic writes."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else C.config_file()

    def load(self) -> Settings:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return Settings()
        except OSError as exc:
            log.warning("could not read settings from %s: %s", self.path, exc)
            return Settings()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("settings file %s is not valid JSON; starting fresh", self.path)
            return Settings()
        if not isinstance(data, dict):
            return Settings()
        return Settings.from_dict(data)

    def save(self, settings: Settings) -> None:
        """Write via a temp file + replace so a crash cannot truncate settings."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(settings.to_dict(), indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".config-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except OSError as exc:
            log.warning("could not save settings to %s: %s", self.path, exc)
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise XpsHelperError(f"Could not save settings: {exc}") from exc


def _package_root() -> Path:
    """The ``src`` directory holding the ``xpshelper`` package.

    The privileged child runs with a different working directory, so the thermal
    snippet has to be told where to import the package from explicitly.
    """
    return Path(__file__).resolve().parent.parent


def describe_charge_mismatch(
    requested: ChargeConfig, observed: ChargeConfig | None
) -> str | None:
    """Explain why a charge read-back does not match the request, or None if it does.

    One rule, shared by both halves of the write. The in-process verifier uses it,
    and so does the privileged helper's ``internal-charge`` child -- whose verdict
    is the *only* verification the parent ever sees, because an unelevated parent
    cannot read firmware to check the child's work itself.

    A missing read-back is a mismatch, never a pass. "We could not read it" and "it
    matches" are different outcomes, and treating the first as success is exactly
    the false-success class this module exists to prevent.
    """
    if observed is None:
        return (
            "The charge setting could not be verified: the firmware returned no "
            "charge configuration to read back."
        )
    if observed.mode != requested.mode:
        return (
            f"The firmware reported {observed.describe} after we asked for "
            f"{requested.describe}. The change did not take effect."
        )
    if requested.mode.needs_thresholds and (observed.start, observed.stop) != (
        requested.start,
        requested.stop,
    ):
        return (
            f"Thresholds did not stick: firmware reports {observed.start}-"
            f"{observed.stop}%, requested {requested.start}-{requested.stop}%."
        )
    return None


class XpsHelper:
    """High-level facade used by both the CLI and the GUI."""

    def __init__(
        self,
        control: ControlBackend | None = None,
        telemetry: TelemetryBackend | None = None,
        *,
        store: ConfigStore | None = None,
        backend: str = "auto",
        bios_password: str | None = None,
    ) -> None:
        if control is None or telemetry is None:
            control, telemetry = build_backends(backend, bios_password=bios_password)
        self.control = control
        self.telemetry = telemetry
        self.store = store or ConfigStore()
        self.settings = self.store.load()
        self._capabilities = None
        self.model = platform_info.system_model()
        self._is_dell = platform_info.is_dell()
        # Charge-read cache. "known" distinguishes "not read yet" from "read and
        # found unreadable": an unreadable result is cached too, so a broken
        # helper cannot cost a 12 s round trip on every poll.
        self._charge_cache: ChargeConfig | None = None
        self._charge_cache_known = False
        self._charge_cached_at = 0.0
        self._charge_cache_ttl = CHARGE_CACHE_TTL_SECONDS
        self._charge_refreshing = False
        self._charge_lock = threading.Lock()
        self._seed_mock()

    def _seed_mock(self) -> None:
        """Replay saved settings into a mock backend, for coherent demo mode.

        Controls observed in tests: a fresh process using ``--backend mock``
        reports the saved profile rather than the mock's built-in default.
        """
        from .backends.mock import MockBackend

        if not isinstance(self.control, MockBackend):
            return
        self.control.seed(
            profile=self.settings.as_profile(), charge=self.settings.as_charge_config()
        )

    # -- capabilities -----------------------------------------------------
    def capabilities(self, *, refresh: bool = False):
        """Capability report, probing the hardware on first use.

        A probe enumerates every BIOS attribute and discovers telemetry
        providers, which took about 14 s on the test laptop. ``refresh=True`` is
        therefore the *only* way to re-probe: callers on a poll path (the GUI
        status timer among them) must read :meth:`cached_capabilities` instead
        and let an explicit startup or user action pay for the probe once.
        """
        if self._capabilities is None or refresh:
            self._capabilities = probe_capabilities(self.control, self.telemetry)
            if self._is_dell is not None:
                self._capabilities.is_dell = self._is_dell
        return self._capabilities

    def cached_capabilities(self):
        """Capability report only if it has already been probed.

        Callers on a hot path (the tray menu redraw, for instance) must not
        trigger a probe: that can spawn several subprocesses and freeze whatever
        thread calls it.
        """
        return self._capabilities

    @property
    def is_dell(self) -> bool | None:
        return self._is_dell

    # -- reads ------------------------------------------------------------
    def status(self, *, refresh_caps: bool = False) -> SystemStatus:
        """Assemble a status snapshot from caches, with no periodic probe.

        This is the GUI's poll path and it must stay cheap: the WMI snapshot is
        re-read (at most one subprocess, often none), the charge configuration
        comes from a TTL cache, and capabilities are reused from the last probe.
        A probe costs about 14 s on the test laptop, so it runs at most once
        here -- on the very first status, so `xps-helper status` and the GUI's
        first frame still have their capability report -- and never again unless
        a caller explicitly asks with ``refresh_caps=True``. Periodic callers
        must leave that flag alone (and may call :meth:`capabilities` in a
        background thread at startup).
        """
        # Invalidate any cached WMI snapshot so the caller sees current values.
        if hasattr(self.telemetry, "invalidate"):
            try:
                self.telemetry.invalidate()
            except Exception:  # noqa: BLE001
                pass
        status = collect_status(
            self.control,
            self.telemetry,
            capabilities=(
                self.capabilities(refresh=True)
                if refresh_caps
                else self._status_capabilities()
            ),
            model=self.model,
            is_dell=self._is_dell,
        )
        # The charge attribute can only be read elevated on this model, so an
        # unelevated process gets None and the panel showed "unavailable" even
        # though the installed helper can read it fine. Fill it in through the
        # helper rather than leaving a blank row the user cannot explain -- but
        # from a TTL cache, because that round trip costs about 12 s.
        if status.charge is None:
            charge = self._charge_for_status()
            if charge is not None:
                status.charge = charge
                status.warnings = [
                    warning
                    for warning in status.warnings
                    if "charge configuration" not in warning.lower()
                ]
        return status

    def _status_capabilities(self):
        """Cached capabilities, probing once on the first ever status call.

        The one-off probe exists because both the CLI's ``status`` command and
        the GUI's initial frame expect a capability report, and neither has
        another hook that could fill it in first. Everything after that first
        call is cache-only; periodic polls never re-probe.
        """
        cached = self.cached_capabilities()
        if cached is not None:
            return cached
        return self.capabilities()

    # -- charge read cache --------------------------------------------------
    def _now(self) -> float:
        """Monotonic clock. A method so tests can advance it deterministically."""
        return time.monotonic()

    def _store_charge(self, charge: ChargeConfig | None) -> None:
        """Record a charge read (including a failed one) and its timestamp."""
        with self._charge_lock:
            self._charge_cache = charge
            self._charge_cache_known = True
            self._charge_cached_at = self._now()
            self._charge_refreshing = False

    def _charge_for_status(self) -> ChargeConfig | None:
        """Charge configuration for the status panel, from the TTL cache.

        * fresh cache: returned without any helper round trip;
        * expired cache: the last known value is returned immediately and a
          background refresh is started, so a poll is never held for ~12 s;
        * no cache yet (startup): read synchronously once, so the first status
          already shows the real setting;
        * unreadable: cached as ``None`` for one TTL, keeping the honest
          "unavailable" result without hammering the helper every poll.
        """
        with self._charge_lock:
            known = self._charge_cache_known
            age = self._now() - self._charge_cached_at
            cached = self._charge_cache
            refreshing = self._charge_refreshing
        if known:
            if age < self._charge_cache_ttl:
                return cached
            # Stale: keep showing the last verified value while a background
            # read runs. A poll must never be held for the helper round trip,
            # and a transient helper failure must not blank a known value.
            if not refreshing and self._should_use_helper():
                self._start_charge_refresh()
            return cached
        if not self._should_use_helper():
            return None
        charge = self._read_charge_via_helper()
        self._store_charge(charge)
        return charge

    def _start_charge_refresh(self) -> None:
        """Refresh the charge cache without blocking the caller."""
        with self._charge_lock:
            if self._charge_refreshing:
                return
            self._charge_refreshing = True
        thread = threading.Thread(
            target=self._refresh_charge_in_background,
            name="xpshelper-charge",
            daemon=True,
        )
        thread.start()

    def _refresh_charge_in_background(self) -> None:
        try:
            # Zero lock wait: if a user action holds the helper, drop this poll's
            # refresh instead of queueing a 12 s read ahead of it.
            charge = self._read_charge_via_helper(lock_wait=0.0)
        except Exception as exc:  # noqa: BLE001 - background work must not raise
            log.debug("background charge read failed: %s", exc)
            charge = None
        if charge is not None:
            self._store_charge(charge)
        else:
            # Do not erase a known-good value, and do not retry on the next poll.
            with self._charge_lock:
                self._charge_refreshing = False
                self._charge_cached_at = self._now()

    def refresh_charge(self) -> ChargeConfig | None:
        """Force a fresh charge read now (the GUI's explicit refresh hook).

        Returns the configuration, or ``None`` when it cannot be read. The cache
        records the attempt either way. Use this after changing the setting
        outside this process, or when the panel must show the firmware's value
        without waiting for the TTL.
        """
        charge = None
        try:
            charge = self.control.read_charge_config()
        except Exception as exc:  # noqa: BLE001 - a read must never break a caller
            log.debug("direct charge read failed: %s", exc)
        if charge is None and self._should_use_helper():
            charge = self._read_charge_via_helper()
        self._store_charge(charge)
        return charge

    def invalidate_charge_cache(self) -> None:
        """Forget the cached charge configuration; the next status re-reads it."""
        with self._charge_lock:
            self._charge_cache_known = False
            self._charge_cached_at = 0.0

    def _read_charge_via_helper(
        self, *, lock_wait: float | None = None
    ) -> "ChargeConfig | None":
        """Read the charge configuration through the privileged helper.

        Returns None when the helper cannot supply it; the caller keeps its own
        "unavailable" result rather than inventing a value. ``lock_wait`` is the
        time to wait for the helper's cross-process lock; a background refresh
        passes 0 so it never queues a sensor read ahead of a user's write.
        """
        import json as _json

        from . import privileged as priv

        try:
            helper_kwargs = {} if lock_wait is None else {"lock_wait": lock_wait}
            result = priv.run_via_helper(
                priv.self_invocation(["internal-charge-read"]), **helper_kwargs
            )
        except Exception as exc:  # noqa: BLE001 - a read must never break status
            log.debug("charge read through the helper failed: %s", exc)
            return None
        if not result.ok:
            log.debug(
                "charge read through the helper failed: %s",
                (result.stderr or result.stdout or "").strip()[:200],
            )
            return None
        payload = None
        for line in reversed((result.stdout or "").splitlines()):
            if line.lstrip().startswith("{"):
                payload = line
                break
        if payload is None:
            return None
        try:
            data = _json.loads(payload)
            mode = ChargeMode.from_token(str(data.get("mode") or ""))
            if mode is None:
                return None
            return ChargeConfig(
                mode=mode,
                start=data.get("start"),
                stop=data.get("stop"),
            )
        except (ValueError, TypeError) as exc:  # noqa: BLE001
            log.debug("could not decode the helper's charge report: %s", exc)
            return None

    # -- writes -----------------------------------------------------------
    def set_profile(
        self,
        profile: ThermalProfile | str,
        *,
        persist: bool = True,
        verify: bool = True,
    ) -> ThermalProfile:
        """Apply a thermal profile and read it back to confirm it was stored.

        The read-back proves the firmware holds the requested value; it does not
        prove the firmware acted on it. On this hardware the thermal modes showed
        no measurable performance effect, so "stored" is all that is claimed.
        """
        target = self._resolve_profile(profile)
        self._ensure_controllable()

        caps = self.capabilities()
        if caps.supports_thermal is False:
            # The attribute does not exist, so this cannot succeed. Say why in
            # terms the user can act on rather than passing on a raw firmware
            # error for a setting this model does not have.
            raise ValidationError(
                "This BIOS exposes no thermal-profile setting, so the performance "
                "mode cannot be changed on this model. Battery charge control is "
                "unaffected."
            )

        supported = caps.thermal_profiles
        if supported and target not in supported:
            options = ", ".join(p.label for p in supported)
            raise ValidationError(
                f"{target.label} is not supported by this BIOS. Available: {options}."
            )

        self.control.set_profile(target)
        if verify:
            self._verify_profile(target)

        if persist:
            self.settings.profile = target.value
            self.store.save(self.settings)
        log.info("thermal profile set to %s", target.value)
        return target

    # -- Dell ACPI-WMI thermal modes --------------------------------------
    #
    # A second, separate thermal interface. On models with no ThermalManagement
    # BIOS attribute (this XPS 13 7390 2-in-1 among them) this is the one Dell
    # Power Manager itself uses, so it is the only way to change the performance
    # mode. It needs elevation, which the privileged helper supplies without a
    # prompt.
    def _should_use_helper(self) -> bool:
        """Whether a thermal call should go through the privileged helper.

        Needed because the thermal paths were delegating whenever the helper was
        installed, without first asking whether this process is *already*
        elevated. In the packaged executable it always is, so every thermal click
        started the scheduled task -- which runs a console Python, so a black
        window appeared on each change and the round trip was paid for nothing.

        The charge path has always had this check; the thermal one did not. Same
        rule for both: a privileged process does the work itself.
        """
        from . import privileged as priv

        if priv.is_privileged_child():
            return False
        try:
            from .elevate import is_elevated

            if is_elevated():
                return False
        except Exception:  # noqa: BLE001 - never let a probe break a write
            return False
        try:
            return priv.is_installed()
        except Exception:  # noqa: BLE001
            return False

    def read_thermal_mode(self) -> "thermal.ThermalTables":
        """Read the firmware's thermal tables over Dell's ACPI-WMI interface."""
        from . import thermal as thermal_mod

        if self._should_use_helper():
            return self._thermal_via_helper(read_only=True)
        return thermal_mod.read_thermal_mode()

    def set_thermal_mode(self, mode: str | int) -> "thermal.ThermalTables":
        """Set the thermal mode over Dell's ACPI-WMI interface, then verify."""
        from . import thermal as thermal_mod

        if self._should_use_helper():
            return self._thermal_via_helper(mode=mode)
        return thermal_mod.set_thermal_mode(mode)

    def _thermal_via_helper(
        self, *, mode: str | int | None = None, read_only: bool = False
    ) -> "thermal.ThermalTables":
        """Run the thermal operation through the no-prompt privileged helper.

        The child is invoked as ``<self> internal-thermal [mode]`` rather than
        ``python -c "<snippet>"``. The snippet form cannot work in a frozen build:
        ``sys.executable`` is then ``xps-helper.exe``, not Python, so ``-c`` is
        meaningless and the snippet is parsed as a subcommand name. A real
        subcommand is identical from source and from the bundled exe.
        """
        import json as _json

        from . import privileged as priv
        from . import thermal as thermal_mod

        argv = priv.self_invocation(["internal-thermal"])
        if not read_only and mode is not None:
            argv.append(str(mode))
        result = priv.run_via_helper(argv)
        if not result.ok:
            from .errors import XpsHelperError

            raise XpsHelperError(
                "the privileged helper could not reach the thermal interface: "
                + (result.stderr or result.stdout or "no output").strip()
            )
        payload = None
        for line in reversed((result.stdout or "").splitlines()):
            if line.lstrip().startswith("{"):
                payload = line
                break
        if payload is None:
            from .errors import XpsHelperError

            raise XpsHelperError("the thermal helper returned no result")
        # as_dict() also carries derived names (supported_modes, current_mode_name),
        # which are properties rather than constructor fields.
        raw = _json.loads(payload)
        return thermal_mod.ThermalTables(
            error=raw.get("error"),
            supported_mask=raw.get("supported_mask", 0),
            current_mode=raw.get("current_mode", 0),
            fan_failure=raw.get("fan_failure", 0),
        )

    def set_charge(
        self,
        config: ChargeConfig | ChargeMode | str,
        *,
        start: int | None = None,
        stop: int | None = None,
        persist: bool = True,
        verify: bool = True,
    ) -> ChargeConfig:
        """Apply a charge configuration and read it back to confirm it stuck.

        On the privileged-helper path the child performs the read-back (an
        unelevated parent cannot), and refuses to exit 0 unless the firmware
        reports exactly what was requested; settings are persisted only after that
        verified success. In-process, :meth:`_verify_charge` does the same check.

        ``verify=False`` is the public ``charge --no-verify`` opt-out for the
        in-process path only. It never disables the helper child's verification:
        the parent has no way to verify that write itself, so a silent opt-out
        there would recreate the false-success bug this method exists to prevent.
        """
        target = self._resolve_charge(config, start=start, stop=stop)
        self._ensure_controllable()

        # Delegate FIRST when a privileged helper is installed.
        #
        # Order matters and this was a real bug: the capability check below reads
        # the firmware, and an unelevated process is refused ("this BIOS exposes no
        # battery charge configuration attribute"), so the write aborted before it
        # ever reached the helper that exists precisely to do it elevated. The
        # helper runs elevated, so it performs both the check and the write.
        if self._via_privileged_helper("charge", target):
            if persist:
                self.settings.charge_mode = target.mode.value
                self.settings.charge_start = target.start
                self.settings.charge_stop = target.stop
                self.store.save(self.settings)
            # The write was verified by the helper child: the cache can hold the
            # value without paying for another 12 s read.
            self._store_charge(target)
            log.info("charge configuration set to %s (via helper)", target.token)
            return target

        caps = self.capabilities()
        if caps.supports_charge is False:
            raise ValidationError(
                "This BIOS exposes no battery charge configuration attribute, so the "
                "charge setting cannot be changed on this model."
            )

        supported = caps.charge_modes
        if supported and target.mode not in supported:
            options = ", ".join(m.label for m in supported)
            raise ValidationError(
                f"{target.mode.label} is not supported by this BIOS. Available: {options}."
            )

        self.control.set_charge_config(target)
        if verify:
            self._verify_charge(target)

        if persist:
            self.settings.charge_mode = target.mode.value
            self.settings.charge_start = target.start
            self.settings.charge_stop = target.stop
            self.store.save(self.settings)
        # Verified in-process: keep the status cache coherent with the firmware.
        self._store_charge(target)
        log.info("charge configuration set to %s", target.token)
        return target

    def _via_privileged_helper(self, kind: str, target: Any) -> bool:
        """Do a write through the installed privileged helper, if there is one.

        Returns True when the helper performed the write, False when the caller
        should do it in-process.

        Why this exists: writing a BIOS setting needs administrator rights, and
        re-launching elevated per action shows a UAC prompt every time. When the
        helper is installed, the write is delegated to an already-elevated
        Scheduled Task, so no prompt appears. When it is not installed, nothing
        changes -- the caller does the write the old way and the usual elevation
        rules apply.
        """
        from . import privileged as priv
        from .elevate import is_elevated

        # Recursion guard, first and unconditionally.
        #
        # This process may be the privileged child the helper started. If it asked
        # for a helper again, the chain would never terminate: each child would
        # start another task, hang, and eventually time out with no useful error.
        # Checking an explicit marker cannot be wrong, whereas relying on an
        # elevation *check* can be -- a failed token query reads as "not elevated".
        if priv.is_privileged_child():
            return False

        # Already privileged: no point paying for a helper round trip.
        if is_elevated():
            return False
        try:
            if not priv.is_installed():
                return False
        except Exception:  # noqa: BLE001 - never let this break a write
            return False

        if kind == "charge":
            # The child runs a dedicated internal command rather than the public
            # "charge" one. The public command re-probes every BIOS attribute
            # before writing -- several seconds of PowerShell -- and the child
            # already knows exactly what to write. On a click that probe was most
            # of the wait.
            cli = priv.self_invocation(
                ["internal-charge", str(target.mode.value)]
            )
            if target.start is not None and target.stop is not None:
                cli += ["--start", str(target.start), "--stop", str(target.stop)]
        else:  # pragma: no cover - profiles cannot use this path yet
            return False

        # Verification is NOT optional here and must not be delegated away.
        #
        # This used to append "--no-verify", which made the child write the BIOS
        # attribute and exit 0 without reading it back; the parent then reported
        # success and saved the setting -- directly contradicting the promise that
        # a write is not successful until it is read back. The parent cannot do the
        # read itself (an unelevated process is refused by the firmware), so the
        # child always verifies and exits non-zero on any mismatch, and success is
        # only ever reported when it did. The child is the only path by which this
        # write can be verified end to end, which is why it is unconditional.
        result = priv.run_via_helper(cli)
        if not result.ok:
            raise XpsHelperError(
                "The privileged helper could not change the setting: "
                f"{(result.stderr or result.stdout or '').strip()[:300]}"
            )
        log.info(
            "charge configuration applied and verified by the privileged helper"
        )
        return True

    def _verify_profile(self, target: ThermalProfile) -> None:
        """Read the profile back and complain if the firmware did not honour it."""
        try:
            actual = self.control.read_profile()
        except Exception as exc:  # noqa: BLE001 - readback is best-effort
            log.debug("could not read back profile: %s", exc)
            return
        if actual is not None and actual != target:
            raise XpsHelperError(
                f"The firmware reported {actual.label} after we asked for "
                f"{target.label}. The change did not take effect -- this can happen "
                "when a Thunderbolt dock is attached, or when the value is locked "
                "by BIOS policy."
            )

    def _verify_charge(self, target: ChargeConfig) -> None:
        """Read the charge setting back and refuse to call the write successful if
        it did not stick.

        This is the in-process half of the tool's central promise. The helper path
        cannot use it (an unelevated parent is refused by the firmware), so the
        privileged child performs the same comparison itself and its exit code is
        what this process trusts -- see :func:`describe_charge_mismatch`.
        """
        try:
            actual = self.control.read_charge_config()
        except Exception as exc:  # noqa: BLE001 - any read failure means unverified
            raise XpsHelperError(
                "The charge setting could not be verified: reading it back failed "
                f"({exc}). Treating this as a failure because success cannot be "
                "confirmed."
            ) from exc
        mismatch = describe_charge_mismatch(target, actual)
        if mismatch:
            raise XpsHelperError(mismatch)

    # -- startup / power-change re-application ---------------------------
    def apply_saved(self) -> list[str]:
        """Re-apply saved settings at startup. Returns human-readable results."""
        messages: list[str] = []
        if self.settings.apply_profile_on_startup:
            profile = self.settings.as_profile()
            if profile is not None:
                try:
                    applied = self.set_profile(profile, persist=False)
                    messages.append(f"Applied thermal profile: {applied.label}")
                except XpsHelperError as exc:
                    messages.append(f"Could not apply saved profile: {exc}")
        if self.settings.apply_charge_on_startup:
            config = self.settings.as_charge_config()
            if config is not None:
                try:
                    applied = self.set_charge(config, persist=False)
                    messages.append(f"Applied charge setting: {applied.describe}")
                except XpsHelperError as exc:
                    messages.append(f"Could not apply saved charge setting: {exc}")
        return messages

    def power_state(self) -> tuple[bool | None, int | None]:
        """Return (plugged_in, battery_percent) for power-change detection."""
        try:
            battery = self.telemetry.read_battery()
        except Exception:  # noqa: BLE001
            return (None, None)
        if battery is None:
            return (None, None)
        return (battery.plugged_in, battery.percent)

    # -- helpers ----------------------------------------------------------
    def _resolve_profile(self, profile: ThermalProfile | str) -> ThermalProfile:
        if isinstance(profile, ThermalProfile):
            return profile
        member = ThermalProfile.from_token(str(profile))
        if member is None:
            options = ", ".join(p.label for p in ThermalProfile)
            raise ValidationError(f"Unknown thermal profile {profile!r}. Try one of: {options}.")
        return member

    def _resolve_charge(
        self,
        config: ChargeConfig | ChargeMode | str,
        *,
        start: int | None,
        stop: int | None,
    ) -> ChargeConfig:
        if isinstance(config, ChargeConfig):
            if start is not None or stop is not None:
                raise ValidationError("Pass either a ChargeConfig or thresholds, not both.")
            return config
        if isinstance(config, ChargeMode):
            mode = config
        else:
            text = str(config)
            # Accept a full token like "custom:75-80" directly.
            if ":" in text:
                parsed = ChargeConfig.from_token(text)
                if parsed is not None:
                    return parsed
            mode = ChargeMode.from_token(text)
            if mode is None:
                options = ", ".join(m.label for m in ChargeMode)
                raise ValidationError(f"Unknown charge mode {config!r}. Try one of: {options}.")
        if mode.needs_thresholds and (start is None or stop is None):
            raise ValidationError(
                "Custom charge mode needs both --start and --stop "
                f"(start {C.CUSTOM_START_MIN}-{C.CUSTOM_START_MAX}%, "
                f"stop {C.CUSTOM_STOP_MIN}-{C.CUSTOM_STOP_MAX}%, gap >= {C.CUSTOM_MIN_GAP}%)."
            )
        return ChargeConfig(mode=mode, start=start, stop=stop)

    def _ensure_controllable(self) -> None:
        if isinstance(self.control, NullControlBackend):
            raise XpsHelperError(self.control.reason)

    def update_settings(self, **changes: Any) -> Settings:
        for key, value in changes.items():
            if not hasattr(self.settings, key):
                raise ValidationError(f"Unknown setting {key!r}.")
            setattr(self.settings, key, value)
        self.store.save(self.settings)
        return self.settings

    def describe_backend(self) -> str:
        return (
            f"control={getattr(self.control, 'name', '?')}, "
            f"telemetry={getattr(self.telemetry, 'name', '?')}"
        )


def make_service(
    backend: str = "auto", *, bios_password: str | None = None, store: ConfigStore | None = None
) -> XpsHelper:
    return XpsHelper(backend=backend, bios_password=bios_password, store=store)
