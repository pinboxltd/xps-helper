"""tkinter window: the G-Helper-style front end.

Why tkinter
-----------
It ships with CPython on Windows, so the app has **zero required dependencies**
and starts instantly -- the two properties that make G-Helper pleasant. The
trade-off is a plainer look than a WinUI/Qt app, which is the right call here.

Layout
------
The window is a port of G-Helper's ``SettingsForm`` (see
``docs/ghelper-layout-spec.md``) with its ``AutoSize = GrowAndShrink`` behaviour:
only the sections that apply to this machine are laid out, so the client area is
a compact **600 x 400** -- 10 px form padding, and a flush top-down stack of four
580 px-wide panels whose controls are 560 px wide. That is a ~35 % x ~37 % popup
on the 1707 x 1067 logical desktop, not the half-screen dialog the 849 x 574
form was. Everything G-Helper moves into its separate **Extra** form (startup
toggles, diagnostics, version and privilege state) lives in a second 600 x 420
Toplevel instead of stretching the main window. The geometry constants and pure
rect helpers live at module level so the structure is testable without a
display -- CI runs headless on ubuntu-latest.

Responsiveness
--------------
Every click paints its pending state and writes the message strip *before* any
worker thread starts, so the click is acknowledged within the same frame. Writes
share one queue and are never dropped; background polls never take the write
slot and are paused while a write is in flight. See ``_run_async``.

Threading rule
--------------
Both cctk writes and WMI reads can take hundreds of milliseconds. Every one of
them runs on a worker thread and the result is marshalled back with
``root.after``, because blocking the Tk event loop makes the window freeze -- the
exact "slow and janky" feeling this project exists to avoid.
"""

from __future__ import annotations

import logging
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .. import constants as C
from ..backends.composite import CompositeControlBackend
from ..errors import XpsHelperError
from ..logsetup import setup_logging
from ..model import (
    BatteryStatus,
    ChargeConfig,
    ChargeMode,
    SystemStatus,
    ThermalProfile,
)
from ..service import ConfigStore, XpsHelper, make_service
from . import theme, widgets

log = logging.getLogger(__name__)

WINDOW_TITLE = f"{C.APP_DISPLAY_NAME} {C.APP_VERSION}"


# ---------------------------------------------------------------------------
# Layout geometry -- extracted from G-Helper's Settings.Designer.cs
#
# WinForms device-independent pixels map 1:1 to tkinter pixels at the default
# scaling, so these are literal numbers, not roundings. ``docs/ghelper-layout-spec.md``
# records the G-Helper source measurements the port was built from; the compact
# stack below is that layout with the machine-specific panels hidden, matching
# ``AutoSize = GrowAndShrink``.
# ---------------------------------------------------------------------------

#: Client area of the window: a compact 600 x 400 popup next to the tray.
#:
#: The physical panel is 3840 x 2400 at 225 % scaling, so the desktop is
#: 1707 x 1067 logical pixels. The previous 849 x 574 form was therefore half
#: the screen width and read as a huge dialog; 600 x 400 is a ~35 % x ~37 %
#: utility window while keeping the same panel language. The height is exact:
#: 10 + 140 + 96 + 76 + 68 + 10 = 400.
CLIENT_WIDTH = 600
CLIENT_HEIGHT = 400

#: Padding on every side of the client area.
FORM_PADDING = 10

#: Panels are full inner width, docked flush (no gap).
PANEL_WIDTH = CLIENT_WIDTH - 2 * FORM_PADDING  # 580

#: Every panel insets its controls by 10 px, so each control row is 560 wide.
CONTENT_X = 10
CONTENT_WIDTH = PANEL_WIDTH - 2 * CONTENT_X  # 560

#: Top-down panel stack: (attribute name, height). The heights plus the two
#: 10 px paddings sum to :data:`CLIENT_HEIGHT` exactly. Only the sections that
#: apply to this machine are in the main window; the startup toggles,
#: diagnostics, version label and privilege line live in the Extra window, the
#: way G-Helper moves everything that does not fit into its separate form.
PANEL_STACK: tuple[tuple[str, int], ...] = (
    ("panelPerformance", 140),
    ("panelCharge", 96),
    ("panelBattery", 76),
    ("panelFooter", 68),
)


@dataclass(frozen=True)
class Rect:
    """A control rectangle in panel-local pixels."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height


# Section headers, one per panel. Each is CONTENT_WIDTH wide and sits at the
# panel-local (10, y) the compact spec gives.
PERFORMANCE_HEADER_RECT = Rect(CONTENT_X, 10, CONTENT_WIDTH, 28)
CHARGE_HEADER_RECT = Rect(CONTENT_X, 8, CONTENT_WIDTH, 26)
BATTERY_HEADER_RECT = Rect(CONTENT_X, 6, CONTENT_WIDTH, 28)

# Performance mode table: four 135 x 84 tiles on the 44 px line. The spec's
# x positions are pinned literally; each tile is created left to right, so the
# 5 px a tile overlaps its right neighbour is covered by that neighbour's left
# border, leaving a flush shared-border row with per-tile hit regions.
PERFORMANCE_COLUMNS = 4
PERFORMANCE_BUTTON_WIDTH = 135
PERFORMANCE_BUTTON_HEIGHT = 84
PERFORMANCE_BUTTON_Y = 44
PERFORMANCE_BUTTON_XS: tuple[int, ...] = (10, 140, 270, 400)

# Charge mode table: five 104 x 40 tiles on the 40 px line.
CHARGE_COLUMNS = 5
CHARGE_BUTTON_WIDTH = 104
CHARGE_BUTTON_HEIGHT = 40
CHARGE_BUTTON_Y = 40
CHARGE_BUTTON_XS: tuple[int, ...] = (10, 118, 226, 334, 442)

# Panel 3 -- battery charge limit: the stop slider, the "100 %" button, and the
# compact Custom start-threshold stepper stacked under it. Dell's Custom mode
# needs a start threshold and the compact form has no room for another row, so
# one click of that 52 x 14 button raises the start value by CHARGE_START_STEP.
BATTERY_STOP_SLIDER_RECT = Rect(CONTENT_X, 38, 380, 22)
BATTERY_FULL_BUTTON_RECT = Rect(398, 40, 52, 20)
BATTERY_START_BUTTON_RECT = Rect(398, 58, 52, 14)
#: How much one click of the compact start-threshold control adds.
CHARGE_START_STEP = 5

# Footer: four 136 x 30 buttons, then the shared message/hint strip.
FOOTER_COLUMNS = 4
FOOTER_BUTTON_WIDTH = 136
FOOTER_BUTTON_HEIGHT = 30
FOOTER_BUTTON_Y = 8
FOOTER_BUTTON_XS: tuple[int, ...] = (10, 151, 292, 433)
#: The hint/status line lives under the footer buttons. It is also the
#: ``_set_message`` surface, so errors and click feedback ("Applying Quiet...")
#: stay visible on the main window without opening Extra.
FOOTER_HINT_RECT = Rect(CONTENT_X, 44, CONTENT_WIDTH, 18)

# ---------------------------------------------------------------------------
# Extra window geometry -- G-Helper's separate form for everything that does not
# fit on the compact main window. Same width, same panel/header language.
# ---------------------------------------------------------------------------
EXTRA_CLIENT_WIDTH = CLIENT_WIDTH
#: 10 + 110 + 150 + 140 + 10 = 420.
EXTRA_CLIENT_HEIGHT = 420
EXTRA_PANEL_STACK: tuple[tuple[str, int], ...] = (
    ("panelExtraStartup", 110),
    ("panelExtraDiagnostics", 150),
    ("panelExtraAbout", 140),
)
EXTRA_HEADER_RECT = Rect(CONTENT_X, 8, CONTENT_WIDTH, 28)
#: G-Helper's ``checkStartup`` toggles, re-flowed for the 560 px content width.
EXTRA_STARTUP_CHECKBOX_RECT = Rect(CONTENT_X, 44, 260, 34)
EXTRA_REAPPLY_RECT = Rect(280, 44, 290, 34)
EXTRA_TOOL_BUTTON_WIDTH = 134
EXTRA_TOOL_BUTTON_HEIGHT = 36
EXTRA_TOOL_BUTTON_Y = 46
#: Four equal tool buttons across the 560 px inner width, 8 px apart.
EXTRA_TOOL_BUTTON_XS: tuple[int, ...] = (10, 152, 294, 436)
EXTRA_VERSION_RECT = Rect(CONTENT_X, 44, 195, 28)
EXTRA_PRIVILEGE_RECT = Rect(CONTENT_X, 76, CONTENT_WIDTH, 56)
EXTRA_WINDOW_TITLE = f"{C.APP_DISPLAY_NAME} — Extra"

#: How much taller the window becomes when the elevation banner is required.
#: The compact 600x400 client area has no spare row for it, and the banner is a
#: conditionally-shown safety affordance -- so it extends the window instead of
#: silently clipping.
ELEVATION_BANNER_HEIGHT = 76


def column_widths(total: int, columns: int) -> tuple[int, ...]:
    """Split ``total`` pixels into ``columns`` near-equal widths.

    WinForms ``ColumnStyles`` with percentage sizes distribute the remainder the
    same way (leftmost columns take the extra pixel), so the final rectangles are
    reproducible to the pixel.
    """
    if columns <= 0:
        raise ValueError("columns must be positive")
    base, extra = divmod(total, columns)
    return tuple(base + (1 if index < extra else 0) for index in range(columns))


def button_column_rects(
    table: Rect,
    columns: int,
    button_width: int,
    button_height: int,
    *,
    margin: int = 4,
) -> tuple[Rect, ...]:
    """Rects for table buttons docked to fill their cell, with ``margin``."""
    rects: list[Rect] = []
    offset = 0
    for width in column_widths(table.width, columns):
        slack = max(0, width - 2 * margin - button_width)
        rects.append(
            Rect(
                table.x + offset + margin + slack // 2,
                table.y + margin,
                button_width,
                button_height,
            )
        )
        offset += width
    return tuple(rects)


def docked_column_rects(
    table: Rect,
    columns: int,
    *,
    margin_x: int = 4,
    margin_y: int = 5,
) -> tuple[Rect, ...]:
    """Rects for buttons docked to fill their cell in both directions."""
    rects: list[Rect] = []
    offset = 0
    for width in column_widths(table.width, columns):
        rects.append(
            Rect(
                table.x + offset + margin_x,
                table.y + margin_y,
                width - 2 * margin_x,
                table.height - 2 * margin_y,
            )
        )
        offset += width
    return tuple(rects)


def stacked_panel_origins(
    stack: tuple[tuple[str, int], ...],
) -> tuple[tuple[str, Rect], ...]:
    """Absolute panel rectangles for a top-down stack inside the form padding."""
    result: list[tuple[str, Rect]] = []
    y = FORM_PADDING
    for name, height in stack:
        result.append((name, Rect(FORM_PADDING, y, PANEL_WIDTH, height)))
        y += height
    return tuple(result)


def panel_origins() -> tuple[tuple[str, Rect], ...]:
    """Absolute rectangles of the compact main-window panels."""
    return stacked_panel_origins(PANEL_STACK)


def extra_panel_origins() -> tuple[tuple[str, Rect], ...]:
    """Absolute rectangles of the Extra window's panels."""
    return stacked_panel_origins(EXTRA_PANEL_STACK)


def row_rects(
    xs: tuple[int, ...], y: int, width: int, height: int
) -> tuple[Rect, ...]:
    """Rects for one row of controls at the literal x positions the spec gives."""
    return tuple(Rect(int(x), int(y), int(width), int(height)) for x in xs)


def performance_button_rects() -> tuple[Rect, ...]:
    """The four 135 x 84 performance tiles at y = 44."""
    return row_rects(
        PERFORMANCE_BUTTON_XS,
        PERFORMANCE_BUTTON_Y,
        PERFORMANCE_BUTTON_WIDTH,
        PERFORMANCE_BUTTON_HEIGHT,
    )


def charge_button_rects() -> tuple[Rect, ...]:
    """The five 104 x 40 charge tiles at y = 40."""
    return row_rects(
        CHARGE_BUTTON_XS,
        CHARGE_BUTTON_Y,
        CHARGE_BUTTON_WIDTH,
        CHARGE_BUTTON_HEIGHT,
    )


def footer_button_rects() -> tuple[Rect, ...]:
    """The four 136 x 30 footer buttons at y = 8."""
    return row_rects(
        FOOTER_BUTTON_XS,
        FOOTER_BUTTON_Y,
        FOOTER_BUTTON_WIDTH,
        FOOTER_BUTTON_HEIGHT,
    )


