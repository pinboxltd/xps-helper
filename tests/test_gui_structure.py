"""Structure guards for the G-Helper layout port.

Two kinds of test live here:

* **Exact geometry** -- the panel stack, table slots and control rectangles are
  extracted from G-Helper's ``Settings.Designer.cs`` and pinned literally. The
  port is not an interpretation, so these are constant assertions.
* **A display-free build** -- ``HelperWindow.__new__`` is populated with a fake
  ``tk`` module and fake ``widgets`` classes, then the real ``_build`` method is
  run. That verifies the code actually *uses* the geometry constants (not just
  that the numbers exist) without creating a Tk root, which CI cannot do on
  ubuntu-latest.

It also keeps the original regression guards: ``_select_charge_mode`` existed
twice and the string-taking version silently lost, so duplicate and empty method
bodies are still rejected.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from xpshelper import constants as C
from xpshelper.gui import app as gui_app
from xpshelper.gui import theme
from xpshelper.model import ChargeMode

APP_PATH = Path(gui_app.__file__)


# ---------------------------------------------------------------------------
# Root geometry
# ---------------------------------------------------------------------------
class _FakeGeometryRoot:
    def __init__(self) -> None:
        self.title_calls: list[str] = []
        self.geometry_calls: list[str] = []
        self.resizable_calls: list[tuple[bool, bool]] = []
        self.minsize_calls: list[tuple[int, int]] = []
        self.bg: str | None = None

    def title(self, value: str) -> None:
        self.title_calls.append(value)

    def geometry(self, value: str) -> None:
        self.geometry_calls.append(value)

    def resizable(self, width: bool, height: bool) -> None:
        self.resizable_calls.append((width, height))

    def minsize(self, width: int, height: int) -> None:
        self.minsize_calls.append((width, height))

    def configure(self, **options) -> None:
        self.bg = options.get("bg")


def test_window_is_g_helper_sized_with_a_11px_form_padding():
    assert (gui_app.CLIENT_WIDTH, gui_app.CLIENT_HEIGHT) == (849, 836)
    assert gui_app.FORM_PADDING == 11
    assert gui_app.PANEL_WIDTH == 827
    assert gui_app.PANEL_WIDTH + 2 * gui_app.FORM_PADDING == gui_app.CLIENT_WIDTH


def test_configure_window_applies_the_exact_client_geometry(monkeypatch):
    # Pin the work area so the assertion is about OUR arithmetic, not this
    # machine's screen: the window is placed above the tray, bottom right.
    monkeypatch.setattr(gui_app, "work_area", lambda root=None: (0, 0, 1920, 1040))
    root = _FakeGeometryRoot()
    gui_app.configure_window(root, palette=theme.DARK)

    assert root.title_calls == [f"XPS Helper {C.APP_VERSION}"]
    assert root.geometry_calls == ["849x836+1061+194"]
    assert root.resizable_calls == [(False, False)]
    assert root.minsize_calls == [(849, 836)]
    assert root.bg == theme.DARK.form_back


# ---------------------------------------------------------------------------
# Window placement: bottom-right next to the tray (G-Helper's rule)
# ---------------------------------------------------------------------------
def test_window_pops_up_bottom_right_ten_pixels_from_the_edges():
    """G-Helper: Left = work.Right - 10 - Width, Top = work.Bottom - 10 - Height."""
    x, y = gui_app.bottom_right_position((0, 0, 1920, 1040), 849, 836)
    assert (x, y) == (1920 - 10 - 849, 1040 - 10 - 836)
    assert gui_app.SCREEN_MARGIN == 10


def test_a_top_docked_taskbar_flips_the_window_to_the_top_edge():
    """With the taskbar at the top the tray is up there, so G-Helper anchors top."""
    x, y = gui_app.bottom_right_position((0, 48, 1920, 1080), 849, 836)
    assert x == 1920 - 10 - 849
    assert y == 48 + 10


def test_placement_clamps_inside_a_small_work_area():
    x, y = gui_app.bottom_right_position((0, 0, 800, 600), 849, 836)
    assert (x, y) == (0, 0)


def test_window_geometry_carries_the_position():
    geometry = gui_app.window_geometry(849, 836)
    assert geometry.startswith("849x836+")
    assert geometry.count("+") == 2


def test_work_area_falls_back_to_the_whole_screen(monkeypatch):
    """SPI_GETWORKAREA is Windows-only; elsewhere we must still get a rectangle."""
    monkeypatch.setattr(gui_app.sys, "platform", "linux")

    class Root:
        @staticmethod
        def winfo_screenwidth():
            return 1600

        @staticmethod
        def winfo_screenheight():
            return 900

    assert gui_app.work_area(Root()) == (0, 0, 1600, 900)


def test_elevation_banner_keeps_the_window_above_the_tray(monkeypatch):
    """Growing for the banner must not push the window off the bottom edge."""
    monkeypatch.setattr(gui_app, "work_area", lambda root=None: (0, 0, 1920, 1040))
    window = gui_app.HelperWindow.__new__(gui_app.HelperWindow)
    window.root = None
    window._banner_shown = False
    normal = window._window_geometry()
    window._banner_shown = True
    grown = window._window_geometry()
    assert normal == "849x836+1061+194"
    assert grown == f"849x{gui_app.CLIENT_HEIGHT + gui_app.ELEVATION_BANNER_HEIGHT}+1061" \
        f"+{1040 - 10 - (gui_app.CLIENT_HEIGHT + gui_app.ELEVATION_BANNER_HEIGHT)}"


def test_unset_theme_uses_the_specs_dark_palette(monkeypatch):
    """The spec's colours (#1c1c1c / #f0f0f0) are G-Helper's dark theme.

    Following the OS made the port render light on a light-mode desktop, which
    is not the layout that was specified. An explicit setting still wins.
    """
    monkeypatch.setattr(theme, "system_is_dark", lambda: False)
    assert gui_app.resolve_palette(SimpleNamespace(theme=None)) is theme.DARK
    assert gui_app.resolve_palette(SimpleNamespace(theme="dark")) is theme.DARK
    assert gui_app.resolve_palette(SimpleNamespace(theme="light")) is theme.LIGHT
    assert gui_app.resolve_palette(SimpleNamespace(theme="windows")) is theme.LIGHT


# ---------------------------------------------------------------------------
# Panel stack
# ---------------------------------------------------------------------------
def test_panel_stack_order_and_heights_match_the_spec():
    assert [name for name, _ in gui_app.PANEL_STACK] == [
        "panelPerformance",
        "panelCharge",
        "panelBattery",
        "panelStartup",
        "panelOptions",
        "panelVersion",
        "panelFooter",
    ]
    assert [height for _, height in gui_app.PANEL_STACK] == [
        208, 208, 160, 50, 50, 50, 88
    ]


def test_panels_are_stacked_flush_inside_the_form_padding():
    origins = gui_app.panel_origins()

    assert [rect.y for _name, rect in origins] == [
        11, 219, 427, 587, 637, 687, 737
    ]
    assert all(rect.x == 11 for _name, rect in origins)
    assert all(rect.width == 827 for _name, rect in origins)

    # Flush docking: each panel starts exactly where the previous one ends.
    for (_n1, previous), (_n2, current) in zip(origins, origins[1:]):
        assert current.y == previous.bottom

    last = origins[-1][1]
    assert last.bottom + gui_app.FORM_PADDING == gui_app.CLIENT_HEIGHT


# ---------------------------------------------------------------------------
# Panel internals
# ---------------------------------------------------------------------------
def test_performance_section_matches_g_helpers_table_geometry():
    assert gui_app.PERFORMANCE_HEADER_RECT == gui_app.Rect(20, 20, 787, 40)
    assert gui_app.PERFORMANCE_TABLE_RECT == gui_app.Rect(20, 60, 787, 128)

    rects = gui_app.performance_button_rects()
    assert len(rects) == 4
    assert all((rect.width, rect.height) == (188, 120) for rect in rects)
    assert all(rect.y == 64 for rect in rects)  # table y=60 + 4 margin
    assert [rect.x for rect in rects] == [24, 221, 418, 615]


def test_charge_section_has_five_equal_columns_and_spec_accents():
    rects = gui_app.charge_button_rects()
    assert len(rects) == 5
    assert all((rect.width, rect.height) == (149, 120) for rect in rects)
    assert all(rect.y == 64 for rect in rects)
    assert [rect.x for rect in rects] == [24, 182, 340, 497, 654]

    order = gui_app.CHARGE_MODE_ORDER
    assert order == (
        ChargeMode.STANDARD,
        ChargeMode.EXPRESS,
        ChargeMode.PRIMARILY_AC,
        ChargeMode.ADAPTIVE,
        ChargeMode.CUSTOM,
    )
    assert [gui_app.CHARGE_MODE_CAPTIONS[mode] for mode in order] == [
        "Standard",
        "Express",
        "Primarily AC",
        "Adaptive",
        "Custom",
    ]
    assert [gui_app.CHARGE_MODE_ACCENTS[mode] for mode in order] == [
        "#3aaeef",
        "#ff2020",
        "#06b48a",
        "#a8a8a8",
        "#ff8000",
    ]


def test_thermal_buttons_use_the_spec_order_and_accents():
    assert gui_app.THERMAL_MODE_ORDER == ("Balanced", "Cool", "Quiet", "Ultra")
    assert [gui_app.THERMAL_MODE_ACCENTS[name] for name in gui_app.THERMAL_MODE_ORDER] == [
        "#3aaeef",
        "#22c1c3",
        "#06b48a",
        "#ff2020",
    ]


def test_battery_panel_geometry_matches_the_spec():
    assert gui_app.BATTERY_HEADER_RECT == gui_app.Rect(20, 15, 787, 44)
    assert gui_app.BATTERY_STOP_SLIDER_RECT == gui_app.Rect(20, 60, 707, 40)
    assert gui_app.BATTERY_FULL_BUTTON_RECT == gui_app.Rect(728, 62, 73, 36)
    assert gui_app.BATTERY_START_SLIDER_RECT == gui_app.Rect(20, 104, 707, 40)
    assert gui_app.BATTERY_APPLY_BUTTON_RECT == gui_app.Rect(728, 104, 73, 36)


def test_startup_row_geometry_matches_g_helpers_panel_startup():
    # G-Helper's checkStartup is 216x50 at x = 20; the second checkbox is
    # docked beside it. Both sit in a 50px panel between battery and options.
    assert gui_app.STARTUP_CHECKBOX_RECT == gui_app.Rect(20, 0, 216, 50)
    assert gui_app.STARTUP_REAPPLY_RECT == gui_app.Rect(250, 0, 240, 50)


def test_version_row_and_footer_geometry_match_the_spec():
    assert gui_app.VERSION_LABEL_RECT == gui_app.Rect(20, 5, 195, 40)

    # Four 140x40 buttons right-docked at G-Helper's inner positions.
    assert gui_app.version_button_rects() == (
        gui_app.Rect(215, 5, 140, 40),
        gui_app.Rect(359, 5, 140, 40),
        gui_app.Rect(503, 5, 140, 40),
        gui_app.Rect(647, 5, 140, 40),
    )
    assert gui_app.VERSION_BUTTON_XS == (215, 359, 503, 647)

    assert gui_app.FOOTER_TABLE_RECT == gui_app.Rect(20, 10, 787, 58)
    footer = gui_app.footer_button_rects()
    assert len(footer) == 3
    assert all(rect.height == 48 for rect in footer)
    assert [rect.x for rect in footer] == [24, 287, 549]
    # Three equal columns: no button is more than a pixel off 254.
    assert all(abs(rect.width - 254) <= 1 for rect in footer)


# ---------------------------------------------------------------------------
# Headless build: run the real _build against fake Tk/widgets
# ---------------------------------------------------------------------------
class _FakeFrame:
    def __init__(self, parent, **options) -> None:
        self.parent = parent
        self.options = dict(options)
        self.packed: dict | None = None
        self.propagate: bool | None = None

    def pack(self, **options) -> None:
        self.packed = options

    def pack_propagate(self, flag: bool) -> None:
        self.propagate = flag

    def configure(self, **options) -> None:
        self.options.update(options)


class _FakeLabel:
    def __init__(self, parent, **options) -> None:
        self.parent = parent
        self.options = dict(options)
        self.placed: dict | None = None

    def place(self, **options) -> None:
        self.placed = options

    def configure(self, **options) -> None:
        self.options.update(options)


class _FakeCheckbutton(_FakeLabel):
    """Records the startup toggles without creating a Tk widget."""


class _FakeStringVar:
    def __init__(self, value: str = "") -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value


class _FakeBooleanVar:
    def __init__(self, value: bool = False) -> None:
        self._value = bool(value)

    def get(self) -> bool:
        return self._value

    def set(self, value: bool) -> None:
        self._value = bool(value)


class _FakeTk:
    def __init__(self) -> None:
        self.frames: list[_FakeFrame] = []
        self.labels: list[_FakeLabel] = []
        self.checkbuttons: list[_FakeCheckbutton] = []

    def Frame(self, parent, **options) -> _FakeFrame:
        frame = _FakeFrame(parent, **options)
        self.frames.append(frame)
        return frame

    def Label(self, parent, **options) -> _FakeLabel:
        label = _FakeLabel(parent, **options)
        self.labels.append(label)
        return label

    def Checkbutton(self, parent, **options) -> _FakeCheckbutton:
        button = _FakeCheckbutton(parent, **options)
        self.checkbuttons.append(button)
        return button

    def StringVar(self, value: str = "") -> _FakeStringVar:
        return _FakeStringVar(value)

    def BooleanVar(self, value: bool = False) -> _FakeBooleanVar:
        return _FakeBooleanVar(value)


class _FakeRoot:
    def __init__(self) -> None:
        self.protocol_calls: list[tuple] = []

    def protocol(self, *args) -> None:
        self.protocol_calls.append(args)


class _RecordedWidget:
    def __init__(self, master, **options) -> None:
        self.master = master
        self.options = dict(options)
        self.placed: dict | None = None
        self.enabled = True
        self.selected = False
        self.value: object = None
        self._value = options.get("value", 0)

    def place(self, **options) -> None:
        self.placed = options

    def pack(self, **options) -> None:  # pragma: no cover - not used by _build
        pass

    def configure(self, **options) -> None:
        self.options.update(options)

    def set_enabled(self, value: bool) -> None:
        self.enabled = bool(value)

    def set_selected(self, value: bool) -> None:
        self.selected = bool(value)

    def set_activated(self, value: bool) -> None:
        self.value = bool(value)

    def set_value(self, value: str) -> None:
        self.value = str(value)

    def set_text(self, text: str) -> None:
        self.options["text"] = str(text)

    def get(self):
        return self._value

    def set(self, value) -> None:
        self._value = value


class _FakeWidgets:
    """Replacement for ``gui_app.widgets`` that records constructor calls."""

    KINDS = ("ModeButton", "ActionButton", "Slider", "PanelHeader", "Hint")

    def __init__(self) -> None:
        self.created: list[_RecordedWidget] = []
        for kind in self.KINDS:
            setattr(self, kind, self._factory(kind))

    def _factory(self, kind: str):
        recorder = self

        class Fake(_RecordedWidget):
            def __init__(self, master, **options) -> None:
                super().__init__(master, **options)
                self.kind = kind
                recorder.created.append(self)

        Fake.__name__ = kind
        return Fake

    def of_kind(self, kind: str) -> list[_RecordedWidget]:
        return [widget for widget in self.created if widget.kind == kind]

    def by_text(self, text: str) -> _RecordedWidget:
        for widget in self.created:
            if widget.options.get("text") == text:
                return widget
        raise AssertionError(f"no widget with text {text!r}")


@pytest.fixture
def headless_build(monkeypatch):
    fake_widgets = _FakeWidgets()
    monkeypatch.setattr(gui_app, "widgets", fake_widgets)

    window = gui_app.HelperWindow.__new__(gui_app.HelperWindow)
    window.tk = _FakeTk()
    window.root = _FakeRoot()
    window.palette = theme.DARK
    window._startup_var = _FakeBooleanVar(value=False)
    window._reapply_var = _FakeBooleanVar(value=True)
    window._elevated_state = lambda: False
    window._helper_state = lambda: False
    window._build()

    return window, window.tk, fake_widgets


def test_build_creates_the_panel_stack_in_order(headless_build):
    window, fake_tk, _widgets = headless_build

    outer, *panels = fake_tk.frames[:8]
    assert outer.options["padx"] == 11
    assert outer.options["pady"] == 11
    assert outer.options["bg"] == theme.DARK.form_back
    assert outer.packed is not None

    assert [panel.options["height"] for panel in panels] == [
        208, 208, 160, 50, 50, 50, 88
    ]
    assert all(panel.options["width"] == 827 for panel in panels)
    assert all(panel.packed == {"fill": "x"} for panel in panels)
    assert all(panel.propagate is False for panel in panels)
    assert list(window._panels) == [name for name, _ in gui_app.PANEL_STACK]


def test_build_places_the_three_section_headers_exactly(headless_build):
    _window, _fake_tk, fake_widgets = headless_build

    headers = fake_widgets.of_kind("PanelHeader")
    assert [h.options["title"] for h in headers] == [
        "Performance Mode",
        "Charge Mode",
        "Battery Charge Limit",
    ]
    assert [h.options.get("variant", "standard") for h in headers] == [
        "standard",
        "standard",
        "battery",
    ]
    assert [h.placed for h in headers] == [
        {"x": 20, "y": 20, "width": 787, "height": 40},
        {"x": 20, "y": 20, "width": 787, "height": 40},
        {"x": 20, "y": 15, "width": 787, "height": 44},
    ]
    # A header with no reading yet says "—" rather than inventing a value.
    assert all(h.value == "—" for h in headers)


def test_build_creates_four_thermal_mode_tiles_in_spec_order(headless_build):
    window, _fake_tk, fake_widgets = headless_build

    buttons = fake_widgets.of_kind("ModeButton")[:4]
    assert list(window._thermal_buttons) == list(gui_app.THERMAL_MODE_ORDER)
    assert [b.options["title"] for b in buttons] == list(gui_app.THERMAL_MODE_ORDER)
    assert [b.options["accent"] for b in buttons] == [
        gui_app.THERMAL_MODE_ACCENTS[name] for name in gui_app.THERMAL_MODE_ORDER
    ]
    assert [(b.options["width"], b.options["height"]) for b in buttons] == [
        (188, 120)
    ] * 4
    assert [b.placed for b in buttons] == [
        {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}
        for rect in gui_app.performance_button_rects()
    ]
    # The command closure passes the mode name, not the loop variable's last value.
    assert all(callable(b.options["command"]) for b in buttons)


def test_build_creates_five_charge_tiles_in_spec_order(headless_build):
    window, _fake_tk, fake_widgets = headless_build

    buttons = fake_widgets.of_kind("ModeButton")[4:]
    assert list(window._charge_buttons) == list(gui_app.CHARGE_MODE_ORDER)
    assert [b.options["title"] for b in buttons] == [
        "Standard",
        "Express",
        "Primarily AC",
        "Adaptive",
        "Custom",
    ]
    assert [(b.options["width"], b.options["height"]) for b in buttons] == [
        (149, 120)
    ] * 5
    assert [b.placed for b in buttons] == [
        {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}
        for rect in gui_app.charge_button_rects()
    ]


def test_build_startup_row_has_both_saved_setting_toggles(headless_build):
    window, fake_tk, _widgets = headless_build

    assert [box.options["text"] for box in fake_tk.checkbuttons] == [
        "Start with Windows",
        "Reapply on power change",
    ]
    startup, reapply = fake_tk.checkbuttons
    # The variables are the ones the handlers read, so a click persists exactly
    # the state shown in the checkbox.
    assert startup.options["variable"] is window._startup_var
    assert reapply.options["variable"] is window._reapply_var
    assert startup.options["command"] == window._on_toggle_startup
    assert reapply.options["command"] == window._on_toggle_reapply
    assert [box.placed for box in fake_tk.checkbuttons] == [
        {"x": 20, "y": 0, "width": 216, "height": 50},
        {"x": 250, "y": 0, "width": 240, "height": 50},
    ]
    # Styled from the window palette, not left as a default light control.
    assert startup.options["bg"] == theme.DARK.form_back
    assert startup.options["fg"] == theme.DARK.fore_main
    assert window._startup_check is startup
    assert window._reapply_check is reapply


def test_build_battery_panel_sliders_and_buttons(headless_build):
    window, _fake_tk, fake_widgets = headless_build

    sliders = fake_widgets.of_kind("Slider")
    assert [s.options["from_"] for s in sliders] == [
        C.CUSTOM_STOP_MIN,
        C.CUSTOM_START_MIN,
    ]
    assert [s.options["to"] for s in sliders] == [
        C.CUSTOM_STOP_MAX,
        C.CUSTOM_START_MAX,
    ]
    assert [s.placed for s in sliders] == [
        {"x": 20, "y": 60, "width": 707, "height": 40},
        {"x": 20, "y": 104, "width": 707, "height": 40},
    ]
    assert window._stop_slider is sliders[0]
    assert window._start_slider is sliders[1]

    full = fake_widgets.by_text("100 %")
    assert full.placed == {"x": 728, "y": 62, "width": 73, "height": 36}

    apply_button = fake_widgets.by_text("Apply")
    assert apply_button.placed == {"x": 728, "y": 104, "width": 73, "height": 36}
    assert window._apply_charge_button is apply_button


def test_build_version_row_has_the_four_utility_buttons(headless_build):
    window, fake_tk, fake_widgets = headless_build

    version_labels = [
        label for label in fake_tk.labels if label.options.get("text", "").startswith("v")
    ]
    assert [label.options["text"] for label in version_labels] == [f"v{C.APP_VERSION}"]
    assert version_labels[0].placed == {"x": 20, "y": 5, "width": 195, "height": 40}

    captions = ["Doctor", "Diagnose", "BIOS pwd", "Updates"]
    buttons = [fake_widgets.by_text(caption) for caption in captions]
    assert list(window._version_buttons) == captions
    assert [b.placed for b in buttons] == [
        {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}
        for rect in gui_app.version_button_rects()
    ]
    assert [(b.options["width"], b.options["height"]) for b in buttons] == [
        (140, 40)
    ] * 4
    # The update check keeps its binding on the renamed "Updates" button.
    assert window._update_button is window._version_buttons["Updates"]
    assert buttons[0].options["command"] == window._show_doctor
    assert buttons[1].options["command"] == window._show_diagnosis
    assert buttons[2].options["command"] == window._on_password_set
    assert buttons[3].options["command"] == window._on_check_updates


def test_build_footer_has_three_equal_buttons_and_a_hint_line(headless_build):
    window, _fake_tk, fake_widgets = headless_build

    # Refresh is not needed (the status poll re-reads every 5 s); its slot is
    # the restored "Apply saved" action.
    captions = ["Reset to default", "Apply saved", "Quit"]
    buttons = [fake_widgets.by_text(caption) for caption in captions]
    assert list(window._footer_buttons) == captions
    assert [b.placed for b in buttons] == [
        {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height}
        for rect in gui_app.footer_button_rects()
    ]

    hints = fake_widgets.of_kind("Hint")
    assert len(hints) == 1
    assert hints[0].placed == {"x": 20, "y": 68, "width": 787, "height": 20}
    assert window._thermal_hint is hints[0]


def test_build_options_row_carries_the_privilege_and_message_lines(headless_build):
    window, fake_tk, _widgets = headless_build

    privilege_labels = [
        label
        for label in fake_tk.labels
        if str(label.options.get("text", "")).startswith("administrator:")
    ]
    assert len(privilege_labels) == 1
    assert privilege_labels[0].placed == {"x": 20, "y": 0, "width": 787, "height": 26}

    message_labels = [
        label for label in fake_tk.labels if label.options.get("textvariable") is window._message_var
    ]
    assert len(message_labels) == 1
    assert message_labels[0].placed == {"x": 20, "y": 26, "width": 787, "height": 24}


def test_build_registers_the_close_protocol(headless_build):
    window, _fake_tk, _widgets = headless_build
    # _build leaves the elevation frame un-packed until a probe needs it.
    assert window._elevate_frame.packed is None
    assert window.root.protocol_calls == [("WM_DELETE_WINDOW", window._on_close)]


# ---------------------------------------------------------------------------
# Static guards (kept from the original suite)
# ---------------------------------------------------------------------------
def test_app_source_no_longer_claims_wattage_or_reported_figures():
    """``_set_thermal_detail`` used to document wattages that never existed.

    The firmware exposes no power figure and a paired benchmark found no
    measurable throughput effect, so neither the code nor its comments may
    reintroduce a per-mode wattage or call one a "reported figure". The detail
    text itself must come from ``thermal.THERMAL_MODE_DETAILS``.
    """
    source = APP_PATH.read_text(encoding="utf-8")
    assert not re.search(r"\b\d+(?:\.\d+)?\s*(?:w|watt|watts)\b", source, re.IGNORECASE)
    assert "reported figures" not in source
    assert "costs in watts" not in source


def test_bios_password_prompt_is_a_masked_modal_dialog():
    """The layout has no permanent password field; the button opens a prompt.

    A plain (unmasked) prompt would put the password on screen, and a permanent
    Entry would leave it visible whenever the window is. Both are what the old
    window avoided, so the port must too.
    """
    source = APP_PATH.read_text(encoding="utf-8")
    assert "simpledialog.askstring(" in source
    assert 'show="*"' in source


def _class_methods() -> dict[str, int]:
    tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "HelperWindow":
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    counts[item.name] = counts.get(item.name, 0) + 1
    return counts


def test_helper_window_defines_no_method_twice():
    """A duplicate silently shadows the earlier definition."""
    duplicates = {name: n for name, n in _class_methods().items() if n > 1}
    assert duplicates == {}, f"duplicate method definitions: {duplicates}"


def test_no_helper_window_method_is_left_without_a_body():
    """The same edit that duplicated a method also stripped bodies.

    A method whose only statement is a docstring is not a syntax error -- it just
    does nothing when called, which is worse than failing.
    """
    tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))
    empty: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "HelperWindow":
            for item in node.body:
                if not isinstance(item, ast.FunctionDef):
                    continue
                body = [
                    statement
                    for statement in item.body
                    if not (
                        isinstance(statement, ast.Expr)
                        and isinstance(statement.value, ast.Constant)
                    )
                ]
                if not body:
                    empty.append(item.name)
    assert empty == [], f"methods with no statements: {empty}"


# ---------------------------------------------------------------------------
# Charge-mode entry point shared by the tiles and the tray
# ---------------------------------------------------------------------------
class _Var:
    """Minimal stand-in for a tk StringVar."""

    def __init__(self) -> None:
        self.value = None

    def set(self, value) -> None:
        self.value = value

    def get(self):
        return self.value


def _charge_mode_window() -> SimpleNamespace:
    window = SimpleNamespace(
        _charge_var=_Var(),
        _charge_buttons={},
        _mark_selected=lambda *_a, **_k: None,
        _on_charge_mode_changed=lambda: None,
        _on_apply_charge=lambda *_a, **_k: None,
    )
    window._select_charge_mode = gui_app.HelperWindow._select_charge_mode.__get__(window)
    return window


@pytest.mark.parametrize("mode", list(ChargeMode))
def test_select_charge_mode_accepts_the_strings_the_buttons_pass(mode):
    """The buttons pass ``mode.value``, a string, not the enum."""
    window = _charge_mode_window()
    window._select_charge_mode(mode.value)  # must not raise
    assert window._charge_var.value == mode.value


@pytest.mark.parametrize("mode", list(ChargeMode))
def test_select_charge_mode_accepts_the_enums_the_tray_passes(mode):
    window = _charge_mode_window()
    window._select_charge_mode(mode)  # must not raise
    assert window._charge_var.value == mode.value


def test_select_charge_mode_ignores_an_unknown_value():
    window = _charge_mode_window()
    window._select_charge_mode("NotAChargeMode")  # must not raise
    assert window._charge_var.value is None
