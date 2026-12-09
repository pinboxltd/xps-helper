"""Behaviour tests for the GUI, display-free.

The bug these guard against was found from a screenshot of the real window on an
XPS 13 7390 2-in-1: every thermal radio button was enabled and clickable on a
machine whose BIOS has no thermal-profile attribute at all, so choosing one
produced a raw firmware error and left the window showing a setting that had
never taken effect.

Deliberately no real Tk objects: creating a Tk root needs a display and a
correctly configured Tcl library, which makes a test suite platform-dependent.
Every widget interaction goes through the small stand-ins below, which mirror
the ``gui.widgets`` API (``set_enabled`` / ``set_selected`` / ``set_value`` /
``get`` / ``set``) rather than the old ttk ``configure``.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from xpshelper import constants as C
from xpshelper.errors import ValidationError
from xpshelper.gui import app as gui_app
from xpshelper.gui.app import (
    THERMAL_MODE_ORDER,
    THERMAL_MODE_REFRESH_POLLS,
    HelperWindow,
    battery_header_text,
    hottest_temperature_text,
)
from xpshelper.model import (
    BatteryStatus,
    Capabilities,
    ChargeConfig,
    ChargeMode,
    SystemStatus,
    TemperatureReading,
    ThermalProfile,
)


# ---------------------------------------------------------------------------
# Stand-ins for the real themed widgets
# ---------------------------------------------------------------------------
class FakeWidget:
    """Records the options ``configure`` was called with."""

    def __init__(self, **options) -> None:
        self.options = dict(options)
        self.configure_calls = 0
        #: Set by ``set_pending``; the window must paint this before any work.
        self.pending = False
        self.pending_calls: list[bool] = []

    def configure(self, **options) -> None:
        self.configure_calls += 1
        self.options.update(options)

    def cget(self, key):
        return self.options.get(key)

    def set_text(self, text: str) -> None:
        """The themed Hint widget's API, replacing ``configure(text=...)``."""
        self.configure(text=text)

    def set_pending(self, value: bool) -> None:
        """Stand-in for ``ModeButton.set_pending`` / ``ActionButton.set_pending``."""
        self.pending = bool(value)
        self.pending_calls.append(bool(value))

    def set_palette(self, _palette) -> None:  # pragma: no cover - theming only
        pass

    @property
    def state(self):
        return self.options.get("state")

    @property
    def text(self):
        return self.options.get("text")


class FakeButton(FakeWidget):
    """Stand-in for ``widgets.ModeButton`` / ``widgets.ActionButton``."""

    def __init__(self, text: str = "") -> None:
        super().__init__(text=text, state="normal")
        self._enabled = True
        self._selected = False

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self.options["state"] = "normal" if enabled else "disabled"

    def set_selected(self, selected: bool) -> None:
        self._selected = bool(selected)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def selected(self) -> bool:
        return self._selected

    def set_text(self, text: str) -> None:
        self.options["text"] = text

    def pack(self, **_kwargs) -> None:  # pragma: no cover - layout only
        pass

    def grid(self, **_kwargs) -> None:  # pragma: no cover - layout only
        pass


class FakeSlider(FakeWidget):
    """Stand-in for ``widgets.Slider`` (``get`` / ``set`` / ``set_enabled``)."""

    def __init__(self, value: int = 0) -> None:
        super().__init__(state="normal")
        self._value = int(value)
        self._enabled = True

    def get(self) -> int:
        return self._value

    def set(self, value) -> None:
        self._value = int(value)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self.options["state"] = "normal" if enabled else "disabled"

    @property
    def enabled(self) -> bool:
        return self._enabled


class FakeHeader(FakeWidget):
    """Stand-in for ``widgets.PanelHeader`` (``set_value``)."""

    def __init__(self) -> None:
        super().__init__()
        self.value: str | None = None

    def set_value(self, value: str) -> None:
        self.value = str(value)
        self.options["value"] = str(value)


class _StringVar:
    """Minimal stand-in for a tk StringVar."""

    def __init__(self, value: str = "") -> None:
        self.value = value

    def set(self, value) -> None:
        self.value = value

    def get(self) -> str:
        return self.value


class _BoolVar:
    """Minimal stand-in for a tk BooleanVar."""

    def __init__(self, value: bool = False) -> None:
        self.value = bool(value)

    def set(self, value) -> None:
        self.value = bool(value)

    def get(self) -> bool:
        return self.value


def _states(buttons) -> dict:
    return {key: button.state for key, button in buttons.items()}


def _selected(buttons) -> set:
    return {key for key, button in buttons.items() if button.selected}


def _bind_click_feedback(window):
    """Give a stand-in the window's real instant-feedback plumbing.

    The click handlers paint pending state and a message through these methods
    before starting any work; a stand-in that omits them would not exercise the
    behaviour these tests are about.
    """
    window._busy = getattr(window, "_busy", False)
    window._pending_writes = getattr(window, "_pending_writes", [])
    for name in ("_begin_click", "_end_click", "_set_button_pending"):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    return window