def extra_tool_button_rects() -> tuple[Rect, ...]:
    """Rects for the extra window's Doctor/Diagnose/BIOS/Updates buttons."""
    return row_rects(
        EXTRA_TOOL_BUTTON_XS,
        EXTRA_TOOL_BUTTON_Y,
        EXTRA_TOOL_BUTTON_WIDTH,
        EXTRA_TOOL_BUTTON_HEIGHT,
    )


def configure_window(root, *, palette) -> None:
    """Apply the compact window geometry and surface colour to a Tk root.

    Split out so the exact numbers can be asserted in a display-free test.
    """
    root.title(WINDOW_TITLE)
    root.geometry(window_geometry(CLIENT_WIDTH, CLIENT_HEIGHT, root))
    root.resizable(False, False)
    root.minsize(CLIENT_WIDTH, CLIENT_HEIGHT)
    root.configure(bg=palette.form_back)


def configure_extra_window(toplevel, *, palette) -> None:
    """Apply the Extra window's geometry and surface colour to a Toplevel.

    Same width as the main window, same placement rule (bottom-right, next to
    the tray) and the same dark palette, so the second form looks like a peer.
    """
    toplevel.title(EXTRA_WINDOW_TITLE)
    toplevel.geometry(
        window_geometry(EXTRA_CLIENT_WIDTH, EXTRA_CLIENT_HEIGHT, toplevel)
    )
    toplevel.resizable(False, False)
    toplevel.configure(bg=palette.form_back)


# ---------------------------------------------------------------------------
# Window placement: bottom-right, next to the tray, as G-Helper does
# ---------------------------------------------------------------------------
# G-Helper's ``Program.SettingsToggle`` positions the window with:
#
#     Left = screen.WorkingArea.Right - 10 - Width
#     Top  = IsTaskbarTop() ? screen.WorkingArea.Top + 10
#                           : screen.WorkingArea.Bottom - 10 - Height
#
# so it appears just above the notification area, 10 px from the edges. When the
# taskbar is docked at the top the tray is up there too, so the window flips to the
# top edge instead. The work area (not the screen) is used because it already
# excludes the taskbar.

#: Distance from the working-area edges, in G-Helper's units.
SCREEN_MARGIN = 10


def bottom_right_position(
    rect: tuple[int, int, int, int],
    width: int,
    height: int,
    margin: int = SCREEN_MARGIN,
) -> tuple[int, int]:
    """Top-left corner for a window that pops up next to the tray.

    ``rect`` is the work area as ``(left, top, right, bottom)``. Pure so the
    arithmetic -- including the taskbar-at-the-top flip -- is testable without a
    display.
    """
    left, top, right, bottom = rect
    x = right - margin - width
    # A work area whose top edge is pushed down means the taskbar is docked at the
    # top, and that is where the tray lives, so anchor to the top edge instead.
    taskbar_at_top = top > 0
    y = top + margin if taskbar_at_top else bottom - margin - height
    return max(left, x), max(top, y)


