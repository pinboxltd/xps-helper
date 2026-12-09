"""Tests for the GUI's capability-driven control states.

The bug these guard against was found from a screenshot of the real window on an
XPS 13 7390 2-in-1: every thermal radio button was enabled and clickable on a
machine whose BIOS has no thermal-profile attribute at all, so choosing one
produced a raw firmware error and left the window showing a setting that had
never taken effect.

Deliberately no real Tk objects: creating a Tk root needs a display and a
correctly configured Tcl library, which makes a test suite platform-dependent.
The widget interaction is one ``configure(state=...)`` call per button, so a
stand-in records exactly what the real widget would have been told.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from xpshelper.errors import ValidationError
from xpshelper.gui.app import (
    THERMAL_MODE_ORDER,
    THERMAL_MODE_REFRESH_POLLS,
    HelperWindow,
)
from xpshelper.model import (
    Capabilities,
    ChargeConfig,
    ChargeMode,
    SystemStatus,
    ThermalProfile,
)


class FakeWidget:
    """Records the options ``configure`` was called with."""

    def __init__(self, **options) -> None:
        self.options = dict(options)
        self.configure_calls = 0

    def configure(self, **options) -> None:
        self.configure_calls += 1
        self.options.update(options)

    def cget(self, key):
        return self.options.get(key)

    def set_text(self, text: str) -> None:
        """The themed Hint widget's API, replacing ``configure(text=...)``."""
        self.configure(text=text)

    def set_palette(self, _palette) -> None:  # pragma: no cover - theming only
        pass

    @property
    def state(self):
        return self.options.get("state")

    @property
    def text(self):
        return self.options.get("text")


class FakeButton(FakeWidget):
    """Stand-in for :class:`xpshelper.gui.widgets.ModeButton`.

    The real widget draws on a Canvas, so it needs a Tk root. These tests stay
    display-free by recording the same calls, and mirror the real API
    (``set_enabled`` / ``set_selected``) rather than the old ttk ``configure``.
    """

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


def _window(caps, *, elevated: bool | None = False, helper: bool = False) -> SimpleNamespace:
    """A stand-in exposing only what ``_apply_capabilities`` touches.

    ``elevated`` / ``helper`` model the two ways a write can have a route: this
    process is raised, or an installed privileged helper performs it. Both default
    to "no route", which is the state the pre-existing tests describe.
    """
    window = SimpleNamespace(
        _profile_buttons={p: FakeButton(p.label) for p in ThermalProfile},
        _charge_buttons={m: FakeButton(m.label) for m in ChargeMode},
        _profile_hint=FakeWidget(text=""),
        _apply_charge_button=FakeButton("Apply charge setting"),
        _charge_can_change=True,
    )
    window._elevated_state = lambda: elevated
    window._helper_state = lambda: helper
    # Bind the real implementations so the test exercises production logic.
    window._disable_group = HelperWindow._disable_group.__get__(window)
    window._enable_only = HelperWindow._enable_only.__get__(window)
    window._mark_selected = HelperWindow._mark_selected.__get__(window)
    window._apply_capabilities = HelperWindow._apply_capabilities.__get__(window)
    return window


def _states(buttons) -> dict:
    return {key: button.state for key, button in buttons.items()}


# ---------------------------------------------------------------------------
# Thermal
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Charge
# ---------------------------------------------------------------------------
def test_absent_charge_attribute_disables_charge_controls():
    caps = Capabilities(control_backend="wmi-bios", supports_charge=False)
    window = _window(caps)
    window._apply_capabilities(caps)

    assert set(_states(window._charge_buttons).values()) == {"disabled"}
    assert window._apply_charge_button.state == "disabled"