# ---------------------------------------------------------------------------
# Capability-driven charge enable/disable
# ---------------------------------------------------------------------------
def _capability_window(
    *, elevated: bool | None = False, helper: bool = False
) -> SimpleNamespace:
    """A stand-in exposing only what ``_apply_capabilities`` touches.

    ``elevated`` / ``helper`` model the two ways a write can have a route: this
    process is raised, or an installed privileged helper performs it. Both default
    to "no route", which is the state the pre-existing tests describe.
    """
    window = SimpleNamespace(
        _charge_buttons={m: FakeButton(m.label) for m in ChargeMode},
        _battery_full_button=FakeButton("100 %"),
        _start_button=FakeButton("Start 50 %"),
        _stop_slider=FakeSlider(80),
        _charge_can_change=True,
    )
    window._elevated_state = lambda: elevated
    window._helper_state = lambda: helper
    for name in (
        "_disable_group",
        "_enable_only",
        "_mark_selected",
        "_set_charge_actions_enabled",
        "_apply_capabilities",
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    return window


def test_absent_charge_attribute_disables_all_charge_controls():
    caps = Capabilities(control_backend="wmi-bios", supports_charge=False)
    window = _capability_window()
    window._apply_capabilities(caps)

    assert set(_states(window._charge_buttons).values()) == {"disabled"}
    assert window._battery_full_button.state == "disabled"
    assert window._start_button.state == "disabled"
    assert window._stop_slider.state == "disabled"
    assert window._charge_can_change is False


def test_supported_charge_modes_disable_only_the_rest():
    caps = Capabilities(
        control_backend="wmi-bios",
        supports_charge=True,
        charge_modes=(ChargeMode.STANDARD, ChargeMode.CUSTOM),
    )
    window = _capability_window()
    window._apply_capabilities(caps)

    states = _states(window._charge_buttons)
    assert states[ChargeMode.STANDARD] == "normal"
    assert states[ChargeMode.CUSTOM] == "normal"
    assert states[ChargeMode.EXPRESS] == "disabled"
    assert states[ChargeMode.PRIMARILY_AC] == "disabled"
    assert states[ChargeMode.ADAPTIVE] == "disabled"


# ---------------------------------------------------------------------------
# The service layer must refuse an impossible write with a useful message
# ---------------------------------------------------------------------------
def test_service_refuses_profile_change_when_attribute_is_absent(monkeypatch):
    from xpshelper.service import make_service

    service = make_service("mock")
    caps = Capabilities(control_backend="wmi-bios", supports_thermal=False)
    monkeypatch.setattr(service, "capabilities", lambda refresh=False: caps)

    with pytest.raises(ValidationError) as excinfo:
        service.set_profile(ThermalProfile.QUIET)
    message = str(excinfo.value)
    assert "no thermal-profile setting" in message
    # It must not leak a raw firmware status at the user.
    assert "status" not in message.lower()


def test_service_refuses_charge_change_when_attribute_is_absent(monkeypatch):
    from xpshelper.service import make_service

    service = make_service("mock")
    caps = Capabilities(control_backend="wmi-bios", supports_charge=False)
    monkeypatch.setattr(service, "capabilities", lambda refresh=False: caps)

    with pytest.raises(ValidationError) as excinfo:
        service.set_charge(ChargeMode.STANDARD)
    assert "no battery charge configuration attribute" in str(excinfo.value)


def test_service_still_works_when_support_is_unknown(monkeypatch):
    """Fail-open must survive: None means unknown, not unsupported."""
    from xpshelper.service import make_service

    service = make_service("mock")
    caps = Capabilities(control_backend="mock", supports_thermal=None, supports_charge=None)
    monkeypatch.setattr(service, "capabilities", lambda refresh=False: caps)

    assert service.set_profile(ThermalProfile.QUIET) is ThermalProfile.QUIET
    assert service.set_charge(ChargeMode.STANDARD).mode is ChargeMode.STANDARD


# ---------------------------------------------------------------------------
# Dell ACPI-WMI thermal modes
#
# The buttons must reflect what the firmware reports and must not present a mode
# the firmware does not offer.
# ---------------------------------------------------------------------------
def _thermal_window() -> SimpleNamespace:
    """A stand-in exposing only what the thermal handlers touch."""
    window = SimpleNamespace(
        _thermal_buttons={name: FakeButton(name) for name in THERMAL_MODE_ORDER},
        _thermal_hint=FakeWidget(text=""),
        _thermal_var=_StringVar(""),
    )
    for name in (
        "_enable_only",
        "_mark_selected",
        "_set_thermal_hint",
        "_set_thermal_detail",
        "_apply_thermal_result",
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    return window


def _thermal_tables(mask=0x0F, current=1):
    from xpshelper import thermal

    return thermal.ThermalTables(
        error=None, supported_mask=mask, current_mode=current, fan_failure=0
    )


def test_every_thermal_mode_is_enabled_when_the_firmware_offers_them():
    window = _thermal_window()
    window._apply_thermal_result(_thermal_tables(mask=0x0F, current=1))
    assert all(b.state == "normal" for b in window._thermal_buttons.values())


def test_modes_the_firmware_does_not_offer_are_disabled():
    """This machine reported 0x0f, but a 0x03 machine must not show Quiet/Ultra."""
    window = _thermal_window()
    window._apply_thermal_result(_thermal_tables(mask=0x03, current=1))
    states = _states(window._thermal_buttons)
    assert states["Balanced"] == "normal"
    assert states["Cool"] == "normal"
    assert states["Quiet"] == "disabled"
    assert states["Ultra"] == "disabled"


def test_the_current_mode_is_selected_from_the_firmware_report():
    window = _thermal_window()
    selected = {}
    window._thermal_var = _StringVar("")

    def record(value) -> None:
        selected["v"] = value

    window._thermal_var.set = record
    window._apply_thermal_result(_thermal_tables(current=4))
    assert selected["v"] == "Quiet"


def test_a_report_with_no_modes_says_so_rather_than_showing_buttons():
    window = _thermal_window()
    window._apply_thermal_result(_thermal_tables(mask=0x00, current=0))
    assert all(b.state == "disabled" for b in window._thermal_buttons.values())
    assert "no thermal modes" in window._thermal_hint.text


def test_thermal_order_covers_every_recovered_mode():
    from xpshelper import thermal

    assert set(THERMAL_MODE_ORDER) == set(thermal.THERMAL_MODES)


# ---------------------------------------------------------------------------
# Review finding 3.4: enablement and wording when the helper performs the write
# ---------------------------------------------------------------------------
def _privilege_line(elevated, helper) -> str:
    window = SimpleNamespace(
        _privilege_label=FakeWidget(text=""),
        palette=SimpleNamespace(fore_dim="#777777", dark=True),
    )
    window._elevated_state = lambda: elevated
    window._helper_state = lambda: helper
    window._update_privilege_label = HelperWindow._update_privilege_label.__get__(window)
    window._update_privilege_label()
    return window._privilege_label.text


def test_privilege_line_says_writes_happen_directly_when_elevated():
    text = _privilege_line(elevated=True, helper=False)
    assert text.startswith("administrator: yes")
    assert "directly" in text


def test_privilege_line_points_at_the_helper_instead_of_promising_refusal():
    """Unelevated with the helper installed, writes are NOT refused.

    The review captured the window in exactly this configuration showing
    "administrator: NO -- BIOS and thermal writes will be refused" while a
    thermal read through the helper had just succeeded.
    """
    text = _privilege_line(elevated=False, helper=True)
    assert text.startswith("administrator: no")
    assert "installed privileged helper" in text
    assert "refused" not in text


def test_privilege_line_only_warns_about_refusal_when_there_is_no_route():
    text = _privilege_line(elevated=False, helper=False)
    assert "will be refused" in text
    assert "helper --install" in text


def test_charge_controls_stay_enabled_when_the_helper_can_write():
    """The capability probe runs unelevated and reports the attribute absent.

    That verdict describes this process's access, not what the user can change:
    the installed helper performs the write as a privileged child. All five modes
    and their descriptions must therefore stay available.
    """
    caps = Capabilities(control_backend="none", supports_charge=False)
    window = _capability_window(elevated=False, helper=True)
    window._apply_capabilities(caps)

    assert set(_states(window._charge_buttons).values()) == {"normal"}
    assert window._charge_can_change is True
    # The write affordances must not have been latched off by the probe either.
    assert window._battery_full_button.enabled is True


def test_elevated_and_genuinely_absent_charge_attribute_is_still_disabled():
    """Elevation makes the probe trustworthy: a real absence must not be hidden."""
    caps = Capabilities(control_backend="wmi-bios", supports_charge=False)
    window = _capability_window(elevated=True, helper=False)
    window._apply_capabilities(caps)

    assert set(_states(window._charge_buttons).values()) == {"disabled"}
    assert window._charge_can_change is False


def test_helper_detection_is_cached(monkeypatch):
    """``is_installed`` shells out; the answer cannot change mid-session."""
    from xpshelper import privileged

    calls: list[int] = []
    monkeypatch.setattr(
        privileged,
        "is_installed",
        lambda task_name=privileged.TASK_NAME: (calls.append(1), True)[1],
    )
    window = SimpleNamespace(_helper_installed=None)
    window._helper_state = HelperWindow._helper_state.__get__(window)

    assert window._helper_state() is True
    assert window._helper_state() is True
    assert len(calls) == 1


class _ExplodingTtk:
    """Fails loudly if the elevation banner is built."""

    def Label(self, *_args, **_kwargs):  # pragma: no cover - must not be called
        raise AssertionError("elevation banner shown although the helper can write")

    def Button(self, *_args, **_kwargs):  # pragma: no cover - must not be called
        raise AssertionError("elevation banner shown although the helper can write")


class _RecordingTtk:
    def __init__(self) -> None:
        self.labels: list[dict] = []
        self.buttons: list[dict] = []

    def Label(self, _parent, **options):
        self.labels.append(options)
        return SimpleNamespace(pack=lambda **_kwargs: None)

    def Button(self, _parent, **options):
        self.buttons.append(options)
        return SimpleNamespace(pack=lambda **_kwargs: None)


def test_elevation_banner_is_suppressed_when_the_helper_is_installed():
    window = SimpleNamespace(
        ttk=_ExplodingTtk(),
        _elevated_state=lambda: False,
        _helper_state=lambda: True,
    )
    window._maybe_offer_elevation = HelperWindow._maybe_offer_elevation.__get__(window)
    window._maybe_offer_elevation(Capabilities())


def test_elevation_banner_is_still_offered_when_there_is_no_route():
    ttk = _RecordingTtk()
    window = SimpleNamespace(
        ttk=ttk,
        _elevated_state=lambda: False,
        _helper_state=lambda: False,
        _elevate_frame=SimpleNamespace(pack=lambda **_kwargs: None),
        service=SimpleNamespace(control=SimpleNamespace(access_denied=lambda: True)),
        _elevate_offered=False,
        _on_elevate=lambda: None,
    )
    window._maybe_offer_elevation = HelperWindow._maybe_offer_elevation.__get__(window)
    window._grow_window_for_banner = HelperWindow._grow_window_for_banner.__get__(window)
    window._maybe_offer_elevation(Capabilities())

    assert ttk.labels and ttk.buttons


def test_elevation_banner_grows_the_window_so_it_cannot_be_clipped():
    """The layout is exactly 836px tall; clipping would hide the fix."""
    from xpshelper.gui import app as gui_app

    root = SimpleNamespace(geometry=lambda value: grew.append(value))
    grew: list[str] = []
    window = SimpleNamespace(
        ttk=_RecordingTtk(),
        _elevated_state=lambda: False,
        _helper_state=lambda: False,
        _elevate_frame=SimpleNamespace(pack=lambda **_kwargs: None),
        service=SimpleNamespace(control=SimpleNamespace(access_denied=lambda: True)),
        _elevate_offered=False,
        _on_elevate=lambda: None,
        root=root,
    )
    window._banner_shown = False
    window._maybe_offer_elevation = HelperWindow._maybe_offer_elevation.__get__(window)
    window._grow_window_for_banner = HelperWindow._grow_window_for_banner.__get__(window)
    window._window_geometry = HelperWindow._window_geometry.__get__(window)
    window._maybe_offer_elevation(Capabilities())

    # The banner grows the window, and the grown window is still anchored to the
    # tray: same width, taller, and positioned with a y offset rather than a bare
    # size string.
    assert window._banner_shown is True
    assert len(grew) == 1
    geometry = grew[0]
    assert geometry.startswith(
        f"{gui_app.CLIENT_WIDTH}x{gui_app.CLIENT_HEIGHT + gui_app.ELEVATION_BANNER_HEIGHT}+"
    ), geometry


# ---------------------------------------------------------------------------
# Review finding 3.3: selection only follows a verified write
# ---------------------------------------------------------------------------
def _charge_window() -> tuple[SimpleNamespace, dict]:
    """A stand-in exposing only what the charge handlers touch."""
    calls: dict = {
        "messages": [],
        "errors": [],
        "refreshes": 0,
        "async": [],
        "charge_calls": [],
    }

    def set_charge(mode, start=None, stop=None):
        calls["charge_calls"].append((mode, start, stop))
        return ChargeConfig(mode, start=start, stop=stop)

    window = SimpleNamespace(
        _charge_buttons={mode: FakeButton(mode.label) for mode in ChargeMode},
        _charge_var=_StringVar(ChargeMode.STANDARD.value),
        _start_value=C.CUSTOM_START_MIN,
        _start_button=FakeButton("Start 50 %"),
        _stop_slider=FakeSlider(80),
        _charge_header=FakeHeader(),
        _battery_header=FakeHeader(),
        _battery_full_button=FakeButton("100 %"),
        _thermal_hint=FakeWidget(text=""),
        _confirmed_charge=ChargeConfig(ChargeMode.STANDARD),
        _charge_can_change=True,
        tray=None,
        service=SimpleNamespace(set_charge=set_charge),
        _update_hints=lambda: None,
        _update_threshold_state=lambda: None,
        _on_charge_mode_changed=lambda: None,
        _set_message=lambda text, severity="info": calls["messages"].append(
            (severity, text)
        ),
        _report_error=lambda error: calls["errors"].append(error),
    )

    def refresh() -> None:
        calls["refreshes"] += 1

    def run_async(work, on_done, **_kwargs):
        calls["async"].append((work, on_done))
        return calls.get("start_async", True)

    window._refresh_async = refresh
    window._run_async = run_async
    for name in (
        "_mark_selected",
        "_set_header_value",
        "_set_thermal_hint",
        "_update_charge_headers",
        "_show_charge_config",
        "_restore_charge_state",
        "_select_charge_mode",
        "_on_apply_charge",
        "_on_charge_full",
        "_start_button_text",
        "_update_start_button_text",
        "_charge_button",
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    _bind_click_feedback(window)
    return window, calls


def _custom_charge_window() -> tuple[SimpleNamespace, dict]:
    window, calls = _charge_window()
    # Custom mode is the only path that uses the threshold state machine, so the
    # real implementation is bound instead of the stub.
    window._update_threshold_state = HelperWindow._update_threshold_state.__get__(window)
    window._on_charge_mode_changed = HelperWindow._on_charge_mode_changed.__get__(window)
    window._on_threshold_slider = HelperWindow._on_threshold_slider.__get__(window)
    window._on_stop_slider_release = HelperWindow._on_stop_slider_release.__get__(window)
    window._on_start_bump = HelperWindow._on_start_bump.__get__(window)
    return window, calls


def test_a_charge_click_is_not_marked_selected_until_the_write_succeeds():
    window, calls = _charge_window()
    window._show_charge_config(window._confirmed_charge)

    window._select_charge_mode(ChargeMode.EXPRESS.value)
    # Still the true (Standard) state while the write is in flight.
    assert _selected(window._charge_buttons) == {ChargeMode.STANDARD}

    work, done = calls["async"][-1]
    done(work(), None)

    assert _selected(window._charge_buttons) == {ChargeMode.EXPRESS}
    assert "stored and read back" in calls["messages"][-1][1]
    assert calls["refreshes"] == 1


def test_a_failed_charge_write_reverts_to_the_firmware_state():
    window, calls = _charge_window()
    window._show_charge_config(window._confirmed_charge)

    window._select_charge_mode("Express")
    assert _selected(window._charge_buttons) == {ChargeMode.STANDARD}

    _work, done = calls["async"][-1]
    done(None, ValidationError("the firmware refused the charge write"))

    assert calls["errors"]
    assert _selected(window._charge_buttons) == {ChargeMode.STANDARD}
    assert window._charge_var.get() == ChargeMode.STANDARD.value


def test_a_charge_write_that_never_starts_reverts_the_click():
    window, calls = _charge_window()
    window._show_charge_config(window._confirmed_charge)
    calls["start_async"] = False

    window._select_charge_mode("Express")

    assert _selected(window._charge_buttons) == {ChargeMode.STANDARD}
    assert window._charge_var.get() == ChargeMode.STANDARD.value


def test_a_non_custom_charge_click_applies_immediately():
    window, calls = _charge_window()
    window._select_charge_mode(ChargeMode.ADAPTIVE.value)

    assert calls["async"], "a mode that needs no thresholds must be written at once"
    work, _done = calls["async"][-1]
    work()  # the worker thread's body is what reaches the firmware
    assert calls["charge_calls"][-1] == (ChargeMode.ADAPTIVE, None, None)


# ---------------------------------------------------------------------------
# Custom charge mode: one row, one slider and a compact start-threshold stepper
# ---------------------------------------------------------------------------
def _disable_custom_controls(window) -> None:
    window._start_button.set_enabled(False)
    window._stop_slider.set_enabled(False)


def test_selecting_custom_enables_its_threshold_controls_without_writing():
    window, calls = _custom_charge_window()
    _disable_custom_controls(window)

    window._select_charge_mode(ChargeMode.CUSTOM.value)

    assert _selected(window._charge_buttons) == {ChargeMode.CUSTOM}
    assert window._start_button.enabled is True
    assert window._stop_slider.enabled is True
    # Select still only reveals the thresholds; nothing is written yet.
    assert calls["async"] == []
    assert calls["charge_calls"] == []


def test_custom_apply_sends_both_threshold_values():
    window, calls = _custom_charge_window()
    window._select_charge_mode(ChargeMode.CUSTOM.value)
    window._start_value = 55
    window._stop_slider.set(70)

    window._on_apply_charge()

    work, done = calls["async"][-1]
    result = work()
    assert calls["charge_calls"][-1] == (ChargeMode.CUSTOM, 55, 70)

    done(result, None)
    assert _selected(window._charge_buttons) == {ChargeMode.CUSTOM}
    assert "Custom" in calls["messages"][-1][1]


def test_the_threshold_controls_are_disabled_when_writing_is_impossible():
    window, _calls = _custom_charge_window()
    window._charge_can_change = False
    window._charge_var.set(ChargeMode.CUSTOM.value)

    window._update_threshold_state()

    assert window._start_button.enabled is False
    assert window._stop_slider.enabled is False
    assert window._battery_full_button.enabled is False


def test_a_base_mode_leaves_the_custom_controls_disabled():
    window, _calls = _custom_charge_window()
    window._charge_var.set(ChargeMode.STANDARD.value)

    window._update_threshold_state()

    assert window._start_button.enabled is False
    assert window._stop_slider.enabled is False
    # Standard/100 % remains available outside Custom mode.
    assert window._battery_full_button.enabled is True


def test_the_battery_panels_100_percent_button_requests_standard_mode():
    window, calls = _charge_window()
    window._on_charge_full()

    work, _done = calls["async"][-1]
    work()
    assert calls["charge_calls"][-1][0] is ChargeMode.STANDARD
    assert window._charge_var.get() == ChargeMode.STANDARD.value


def test_a_stop_slider_drag_only_previews_and_the_release_applies():
    """One write per completed drag, like G-Helper's battery slider."""
    window, calls = _custom_charge_window()
    window._select_charge_mode(ChargeMode.CUSTOM.value)
    calls["async"].clear()

    window._on_threshold_slider()

    assert calls["charge_calls"] == []
    assert "not stored yet" in window._thermal_hint.text
    assert "release the slider" in window._thermal_hint.text

    window._on_stop_slider_release()

    work, _done = calls["async"][-1]
    work()
    assert calls["charge_calls"][-1] == (ChargeMode.CUSTOM, 50, 80)


def test_a_stop_slider_release_outside_custom_does_not_write():
    window, calls = _custom_charge_window()
    window._charge_var.set(ChargeMode.STANDARD.value)

    window._on_stop_slider_release()

    assert calls["async"] == []
    assert calls["charge_calls"] == []


def test_the_start_stepper_raises_the_start_value_by_five_and_applies():
    window, calls = _custom_charge_window()
    window._select_charge_mode(ChargeMode.CUSTOM.value)
    calls["async"].clear()

    assert window._start_value == C.CUSTOM_START_MIN
    window._on_start_bump()

    assert window._start_value == 55
    assert window._start_button.options["text"] == "Start 55 %"
    work, _done = calls["async"][-1]
    work()
    assert calls["charge_calls"][-1] == (ChargeMode.CUSTOM, 55, 80)


def test_the_start_stepper_wraps_instead_of_breaking_the_minimum_gap():
    """Dell needs stop - start >= 5; stepping past it would be refused."""
    window, calls = _custom_charge_window()
    window._select_charge_mode(ChargeMode.CUSTOM.value)
    window._start_value = 75
    window._stop_slider.set(80)

    window._on_start_bump()

    assert window._start_value == C.CUSTOM_START_MIN
    assert window._start_button.options["text"] == "Start 50 %"
    work, _done = calls["async"][-1]
    work()
    assert calls["charge_calls"][-1] == (ChargeMode.CUSTOM, 50, 80)


def test_the_start_stepper_is_inert_outside_custom_mode():
    window, calls = _custom_charge_window()
    window._charge_var.set(ChargeMode.STANDARD.value)

    window._on_start_bump()

    assert window._start_value == C.CUSTOM_START_MIN
    assert calls["async"] == []


def test_the_start_stepper_label_follows_the_reported_configuration():
    window, _calls = _charge_window()
    window._show_charge_config(
        ChargeConfig(ChargeMode.CUSTOM, start=70, stop=90)
    )

    assert window._start_value == 70
    assert window._start_button.options["text"] == "Start 70 %"


def test_a_failed_start_stepper_write_reverts_the_label_and_value():
    window, calls = _custom_charge_window()
    window._confirmed_charge = ChargeConfig(ChargeMode.CUSTOM, start=60, stop=80)
    window._show_charge_config(window._confirmed_charge)
    window._select_charge_mode(ChargeMode.CUSTOM.value)

    window._on_start_bump()
    assert window._start_value == 65

    _work, done = calls["async"][-1]
    done(None, ValidationError("the firmware refused the charge write"))

    assert calls["errors"]
    # Back to the last firmware-reported configuration, not the clicked value.
    assert window._start_value == 60
    assert window._start_button.options["text"] == "Start 60 %"


# ---------------------------------------------------------------------------
# Thermal clicks: apply, verify, revert (review finding 3.3)
# ---------------------------------------------------------------------------
def _thermal_click_window() -> tuple[SimpleNamespace, dict]:
    calls: dict = {"messages": [], "refreshes": 0, "async": []}
    window = SimpleNamespace(
        _thermal_buttons={name: FakeButton(name) for name in THERMAL_MODE_ORDER},
        _thermal_var=_StringVar(""),
        _thermal_hint=FakeWidget(text=""),
        _set_message=lambda text, severity="info": calls["messages"].append(
            (severity, text)
        ),
    )

    def refresh() -> None:
        calls["refreshes"] += 1

    def run_async(work, on_done, **_kwargs):
        calls["async"].append((work, on_done))
        return calls.get("start_async", True)

    window._refresh_thermal = refresh
    window._run_async = run_async
    for name in (
        "_set_thermal_hint",
        "_enable_only",
        "_mark_selected",
        "_set_thermal_detail",
        "_apply_thermal_result",
        "_select_and_apply_thermal",
        "_on_thermal_mode_selected",
        "_thermal_button",
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    _bind_click_feedback(window)
    return window, calls


def test_a_thermal_click_is_not_marked_selected_before_the_firmware_confirms():
    window, _calls = _thermal_click_window()

    window._select_and_apply_thermal("Quiet")
    assert window._thermal_buttons["Quiet"].selected is False
    assert "Applying Quiet" in window._thermal_hint.text

    window._apply_thermal_result(_thermal_tables(current=4))
    # The success path itself marks the firmware's reported mode.
    assert _selected(window._thermal_buttons) == {"Quiet"}


def test_a_failed_thermal_write_reverts_to_the_firmware_state():
    window, calls = _thermal_click_window()
    window._apply_thermal_result(_thermal_tables(current=1))

    window._select_and_apply_thermal("Ultra")
    assert _selected(window._thermal_buttons) == {"Balanced"}

    _work, done = calls["async"][-1]
    done(None, RuntimeError("the thermal mode did not change"))

    assert "was not changed" in window._thermal_hint.text
    assert _selected(window._thermal_buttons) == {"Balanced"}
    assert calls["refreshes"] == 1


def test_a_successful_thermal_write_says_stored_and_read_back():
    window, calls = _thermal_click_window()
    window._select_and_apply_thermal("Quiet")

    _work, done = calls["async"][-1]
    done(_thermal_tables(mask=0x0F, current=4), None)

    message = calls["messages"][-1][1]
    assert "Thermal mode stored and read back: Quiet" in message
    assert "effect unconfirmed" in message
    assert "Applied" not in message


def test_a_thermal_write_that_never_starts_does_not_look_pending():
    window, calls = _thermal_click_window()
    window._apply_thermal_result(_thermal_tables(current=1))
    calls["start_async"] = False

    window._select_and_apply_thermal("Ultra")

    assert window._thermal_buttons["Ultra"].pending is False
    assert "was not changed" in window._thermal_hint.text
    assert _selected(window._thermal_buttons) == {"Balanced"}
    assert calls["refreshes"] == 1


# ---------------------------------------------------------------------------
# Review finding 3.5: the thermal mode is re-read, not read once
# ---------------------------------------------------------------------------
def _thermal_poll_window(every: int = THERMAL_MODE_REFRESH_POLLS):
    window = SimpleNamespace(
        _thermal_read_done=False,
        _thermal_polls_since_read=0,
        _thermal_refresh_every=every,
    )
    reads: list[int] = []
    window._refresh_thermal = lambda: reads.append(1)
    window._maybe_refresh_thermal = HelperWindow._maybe_refresh_thermal.__get__(
        window
    )
    return window, reads


def test_the_thermal_mode_is_read_at_startup_then_every_n_polls():
    window, reads = _thermal_poll_window(every=3)

    window._maybe_refresh_thermal()  # first read, after the first status poll
    assert len(reads) == 1

    window._maybe_refresh_thermal()
    window._maybe_refresh_thermal()
    assert len(reads) == 1, "the multi-second read must not run every poll"

    window._maybe_refresh_thermal()  # third poll since the last read
    assert len(reads) == 2


def test_thermal_re_reads_can_be_disabled_for_tests():
    window, reads = _thermal_poll_window(every=0)
    for _ in range(5):
        window._maybe_refresh_thermal()
    assert len(reads) == 1


def _status_window() -> tuple[SimpleNamespace, list[int]]:
    window = SimpleNamespace(
        _apply_capabilities=lambda caps: None,
        _maybe_offer_elevation=lambda caps: None,
        _performance_header=FakeHeader(),
        _battery_header=FakeHeader(),
        _update_charge_headers=lambda config: None,
        _update_hints=lambda: None,
        _update_threshold_state=lambda: None,
        tray=None,
        _set_message=lambda *_a, **_k: None,
    )
    calls: list[int] = []
    window._maybe_refresh_thermal = lambda: calls.append(1)
    window._set_header_value = HelperWindow._set_header_value.__get__(window)
    window._apply_status = HelperWindow._apply_status.__get__(window)
    return window, calls


def test_a_status_refresh_schedules_the_periodic_thermal_read():
    window, calls = _status_window()

    window._apply_status(SystemStatus())

    assert calls == [1]


def test_the_performance_header_shows_the_hottest_readable_temperature():
    window, _calls = _status_window()

    window._apply_status(
        SystemStatus(
            temperatures=[
                TemperatureReading("GPU", 55.0),
                TemperatureReading("CPU Package", 73.0),
            ]
        )
    )

    assert window._performance_header.value == "CPU Package 73 °C"


def test_the_performance_header_says_dash_without_a_sensor_source():
    window, _calls = _status_window()
    window._apply_status(SystemStatus())
    assert window._performance_header.value == "—"


def test_hottest_temperature_text_handles_no_readings():
    assert hottest_temperature_text(SystemStatus()) == "—"


def test_battery_header_text_summarises_percent_ac_and_health():
    """G-Helper prints the battery summary in the section header, not a table."""
    battery = BatteryStatus(
        percent=85, plugged_in=True, charging=False, health_percent=90.4
    )
    assert battery_header_text(battery) == "85% · on AC · health 90.4%"


def test_battery_header_text_follows_the_reported_power_state():
    assert (
        battery_header_text(BatteryStatus(percent=50, plugged_in=True, charging=True))
        == "50% · charging"
    )
    assert (
        battery_header_text(BatteryStatus(percent=20, plugged_in=False, charging=False))
        == "20% · on battery"
    )


def test_battery_header_text_says_dash_without_a_battery_source():
    assert battery_header_text(None) == "—"
    assert battery_header_text(BatteryStatus()) == "—"


def test_a_status_refresh_sets_the_battery_header():
    window, _calls = _status_window()

    window._apply_status(
        SystemStatus(
            battery=BatteryStatus(
                percent=85, plugged_in=True, charging=False, health_percent=90.4
            )
        )
    )

    assert window._battery_header.value == "85% · on AC · health 90.4%"


def test_a_status_refresh_without_a_battery_shows_a_dash_in_the_header():
    window, _calls = _status_window()
    window._apply_status(SystemStatus())
    assert window._battery_header.value == "—"


def test_thermal_read_failure_disables_the_group_through_the_widget_api():
    """``ModeButton`` is a Canvas: ``configure(state=...)`` never disabled it."""
    window = SimpleNamespace(
        _thermal_buttons={name: FakeButton(name) for name in THERMAL_MODE_ORDER},
        _thermal_hint=FakeWidget(text=""),
    )
    window._set_thermal_hint = HelperWindow._set_thermal_hint.__get__(window)
    window._disable_thermal_group = HelperWindow._disable_thermal_group.__get__(window)

    window._disable_thermal_group()

    assert all(button.enabled is False for button in window._thermal_buttons.values())


def test_a_thermal_read_releases_its_guard_even_when_it_fails():
    """A wedged guard would silently stop every later re-read."""
    window = SimpleNamespace(
        _closing=False,
        _thermal_read_in_flight=False,
        _thermal_hint=FakeWidget(text=""),
        _thermal_buttons={name: FakeButton(name) for name in THERMAL_MODE_ORDER},
        service=SimpleNamespace(read_thermal_mode=lambda: None),
    )
    captured: list = []
    window._set_thermal_hint = HelperWindow._set_thermal_hint.__get__(window)
    window._disable_thermal_group = HelperWindow._disable_thermal_group.__get__(window)
    window._apply_thermal_result = lambda result: None
    window._run_read = lambda work, done: captured.append(done)
    window._refresh_thermal = HelperWindow._refresh_thermal.__get__(window)

    window._refresh_thermal()
    assert window._thermal_read_in_flight is True
    window._refresh_thermal()  # must not stack a second read
    assert len(captured) == 1

    captured[0](None, RuntimeError("access denied"))

    assert window._thermal_read_in_flight is False
    assert "unavailable" in window._thermal_hint.text


# ---------------------------------------------------------------------------
# Review finding 3.2: a dropped poll must not wedge the refresh loop
# ---------------------------------------------------------------------------
def _refresh_window() -> tuple[SimpleNamespace, list[int]]:
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._refresh_in_flight = False
    window._busy = False
    window._set_message = lambda *_a, **_k: None
    window._apply_status = lambda status: None
    window.service = SimpleNamespace(
        cached_capabilities=lambda: object(),
        status=lambda **_kwargs: None,
        settings=SimpleNamespace(refresh_seconds=5),
    )
    scheduled: list[int] = []
    window._schedule_refresh = lambda: scheduled.append(1)
    window._run_async = HelperWindow._run_async.__get__(window)
    window._finish = HelperWindow._finish.__get__(window)
    window._refresh_async = HelperWindow._refresh_async.__get__(window)
    return window, scheduled


def test_a_dropped_background_refresh_clears_the_in_flight_flag():
    """A poll landing while a write owns the worker slot is dropped.

    It must release the flag and re-schedule; otherwise every later refresh sees
    "already in flight" and the status panel freezes permanently.
    """
    window, scheduled = _refresh_window()
    window._busy = True  # a user action owns the slot

    window._refresh_async()

    assert window._refresh_in_flight is False
    assert scheduled, "the dropped poll must schedule its next tick"


def test_a_raising_status_handler_still_clears_the_in_flight_flag():
    window, scheduled = _refresh_window()

    def fake_apply(_status) -> None:
        raise RuntimeError("boom")

    def fake_run_async(_work, on_done, **_kwargs):
        on_done(SystemStatus(), None)
        return True

    window._apply_status = fake_apply
    window._run_async = fake_run_async

    with pytest.raises(RuntimeError):
        window._refresh_async()

    assert window._refresh_in_flight is False
    assert scheduled


# ---------------------------------------------------------------------------
# Error surface and honest wording
# ---------------------------------------------------------------------------
def test_set_message_writes_the_visible_line_and_its_severity_colour():
    window = SimpleNamespace(
        _message_var=_StringVar(""),
        _message_label=FakeWidget(),
        palette=SimpleNamespace(dark=True, fore_dim="#a8a8a8"),
    )
    window._set_message = HelperWindow._set_message.__get__(window)

    window._set_message("the firmware refused the write", severity="error")
    assert window._message_var.get() == "the firmware refused the write"
    assert window._message_label.options["foreground"] == "#ff6b6b"

    window._set_message("stored and read back", severity="ok")
    assert window._message_label.options["foreground"] == "#6fdc6f"


def test_a_failed_charge_write_reports_the_error_and_restores_the_state():
    """The error must survive the restore, not be replaced by a description."""
    window, calls = _charge_window()
    window._show_charge_config(window._confirmed_charge)

    window._select_charge_mode("Express")
    _work, done = calls["async"][-1]
    done(None, ValidationError("the firmware refused the charge write"))

    assert len(calls["errors"]) == 1
    assert _selected(window._charge_buttons) == {ChargeMode.STANDARD}


def test_check_updates_uses_the_widget_api_and_reports_a_failure(monkeypatch):
    from xpshelper import updates

    monkeypatch.setattr(updates, "check", lambda: None)
    messages: list[tuple[str, str]] = []
    window = SimpleNamespace(
        _update_button=FakeButton("Check for updates"),
        _set_message=lambda text, severity="info": messages.append((severity, text)),
    )
    captured: dict = {}
    window._run_read = lambda work, done: captured.update(work=work, done=done)
    window._on_check_updates = HelperWindow._on_check_updates.__get__(window)
    _bind_click_feedback(window)

    window._on_check_updates()

    assert window._update_button.enabled is False
    assert messages[-1] == ("info", "Checking for updates...")

    captured["done"](None, RuntimeError("offline"))
    assert window._update_button.enabled is True
    assert "Could not check for updates" in messages[-1][1]


def test_reset_to_default_clears_saved_settings_and_refreshes():
    updates: dict = {}
    syncs: list[int] = []
    refreshes: list[int] = []
    messages: list[tuple[str, str]] = []
    window = SimpleNamespace(
        service=SimpleNamespace(update_settings=lambda **changes: updates.update(changes)),
        _confirmed_charge=ChargeConfig(ChargeMode.STANDARD),
        _sync_from_service=lambda: syncs.append(1),
        _refresh_async=lambda: refreshes.append(1),
        _set_message=lambda text, severity="info": messages.append((severity, text)),
        _report_error=lambda error: None,
    )
    window._on_reset_default = HelperWindow._on_reset_default.__get__(window)

    window._on_reset_default()

    assert updates["profile"] is None
    assert updates["charge_mode"] is None
    assert updates["charge_start"] is None
    assert updates["charge_stop"] is None
    assert window._confirmed_charge is None
    assert syncs and refreshes
    assert messages[-1] == ("ok", "Saved settings reset to defaults.")


def test_thermal_detail_uses_thermal_py_wording_and_claims_no_wattage():
    from xpshelper import thermal

    window = SimpleNamespace(_thermal_hint=FakeWidget(text=""))
    window._set_thermal_hint = HelperWindow._set_thermal_hint.__get__(window)
    window._set_thermal_detail = HelperWindow._set_thermal_detail.__get__(window)

    window._set_thermal_detail("Quiet", thermal.THERMAL_MODES.keys())

    text = window._thermal_hint.text
    assert thermal.THERMAL_MODE_DETAILS["Quiet"]["effect"] in text
    assert "unconfirmed" in text
    assert not re.search(r"\b\d+(?:\.\d+)?\s*(?:w|watt|watts)\b", text, re.IGNORECASE)


def test_the_charge_hint_uses_the_modes_own_description():
    window = SimpleNamespace(
        _charge_var=_StringVar(ChargeMode.EXPRESS.value),
        _last_charge_hint=None,
        _thermal_hint=FakeWidget(text=""),
    )
    window._set_thermal_hint = HelperWindow._set_thermal_hint.__get__(window)
    window._update_hints = HelperWindow._update_hints.__get__(window)

    window._update_hints()

    assert window._thermal_hint.text == ChargeMode.EXPRESS.description


def test_profile_message_reports_a_read_back_not_an_effect():
    calls: dict = {"messages": [], "async": []}
    window = SimpleNamespace(
        _set_message=lambda text, severity="info": calls["messages"].append(text),
        service=SimpleNamespace(set_profile=lambda profile: profile),
    )

    def run_async(work, on_done, **_kwargs):
        calls["async"].append((work, on_done))
        return True

    window._run_async = run_async
    window._select_profile = HelperWindow._select_profile.__get__(window)

    window._select_profile(ThermalProfile.QUIET)
    work, done = calls["async"][-1]
    done(work(), None)

    message = calls["messages"][-1]
    assert "read back" in message
    assert "Applied" not in message


# ---------------------------------------------------------------------------
# Restored controls: the startup toggles the layout port deleted
# ---------------------------------------------------------------------------
def _toggle_window(value: bool) -> tuple[SimpleNamespace, list[dict], list[Exception]]:
    updates: list[dict] = []
    errors: list[Exception] = []
    window = SimpleNamespace(
        _startup_var=_BoolVar(value),
        _reapply_var=_BoolVar(value),
        service=SimpleNamespace(update_settings=lambda **changes: updates.append(changes)),
        _report_error=lambda error: errors.append(error),
    )
    return window, updates, errors


@pytest.mark.parametrize("value", [True, False])
def test_start_with_windows_toggle_persists_the_checkbox_state(value):
    window, updates, _errors = _toggle_window(value)
    window._on_toggle_startup = HelperWindow._on_toggle_startup.__get__(window)

    window._on_toggle_startup()

    assert updates == [{"apply_profile_on_startup": value}]
    assert _errors == []


@pytest.mark.parametrize("value", [True, False])
def test_reapply_on_power_change_toggle_persists_the_checkbox_state(value):
    window, updates, _errors = _toggle_window(value)
    window._on_toggle_reapply = HelperWindow._on_toggle_reapply.__get__(window)

    window._on_toggle_reapply()

    assert updates == [{"reapply_on_power_change": value}]


def test_a_failed_startup_toggle_write_is_reported_not_swallowed():
    errors: list[Exception] = []

    def refuse(**_changes):
        raise ValidationError("settings file is read-only")

    window = SimpleNamespace(
        _startup_var=_BoolVar(True),
        service=SimpleNamespace(update_settings=refuse),
        _report_error=lambda error: errors.append(error),
    )
    window._on_toggle_startup = HelperWindow._on_toggle_startup.__get__(window)

    window._on_toggle_startup()

    assert len(errors) == 1


# ---------------------------------------------------------------------------
# Restored controls: Apply saved
# ---------------------------------------------------------------------------
def _apply_saved_window() -> tuple[SimpleNamespace, dict, dict]:
    calls = {"apply": 0, "refreshes": 0, "errors": [], "messages": []}

    def apply_saved():
        calls["apply"] += 1
        return ["Applied thermal profile: Quiet", "Applied charge setting: Adaptive"]

    window = SimpleNamespace(
        service=SimpleNamespace(apply_saved=apply_saved),
        _set_message=lambda text, severity="info": calls["messages"].append(
            (severity, text)
        ),
        _report_error=lambda error: calls["errors"].append(error),
        _refresh_async=lambda: calls.__setitem__("refreshes", calls["refreshes"] + 1),
    )
    captured: dict = {}
    window._run_async = lambda work, done: captured.update(work=work, done=done)
    window._on_apply_saved = HelperWindow._on_apply_saved.__get__(window)
    _bind_click_feedback(window)
    return window, calls, captured


def test_apply_saved_calls_the_service_reports_every_message_and_refreshes():
    window, calls, captured = _apply_saved_window()

    window._on_apply_saved()
    result = captured["work"]()
    captured["done"](result, None)

    assert calls["apply"] == 1
    assert calls["messages"][-1] == (
        "ok",
        "Applied thermal profile: Quiet  Applied charge setting: Adaptive",
    )
    assert calls["refreshes"] == 1


def test_apply_saved_with_nothing_saved_says_so_instead_of_going_silent():
    window, calls, captured = _apply_saved_window()
    window.service = SimpleNamespace(apply_saved=lambda: [])

    window._on_apply_saved()
    captured["done"](captured["work"](), None)

    assert calls["messages"][-1] == ("ok", "Nothing saved to apply.")


def test_a_failed_apply_saved_reports_the_error_and_does_not_refresh():
    window, calls, captured = _apply_saved_window()
    window.service = SimpleNamespace(
        apply_saved=lambda: (_ for _ in ()).throw(ValidationError("refused"))
    )

    window._on_apply_saved()
    captured["done"](None, ValidationError("refused"))

    assert len(calls["errors"]) == 1
    assert calls["refreshes"] == 0


# ---------------------------------------------------------------------------
# Restored controls: BIOS password
# ---------------------------------------------------------------------------
def _password_window(monkeypatch, prompt_result, *, has_attribute: bool = True):
    from xpshelper.gui import app as gui_app

    monkeypatch.setattr(
        gui_app, "ask_bios_password", lambda root=None: prompt_result
    )
    calls = {"probes": [], "messages": [], "errors": []}
    control = (
        SimpleNamespace(bios_password=None)
        if has_attribute
        else SimpleNamespace()
    )
    window = SimpleNamespace(
        service=SimpleNamespace(
            control=control,
            capabilities=lambda refresh=False: calls["probes"].append(refresh),
        ),
        _set_message=lambda text, severity="info": calls["messages"].append(
            (severity, text)
        ),
        _report_error=lambda error: calls["errors"].append(error),
        root=object(),
    )
    window._on_password_set = HelperWindow._on_password_set.__get__(window)
    return window, control, calls


@pytest.mark.parametrize(
    "prompt_result, expected",
    [("hunter2", "hunter2"), ("", None)],
)
def test_bios_password_is_stored_on_the_backend_and_capabilities_reprobed(
    monkeypatch, prompt_result, expected
):
    window, control, calls = _password_window(monkeypatch, prompt_result)

    window._on_password_set()

    assert control.bios_password == expected
    # Without a re-probe the attributes the password unlocks stay reported as
    # password-protected, so every write keeps failing.
    assert calls["probes"] == [True]
    message = (
        "BIOS password set for this session."
        if expected
        else "BIOS password cleared."
    )
    assert calls["messages"][-1] == ("ok", message)


def test_cancelling_the_bios_password_prompt_changes_nothing(monkeypatch):
    window, control, calls = _password_window(monkeypatch, None)

    window._on_password_set()

    assert control.bios_password is None
    assert calls["probes"] == []
    assert calls["messages"] == []


def test_a_backend_without_bios_password_says_so(monkeypatch):
    window, _control, calls = _password_window(
        monkeypatch, "hunter2", has_attribute=False
    )

    window._on_password_set()

    assert calls["probes"] == []
    assert calls["messages"] == [
        ("warn", "This backend does not use a BIOS password.")
    ]


# ---------------------------------------------------------------------------
# Restored controls: Doctor report and WMI diagnosis
# ---------------------------------------------------------------------------
def test_doctor_report_runs_off_thread_and_opens_the_scrolling_popup(monkeypatch):
    from xpshelper import doctor

    monkeypatch.setattr(
        doctor,
        "run_doctor",
        lambda service: SimpleNamespace(render=lambda: "DOCTOR REPORT"),
    )
    shown: dict = {}
    window = SimpleNamespace(
        service=object(),
        _set_message=lambda text, severity="info": None,
        _show_text_window=lambda title, text: shown.update(title=title, text=text),
        _report_error=lambda error: None,
    )
    captured: dict = {}
    window._run_read = lambda work, done: captured.update(work=work, done=done)
    window._show_doctor = HelperWindow._show_doctor.__get__(window)
    _bind_click_feedback(window)

    window._show_doctor()
    captured["done"](captured["work"](), None)

    assert shown == {"title": "Doctor report", "text": "DOCTOR REPORT"}


def test_wmi_diagnosis_opens_the_same_scrolling_popup(monkeypatch):
    from xpshelper.backends import wmi_diagnose

    monkeypatch.setattr(wmi_diagnose, "run_diagnosis", lambda: {"interfaces": []})
    monkeypatch.setattr(wmi_diagnose, "render", lambda _result: "WMI OUTPUT")
    shown: dict = {}
    messages: list[tuple[str, str]] = []
    window = SimpleNamespace(
        _show_text_window=lambda title, text: shown.update(title=title, text=text),
        _report_error=lambda error: None,
        _set_message=lambda text, severity="info": messages.append((severity, text)),
    )
    captured: dict = {}
    window._run_read = lambda work, done: captured.update(work=work, done=done)
    window._show_diagnosis = HelperWindow._show_diagnosis.__get__(window)
    _bind_click_feedback(window)

    window._show_diagnosis()
    assert messages[-1] == ("info", "Querying WMI interfaces...")

    captured["done"](captured["work"](), None)

    assert shown == {"title": "WMI diagnosis", "text": "WMI OUTPUT"}
    assert messages[-1] == ("ok", "WMI diagnosis complete.")


# ---------------------------------------------------------------------------
# Extra window: one instance, focused on reopen (G-Helper keeps one form each)
# ---------------------------------------------------------------------------
class _FakeToplevel:
    """Records the Extra form's lifecycle without creating a Tk window."""

    def __init__(self, parent) -> None:
        self.parent = parent
        self.title_calls: list[str] = []
        self.geometry_calls: list[str] = []
        self.resizable_calls: list[tuple[bool, bool]] = []
        self.protocol_calls: list[tuple] = []
        self.options: dict = {}
        self.deiconify_calls = 0
        self.lift_calls = 0
        self.focus_calls = 0
        self.withdraw_calls = 0

    def title(self, value: str) -> None:
        self.title_calls.append(value)

    def geometry(self, value: str) -> None:
        self.geometry_calls.append(value)

    def resizable(self, width: bool, height: bool) -> None:
        self.resizable_calls.append((width, height))

    def configure(self, **options) -> None:
        self.options.update(options)

    def protocol(self, *args) -> None:
        self.protocol_calls.append(args)

    def deiconify(self) -> None:
        self.deiconify_calls += 1

    def lift(self) -> None:
        self.lift_calls += 1

    def focus_force(self) -> None:
        self.focus_calls += 1

    def withdraw(self) -> None:
        self.withdraw_calls += 1

    def winfo_exists(self) -> bool:
        return True


class _FakeToplevelTk:
    def __init__(self) -> None:
        self.toplevels: list[_FakeToplevel] = []

    def Toplevel(self, parent) -> _FakeToplevel:
        toplevel = _FakeToplevel(parent)
        self.toplevels.append(toplevel)
        return toplevel


def _extra_form_stub(monkeypatch) -> tuple[SimpleNamespace, list]:
    """A window whose Extra build step is recorded instead of run."""
    from xpshelper.gui import app as gui_app

    monkeypatch.setattr(gui_app, "work_area", lambda root=None: (0, 0, 1920, 1040))
    window = SimpleNamespace(
        tk=_FakeToplevelTk(),
        root=object(),
        palette=SimpleNamespace(form_back="#1c1c1c", dark=True),
        _extra_window=None,
    )
    built: list = []
    window._build_extra = lambda toplevel: built.append(toplevel)
    for name in ("_open_extra", "_hide_extra"):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    return window, built


def test_the_extra_form_opens_once_and_reopening_focuses_the_same_window(monkeypatch):
    window, built = _extra_form_stub(monkeypatch)

    window._open_extra()
    extra = window._extra_window
    assert window.tk.toplevels == [extra]
    assert built == [extra]
    assert extra.geometry_calls == ["600x420+1310+610"]
    assert extra.resizable_calls == [(False, False)]
    assert extra.deiconify_calls == 1

    window._open_extra()

    assert window.tk.toplevels == [extra], "a second click must not stack a form"
    assert built == [extra], "the form must not be rebuilt"
    assert extra.deiconify_calls == 2
    assert extra.lift_calls == 2
    assert extra.focus_calls == 2


def test_closing_the_extra_form_hides_it_and_reopening_reuses_it(monkeypatch):
    window, built = _extra_form_stub(monkeypatch)

    window._open_extra()
    extra = window._extra_window
    window._hide_extra()
    assert extra.withdraw_calls == 1

    window._open_extra()

    assert window.tk.toplevels == [extra]
    assert built == [extra]
    assert extra.deiconify_calls == 2


# ---------------------------------------------------------------------------
# Instant click feedback and poll/write arbitration
#
# The user's second complaint was "such a huge lag between clicking something
# and it actually doing anything". The fixes are: paint the click before any
# work starts, never refuse a click because a poll is running, and never poll at
# the same time as a write.
# ---------------------------------------------------------------------------
def test_a_thermal_click_is_pending_and_says_applying_before_any_work():
    window, calls = _thermal_click_window()

    window._select_and_apply_thermal("Quiet")

    button = window._thermal_buttons["Quiet"]
    assert button.pending is True
    assert button.pending_calls[-1] is True
    assert calls["messages"][0] == ("info", "Applying Quiet…")
    # The write has been handed to the worker but has not completed; the click
    # is already visible and the accent fill is still the firmware's state.
    assert _selected(window._thermal_buttons) == set()

    _work, done = calls["async"][-1]
    done(_thermal_tables(mask=0x0F, current=4), None)
    assert button.pending is False


def test_a_failed_thermal_click_still_clears_the_pending_state():
    window, calls = _thermal_click_window()
    window._apply_thermal_result(_thermal_tables(current=1))

    window._select_and_apply_thermal("Ultra")
    assert window._thermal_buttons["Ultra"].pending is True

    _work, done = calls["async"][-1]
    done(None, RuntimeError("the thermal mode did not change"))

    assert window._thermal_buttons["Ultra"].pending is False
    assert "was not changed" in window._thermal_hint.text
    assert _selected(window._thermal_buttons) == {"Balanced"}


def test_a_charge_click_is_pending_immediately_and_cleared_on_success():
    window, calls = _charge_window()
    window._show_charge_config(window._confirmed_charge)

    window._select_charge_mode("Express")

    button = window._charge_buttons[ChargeMode.EXPRESS]
    assert button.pending is True
    assert calls["messages"][0] == ("info", "Applying Express…")

    _work, done = calls["async"][-1]
    done(_work(), None)

    assert button.pending is False
    assert _selected(window._charge_buttons) == {ChargeMode.EXPRESS}


def test_a_click_during_a_write_says_queued_and_stays_pending():
    window, calls = _charge_window()
    window._busy = True  # another write owns the slot
    window._pending_writes = []

    window._select_charge_mode("Express")

    assert window._charge_buttons[ChargeMode.EXPRESS].pending is True
    assert calls["messages"][0] == ("info", "Queued: Applying Express…")


def test_the_100_percent_button_pends_itself_and_the_standard_tile():
    window, _calls = _charge_window()

    window._on_charge_full()

    assert window._battery_full_button.pending is True
    assert window._charge_buttons[ChargeMode.STANDARD].pending is True


def _arbitration_window():
    """A HelperWindow skeleton whose queue mechanics can be tested directly."""
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._busy = False
    window._pending_writes = []
    window._poll_deferred = False
    window._refresh_handle = None
    window._pause_calls: list = []
    window._pause_polls = lambda: window._pause_calls.append("pause")
    window._resume_polls = HelperWindow._resume_polls.__get__(window)
    window._pump_write_queue = HelperWindow._pump_write_queue.__get__(window)
    window._finish = HelperWindow._finish.__get__(window)
    window._schedule_refresh = lambda: window._pause_calls.append("schedule")
    started: list = []

    def fake_start(work, on_done, abandoned, *, owned: bool) -> None:
        started.append((work, on_done, owned))

    window._start_worker = fake_start
    return window, started


def test_a_user_action_owns_the_slot_and_pauses_the_poll():
    window, started = _arbitration_window()

    assert window._run_async(lambda: "x", lambda _r, _e: None) is True

    assert window._busy is True
    assert [entry[2] for entry in started] == [True]
    assert window._pause_calls == ["pause"]


def test_a_click_is_started_even_while_a_read_only_poll_is_in_flight():
    """A poll no longer owns the slot, so a click must never wait for it."""
    window, started = _arbitration_window()

    assert (
        window._run_async(lambda: None, lambda _r, _e: None, background_poll=True)
        is True
    )
    assert window._busy is False, "a poll must not take the write slot"

    assert window._run_async(lambda: None, lambda _r, _e: None) is True
    assert window._busy is True
    assert [entry[2] for entry in started] == [False, True]


def test_a_click_while_a_write_is_in_flight_is_queued_not_refused():
    window, started = _arbitration_window()
    window._run_async(lambda: "first", lambda _r, _e: None)

    assert window._run_async(lambda: "second", lambda _r, _e: None) is True

    assert len(started) == 1, "the second click must wait, not start"
    assert len(window._pending_writes) == 1
    assert window._busy is True


def test_a_background_poll_yields_to_an_in_flight_write():
    window, started = _arbitration_window()
    window._busy = True
    abandoned: list[int] = []

    started_ok = window._run_async(
        lambda: None,
        lambda _r, _e: None,
        background_poll=True,
        on_abandoned=lambda: abandoned.append(1),
    )

    assert started_ok is False
    assert started == []
    assert abandoned == [1]


def test_finishing_a_write_runs_the_queued_click_next():
    window, started = _arbitration_window()
    first_done: list = []
    window._run_async(lambda: "first", lambda r, e: first_done.append((r, e)))
    window._run_async(lambda: "second", lambda _r, _e: None)

    window._finish(lambda r, e: first_done.append((r, e)), "first", None)

    assert first_done == [("first", None)]
    assert len(started) == 2, "the queued click starts as soon as the slot frees"
    assert started[1][2] is True
    assert window._busy is True


def test_a_user_action_is_refused_only_when_the_window_is_closing():
    window, started = _arbitration_window()
    window._closing = True

    assert window._run_async(lambda: None, lambda _r, _e: None) is False
    assert started == []


# -- poll cadence -----------------------------------------------------------
def _scheduler_window(refresh_seconds: int):
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._busy = False
    window._pending_writes = []
    window._poll_deferred = False
    window._refresh_handle = None
    window.service = SimpleNamespace(
        settings=SimpleNamespace(refresh_seconds=refresh_seconds)
    )
    calls: list = []

    class _Root:
        def after(self, delay_ms, callback):
            calls.append(delay_ms)
            return f"after-{len(calls)}"

        def after_cancel(self, handle):
            calls.append(("cancel", handle))

    window.root = _Root()
    window._schedule_refresh = HelperWindow._schedule_refresh.__get__(window)
    window._resume_polls = HelperWindow._resume_polls.__get__(window)
    return window, calls


def test_the_gui_polls_every_twelve_seconds_even_on_the_service_default():
    """The service setting defaults to 5 s; the GUI's own floor is 12 s."""
    assert gui_app.GUI_POLL_MIN_SECONDS == 12
    assert THERMAL_MODE_REFRESH_POLLS * gui_app.GUI_POLL_MIN_SECONDS == 60

    window, calls = _scheduler_window(5)
    window._schedule_refresh()
    assert calls == [12_000]

    # A deliberately slower user setting is still honoured.
    slow, slow_calls = _scheduler_window(30)
    slow._schedule_refresh()
    assert slow_calls == [30_000]


def test_the_poll_is_deferred_while_a_write_is_in_flight():
    window, calls = _scheduler_window(5)
    window._busy = True

    window._schedule_refresh()

    assert calls == [], "no poll tick may be scheduled during a write"
    assert window._poll_deferred is True


def test_a_status_result_that_lands_during_a_write_does_not_repaint_the_window():
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._busy = True  # a write started while this poll was in flight
    window._pending_writes = []
    window._refresh_in_flight = False
    window._refresh_handle = None
    window.service = SimpleNamespace(
        cached_capabilities=lambda: object(),
        status=lambda **_kwargs: None,
        settings=SimpleNamespace(refresh_seconds=5),
    )
    applied: list = []
    window._apply_status = lambda status: applied.append(status)
    window._schedule_refresh = lambda: None
    window._set_message = lambda *_a, **_k: None
    captured: dict = {}
    window._run_async = lambda work, on_done, **kw: captured.update(on_done=on_done) or True
    window._refresh_async = HelperWindow._refresh_async.__get__(window)

    window._refresh_async()
    captured["on_done"](SystemStatus(), None)

    assert applied == []
    assert window._refresh_in_flight is False


def test_a_thermal_read_does_not_compete_with_a_write():
    window = SimpleNamespace(
        _closing=False,
        _busy=True,
        _thermal_read_in_flight=False,
        _thermal_read_done=True,
    )
    reads: list[int] = []
    window._run_read = lambda work, done: reads.append(1)
    window._refresh_thermal = HelperWindow._refresh_thermal.__get__(window)

    window._refresh_thermal()

    assert reads == []
    assert window._thermal_read_done is False, "the read must be retried later"


# -- the one-time capability probe is off the poll path ---------------------
def _probe_window():
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._capabilities_probed = False
    window._capabilities_probe_in_flight = False
    window.service = SimpleNamespace(capabilities=lambda refresh=False: object())
    registered: list = []
    window._run_read = lambda work, done: registered.append((work, done))
    applied: list = []
    refreshed: list[int] = []
    messages: list[tuple[str, str]] = []
    window._apply_capabilities = lambda caps: applied.append(caps)
    window._maybe_offer_elevation = lambda caps: None
    window._refresh_async = lambda: refreshed.append(1)
    window._set_message = lambda text, severity="info": messages.append((severity, text))
    window._probe_capabilities_async = HelperWindow._probe_capabilities_async.__get__(
        window
    )
    return window, registered, applied, refreshed, messages


def test_the_capability_probe_runs_once_on_a_read_worker():
    """The cold BIOS enumeration must not sit inside the status poll."""
    window, registered, applied, refreshed, _messages = _probe_window()

    window._probe_capabilities_async()
    window._probe_capabilities_async()  # a second call must not stack

    assert len(registered) == 1, "one probe per session, not one per poll"
    work, done = registered[0]
    caps = work()
    done(caps, None)

    assert window._capabilities_probed is True
    assert window._capabilities_probe_in_flight is False
    assert applied == [caps]
    assert refreshed == [1], "the first plain status poll starts after the probe"


def test_a_failed_capability_probe_is_reported_and_the_window_still_polls():
    window, registered, _applied, refreshed, messages = _probe_window()

    window._probe_capabilities_async()
    _work, done = registered[0]
    done(None, RuntimeError("the firmware refused the probe"))

    assert window._capabilities_probe_in_flight is False
    assert window._capabilities_probed is False
    assert messages == [
        ("warn", "Could not read hardware capabilities: the firmware refused the probe")
    ]
    assert refreshed == [1], "status values are still worth showing"


def test_a_probed_session_does_not_probe_again():
    window, registered, _applied, refreshed, _messages = _probe_window()
    window._capabilities_probed = True

    window._probe_capabilities_async()

    assert registered == []
    assert refreshed == []


def test_the_status_poll_never_asks_the_service_to_probe_capabilities():
    """The poll is cache-only: a cold probe there would freeze the first tick."""
    window = HelperWindow.__new__(HelperWindow)
    window._closing = False
    window._refresh_in_flight = False
    window._busy = False
    window._pending_writes = []
    window._refresh_handle = None
    calls: list = []
    window.service = SimpleNamespace(
        status=lambda **kwargs: calls.append(kwargs) or SystemStatus(),
        cached_capabilities=lambda: object(),
        settings=SimpleNamespace(refresh_seconds=5),
    )
    applied: list = []
    window._apply_status = lambda status: applied.append(status)
    window._schedule_refresh = lambda: None
    window._set_message = lambda *_a, **_k: None
    captured: dict = {}
    window._run_async = (
        lambda work, on_done, **kw: captured.update(work=work, on_done=on_done) or True
    )
    window._refresh_async = HelperWindow._refresh_async.__get__(window)

    window._refresh_async()
    result = captured["work"]()
    captured["on_done"](result, None)

    assert calls == [{}], "plain status(); no refresh_caps=True on the poll path"
    assert len(applied) == 1


def test_a_thermal_read_waits_for_the_cold_capability_probe():
    window = SimpleNamespace(
        _closing=False,
        _busy=False,
        _capabilities_probe_in_flight=True,
        _thermal_read_in_flight=False,
        _thermal_read_done=True,
    )
    reads: list[int] = []
    window._run_read = lambda work, done: reads.append(1)
    window._refresh_thermal = HelperWindow._refresh_thermal.__get__(window)

    window._refresh_thermal()

    assert reads == []
    assert window._thermal_read_done is False