def work_area(root=None) -> tuple[int, int, int, int]:
    """The usable desktop rectangle as ``(left, top, right, bottom)``.

    On Windows this is ``SPI_GETWORKAREA``, which already excludes the taskbar in
    any dock position. Everywhere else -- and if the query fails -- the full
    primary screen is used so the window still lands in a sane place.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            SPI_GETWORKAREA = 0x0030
            ok = ctypes.windll.user32.SystemParametersInfoW(
                SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
            )
            if ok:
                return (rect.left, rect.top, rect.right, rect.bottom)
        except Exception:  # noqa: BLE001 - fall back to the full screen
            pass

    width = height = 0
    if root is not None:
        try:
            width = int(root.winfo_screenwidth())
            height = int(root.winfo_screenheight())
        except Exception:  # noqa: BLE001
            width = height = 0
    if width <= 0 or height <= 0:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            width, height = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        except Exception:  # noqa: BLE001
            width, height = 1920, 1080
    return (0, 0, width, height)


def window_geometry(width: int, height: int, root=None) -> str:
    """Tk geometry string placing the window at the tray, bottom right."""
    x, y = bottom_right_position(work_area(root), width, height)
    return f"{width}x{height}+{x}+{y}"


#: The ported window is dark unless the user explicitly chose another theme:
#: the layout spec's colours (form #1c1c1c, text #f0f0f0) are G-Helper's dark
#: theme, and "follow the OS" made the port render light on a light-mode desktop.
DEFAULT_THEME = "dark"


def resolve_palette(settings) -> theme.Palette:
    """Pick the palette for this window.

    An explicit ``theme`` setting still wins -- ``light`` and ``windows`` keep
    working -- but the unset default is the spec's dark palette instead of the
    operating-system preference.
    """
    setting = getattr(settings, "theme", None) or DEFAULT_THEME
    return theme.resolve(setting)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without a display)
# ---------------------------------------------------------------------------
def battery_text(battery: BatteryStatus | None) -> str:
    if battery is None:
        return "unavailable"
    bits: list[str] = []
    if battery.percent is not None:
        bits.append(f"{battery.percent}%")
    if battery.plugged_in is not None:
        if battery.charging:
            bits.append("charging")
        else:
            bits.append("on AC" if battery.plugged_in else "on battery")
    if battery.health_percent is not None:
        bits.append(f"health {battery.health_percent}%")
    if battery.minutes_remaining and not battery.plugged_in:
        hours, minutes = divmod(battery.minutes_remaining, 60)
        bits.append(f"{hours}h{minutes:02d}m left" if hours else f"{minutes}m left")
    return " - ".join(bits) or "detected"


def battery_header_text(battery: BatteryStatus | None) -> str:
    """Battery panel header value: ``85% · on AC · health 90.4%``.

    G-Helper prints the battery summary in the section header's right-hand
    label, not in a status table; this is that summary. Only facts the telemetry
    actually reported are included, and ``—`` stands in when there is no battery
    source at all -- the same honest dash the other headers use.
    """
    if battery is None:
        return "—"
    bits: list[str] = []
    if battery.percent is not None:
        bits.append(f"{battery.percent}%")
    if battery.plugged_in is not None:
        if battery.charging:
            bits.append("charging")
        else:
            bits.append("on AC" if battery.plugged_in else "on battery")
    if battery.health_percent is not None:
        bits.append(f"health {battery.health_percent}%")
    return " · ".join(bits) or "—"


def status_rows(status: SystemStatus) -> list[tuple[str, str]]:
    """Label/value pairs for a status summary.

    The G-Helper port has no status table, but the CLI and the existing helper
    tests share this formatting, so it stays a pure function.
    """
    rows: list[tuple[str, str]] = [("Battery", battery_text(status.battery))]

    cpu = status.cpu_temperature
    rows.append(
        ("Temperature", f"{cpu.name}: {cpu.celsius:.1f} C" if cpu else "unavailable")
    )

    if status.fans:
        rows.append(("Fan", ", ".join(f"{f.name} {f.rpm} RPM" for f in status.fans)))

    rows.append(
        ("Charge setting", status.charge.describe if status.charge else "unavailable")
    )
    return rows


def hottest_temperature_text(status: SystemStatus) -> str:
    """Header value for the performance panel: ``<sensor> <n> °C`` or an em dash.

    The spec says "the hottest readable temperature", so every reading is
    considered rather than only the CPU one; with no readable sensor the panel
    shows ``—`` instead of inventing a number.
    """
    readings = getattr(status, "temperatures", None) or []
    if not readings:
        return "—"
    try:
        hottest = max(readings, key=lambda reading: float(reading.celsius))
        return f"{hottest.name} {float(hottest.celsius):.0f} °C"
    except (TypeError, ValueError):
        return "—"


def charge_config_text(config: ChargeConfig | None) -> str:
    """Header value for the charge/battery panels: the active configuration."""
    if config is None:
        return "—"
    if config.mode.needs_thresholds:
        return f"Custom {config.start}–{config.stop} %"
    return config.mode.label


#: Display order for the Dell ACPI-WMI thermal-mode radios. Names match
#: ``thermal.THERMAL_MODES``.
THERMAL_MODE_ORDER = ("Balanced", "Cool", "Quiet", "Ultra")

#: Accent per thermal button, straight from the spec / ``theme.MODE_ACCENTS``.
THERMAL_MODE_ACCENTS: dict[str, str] = {
    name: theme.mode_accent(name) for name in THERMAL_MODE_ORDER
}

#: Charge buttons, in G-Helper's table order (and Dell's enum order).
CHARGE_MODE_ORDER: tuple[ChargeMode, ...] = (
    ChargeMode.STANDARD,
    ChargeMode.EXPRESS,
    ChargeMode.PRIMARILY_AC,
    ChargeMode.ADAPTIVE,
    ChargeMode.CUSTOM,
)

#: Captions are the spec's short forms, not ``ChargeMode.label`` (which is the
#: CLI wording, e.g. "Express Charge").
CHARGE_MODE_CAPTIONS: dict[ChargeMode, str] = {
    ChargeMode.STANDARD: "Standard",
    ChargeMode.EXPRESS: "Express",
    ChargeMode.PRIMARILY_AC: "Primarily AC",
    ChargeMode.ADAPTIVE: "Adaptive",
    ChargeMode.CUSTOM: "Custom",
}

#: Accent per charge button, from the spec.
CHARGE_MODE_ACCENTS: dict[ChargeMode, str] = {
    ChargeMode.STANDARD: theme.ACCENT_STANDARD,
    ChargeMode.EXPRESS: theme.ACCENT_TURBO,
    ChargeMode.PRIMARILY_AC: theme.ACCENT_ECO,
    ChargeMode.ADAPTIVE: theme.ACCENT_GRAY,
    ChargeMode.CUSTOM: theme.ACCENT_CUSTOM,
}

#: How many status polls occur between re-reads of the thermal mode.
#:
#: The read is a multi-second WMI round trip (about 5 s on the test unit, and it
#: may go through the privileged helper), so repeating it on every poll would
#: keep the window permanently busy. Five polls is roughly once a minute at the
#: 12-second GUI poll interval -- frequent enough that a mode changed in Dell
#: Power Manager is picked up, infrequent enough not to hammer the firmware.
#: ``HelperWindow._thermal_refresh_every`` is set from this in the constructor and
#: may be overridden (0 disables re-reading entirely, which tests use).
THERMAL_MODE_REFRESH_POLLS = 5

#: Minimum spacing between background status polls, in seconds.
#:
#: The GUI does not poll quickly: a poll is a firmware read and the user does not
#: need battery/temperature values refreshed every five seconds. ``service``
#: settings still carry ``refresh_seconds`` (default 5, and the CLI uses it); the
#: GUI enforces this floor so a stale/default setting cannot make the window poll
#: five times more often than it should.
GUI_POLL_MIN_SECONDS = 12


def _normalise(value) -> str:
    """Reduce an enum, token or string to a comparable string.

    ``ThermalProfile`` and ``ChargeMode`` are ``str`` enums, but
    ``ThermalProfile.QUIET == "quiet"`` is False (the value is ``"Quiet"``), so a
    direct comparison against a token silently fails. This uses ``.value`` when
    present and falls back to ``str``.
    """
    inner = getattr(value, "value", value)
    return str(inner)


def profile_options(caps) -> tuple[ThermalProfile, ...]:
    """Profiles to offer. Falls back to all when the probe found none."""
    return caps.thermal_profiles or tuple(ThermalProfile)


def charge_options(caps) -> tuple[ChargeMode, ...]:
    return caps.charge_modes or tuple(ChargeMode)


def ask_bios_password(root=None) -> str | None:
    """Ask for the BIOS password in a masked modal; ``None`` means cancelled.

    G-Helper's layout has no room for a permanent password field, so the version
    row's "BIOS pwd" button opens this prompt instead. ``show="*"`` keeps the
    value off the screen, and the string only ever lives in memory. The tkinter
    import is deliberately local: importing this module must not pull tkinter in.
    """
    from tkinter import simpledialog

    return simpledialog.askstring(
        "BIOS password",
        "BIOS password (only needed if the BIOS has one; it is kept in "
        "memory for this session and never written to disk).\n\n"
        "Leave empty to clear it.",
        show="*",
        parent=root,
    )


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------
class HelperWindow:
    def __init__(self, service: XpsHelper, *, use_tray: bool = True) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.service = service
        self.tk = tk
        self.ttk = ttk
        self._closing = False
        self._refresh_in_flight = False
        self._refresh_handle = None
        # The one slot that may carry a *write*. Polls never take it, so a click
        # can never be refused because a slow status read is in flight.
        self._busy = False
        # User actions that arrived while a write was in flight. They are shown
        # as pending immediately and run in order once the slot frees up; a
        # click is never silently dropped and never fights a poll for the slot.
        self._pending_writes: list[tuple[Callable[[], object], Callable]] = []
        # Set when the periodic status poll is being held back while a write is
        # in flight; cleared (and the timer restarted) when the slot frees up.
        self._poll_deferred = False
        # The one-time capability probe. It is a cold firmware enumeration, so it
        # is started once on a read worker and its result feeds the capability
        # gating; status polls themselves never trigger it.
        self._capabilities_probed = False
        self._capabilities_probe_in_flight = False
        self._photo = None
        # Whether the conditional elevation banner has grown the window; the
        # placement helper needs the current height to keep the window above the
        # tray after it grows.
        self._banner_shown = False
        # Whether the thermal mode has been read at least once, and how many status
        # polls have happened since the last read. The read is a multi-second WMI
        # round trip, so it is refreshed every THERMAL_MODE_REFRESH_POLLS polls
        # instead of on every one; a mode changed in Dell's own app must not leave
        # the wrong button highlighted forever.
        self._thermal_read_done = False
        self._thermal_polls_since_read = 0
        self._thermal_refresh_every = THERMAL_MODE_REFRESH_POLLS
        # Guards against stacking thermal reads: one WMI round trip can outlast a
        # poll interval on slow firmware, and overlapping reads are exactly the
        # helper contention the privileged path cannot tolerate.
        self._thermal_read_in_flight = False
        # The last charge configuration the firmware/report actually showed. Used
        # to put the buttons back when a write fails, instead of leaving the
        # clicked (but never stored) mode looking active.
        self._confirmed_charge: ChargeConfig | None = None
        # Whether the charge controls can be changed at all (elevated, or an
        # installed helper will perform the write). Set by _apply_capabilities.
        self._charge_can_change = True
        # Lazily detected: is the privileged helper installed? Cached because the
        # answer cannot change while this process runs and the probe shells out.
        self._helper_installed: bool | None = None
        # Capability notes already logged. _apply_capabilities runs on every
        # status refresh, so without this the same hardware facts were re-printed
        # every few seconds and buried everything else in the log.
        self._logged_capability_notes: list[str] = []
        # The last charge description written to the shared hint line, so the
        # periodic status poll does not stomp a thermal hint with the same text.
        self._last_charge_hint: str | None = None
        self._active_profile: ThermalProfile | None = None
        # Custom start threshold shown/committed by the compact stepper. Kept as
        # state because the control is a one-button stepper, not a slider with a
        # value of its own.
        self._start_value: int = C.CUSTOM_START_MIN
        # The single Extra form instance; re-opening focuses it instead of
        # stacking another window, the way G-Helper keeps one form per purpose.
        self._extra_window = None

        # G-Helper's palette. Read once at construction: the window is not
        # designed to flip theme live, and re-styling every widget on the fly is
        # what makes this kind of GUI fragile.
        self.palette = resolve_palette(service.settings)

        self.root = tk.Tk()
        configure_window(self.root, palette=self.palette)

        # Selection state. The accent fill is the only indicator, so these are the
        # single source of truth for "what the firmware last reported".
        self._thermal_var = tk.StringVar(value="")
        self._charge_var = tk.StringVar(value="")
        # Startup toggles, restored from the saved settings exactly as the
        # pre-port window did. They are writes to the settings file, not to the
        # firmware, so they are plain checkboxes and never gated on capabilities.
        self._startup_var = tk.BooleanVar(
            value=bool(service.settings.apply_profile_on_startup)
        )
        self._reapply_var = tk.BooleanVar(
            value=bool(service.settings.reapply_on_power_change)
        )

        self._build()
        self._wire_tray(use_tray)
        self._sync_from_service()
        # The capability probe is the one genuinely cold read (a full BIOS
        # attribute enumeration, ~28 s with real backends). It must never be
        # part of a status poll: the poll only consumes the service's cache. Run
        # it once, off the UI thread and out of the write slot, then start the
        # first plain status poll when it finishes.
        self._capabilities_probed = service.cached_capabilities() is not None
        if self._capabilities_probed:
            self._refresh_async()
        else:
            self._probe_capabilities_async()
        # NOTE: deliberately no _refresh_thermal() here. See _apply_status.

    # -- construction -----------------------------------------------------
    def _build(self) -> None:
        tk = self.tk
        p = self.palette

        outer = tk.Frame(self.root, bg=p.form_back, padx=FORM_PADDING,
                         pady=FORM_PADDING)
        outer.pack(fill="both", expand=True)
        self._outer = outer

        # The panel stack is created in spec order and packed flush: the
        # separation between sections comes from their internal padding, exactly
        # as G-Helper docks its panels.
        self._panels: dict[str, object] = {}
        for name, height in PANEL_STACK:
            panel = tk.Frame(outer, width=PANEL_WIDTH, height=height, bg=p.form_back)
            panel.pack(fill="x")
            panel.pack_propagate(False)
            self._panels[name] = panel

        self._build_performance(self._panels["panelPerformance"])
        self._build_charge(self._panels["panelCharge"])
        self._build_battery(self._panels["panelBattery"])
        self._build_footer(self._panels["panelFooter"])

        self._elevate_frame = tk.Frame(outer, bg=p.form_back)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- construction (main window) ---------------------------------------
    def _place(self, widget, rect: Rect) -> None:
        """Place ``widget`` at an exact panel-local rectangle."""
        widget.place(x=rect.x, y=rect.y, width=rect.width, height=rect.height)

    def _build_performance(self, panel) -> None:
        p = self.palette
        self._performance_header = widgets.PanelHeader(
            panel,
            palette=p,
            title="Performance Mode",
            width=PERFORMANCE_HEADER_RECT.width,
            height=PERFORMANCE_HEADER_RECT.height,
            icon="gauge",
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._set_header_value(self._performance_header, "—")
        self._place(self._performance_header, PERFORMANCE_HEADER_RECT)

        self._thermal_buttons: dict[str, widgets.ModeButton] = {}
        for index, name in enumerate(THERMAL_MODE_ORDER):
            rect = performance_button_rects()[index]
            button = widgets.ModeButton(
                panel,
                palette=p,
                title=name,
                accent=THERMAL_MODE_ACCENTS[name],
                command=lambda value=name: self._select_and_apply_thermal(value),
                width=PERFORMANCE_BUTTON_WIDTH,
                height=PERFORMANCE_BUTTON_HEIGHT,
                icon="gauge",
                font_px=theme.CAPTION_FONT_PX,
                icon_px=theme.MODE_ICON_PX,
                radius=theme.BUTTON_RADIUS_COMPACT,
            )
            self._place(button, rect)
            self._thermal_buttons[name] = button

    def _build_charge(self, panel) -> None:
        p = self.palette
        self._charge_header = widgets.PanelHeader(
            panel,
            palette=p,
            title="Charge Mode",
            width=CHARGE_HEADER_RECT.width,
            height=CHARGE_HEADER_RECT.height,
            icon="battery",
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._set_header_value(self._charge_header, "—")
        self._place(self._charge_header, CHARGE_HEADER_RECT)

        self._charge_buttons: dict[ChargeMode, widgets.ModeButton] = {}
        for index, mode in enumerate(CHARGE_MODE_ORDER):
            rect = charge_button_rects()[index]
            button = widgets.ModeButton(
                panel,
                palette=p,
                title=CHARGE_MODE_CAPTIONS[mode],
                accent=CHARGE_MODE_ACCENTS[mode],
                command=lambda value=mode.value: self._select_charge_mode(value),
                width=CHARGE_BUTTON_WIDTH,
                height=CHARGE_BUTTON_HEIGHT,
                icon="battery",
                font_px=theme.CAPTION_FONT_PX,
                icon_px=theme.ACTION_ICON_PX,
                radius=theme.BUTTON_RADIUS_COMPACT,
            )
            self._place(button, rect)
            self._charge_buttons[mode] = button

    def _build_battery(self, panel) -> None:
        p = self.palette
        self._battery_header = widgets.PanelHeader(
            panel,
            palette=p,
            title="Battery Charge Limit",
            variant="battery",
            icon="battery",
            width=BATTERY_HEADER_RECT.width,
            height=BATTERY_HEADER_RECT.height,
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._set_header_value(self._battery_header, "—")
        self._place(self._battery_header, BATTERY_HEADER_RECT)

        # The stop limit is G-Helper's single battery slider: always visible.
        self._stop_slider = widgets.Slider(
            panel,
            palette=p,
            from_=C.CUSTOM_STOP_MIN,
            to=C.CUSTOM_STOP_MAX,
            value=C.CUSTOM_STOP_MIN + 20,
            command=self._on_threshold_slider,
            width=BATTERY_STOP_SLIDER_RECT.width,
            height=BATTERY_STOP_SLIDER_RECT.height,
            step=1,
            accent=theme.ACCENT_STANDARD,
        )
        self._place(self._stop_slider, BATTERY_STOP_SLIDER_RECT)
        # G-Helper applies its battery slider on release. Dell's Custom mode
        # needs two numbers, while a Compact layout has no room for a separate
        # Apply button, so an explicit release binds the one-write-per-drag
        # behaviour here. It is added alongside the widget's own release handler
        # and only fires for a real drag (programmatic ``set`` emits nothing).
        try:
            self._stop_slider.bind(
                "<ButtonRelease-1>", self._on_stop_slider_release, add="+"
            )
        except Exception:  # noqa: BLE001 - headless stand-ins may lack bind()
            pass

        self._battery_full_button = widgets.ActionButton(
            panel,
            palette=p,
            text="100 %",
            command=self._on_charge_full,
            width=BATTERY_FULL_BUTTON_RECT.width,
            height=BATTERY_FULL_BUTTON_RECT.height,
            font_px=theme.SMALL_FONT_PX,
            radius=theme.BUTTON_RADIUS_COMPACT,
        )
        self._place(self._battery_full_button, BATTERY_FULL_BUTTON_RECT)

        # Compact start-threshold stepper under the "100 %" button; one click
        # raises the start value by CHARGE_START_STEP. Enabled only in Custom
        # mode (see _update_threshold_state).
        self._start_button = widgets.ActionButton(
            panel,
            palette=p,
            text=self._start_button_text(),
            command=self._on_start_bump,
            width=BATTERY_START_BUTTON_RECT.width,
            height=BATTERY_START_BUTTON_RECT.height,
            secondary=True,
            font_px=theme.SMALL_FONT_PX,
            radius=theme.BUTTON_RADIUS_COMPACT,
        )
        self._place(self._start_button, BATTERY_START_BUTTON_RECT)
        try:
            self._start_button.set_enabled(False)
        except Exception:  # noqa: BLE001
            pass

    def _start_button_text(self) -> str:
        """Caption for the compact start-threshold control, e.g. ``Start 50 %``."""
        start = int(getattr(self, "_start_value", C.CUSTOM_START_MIN))
        return f"Start {start} %"

    def _update_start_button_text(self) -> None:
        """Show the current start threshold on the compact stepper."""
        button = getattr(self, "_start_button", None)
        if button is None:
            return
        try:
            button.set_text(self._start_button_text())
        except Exception:  # noqa: BLE001 - widget may be gone
            pass

    def _startup_checkbox(self, panel, *, text, variable, command, rect: Rect):
        """One G-Helper check control in the window's own palette.

        tk's ``Checkbutton`` is the only control here that is a native widget
        rather than one of ``gui.widgets`` -- the port has no themed checkbox,
        and adding one would mean touching the theme modules. Colouring it from
        the palette keeps it inside the same dark/light surface language.
        """
        checkbox = self.tk.Checkbutton(
            panel,
            text=text,
            variable=variable,
            command=command,
            bg=self.palette.form_back,
            fg=self.palette.fore_main,
            activebackground=self.palette.form_back,
            activeforeground=self.palette.fore_main,
            selectcolor=self.palette.button_second,
            font=("Segoe UI", theme.TITLE_FONT_PT),
            anchor="w",
            highlightthickness=0,
            bd=0,
        )
        self._place(checkbox, rect)
        return checkbox

    def _build_footer(self, panel) -> None:
        p = self.palette
        # Four 136x30 footer buttons, scaled down from G-Helper's docked footer
        # row. "Apply saved" replaces the old middle "Refresh" (the poll already
        # refreshes); "Extra…" opens the second form that carries everything
        # that does not fit on this compact window.
        specs = (
            ("Reset to default", self._on_reset_default, "reset"),
            ("Apply saved", self._on_apply_saved, "refresh"),
            ("Extra…", self._open_extra, None),
            ("Quit", self._quit, "power"),
        )
        self._footer_buttons: dict[str, widgets.ActionButton] = {}
        for (caption, command, icon), rect in zip(specs, footer_button_rects()):
            button = widgets.ActionButton(
                panel,
                palette=p,
                text=caption,
                command=command,
                width=rect.width,
                height=rect.height,
                icon=icon,
                font_px=theme.CAPTION_FONT_PX,
                icon_px=theme.ACTION_ICON_PX,
                radius=theme.BUTTON_RADIUS_COMPACT,
            )
            self._place(button, rect)
            self._footer_buttons[caption] = button

        # The footer's 18px strip is both the hint line and the transient
        # message/status surface: this project's honesty rules need somewhere to
        # say "stored and read back", and errors must stay visible without
        # opening Extra. One label carries whichever was written last.
        self._message_var = self.tk.StringVar(value="")
        self._thermal_hint = widgets.Hint(
            panel, palette=p, font_px=theme.SMALL_FONT_PX
        )
        try:
            self._thermal_hint.configure(
                wraplength=FOOTER_HINT_RECT.width,
                anchor="w",
                justify="left",
            )
        except Exception:  # noqa: BLE001 - theming must never break the build
            pass
        self._place(self._thermal_hint, FOOTER_HINT_RECT)
        # ``_set_message`` writes through this alias, so its existing contract
        # (set the text, colour it by severity) keeps working on the strip.
        self._message_label = self._thermal_hint

    # -- construction (Extra window) --------------------------------------
    def _build_extra(self, toplevel) -> None:
        """Build the Extra form: startup toggles, diagnostics, version/privilege.

        G-Helper keeps its main form compact and moves everything that does not
        apply to the machine into a separate form opened from a button. This is
        that form: same 600 px width as the main window, same 10 px padding,
        same panel/header language and palette, so it reads as part of the same
        window.
        """
        tk = self.tk
        p = self.palette

        outer = tk.Frame(toplevel, bg=p.form_back, padx=FORM_PADDING,
                         pady=FORM_PADDING)
        outer.pack(fill="both", expand=True)
        self._extra_outer = outer

        self._extra_panels: dict[str, object] = {}
        for name, height in EXTRA_PANEL_STACK:
            panel = tk.Frame(
                outer, width=PANEL_WIDTH, height=height, bg=p.form_back
            )
            panel.pack(fill="x")
            panel.pack_propagate(False)
            self._extra_panels[name] = panel

        self._build_extra_startup(self._extra_panels["panelExtraStartup"])
        self._build_extra_diagnostics(
            self._extra_panels["panelExtraDiagnostics"]
        )
        self._build_extra_about(self._extra_panels["panelExtraAbout"])

    def _build_extra_startup(self, panel) -> None:
        p = self.palette
        header = widgets.PanelHeader(
            panel,
            palette=p,
            title="Startup",
            width=EXTRA_HEADER_RECT.width,
            height=EXTRA_HEADER_RECT.height,
            icon="power",
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._place(header, EXTRA_HEADER_RECT)

        # G-Helper's checkStartup geometry, moved here from the deleted
        # panelStartup row. Both toggles persist app settings, not firmware.
        self._startup_check = self._startup_checkbox(
            panel,
            text="Start with Windows",
            variable=self._startup_var,
            command=self._on_toggle_startup,
            rect=EXTRA_STARTUP_CHECKBOX_RECT,
        )
        self._reapply_check = self._startup_checkbox(
            panel,
            text="Reapply on power change",
            variable=self._reapply_var,
            command=self._on_toggle_reapply,
            rect=EXTRA_REAPPLY_RECT,
        )

    def _build_extra_diagnostics(self, panel) -> None:
        p = self.palette
        header = widgets.PanelHeader(
            panel,
            palette=p,
            title="Diagnostics",
            width=EXTRA_HEADER_RECT.width,
            height=EXTRA_HEADER_RECT.height,
            icon="dot",
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._place(header, EXTRA_HEADER_RECT)

        # The four utility actions that used to sit in the main window's version
        # row. Same handlers and same service calls, just a separate form.
        specs = (
            ("Doctor", self._show_doctor),
            ("Diagnose WMI", self._show_diagnosis),
            ("BIOS pwd", self._on_password_set),
            ("Check for updates", self._on_check_updates),
        )
        self._extra_buttons: dict[str, widgets.ActionButton] = {}
        for (caption, command), rect in zip(specs, extra_tool_button_rects()):
            button = widgets.ActionButton(
                panel,
                palette=p,
                text=caption,
                command=command,
                width=rect.width,
                height=rect.height,
                font_px=theme.CAPTION_FONT_PX,
                radius=theme.BUTTON_RADIUS_COMPACT,
            )
            self._place(button, rect)
            self._extra_buttons[caption] = button
        self._update_button = self._extra_buttons["Check for updates"]

    def _build_extra_about(self, panel) -> None:
        tk = self.tk
        p = self.palette
        header = widgets.PanelHeader(
            panel,
            palette=p,
            title="About",
            width=EXTRA_HEADER_RECT.width,
            height=EXTRA_HEADER_RECT.height,
            icon="dot",
            icon_px=theme.HEADER_ICON_PX,
            font_pt=theme.TITLE_FONT_PT,
        )
        self._place(header, EXTRA_HEADER_RECT)

        self._version_label = tk.Label(
            panel,
            text=f"v{C.APP_VERSION}",
            bg=p.form_back,
            fg=p.fore_main,
            font=("Segoe UI", theme.TITLE_FONT_PT),
            anchor="w",
            padx=5,
        )
        self._place(self._version_label, EXTRA_VERSION_RECT)

        # Elevation/helper state, stated plainly -- including which code path
        # will carry a write. This was the main window's options row; it lives
        # here now, with the full sentence rather than a clipped single line.
        self._privilege_label = tk.Label(
            panel,
            text="",
            bg=p.form_back,
            fg=p.fore_dim,
            font=("Segoe UI", theme.TITLE_FONT_PT),
            anchor="w",
            justify="left",
            wraplength=EXTRA_PRIVILEGE_RECT.width,
        )
        self._place(self._privilege_label, EXTRA_PRIVILEGE_RECT)
        self._update_privilege_label()

    def _open_extra(self) -> None:
        """Open the Extra form, or focus the one already open.

        G-Helper keeps a single instance of each form: a second click brings the
        existing window forward instead of stacking duplicates. Closing it hides
        it, so reopening restores the same window (and its state).
        """
        extra = getattr(self, "_extra_window", None)
        if extra is not None:
            try:
                if extra.winfo_exists():
                    extra.deiconify()
                    extra.lift()
                    extra.focus_force()
                    return
            except Exception:  # noqa: BLE001 - window may be closing
                pass

        extra = self.tk.Toplevel(self.root)
        self._extra_window = extra
        configure_extra_window(extra, palette=self.palette)
        extra.protocol("WM_DELETE_WINDOW", self._hide_extra)
        self._build_extra(extra)
        try:
            extra.deiconify()
            extra.lift()
            extra.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def _hide_extra(self) -> None:
        """Hide the Extra form; it stays a single reusable instance."""
        extra = getattr(self, "_extra_window", None)
        if extra is None:
            return
        try:
            extra.withdraw()
        except Exception:  # noqa: BLE001 - window may be gone
            pass

    # -- elevation --------------------------------------------------------
    def _maybe_offer_elevation(self, caps) -> None:
        """Offer to re-launch raised when the firmware is refusing access.

        On this hardware the BIOS interface exists but is privilege-gated, so
        without this the window would show every control as unavailable with no
        hint that administrator rights are the whole problem.
        """
        ttk = self.ttk
        # When the helper is installed, writes never need this process to be
        # elevated, so the banner's premise ("rights are required ... refusing
        # access as it is") is false even though the direct probe reports
        # access_denied. Offering elevation would teach the user to ignore it.
        # Check elevation first so an already-raised process does not pay for the
        # helper probe.
        if self._elevated_state() is not True and self._helper_state():
            return
        control = self.service.control
        # The control object is normally a CompositeControlBackend that picks the
        # first backend able to work. The capability that matters
        # (access_denied) lives on the backend it selected, not on the wrapper --
        # and CompositeControlBackend.selected() returns the wrapper when it has
        # not picked one, so unwrap explicitly.
        selected = control
        if isinstance(control, CompositeControlBackend):
            selected = control.selected() or control

        needs = False
        if hasattr(selected, "access_denied"):
            try:
                needs = bool(selected.access_denied())
            except Exception:  # noqa: BLE001 - never break the UI over a probe
                needs = False
        if not needs:
            return
        if getattr(self, "_elevate_offered", False):
            return
        self._elevate_offered = True

        frame = self._elevate_frame
        frame.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Label(
            frame,
            text="Administrator rights are required to change BIOS settings.\n"
                 "The firmware is refusing access to this app as it is.",
            wraplength=400,
            justify="left",
            foreground="#8a6d3b",
        ).pack(anchor="w")
        ttk.Button(
            frame, text="Restart as administrator", command=self._on_elevate
        ).pack(anchor="w", pady=(4, 0))
        self._grow_window_for_banner()

    def _grow_window_for_banner(self) -> None:
        """Make room for the conditional elevation banner.

        The ported layout is exactly 400px tall, so clipping the banner would
        silently remove the only way to fix a firmware access-denied state. Only
        the abnormal case grows the window, and it is re-placed afterwards so it
        keeps sitting above the tray rather than growing off the bottom edge.
        """
        root = getattr(self, "root", None)
        if root is None:
            return
        self._banner_shown = True
        try:
            root.geometry(self._window_geometry())
        except Exception:  # noqa: BLE001 - window may be closing
            pass

    def _window_geometry(self) -> str:
        """Geometry string for the current window size, anchored to the tray."""
        height = CLIENT_HEIGHT
        if getattr(self, "_banner_shown", False):
            height += ELEVATION_BANNER_HEIGHT
        return window_geometry(CLIENT_WIDTH, height, getattr(self, "root", None))

    def _on_elevate(self) -> None:
        """Re-launch this window raised, then close the current one."""
        from ..elevate import (
            ElevationDeclined,
            ElevationError,
            elevation_supported,
            is_elevated,
            spawn_elevated,
        )

        if not elevation_supported():
            self._set_message(
                "Self-elevation is only available on Windows. Use sudo on Linux.",
                severity="warn",
            )
            return
        if is_elevated():
            self._set_message("Already running as administrator.", severity="info")
            return

        # argv[0] is the script path, so rebuild the "gui <flags>" form explicitly.
        argv = [sys.argv[0], "gui"]
        if self.service.store is not None and getattr(self.service.store, "path", None):
            argv += ["--config", str(self.service.store.path)]
        if getattr(self.service.control, "name", "") == "mock":
            argv += ["--backend", "mock"]

        self._set_message("Requesting administrator rights (UAC prompt)...", severity="info")
        try:
            spawn_elevated(argv, mode="gui", capture=False, wait=False)
        except ElevationDeclined as exc:
            self._set_message(str(exc), severity="warn")
            return
        except ElevationError as exc:
            self._set_message(f"Could not elevate: {exc}", severity="error")
            return

        # The raised copy owns the controls now; this one steps aside.
        self._quit()

    def _update_privilege_label(self) -> None:
        """Show elevation state **and which path a write will take**.

        The packaged executable requests elevation in its manifest, so a normal
        launch is already elevated and this reads "administrator". A source
        install is not elevated, but writes are not necessarily refused: when the
        privileged helper is installed, charge and thermal writes are delegated to
        it and succeed without a UAC prompt. Saying "will be refused" in that
        configuration contradicted a thermal read that had just worked through the
        helper (review finding 3.4), so the label now names the path instead of
        guessing from the elevation bit alone.
        """
        elevated = self._elevated_state()
        dark = bool(getattr(self.palette, "dark", True))
        if elevated is True:
            text = "administrator: yes (settings are written directly)"
            colour = "#6fdc6f" if dark else "#3c763d"
        elif self._helper_state():
            text = (
                "administrator: no -- changes will be made through the installed "
                "privileged helper (no UAC prompt)."
            )
            colour = "#e0a800" if dark else "#8a6d3b"
        elif elevated is False:
            text = (
                "administrator: NO -- BIOS and thermal writes will be refused. "
                "Restart the app and accept the prompt, or install the privileged "
                "helper with 'xps-helper helper --install'."
            )
            colour = "#ff6b6b" if dark else "#a94442"
        else:
            text = "administrator: unknown"
            colour = self.palette.fore_dim
        label = getattr(self, "_privilege_label", None)
        if label is None:
            # The Extra form has not been opened yet; _build_extra calls this
            # again as soon as its label exists.
            return
        try:
            label.configure(text=text, fg=colour)
        except Exception:  # noqa: BLE001
            pass

    def _elevated_state(self) -> bool | None:
        """Whether this process is elevated; ``None`` when that cannot be checked."""
        try:
            from ..elevate import is_elevated

            return bool(is_elevated())
        except Exception:  # noqa: BLE001 - never let a probe break the window
            return None

    def _helper_state(self) -> bool:
        """Whether the privileged helper is installed. Detected once, then cached.

        ``privileged.is_installed`` shells out to ``schtasks``; that is cheap
        compared with a firmware probe, but it is still unnecessary to repeat on
        every status refresh, and the answer cannot change while this process
        runs.
        """
        cached = getattr(self, "_helper_installed", None)
        if cached is not None:
            return cached
        try:
            from .. import privileged as priv

            installed = bool(priv.is_installed())
        except Exception:  # noqa: BLE001 - unknown means "do not promise anything"
            installed = False
        self._helper_installed = installed
        return installed

    def _wire_tray(self, use_tray: bool) -> None:
        self.tray = None
        if not use_tray:
            return
        from .tray import TrayIcon

        tray = TrayIcon(
            root=self.root,
            service=self.service,
            on_show=self._show_window,
            on_quit=self._quit,
            on_select_profile=self._select_profile,
            on_select_charge=self._select_charge_mode,
        )
        if tray.available and tray.start():
            self.tray = tray

        # The active profile is not known yet, so start with the neutral icon.
        from .icon import make_photo_icon

        self._photo = make_photo_icon(self.root, None)
        if self._photo is not None:
            try:
                self.root.iconphoto(True, self._photo)
            except Exception:  # noqa: BLE001
                pass

    # -- capability-driven control states ---------------------------------
    # -- capability probe (once, off the poll path) ------------------------
    def _probe_capabilities_async(self) -> None:
        """Probe the firmware's capabilities once, off the UI thread.

        The probe is the one genuinely cold read: it enumerates every BIOS
        attribute (about 28 s with real backends) and then the charge state is
        read for the first time. Running it inside the status poll made the first
        poll take half a minute and made the window look stuck; running it on the
        periodic timer would be worse. So it runs exactly once, on a read worker
        -- never the write slot, so a click during the probe still starts at
        once -- and the first status poll is started when it finishes.

        Capability facts cannot change while the app runs, so a failure only
        means the gating is skipped this session; it is reported, not retried.
        """
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_capabilities_probed", False):
            return
        if getattr(self, "_capabilities_probe_in_flight", False):
            return
        self._capabilities_probe_in_flight = True

        def done(caps, error) -> None:
            try:
                if error is not None:
                    self._set_message(
                        f"Could not read hardware capabilities: {error}",
                        severity="warn",
                    )
                else:
                    self._capabilities_probed = caps is not None
                    self._apply_capabilities(caps)
                    self._maybe_offer_elevation(caps)
            finally:
                self._capabilities_probe_in_flight = False
                # Whether the probe succeeded or not, cached status values are
                # still worth showing: start the plain poll now.
                self._refresh_async()

        self._run_read(lambda: self.service.capabilities(refresh=True), done)

    def _apply_capabilities(self, caps) -> None:
        """Disable options the firmware does not support, once we know.

        The old rule was "only touch the buttons when the supported list is
        non-empty", which meant a machine whose BIOS has **no** thermal attribute
        at all (an XPS 13 7390 2-in-1) kept every thermal radio button enabled --
        the list was empty, so nothing was disabled. Clicking one then attempted a
        write the firmware rejected, surfacing a raw error.
        """
        if caps is None:
            return

        # The Performance profile group has been removed. It controlled the same
        # firmware setting as the Thermal mode group, but only over the
        # ThermalManagement BIOS attribute, which many models (including this
        # XPS 13 7390) do not expose.
        #
        # Charge enablement must account for the privileged helper. The capability
        # probe runs in *this* process; unelevated, the firmware refuses it and it
        # reports supports_charge=False. But an installed helper performs the write
        # as a privileged child, so that verdict is about this process's access,
        # not about what the user can change. Disabling the controls there was
        # review finding 3.4: the window showed "will be refused" for writes that
        # succeed. A helper-routed or elevated write is trusted; an absent attribute
        # is still reported honestly when there is no such route.
        # A privileged process is the trustworthy case, so check that first: the
        # helper probe shells out to ``schtasks`` and is pointless when elevated.
        elevated = self._elevated_state()
        helper_path = elevated is not True and self._helper_state()
        if caps.supports_charge is False and not helper_path:
            self._charge_can_change = False
            self._disable_group(self._charge_buttons)
            self._set_charge_actions_enabled(False)
        elif caps.charge_modes:
            self._charge_can_change = True
            self._enable_only(self._charge_buttons, caps.charge_modes)
            self._set_charge_actions_enabled(True)
        elif helper_path:
            # The probe could not see the charge attribute, but the helper will do
            # the write elevated. Keep every mode selectable rather than inventing
            # a restriction from an unprivileged probe.
            self._charge_can_change = True
            for button in self._charge_buttons.values():
                try:
                    button.set_enabled(True)
                except Exception:  # noqa: BLE001
                    pass
            self._set_charge_actions_enabled(True)
        # Otherwise supports_charge is None (unknown): fail open and leave the
        # buttons as they are, exactly as before.

        # Log the capability notes once, not on every refresh.
        #
        # This method runs on every status poll, so logging here repeated the same
        # six lines every few seconds and buried everything else. The notes are
        # also facts about the hardware -- "no fan sensors on this model" does not
        # change -- so repeating them implies something is wrong when it is not.
        if caps.notes and caps.notes != self._logged_capability_notes:
            self._logged_capability_notes = list(caps.notes)
            for note in caps.notes:
                log.info("capability: %s", note)

    def _set_charge_actions_enabled(self, enabled: bool) -> None:
        """Enable/disable the write affordances without touching the threshold rule.

        The threshold controls are only meaningful in Custom mode, so the final
        state is decided by :meth:`_update_threshold_state`; this only carries the
        capability verdict. Called with the rest of the group so an absent
        attribute cannot leave a live stepper behind.
        """
        if enabled:
            return
        for widget in (
            getattr(self, "_stop_slider", None),
            getattr(self, "_battery_full_button", None),
            getattr(self, "_start_button", None),
        ):
            try:
                widget.set_enabled(False)
            except Exception:  # noqa: BLE001 - widget may not exist yet
                pass

    def _disable_group(self, buttons) -> None:
        """Disable every ModeButton in a group."""
        for button in buttons.values():
            try:
                button.set_enabled(False)
            except Exception:  # noqa: BLE001
                pass

    def _enable_only(self, buttons, supported) -> None:
        """Enable only the ModeButtons whose value is supported."""
        for value, button in buttons.items():
            try:
                button.set_enabled(value in supported)
            except Exception:  # noqa: BLE001
                pass

    def _mark_selected(self, buttons, selected) -> None:
        """Show ``selected`` as the active option and clear the rest.

        The accent fill is the only state indicator, so exactly one button may
        ever be marked -- otherwise the window implies two active modes.

        ``selected`` may be a string token, a ``ThermalProfile`` or a
        ``ChargeMode``, and the button keys may be enums or plain strings.
        Everything is normalised before comparing, because
        ``ThermalProfile.QUIET == "quiet"`` is False and would silently leave the
        caller's own button unmarked.
        """
        wanted = _normalise(selected)
        for value, button in buttons.items():
            try:
                button.set_selected(_normalise(value) == wanted)
            except Exception:  # noqa: BLE001
                pass

    def _set_header_value(self, header, text: str) -> None:
        """Update a header's right-hand value label, tolerating a closing window."""
        if header is None:
            return
        try:
            header.set_value(text)
        except Exception:  # noqa: BLE001 - the window may be gone
            pass

    # -- instant click feedback -------------------------------------------
    def _set_button_pending(self, button, pending: bool) -> None:
        """Toggle a control's pending look, tolerating a stand-in without it."""
        if button is None:
            return
        try:
            button.set_pending(bool(pending))
        except Exception:  # noqa: BLE001 - widget may be gone or a stand-in
            pass

    def _begin_click(
        self, message: str, *buttons, queueable: bool = True
    ) -> None:
        """Show a click's pending state and message before any work starts.

        Called at the very top of every click handler, on the UI thread, before a
        worker thread exists: the widgets redraw and the message strip says what
        is happening within the same Tk frame. If a write is already in flight
        the action is queued, and the strip says so immediately; the pending look
        stays until the write's completion callback clears it.

        ``queueable=False`` is for read-only actions (a network check, a report)
        that never enter the write queue.
        """
        for button in buttons:
            self._set_button_pending(button, True)
        busy = getattr(self, "_busy", False) or getattr(self, "_pending_writes", None)
        if queueable and busy:
            self._set_message(f"Queued: {message}", severity="info")
        else:
            self._set_message(message, severity="info")

    def _end_click(self, *buttons) -> None:
        """Clear the pending look; the write has finished, one way or another."""
        for button in buttons:
            self._set_button_pending(button, False)

    def _thermal_button(self, name: str):
        """The mode tile for ``name``, or None if the window is not built."""
        return getattr(self, "_thermal_buttons", {}).get(name)

    def _charge_button(self, mode):
        """The charge tile for ``mode``, or None if the window is not built."""
        try:
            return getattr(self, "_charge_buttons", {}).get(mode)
        except TypeError:  # pragma: no cover - odd stand-in mapping
            return None

    def _set_thermal_hint(self, text: str) -> None:
        hint = getattr(self, "_thermal_hint", None)
        if hint is None:
            return
        try:
            hint.set_text(text)
        except Exception:  # noqa: BLE001
            return
        # The same 18px strip carries severity-coloured _set_message output, so
        # restoring the hint's own subdued colour keeps a normal hint from
        # inheriting an earlier error's red/green.
        colour = getattr(getattr(self, "palette", None), "fore_dim", None)
        if colour:
            try:
                hint.configure(foreground=colour)
            except Exception:  # noqa: BLE001
                pass

    # -- thermal selection -------------------------------------------------
    def _select_and_apply_thermal(self, name: str) -> None:
        """Apply a thermal mode from a button click.

        Deliberately does **not** mark the clicked button. The accent fill is the
        only state indicator, so marking here would show a mode as active before
        the firmware had even been asked -- and leave it showing after a failed
        write. Selection is applied only from the firmware's own report in
        :meth:`_apply_thermal_result`; on failure the buttons are re-read.
        """
        self._thermal_var.set(name)
        self._on_thermal_mode_selected(name)

    def _disable_thermal_group(self) -> None:
        """Disable every thermal mode button.

        ``ModeButton`` is a ``tk.Canvas``, which has no ``state`` option: the old
        ``configure(state="disabled")`` raised (and was swallowed) so the group
        never actually disabled. Use the widget's own API.
        """
        for button in self._thermal_buttons.values():
            try:
                button.set_enabled(False)
            except Exception:  # noqa: BLE001
                pass

    def _on_thermal_mode_selected(self, target: str | None = None) -> None:
        """Apply a thermal mode, reverting the display if it is refused.

        The clicked tile is marked *pending* and the message strip is updated
        before the write is queued, so the click is visibly acknowledged at once.
        The pending mark is cleared by the completion callback whichever way the
        write ends. Selection stays untouched: only the firmware's report may
        mark a mode as active.

        ``target`` is passed explicitly rather than read from ``_thermal_var``:
        the variable is a leftover from when these were radio buttons, and
        reading it here meant a click could act on an empty value.
        """
        target = target or self._thermal_var.get()
        if not target:
            return
        button = self._thermal_button(target)
        # Feedback first: both of these run before any thread is started.
        self._begin_click(f"Applying {target}…", button)
        self._set_thermal_hint(f"Applying {target}...")

        def done(result, error) -> None:
            try:
                if error is not None:
                    self._set_thermal_hint(f"{target} was not changed: {error}")
                    # Re-read the firmware rather than guessing: the write may
                    # have been refused or may have landed and failed
                    # verification, and only the firmware's report can say which
                    # mode is really active.
                    self._refresh_thermal()
                    return
                self._apply_thermal_result(result)
                name = getattr(result, "current_mode_name", None) or target
                # A successful write means the mode read back, not that the
                # firmware acted on it: say "stored and read back", matching the
                # CLI, and keep the effect unclaimed.
                self._set_message(
                    f"Thermal mode stored and read back: {name} "
                    "(effect unconfirmed on this hardware).",
                    severity="ok",
                )
            finally:
                self._end_click(button)

        # A write is never refused because the worker slot is busy: it queues and
        # the pending state above already shows that. It can only not start when
        # the window is closing.
        started = self._run_async(lambda: self.service.set_thermal_mode(target), done)
        if not started:
            self._end_click(button)
            self._set_thermal_hint(
                "The window is closing; the thermal mode was not changed."
            )
            self._refresh_thermal()

    def _apply_thermal_result(self, result) -> None:
        """Refresh the mode buttons from a ThermalTables report."""
        if result is None:
            return
        try:
            current = result.current_mode_name
            supported = set(result.supported_modes)
        except Exception:  # noqa: BLE001
            return
        self._enable_only(self._thermal_buttons, supported)
        if current:
            self._thermal_var.set(current)
        self._mark_selected(self._thermal_buttons, current)
        if not supported:
            self._set_thermal_hint("The firmware reports no thermal modes.")
        else:
            self._set_thermal_detail(current, result.supported_modes)

    def _set_thermal_detail(self, current: str | None, supported) -> None:
        """Describe the active mode, using thermal.py's own wording.

        The detail strings come from :data:`thermal.THERMAL_MODE_DETAILS`; this
        method only arranges them so the honest wording lives in one place. They
        deliberately contain no wattage and no performance claim: the firmware
        exposes no power figure, and a paired benchmark on the target hardware
        found no measurable throughput effect (see
        :data:`thermal.THERMAL_MODE_CAVEAT`). A read-back proves the mode index was
        *stored*, which is all the text should claim.
        """
        from .. import thermal as thermal_mod

        if not current:
            self._set_thermal_hint("Available: " + ", ".join(supported) + ".")
            return
        detail = thermal_mod.THERMAL_MODE_DETAILS.get(current, {})
        if not detail:
            self._set_thermal_hint("Available: " + ", ".join(supported) + ".")
            return
        parts = [detail[key] for key in ("power", "fans", "effect") if detail.get(key)]
        self._set_thermal_hint(f"{current}: " + " ".join(parts))

    def _refresh_thermal(self) -> None:
        """Read the thermal mode without blocking the UI thread.

        Guarded so periodic re-reads cannot stack: a WMI read can take several
        seconds, and two overlapping reads through the privileged helper are the
        contention case the helper cannot serve. The flag is released in a
        ``finally`` so one failed read cannot stop every later refresh.

        The read never holds the write slot, but it *does* yield to a write in
        flight: a firmware read and a firmware write through the helper at the
        same time is exactly the contention this path must avoid. When it is
        skipped, ``_thermal_read_done`` is cleared so the next poll retries.
        """
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_busy", False) or getattr(
            self, "_capabilities_probe_in_flight", False
        ):
            # A firmware write or the one-time cold capability probe is already
            # using the interface; do not stack another multi-second read on it.
            # The next poll retries because _thermal_read_done is cleared.
            log.debug("deferring a thermal read; the interface is busy")
            self._thermal_read_done = False
            return
        if getattr(self, "_thermal_read_in_flight", False):
            log.debug("skipping a thermal re-read; one is already in flight")
            return
        self._thermal_read_in_flight = True

        def done(result, error) -> None:
            try:
                if getattr(self, "_busy", False):
                    # The value is already stale: a write has started since this
                    # read did. Do not repaint the buttons with it.
                    self._thermal_read_done = False
                    return
                if error is not None:
                    self._set_thermal_hint(f"Thermal mode unavailable: {error}")
                    self._disable_thermal_group()
                    return
                self._apply_thermal_result(result)
            finally:
                self._thermal_read_in_flight = False

        self._run_read(self.service.read_thermal_mode, done)

    def _maybe_refresh_thermal(self) -> None:
        """Read the thermal mode on first use, then once every N status polls.

        The mode is changed by this window *and* by Dell's own software, so a
        one-shot read left the wrong button highlighted for the rest of the
        session (review finding 3.5). The read is a multi-second WMI round trip,
        hence a counter rather than a read on every poll. ``_thermal_refresh_every``
        of 0 disables re-reading; tests use that and can also exercise the counter
        directly.
        """
        every = getattr(self, "_thermal_refresh_every", 0)
        polls = getattr(self, "_thermal_polls_since_read", 0) + 1
        if not getattr(self, "_thermal_read_done", False) or (every and polls >= every):
            self._thermal_polls_since_read = 0
            self._thermal_read_done = True
            self._refresh_thermal()
        else:
            self._thermal_polls_since_read = polls

    # -- state sync -------------------------------------------------------
    def _update_charge_headers(self, config: ChargeConfig | None) -> None:
        """Charge panel header value: the active configuration.

        G-Helper prints the active mode in the section header rather than in a
        separate row, so this is the whole charge "table". The battery panel's
        header carries the battery summary instead (:func:`battery_header_text`);
        it used to mirror this text, which left the port with no battery state at
        all once the status table was dropped.
        """
        text = charge_config_text(config)
        self._set_header_value(getattr(self, "_charge_header", None), text)

    def _show_charge_config(self, config: ChargeConfig) -> None:
        """Render a charge configuration as the selected state.

        One place for "this is what the firmware reports", used by the first
        settings sync, every status poll, and a successful write. Keeping it
        together means the buttons cannot disagree with the hint or the
        thresholds after one of those paths runs.
        """
        self._charge_var.set(config.mode.value)
        self._mark_selected(self._charge_buttons, config.mode)
        if config.start is not None:
            self._start_value = int(config.start)
            self._update_start_button_text()
        if config.stop is not None:
            try:
                self._stop_slider.set(int(config.stop))
            except Exception:  # noqa: BLE001
                pass
        self._update_charge_headers(config)
        self._update_hints()
        self._update_threshold_state()

    def _sync_from_service(self) -> None:
        settings = self.service.settings
        charge = settings.as_charge_config()
        # Reset-to-default rewrites these two settings, so the checkboxes must
        # follow what is stored rather than keep whatever was last clicked.
        for variable, value in (
            (getattr(self, "_startup_var", None), settings.apply_profile_on_startup),
            (getattr(self, "_reapply_var", None), settings.reapply_on_power_change),
        ):
            try:
                if variable is not None:
                    variable.set(bool(value))
            except Exception:  # noqa: BLE001 - widget may be closing
                pass
        self._update_charge_headers(charge)
        if charge is not None:
            self._confirmed_charge = charge
            self._show_charge_config(charge)
            return
        self._charge_var.set("")
        self._last_charge_hint = None
        self._update_hints()
        self._update_threshold_state()

    def _update_hints(self) -> None:
        """Show the selected charge mode's description.

        The hint line is shared with the thermal description. Only rewrite it when
        the charge mode actually changed, so a periodic status poll cannot erase a
        thermal hint (e.g. the mode just read back from firmware) on the next
        poll.
        """
        mode = ChargeMode.from_token(self._charge_var.get())
        text = mode.description if mode else ""
        if text == getattr(self, "_last_charge_hint", None):
            return
        self._last_charge_hint = text
        self._set_thermal_hint(text)

    def _update_threshold_state(self) -> None:
        """Enable the Custom threshold controls only in Custom mode.

        The stop slider and the compact start stepper stay visible at all times
        -- the panel geometry is G-Helper's -- but only Custom lets them take
        input. They are additionally gated on a write route: when the capability
        probe says the firmware is unwritable and no helper can perform the write,
        a live control would only produce a raw error.

        ``_charge_can_change`` defaults to True (fail open) until a probe says
        otherwise; the capability path disables the actions explicitly.
        """
        mode = ChargeMode.from_token(self._charge_var.get())
        wants_thresholds = bool(mode is not None and mode.needs_thresholds)
        writable = bool(getattr(self, "_charge_can_change", True))
        custom = wants_thresholds and writable

        for widget in (
            getattr(self, "_stop_slider", None),
            getattr(self, "_start_button", None),
        ):
            try:
                widget.set_enabled(custom)
            except Exception:  # noqa: BLE001 - window may be closing
                pass
        try:
            self._battery_full_button.set_enabled(writable)
        except Exception:  # noqa: BLE001
            pass

    def _on_threshold_slider(self) -> None:
        """Preview the Custom thresholds; the write happens on release.

        The slider fires continuously while dragging, and one firmware write per
        drag event would hammer the firmware, so a drag only updates the hint.
        ``_on_stop_slider_release`` commits the single coherent pair once the
        drag is over (G-Helper's battery slider behaves the same way).
        """
        stop_slider = getattr(self, "_stop_slider", None)
        if stop_slider is None:
            return
        try:
            stop = int(stop_slider.get())
        except Exception:  # noqa: BLE001 - widget may be disabled or gone
            return
        start = int(getattr(self, "_start_value", C.CUSTOM_START_MIN))
        self._set_thermal_hint(
            f"Custom thresholds: {start}–{stop} % "
            "(not stored yet; release the slider to apply)."
        )

    def _on_stop_slider_release(self, _event=None) -> None:
        """Commit the charge limit when the stop-slider drag ends.

        One write per completed drag, exactly like G-Helper's battery slider
        (which applies on release). Programmatic ``Slider.set`` calls used for
        firmware sync never emit this event, so a status poll cannot echo a
        write back into the firmware.
        """
        mode = ChargeMode.from_token(self._charge_var.get())
        if mode is not ChargeMode.CUSTOM:
            return
        if not getattr(self, "_charge_can_change", True):
            return
        self._on_apply_charge(target=ChargeMode.CUSTOM)

    def _on_start_bump(self) -> None:
        """Raise the Custom start threshold by one step, then apply it.

        Dell requires ``stop - start >= CUSTOM_MIN_GAP``, so the stepper wraps
        back to the minimum instead of stepping past the highest start the
        current stop value allows. Applying goes through the same verified write
        path as the slider, so a refusal reverts to the firmware's report.
        """
        mode = ChargeMode.from_token(self._charge_var.get())
        if mode is not ChargeMode.CUSTOM:
            return
        if not getattr(self, "_charge_can_change", True):
            return
        try:
            stop = int(self._stop_slider.get())
        except Exception:  # noqa: BLE001 - widget may be gone
            return
        start = int(getattr(self, "_start_value", C.CUSTOM_START_MIN))
        highest = min(C.CUSTOM_START_MAX, stop - C.CUSTOM_MIN_GAP)
        nxt = start + CHARGE_START_STEP
        if nxt > highest or nxt < C.CUSTOM_START_MIN:
            nxt = C.CUSTOM_START_MIN
        self._start_value = nxt
        self._update_start_button_text()
        self._set_thermal_hint(f"Start threshold: {nxt} % (stop {stop} %).")
        self._on_apply_charge(target=ChargeMode.CUSTOM, source=self._start_button)

    def _on_charge_full(self) -> None:
        """G-Helper's ``buttonBatteryFull``: set the limit to 100 % (Standard)."""
        self._select_charge_mode(
            ChargeMode.STANDARD, source=getattr(self, "_battery_full_button", None)
        )

    def _on_reset_default(self) -> None:
        """G-Helper's "Reset to default": clear saved app settings and re-read.

        It deliberately does not write the firmware: the packages' promise is that
        a write is only made when the user asks for one, so "default" here means
        the app's saved preferences, not an unseen BIOS change.
        """
        try:
            self.service.update_settings(
                profile=None,
                charge_mode=None,
                charge_start=None,
                charge_stop=None,
                apply_profile_on_startup=False,
                apply_charge_on_startup=False,
                reapply_on_power_change=False,
            )
        except XpsHelperError as exc:
            self._report_error(exc)
            return
        self._confirmed_charge = None
        self._sync_from_service()
        self._refresh_async()
        self._set_message("Saved settings reset to defaults.", severity="ok")

    # -- status -----------------------------------------------------------
    def _apply_status(self, status: SystemStatus) -> None:
        self._apply_capabilities(status.capabilities)
        self._maybe_offer_elevation(status.capabilities)

        # The performance header prints the hottest readable sensor, like
        # G-Helper's CPU-temp value; "—" when no sensor source is available.
        self._set_header_value(
            getattr(self, "_performance_header", None),
            hottest_temperature_text(status),
        )

        profile = status.profile
        if profile is not None:
            self._active_profile = profile
        charge = status.charge
        if charge is not None:
            self._confirmed_charge = charge
            self._show_charge_config(charge)
        else:
            self._update_charge_headers(None)
            self._update_hints()
            self._update_threshold_state()

        # The battery panel's header is where G-Helper shows the battery summary
        # (percent, AC state, health). The port had a separate status table for
        # this; with the table gone the header is the only place it can live.
        self._set_header_value(
            getattr(self, "_battery_header", None),
            battery_header_text(status.battery),
        )
        if self.tray is not None:
            self.tray.update_profile(profile)

        for warning in status.warnings:
            self._set_message(warning, severity="warn")

        # The thermal read is started here, not in __init__. The write slot is
        # free once a poll's result has been delivered, so chaining it off the
        # first completed refresh means the initial thermal read actually runs
        # instead of being deferred behind the startup probe.
        #
        # Re-read periodically: the mode can be changed in Dell Power Manager too,
        # so a one-shot read left the wrong button highlighted forever.
        self._maybe_refresh_thermal()

    def _set_message(self, text: str, *, severity: str = "info") -> None:
        """Write the transient status/error line in the footer's 18px strip.

        It shares that strip with the mode hint (``_set_thermal_hint``), so the
        last writer wins: errors stay visible on the compact main window without
        the user having to open Extra, and the next periodic hint replaces them
        once the mode is re-read.
        """
        dark = bool(getattr(self.palette, "dark", True))
        if dark:
            colours = {
                "info": self.palette.fore_dim,
                "warn": "#e0a800",
                "error": "#ff6b6b",
                "ok": "#6fdc6f",
            }
        else:
            colours = {
                "info": "#333333",
                "warn": "#8a6d3b",
                "error": "#a94442",
                "ok": "#3c763d",
            }
        try:
            self._message_var.set(text)
        except Exception:  # noqa: BLE001 - window may be closing
            return
        label = getattr(self, "_message_label", None)
        if label is None:
            return
        try:
            label.set_text(text)
        except Exception:  # noqa: BLE001 - plain labels take ``configure``
            try:
                label.configure(text=text)
            except Exception:  # noqa: BLE001
                pass
        try:
            label.configure(foreground=colours.get(severity, colours["info"]))
        except Exception:  # noqa: BLE001
            pass

    # -- async plumbing ---------------------------------------------------
    def _run_async(
        self,
        work: Callable[[], object],
        on_done: Callable[[object, Exception | None], None],
        *,
        background_poll: bool = False,
        on_abandoned: Callable[[], None] | None = None,
    ) -> bool:
        """Run ``work`` off the UI thread, then deliver the result on it.

        Returns whether the work was accepted.

        The arbitration is deliberately asymmetric, because the two callers are
        not equal:

        * a **user action** (a click) is never refused. While another write is in
          flight it is queued, not dropped: its pending state and message were
          already painted by :meth:`_begin_click`, and the queue runs it as soon
          as the slot frees. A click therefore can never be lost, and it never
          has to fight a poll for the slot.
        * a **background poll** is optional and read-only. It does not take the
          write slot at all. If a write is in flight it skips this tick and
          reschedules, so a slow ``status()`` can no longer make a button look
          dead -- the exact "click does nothing" behaviour this window must not
          have.

        ``on_abandoned`` is called when the work cannot start (closing window, or
        a poll skipping its tick) or when its result can never be delivered.
        Callers that keep their own in-flight flag -- :meth:`_refresh_async` does
        -- need this so a dropped job cannot leave that flag set forever.
        """
        def abandoned() -> None:
            if on_abandoned is not None:
                try:
                    on_abandoned()
                except Exception:  # noqa: BLE001 - cleanup must not mask the cause
                    log.debug("abandon-cleanup callback failed", exc_info=True)

        if getattr(self, "_closing", False):
            abandoned()
            return False
        if background_poll:
            if self._busy or getattr(self, "_pending_writes", None):
                log.debug("skipping a background poll; a write owns the worker slot")
                abandoned()
                return False
            # Read-only: no slot, so it cannot block a click that arrives while
            # it is running.
            self._start_worker(work, on_done, abandoned, owned=False)
            return True
        if self._busy:
            # Queue behind the in-flight write. The click already painted itself
            # pending and wrote its message, so acceptance is visible immediately.
            self._pending_writes.append((work, on_done))
            self._pause_polls()
            log.debug("queued a user action behind the in-flight write")
            return True
        self._busy = True
        self._pause_polls()
        try:
            self._start_worker(work, on_done, abandoned, owned=True)
        except Exception as exc:  # noqa: BLE001 - thread creation itself failed
            # The worker never started, so release the slot by hand: otherwise
            # the window would refuse every later request. The delivery-failure
            # equivalent is handled in _start_worker.
            self._busy = False
            abandoned()
            log.warning("could not start a worker thread: %s", exc)
            self._pump_write_queue()
            return False
        return True

    def _start_worker(self, work, on_done, abandoned, *, owned: bool) -> None:
        """Start the worker thread for one accepted job.

        ``owned`` jobs hold the single write slot, so their delivery goes through
        :meth:`_finish` (release slot, run callback, pump the queue). Read-only
        jobs are unowned: their callback runs directly and the slot is untouched.
        """
        def deliver(result, error) -> None:
            if owned:
                self._finish(on_done, result, error)
            else:
                on_done(result, error)

        def runner() -> None:
            try:
                result = work()
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                result, error = None, exc
            try:
                self.root.after(0, lambda: deliver(result, error))
            except Exception as exc:  # noqa: BLE001 - window may be gone
                # The result can never be delivered; the slot must be released
                # by hand or every later request would wait on a dead write.
                if owned:
                    self._busy = False
                abandoned()
                log.warning("could not deliver a result to the UI thread: %s", exc)
                if owned:
                    self._pump_write_queue()

        threading.Thread(target=runner, name="xps-helper-work", daemon=True).start()

    def _finish(self, on_done, result, error) -> None:
        """Release the write slot, report the outcome, then run the next click."""
        self._busy = False
        try:
            on_done(result, error)
        finally:
            self._pump_write_queue()

    def _pump_write_queue(self) -> None:
        """Start the next queued click, or let the periodic poll resume."""
        if getattr(self, "_closing", False):
            try:
                self._pending_writes.clear()
            except Exception:  # noqa: BLE001
                pass
            return
        if self._busy:
            return
        pending = getattr(self, "_pending_writes", None)
        if pending:
            work, on_done = pending.pop(0)
            self._busy = True
            self._start_worker(work, on_done, lambda: None, owned=True)
            return
        self._resume_polls()

    def _pause_polls(self) -> None:
        """Hold the periodic status poll back while a write is in flight.

        Polls cannot block a click either way; stopping them for the duration of
        a write just keeps two firmware accesses from contending for the same
        helper/serial link. The timer restarts when the queue drains.
        """
        self._poll_deferred = True
        handle = getattr(self, "_refresh_handle", None)
        if handle is None:
            return
        try:
            self.root.after_cancel(handle)
        except Exception:  # noqa: BLE001 - window may be gone
            pass
        self._refresh_handle = None

    def _resume_polls(self) -> None:
        """Restart the deferred status poll once no write is queued or running."""
        if not getattr(self, "_poll_deferred", False):
            return
        self._poll_deferred = False
        self._schedule_refresh()

    def _run_read(
        self,
        work: Callable[[], object],
        on_done: Callable[[object, Exception | None], None],
    ) -> None:
        """Run a read-only job without claiming the write slot.

        Reads are frequent and slow -- the initial capability probe takes about
        8 seconds and a thermal read about 5 -- and they change nothing. Letting
        them hold the single worker slot meant a click could arrive while a read
        was in flight and be refused, which the user experiences as a button that
        does nothing. Reads therefore never serialise against clicks; only writes
        claim the slot. Every read that matters for arbitration goes through
        :meth:`_run_async` with ``background_poll=True``; this helper remains for
        one-off report/network reads where no queueing is needed.
        """

        def runner() -> None:
            try:
                result = work()
                error: Exception | None = None
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                result, error = None, exc
            try:
                self.root.after(0, lambda: on_done(result, error))
            except Exception as exc:  # noqa: BLE001 - window may be gone
                log.warning("could not deliver a read result to the UI thread: %s", exc)

        threading.Thread(target=runner, name="xps-helper-read", daemon=True).start()

    def _refresh_async(self) -> None:
        if self._closing:
            return
        if self._refresh_in_flight:
            self._schedule_refresh()
            return
        self._refresh_in_flight = True

        # The poll is cache-only. It never asks the service to re-probe: the
        # capability enumeration happens once at startup in
        # :meth:`_probe_capabilities_async`, and a status read is just the
        # service's cached charge/telemetry snapshot. With the real backends
        # that makes a warm poll effectively free; the cold one-time cost lives
        # off this path.
        def work():
            return self.service.status()

        def abandon() -> None:
            # The poll was dropped (a write owns the slot) or its result can never
            # be delivered. Releasing the flag here is essential: it used to stay
            # set forever, so every later refresh saw "already in flight",
            # re-scheduled itself and never polled -- the status panel froze on
            # stale values for the rest of the session (review finding 3.2).
            self._refresh_in_flight = False
            self._schedule_refresh()

        def done(result, error) -> None:
            try:
                if self._busy or getattr(self, "_pending_writes", None):
                    # A write started while this read was in flight; its result is
                    # stale and repainting from it would fight the pending state.
                    log.debug("status poll finished during a write; keeping its state")
                elif error is None and isinstance(result, SystemStatus):
                    self._apply_status(result)
                elif error is not None:
                    self._set_message(f"Could not read status: {error}", severity="error")
            finally:
                # Whatever _apply_status did, the slot must be released and the
                # next tick scheduled -- a raising handler must not stop refresh.
                self._refresh_in_flight = False
                self._schedule_refresh()

        self._run_async(
            work, done, background_poll=True, on_abandoned=abandon
        )

    def _schedule_refresh(self) -> None:
        if self._closing:
            return
        if self._busy or getattr(self, "_pending_writes", None):
            # A click is doing something; restart the poll when it is done rather
            # than polling at the same time.
            self._poll_deferred = True
            return
        # The GUI floor is deliberately slower than the service default: twelve
        # seconds between polls is enough for battery/temperature context and
        # leaves the firmware/helper alone the rest of the time. An explicit
        # slower user value is still honoured.
        interval = max(
            GUI_POLL_MIN_SECONDS, max(1, int(self.service.settings.refresh_seconds))
        )
        handle = getattr(self, "_refresh_handle", None)
        if handle is not None:
            try:
                self.root.after_cancel(handle)
            except Exception:  # noqa: BLE001 - the callback may already have fired
                pass
            self._refresh_handle = None
        try:
            # Kept so shutdown can cancel it: a callback still queued when the
            # window is destroyed raises inside Tk's callback dispatcher.
            self._refresh_handle = self.root.after(
                interval * 1000, self._refresh_async
            )
        except Exception:  # noqa: BLE001
            pass

    # -- actions ----------------------------------------------------------
    def _select_profile(self, profile: ThermalProfile) -> None:
        """Apply a thermal profile. Entry point for tray menu actions.

        The window no longer has a profile group -- the setting lives behind the
        ``ThermalManagement`` BIOS attribute, which many models do not expose --
        but the tray menu still offers it for machines that do, so this applies it
        through the service and reports the outcome rather than failing silently.
        """
        token = getattr(profile, "value", profile)
        try:
            target = ThermalProfile.from_token(str(token))
        except Exception:  # noqa: BLE001
            return
        if target is None:
            return

        def done(result, error) -> None:
            if error is not None:
                self._set_message(f"Could not set {target.label}: {error}", severity="error")
                return
            # set_profile reads the value back before returning, so this proves it
            # was stored -- not that the firmware acted on it. Use the CLI's
            # wording instead of "Applied", which would overclaim.
            self._set_message(
                f"Thermal profile set to {target.label} and read back from the firmware.",
                severity="ok",
            )

        self._run_async(lambda: self.service.set_profile(target), done)

    def _on_charge_mode_changed(self) -> None:
        self._update_hints()
        self._update_threshold_state()

    def _select_charge_mode(self, mode, *, source=None) -> None:
        """Select a charge mode; apply it when it needs no thresholds.

        Accepts either a ``ChargeMode`` or its string value: the buttons pass
        strings and the tray passes enums. There used to be two definitions of
        this method, one per caller, and the later one silently won -- so the
        buttons raised ``'str' object has no attribute 'value'``.

        A mode that needs thresholds (Custom) only reveals the threshold controls
        here; Apply is a separate click, so marking it selected is honest. Any
        other mode is applied immediately, and is marked selected only after the
        write succeeds -- the old code marked the click before trying, so a
        refused write left the window showing a setting that was never stored.

        ``source`` is the widget that was clicked when it is not one of the charge
        tiles (the "100 %" button, the start stepper); it is shown pending as
        well, so clicking anything always produces an immediate visual change.
        """
        try:
            target = mode if isinstance(mode, ChargeMode) else ChargeMode(str(mode))
        except ValueError:
            return
        if target.needs_thresholds:
            self._charge_var.set(target.value)
            self._mark_selected(self._charge_buttons, target)
            self._on_charge_mode_changed()
            return
        # Track what is being attempted, but do NOT touch the accent fill: that
        # is the state indicator and may only show a mode the firmware has
        # actually stored. Reverted by _restore_charge_state if the write fails.
        self._charge_var.set(target.value)
        self._on_apply_charge(target=target, source=source)

    def _on_apply_charge(self, target: ChargeMode | None = None, *, source=None) -> None:
        """Apply (and verify) a charge mode, marking it only on success."""
        mode = target or ChargeMode.from_token(self._charge_var.get())
        if mode is None:
            return

        start = stop = None
        if mode.needs_thresholds:
            try:
                start = int(getattr(self, "_start_value", C.CUSTOM_START_MIN))
                stop = int(self._stop_slider.get())
            except (TypeError, ValueError):
                self._set_message("Thresholds must be whole numbers.", severity="error")
                return

        caption = CHARGE_MODE_CAPTIONS.get(mode, mode.label)
        if mode.needs_thresholds and start is not None:
            caption = f"Custom {start}–{stop} %"
        buttons = [self._charge_button(mode)]
        if source is not None and source is not buttons[0]:
            buttons.append(source)
        # Feedback before the write is even queued.
        self._begin_click(f"Applying {caption}…", *buttons)

        def work():
            return self.service.set_charge(mode, start=start, stop=stop)

        def done(result, error) -> None:
            try:
                if error is not None:
                    self._report_error(error)
                    # Revert: the clicked mode was never stored, so it must not
                    # keep the accent fill. Ask/restore the state the firmware
                    # really has.
                    self._restore_charge_state()
                    return
                if isinstance(result, ChargeConfig):
                    self._confirmed_charge = result
                    self._show_charge_config(result)
                description = (
                    result.describe if isinstance(result, ChargeConfig) else mode.label
                )
                # set_charge only ever returns after a read-back matched
                # (in-process or by the privileged child), so "stored and read
                # back" is all that is known -- it is not proof that the firmware
                # acted on it.
                self._set_message(
                    f"Charge setting stored and read back: {description}.",
                    severity="ok",
                )
                if self.tray is not None:
                    self.tray.notify(f"Charge: {description}")
                self._refresh_async()
            finally:
                self._end_click(*buttons)

        # A busy worker slot never drops this click: it queues behind the current
        # write and the pending state above says so. Only a closing window can
        # refuse to start it.
        started = self._run_async(work, done)
        if not started:
            # The write never began, so undo the pending look rather than leaving
            # a control that looks busy forever.
            self._end_click(*buttons)
            self._restore_charge_state()

    def _restore_charge_state(self) -> None:
        """Put the charge controls back on the last confirmed firmware state.

        Called when a write fails or never starts: the clicked mode must not stay
        highlighted when the firmware never accepted it. If no state has been
        confirmed yet, ask the backend rather than guessing.
        """
        confirmed = getattr(self, "_confirmed_charge", None)
        if confirmed is not None:
            self._show_charge_config(confirmed)
            return
        self._refresh_async()

    def _on_apply_saved(self) -> None:
        """Re-apply the saved settings through the service, then refresh.

        Restored from the pre-port window: the action is a write, so it goes
        through the worker slot and reports each result message the service
        returned. "Nothing saved to apply." is the service's own way of saying
        the click was a no-op, so it is echoed rather than hidden.
        """
        button = getattr(self, "_footer_buttons", {}).get("Apply saved")
        self._begin_click("Applying saved settings…", button)

        def work():
            return self.service.apply_saved()

        def done(result, error) -> None:
            try:
                if error is not None:
                    self._report_error(error)
                    return
                messages = result or ["Nothing saved to apply."]
                self._set_message("  ".join(messages), severity="ok")
                self._refresh_async()
            finally:
                self._end_click(button)

        if not self._run_async(work, done):
            self._end_click(button)

    def _on_toggle_startup(self) -> None:
        """Persist "Start with Windows" (apply saved profile at login)."""
        try:
            self.service.update_settings(
                apply_profile_on_startup=self._startup_var.get()
            )
        except XpsHelperError as exc:
            self._report_error(exc)

    def _on_toggle_reapply(self) -> None:
        """Persist "Reapply on power change"."""
        try:
            self.service.update_settings(
                reapply_on_power_change=self._reapply_var.get()
            )
        except XpsHelperError as exc:
            self._report_error(exc)

    def _on_password_set(self) -> None:
        """Accept (or clear) the BIOS password, then re-probe capabilities.

        Password-protected firmware refuses every write without this, so it is a
        prerequisite for the charge and thermal controls rather than a nicety.
        Cancelling the prompt is "no change", not "clear the password".
        """
        password = ask_bios_password(getattr(self, "root", None))
        if password is None:
            return
        control = self.service.control
        if hasattr(control, "bios_password"):
            control.bios_password = password or None
            # Re-probe: a password may unlock attributes that were previously
            # reported as password-protected.
            self.service.capabilities(refresh=True)
            self._set_message(
                "BIOS password set for this session." if password else "BIOS password cleared.",
                severity="ok",
            )
        else:
            self._set_message("This backend does not use a BIOS password.", severity="warn")

    def _report_error(self, error: Exception) -> None:
        if isinstance(error, XpsHelperError):
            message = str(error)
            # Point at the deep diagnostic when the problem is the BIOS interface
            # itself: the CLI report says exactly why it was not found.
            if "BIOSAttributeInterface" in message or "Cannot change settings" in message:
                message += "  Use 'xps-helper diagnose-wmi' for a detailed report."
            self._set_message(message, severity="error")
        else:
            self._set_message(f"Unexpected error: {error}", severity="error")
        log.warning("operation failed: %s", error)

    def _show_text_window(self, title: str, text: str) -> None:
        """Display a block of monospace text in a scrollable popup.

        Restored because the Doctor report and the WMI diagnosis are multi-screen
        reports: a message line cannot carry them, and the old window opened them
        in exactly this scrolling text view.
        """
        popup = self.tk.Toplevel(self.root)
        popup.title(title)
        popup.geometry("860x600")
        frame = self.ttk.Frame(popup)
        frame.pack(fill="both", expand=True)
        scrollbar = self.ttk.Scrollbar(frame)
        scrollbar.pack(side="right", fill="y")
        widget = self.tk.Text(
            frame, wrap="none", font=("Consolas", 9), yscrollcommand=scrollbar.set
        )
        widget.insert("1.0", text or "(no output)")
        widget.configure(state="disabled")
        widget.pack(fill="both", expand=True)
        scrollbar.configure(command=widget.yview)
        self.ttk.Button(popup, text="Close", command=popup.destroy).pack(pady=6)

    def _on_check_updates(self) -> None:
        """Ask GitHub whether a newer release exists, off the UI thread.

        Only reports. Installing would mean replacing the running executable,
        which on Windows is the sort of thing that half-succeeds, so the download
        and the release page are handed to the user instead.
        """
        from .. import updates

        button = getattr(self, "_update_button", None)

        def done(result, error) -> None:
            try:
                try:
                    self._update_button.set_enabled(True)
                except Exception:  # noqa: BLE001
                    pass
                if error is not None:
                    # "Could not check" is not "up to date"; say which it is.
                    self._set_message(
                        f"Could not check for updates: {error}", severity="warn"
                    )
                    return
                if result is None:
                    self._set_message(
                        f"XPS Helper {C.APP_VERSION} is the latest release.",
                        severity="ok",
                    )
                    return
                self._set_message(
                    f"Version {result.version} is available. Opening the release page...",
                    severity="ok",
                )
                try:
                    import webbrowser

                    webbrowser.open(result.url)
                except Exception as exc:  # noqa: BLE001
                    log.warning("could not open the release page: %s", exc)
                    self._set_message(
                        f"Version {result.version} is available: {result.url}",
                        severity="info",
                    )
            finally:
                self._end_click(button)

        # Feedback first, then the disable: both happen before the network call.
        # The button's own dimmed/disabled look is the pending feedback here, so
        # no pending tint is needed (disabling would clear it anyway).
        self._begin_click("Checking for updates...", queueable=False)
        try:
            self._update_button.set_enabled(False)
        except Exception:  # noqa: BLE001
            pass
        self._run_read(updates.check, done)

    def _show_doctor(self) -> None:
        """Run the full doctor report off the UI thread and show it.

        A report is a read: it does not take the write slot, so a slow doctor
        run (it probes several backends) cannot make a mode or charge click wait
        behind it. The button still shows its pending state immediately.
        """
        from ..doctor import run_doctor

        button = getattr(self, "_extra_buttons", {}).get("Doctor")
        self._begin_click("Running the doctor report…", button, queueable=False)

        def work():
            return run_doctor(self.service).render()

        def done(result, error) -> None:
            try:
                if error is not None:
                    self._report_error(error)
                    return
                self._show_text_window("Doctor report", result or "")
            finally:
                self._end_click(button)

        self._run_read(work, done)

    def _show_diagnosis(self) -> None:
        """Explain exactly which Dell BIOS interface this machine exposes."""
        from ..backends.wmi_diagnose import render as render_diagnosis
        from ..backends.wmi_diagnose import run_diagnosis

        button = getattr(self, "_extra_buttons", {}).get("Diagnose WMI")
        self._begin_click("Querying WMI interfaces...", button, queueable=False)

        def work():
            return render_diagnosis(run_diagnosis())

        def done(result, error) -> None:
            try:
                if error is not None:
                    self._report_error(error)
                    return
                self._set_message("WMI diagnosis complete.", severity="ok")
                self._show_text_window("WMI diagnosis", result or "")
            finally:
                self._end_click(button)

        self._run_read(work, done)

    # -- window lifecycle -------------------------------------------------
    def _show_window(self) -> None:
        """Pop the window up at the tray, like G-Helper's tray toggle.

        Re-placed on every show rather than only at startup: the taskbar can move,
        the resolution can change, and a window restored from a hidden state should
        reappear in the same corner instead of wherever it was dragged.
        """
        try:
            self.root.geometry(self._window_geometry())
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def _on_close(self) -> None:
        """Hide to the tray when one exists; otherwise exit.

        The Extra form is hidden too: it belongs to this window, and leaving it
        on screen after the main form went to the tray would look like a stray
        window.
        """
        if self.tray is not None:
            try:
                self._hide_extra()
                self.root.withdraw()
                self.tray.notify("XPS Helper is still running in the tray.")
                return
            except Exception:  # noqa: BLE001
                pass
        self._quit()

    def _quit(self) -> None:
        self._closing = True
        if self.tray is not None:
            self.tray.stop()
        # Queued user actions can no longer run; drop them with the window.
        try:
            self._pending_writes.clear()
        except Exception:  # noqa: BLE001
            pass
        # Cancel the pending refresh first: a queued callback that fires after the
        # widgets are destroyed prints a traceback from inside Tk.
        handle = getattr(self, "_refresh_handle", None)
        if handle is not None:
            try:
                self.root.after_cancel(handle)
            except Exception:  # noqa: BLE001
                pass
            self._refresh_handle = None
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> None:
        self.root.mainloop()