def test_supported_charge_modes_disable_only_the_rest():
    caps = Capabilities(
        control_backend="wmi-bios",
        supports_charge=True,
        charge_modes=(ChargeMode.STANDARD, ChargeMode.CUSTOM),
    )
    window = _window(caps)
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
# Added once the interface was reverse-engineered. The radios must reflect what the
# firmware reports and must not present a mode the firmware does not offer.
# ---------------------------------------------------------------------------
def _thermal_window() -> SimpleNamespace:
    """A stand-in exposing only what the thermal handlers touch."""
    window = SimpleNamespace(
        _thermal_buttons={
            name: FakeButton(name) for name in THERMAL_MODE_ORDER
        },
        _thermal_hint=FakeWidget(text=""),
        _thermal_var=SimpleNamespace(_value="", set=lambda v: None),
    )
    window._enable_only = HelperWindow._enable_only.__get__(window)
    window._mark_selected = HelperWindow._mark_selected.__get__(window)
    window._set_thermal_hint = HelperWindow._set_thermal_hint.__get__(window)
    window._set_thermal_detail = HelperWindow._set_thermal_detail.__get__(window)
    window._apply_thermal_result = HelperWindow._apply_thermal_result.__get__(window)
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
    window._thermal_var = SimpleNamespace(set=lambda v: selected.__setitem__("v", v))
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
class _StringVar:
    """Minimal stand-in for a tk StringVar."""

    def __init__(self, value: str = "") -> None:
        self.value = value

    def set(self, value) -> None:
        self.value = value

    def get(self) -> str:
        return self.value


def _privilege_line(elevated, helper) -> str:
    window = SimpleNamespace(
        _privilege_label=FakeWidget(text=""),
        palette=SimpleNamespace(fore_dim="#777777"),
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
    window = _window(caps, elevated=False, helper=True)
    window._apply_capabilities(caps)

    assert set(_states(window._charge_buttons).values()) == {"normal"}
    assert window._charge_can_change is True


def test_elevated_and_genuinely_absent_charge_attribute_is_still_disabled():
    """Elevation makes the probe trustworthy: a real absence must not be hidden."""
    caps = Capabilities(control_backend="wmi-bios", supports_charge=False)
    window = _window(caps, elevated=True, helper=False)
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
    window._maybe_offer_elevation(Capabilities())

    assert ttk.labels and ttk.buttons


# ---------------------------------------------------------------------------
# Review finding 3.3: selection only follows a verified write
# ---------------------------------------------------------------------------
def _selected(buttons) -> set:
    return {key for key, button in buttons.items() if button.selected}


def _charge_window() -> tuple[SimpleNamespace, dict]:
    calls: dict = {"messages": [], "errors": [], "refreshes": 0, "async": []}
    window = SimpleNamespace(
        _charge_buttons={mode: FakeButton(mode.label) for mode in ChargeMode},
        _charge_var=_StringVar(ChargeMode.STANDARD.value),
        _charge_start_var=_StringVar("60"),
        _charge_stop_var=_StringVar("80"),
        _charge_hint=FakeWidget(text=""),
        _confirmed_charge=ChargeConfig(ChargeMode.STANDARD),
        _charge_can_change=True,
        tray=None,
        service=SimpleNamespace(
            set_charge=lambda mode, start=None, stop=None: ChargeConfig(mode)
        ),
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
        "_show_charge_config",
        "_restore_charge_state",
        "_select_charge_mode",
        "_on_apply_charge",
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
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
    ):
        setattr(window, name, getattr(HelperWindow, name).__get__(window))
    return window, calls


def test_a_thermal_click_is_not_marked_selected_before_the_firmware_confirms():
    window, calls = _thermal_click_window()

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


def test_a_status_refresh_schedules_the_periodic_thermal_read():
    window = SimpleNamespace(
        _status_var=_StringVar(""),
        _apply_capabilities=lambda caps: None,
        _maybe_offer_elevation=lambda caps: None,
        _update_hints=lambda: None,
        _update_threshold_state=lambda: None,
        tray=None,
        _set_message=lambda *_a, **_k: None,
    )
    calls: list[int] = []
    window._maybe_refresh_thermal = lambda: calls.append(1)
    window._apply_status = HelperWindow._apply_status.__get__(window)

    window._apply_status(SystemStatus())

    assert calls == [1]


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
# Review findings 3.3/3.6: wording must not overclaim what a write proved
# ---------------------------------------------------------------------------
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