def run_gui(service: XpsHelper, *, use_tray: bool = True) -> int:
    """Open the window and block until it closes. Returns a process exit code."""
    try:
        import tkinter  # noqa: F401
    except ImportError as exc:
        print(
            f"The GUI needs tkinter, which is not available: {exc}\n"
            "On Debian/Ubuntu install python3-tk; on Windows use the official "
            "python.org installer (which includes it).\n"
            "The command line still works: xps-helper status",
            file=sys.stderr,
        )
        return 1

    try:
        window = HelperWindow(service, use_tray=use_tray)
    except Exception as exc:  # noqa: BLE001 - commonly "no display name"
        print(
            f"Could not open the window: {exc}\n"
            "If this is a headless machine, use the CLI instead: xps-helper status",
            file=sys.stderr,
        )
        return 1

    window.run()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``xps-helper-gui`` script and the packaged GUI exe.

    Accepts the same backend/config flags as the CLI so the GUI can be pointed
    at the mock backend for demos on any machine.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog=f"{C.APP_NAME}-gui",
        description="Tray/window front end for XPS thermal and battery control.",
    )
    parser.add_argument(
        "--backend", choices=("auto", "cctk", "mock", "null"), default="auto",
        help="Backend to use: auto (default), cctk, mock, or null.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Settings file path.")
    parser.add_argument("--no-tray", action="store_true", help="Do not add a tray icon.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    parser.add_argument(
        "--elevate", action="store_true",
        help="Re-launch the GUI as administrator (Windows UAC prompt).",
    )
    args = parser.parse_args(argv)

    setup_logging(args.verbose)

    if args.elevate:
        from ..elevate import (
            ELEVATE_FLAG,
            ElevationDeclined,
            ElevationError,
            elevation_supported,
            is_elevated,
            spawn_elevated,
        )

        if not elevation_supported():
            print("error: --elevate is only implemented on Windows.", file=sys.stderr)
            return 1
        if is_elevated():
            print(f"note: already running elevated, ignoring {ELEVATE_FLAG}.", file=sys.stderr)
        else:
            raw = [sys.argv[0], *[a for a in (argv or sys.argv[1:]) if a != ELEVATE_FLAG]]
            print("Requesting administrator rights (a UAC prompt will appear)...", file=sys.stderr)
            try:
                spawn_elevated(raw, mode="gui", capture=False, wait=False)
            except ElevationDeclined as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            except ElevationError as exc:
                print(f"error: could not elevate: {exc}", file=sys.stderr)
                return 1
            return 0

    store = ConfigStore(args.config) if args.config else None
    try:
        service = make_service(args.backend, store=store)
    except XpsHelperError as exc:
        print(f"Could not start: {exc}", file=sys.stderr)
        return 1
    return run_gui(service, use_tray=not args.no_tray)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
