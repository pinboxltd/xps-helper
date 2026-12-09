"""Flat, themed controls that reproduce G-Helper's WinForms widgets.

The rendering rules come from ``docs/ghelper-layout-spec.md``, which was extracted
from G-Helper's ``app/UI/RButton.cs``, ``RForm.cs`` and ``ControlHelper.cs``:

- flat fills, a 1 px border and a **5 px corner radius** (``RButton``),
- an activated button gets an **accent border with a lighter top** (the spec's
  ``ActiveTopLighten = 0.15``) plus a **subtle accent tint** that is strongest at
  the top and fades out by 20 % of the height (``ActiveBgTopAlpha = 32``),
- hover shifts the fill 4 % toward light/dark, press 8 %,
- no bevels, no focus ring.

tkinter's ``ttk`` cannot express any of that -- its styling is bound to the
platform theme -- so these are plain ``tk.Canvas`` widgets that paint themselves.

What is deliberately *not* copied is G-Helper's artwork: it uses 32 px PNG
resources. Every icon here is a small neutral vector glyph drawn on the canvas
(a gauge for performance, a battery for charge/limit, a dot otherwise) in
``fore_main`` or the accent colour, so nothing third-party is embedded.

Geometry is WinForms device-independent pixels at 100 % DPI, which map 1:1 to tk
pixels at the default scaling: mode buttons 188 x 120 with the icon above the
caption, action buttons 163 x 40, the charge-limit slider 707 x 40, and section
headers 787 x 40 (44 in the battery variant). Every one of those is the roomy
G-Helper default; the compact 600 x 400 window passes smaller ``width`` /
``height`` / ``font_px`` / ``icon_px`` values and a 3 px ``radius``, because the
controls have to shrink with the form rather than keeping their design-time size.
"""

from __future__ import annotations

import logging
import math
import re
import tkinter as tk
from typing import Callable

from . import theme

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------

def _font(size_px: int) -> tuple[str, int]:
    """A Segoe UI font tuple sized in pixels.

    Tk treats a *negative* size as pixels; that is how a WinForms point size
    (9 pt at 96 DPI = 12 px) is reproduced exactly, independent of the Tk
    scaling factor.
    """
    return (theme.FONT_FAMILY, -max(1, int(size_px)))


#: Segoe UI 9 pt on a section header's labels.
_HEADER_FONT = (theme.FONT_FAMILY, 9)


# ---------------------------------------------------------------------------
# Colour maths (pure; unit-tested without a display)
# ---------------------------------------------------------------------------

def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    """``"#rrggbb"`` -> ``(r, g, b)``; raises ``ValueError`` on anything else."""
    v = str(value).lstrip("#")
    if len(v) != 6:
        raise ValueError(value)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _rgb_to_hex(rgb) -> str:
    """``(r, g, b)`` floats or ints -> ``"#rrggbb"``, clamped to 0..255."""
    channels = [max(0, min(255, int(round(float(c))))) for c in rgb]
    return "#{:02x}{:02x}{:02x}".format(*channels)


def _blend(base: str, toward: str, amount: float) -> str:
    """Mix ``base`` toward ``toward`` by ``amount`` (0..1)."""
    amount = max(0.0, min(1.0, float(amount)))
    br, bg, bb = _hex_to_rgb(base)
    tr, tg, tb = _hex_to_rgb(toward)
    return _rgb_to_hex(
        (
            br + (tr - br) * amount,
            bg + (tg - bg) * amount,
            bb + (tb - bb) * amount,
        )
    )


def _shade(colour: str, amount: float, *, lighten: bool) -> str:
    """Shift ``colour`` by ``amount`` (0..1) toward white (lighten) or black."""
    return _blend(colour, "#ffffff" if lighten else "#000000", abs(float(amount)))


def _lighten(colour: str, amount: float) -> str:
    return _shade(colour, amount, lighten=True)


def _darken(colour: str, amount: float) -> str:
    return _shade(colour, amount, lighten=False)


def _hover_fill(colour: str, palette: theme.Palette, amount: float) -> str:
    """Apply a hover/press background shift in the direction the theme wants.

    G-Helper shifts "4 % toward light/dark": lighten on a dark theme, darken on
    a light one. Returning a colour (rather than mutating) keeps the helpers
    pure, which is what makes them testable without a display.
    """
    return _shade(colour, amount, lighten=palette.dark)


def _contrast_on(background: str) -> str:
    """Black or white text, whichever is legible on ``background``.

    G-Helper hardcodes white here; computing it means a light accent (custom
    orange) stays readable instead of turning into white-on-orange.
    """
    try:
        r, g, b = _hex_to_rgb(background)
    except (TypeError, ValueError):
        return "#ffffff"
    # Rec. 601 luma is good enough for a legibility call.
    luma = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return "#101010" if luma > 0.6 else "#ffffff"


# ---------------------------------------------------------------------------
# Icons: vector glyphs, chosen from a caption when no explicit icon is given
# ---------------------------------------------------------------------------

#: The glyphs that can actually be drawn.
GLYPHS = ("dot", "gauge", "battery", "refresh", "power")

#: Accepted ``icon`` spellings -> glyph name.
_ICON_ALIASES = {
    "dot": "dot",
    "circle": "dot",
    "gauge": "gauge",
    "speedometer": "gauge",
    "performance": "gauge",
    "battery": "battery",
    "charge": "battery",
    "limit": "battery",
    "refresh": "refresh",
    "update": "refresh",
    "reset": "refresh",
    "arrow": "refresh",
    "power": "power",
    "quit": "power",
    "exit": "power",
}

#: Words in a caption that imply a glyph. Checked in this order, so
#: "Performance" does not get mistaken for the power glyph.
_TITLE_GLYPHS = (
    (("performance", "balanced", "cool", "quiet", "ultra", "turbo", "silent"), "gauge"),
    (("battery", "charge", "limit", "standard", "express", "primarily", "adaptive",
      "custom", "ac"), "battery"),
    (("update", "refresh", "check"), "refresh"),
    (("quit", "exit", "shutdown"), "power"),
)


def _icon_for_title(title: str) -> str:
    """Pick the glyph a caption implies; ``dot`` when nothing matches.

    This is what the spec means by "a gauge for performance, a battery for
    charge/limit, a dot otherwise" without ordering every caller around.
    """
    words = re.findall(r"[a-z0-9]+", str(title or "").lower())
    for triggers, glyph in _TITLE_GLYPHS:
        if any(word in words for word in triggers):
            return glyph
    return "dot"


def _resolve_icon(icon, title: str = "") -> str:
    """Map an ``icon=`` argument to a glyph name.

    ``None``/``""``/``"dot"``/``"auto"`` all mean "the neutral default", which
    still infers from the title so an unadorned ``ModeButton(title="Balanced")``
    gets a gauge. Any explicit token always wins; unknown tokens degrade to
    ``dot`` rather than raising, because a typo in a caption must not take the
    window down.
    """
    token = str(icon).strip().lower() if icon else ""
    if token and token not in ("dot", "auto", "default"):
        return _ICON_ALIASES.get(token, "dot")
    return _icon_for_title(title) if title else "dot"


def _glyph(canvas: tk.Canvas, kind: str, cx: float, cy: float, size: float,
           colour: str) -> None:
    """Draw ``kind`` centred on ``(cx, cy)``, roughly ``size`` px across."""
    draw = {
        "gauge": _glyph_gauge,
        "battery": _glyph_battery,
        "refresh": _glyph_refresh,
        "power": _glyph_power,
    }.get(kind, _glyph_dot)
    draw(canvas, float(cx), float(cy), float(size), colour)


def _pen(size: float) -> int:
    """Stroke width that stays visible down to a 12 px icon."""
    return max(1, int(round(size / 14.0)))


def _glyph_dot(canvas, cx, cy, size, colour) -> None:
    radius = max(1.5, size * 0.17)
    canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                       fill=colour, outline="")


def _glyph_gauge(canvas, cx, cy, size, colour) -> None:
    """A dial: upper semicircular arc with a needle and a pivot."""
    pen = _pen(size)
    radius = size * 0.36
    canvas.create_arc(
        cx - radius, cy - radius, cx + radius, cy + radius,
        start=0, extent=180, style=tk.ARC, outline=colour, width=pen,
    )
    angle = math.radians(55)
    needle = radius * 0.72
    canvas.create_line(
        cx, cy, cx + needle * math.cos(angle), cy - needle * math.sin(angle),
        fill=colour, width=pen,
    )
    pivot = max(1.0, pen * 0.9)
    canvas.create_oval(cx - pivot, cy - pivot, cx + pivot, cy + pivot,
                       fill=colour, outline="")


def _glyph_battery(canvas, cx, cy, size, colour) -> None:
    """A battery outline with a terminal and a partly-filled charge bar."""
    pen = _pen(size)
    body_h = size * 0.38
    body_w = size * 0.56
    body_x2 = cx + body_w / 2.0
    body_x1 = body_x2 - body_w
    top = cy - body_h / 2.0
    bottom = cy + body_h / 2.0

    _rounded_rect(
        canvas, body_x1, top, body_x2, bottom, max(1.0, size * 0.07),
        fill="", outline=colour, width=pen,
    )
    nub_w = max(1.5, size * 0.07)
    nub_h = body_h * 0.44
    canvas.create_rectangle(
        body_x2, cy - nub_h / 2.0, body_x2 + nub_w, cy + nub_h / 2.0,
        fill=colour, outline="",
    )
    inner_left = body_x1 + pen + 1
    inner_right = body_x2 - pen - 1
    bar_right = inner_left + max(0.0, inner_right - inner_left) * 0.62
    if bar_right > inner_left:
        canvas.create_rectangle(
            inner_left, top + pen + 1, bar_right, bottom - pen - 1,
            fill=colour, outline="",
        )


def _glyph_refresh(canvas, cx, cy, size, colour) -> None:
    """A circular arrow: arc plus an arrowhead on its open end."""
    pen = _pen(size)
    radius = size * 0.32
    canvas.create_arc(
        cx - radius, cy - radius, cx + radius, cy + radius,
        start=40, extent=280, style=tk.ARC, outline=colour, width=pen,
    )
    angle = math.radians(40)
    ax = cx + radius * math.cos(angle)
    ay = cy - radius * math.sin(angle)
    head = size * 0.17
    canvas.create_polygon(
        ax + head * 0.7, ay - head,
        ax - head, ay - head * 0.1,
        ax + head * 0.5, ay + head * 0.8,
        fill=colour, outline="",
    )


def _glyph_power(canvas, cx, cy, size, colour) -> None:
    """The power symbol: a broken ring with a vertical bar through the gap."""
    pen = _pen(size)
    radius = size * 0.32
    canvas.create_arc(
        cx - radius, cy - radius, cx + radius, cy + radius,
        start=120, extent=300, style=tk.ARC, outline=colour, width=pen,
    )
    canvas.create_line(cx, cy - radius * 1.15, cx, cy - radius * 0.05,
                       fill=colour, width=pen)


# ---------------------------------------------------------------------------
# Rounded-rectangle painting
# ---------------------------------------------------------------------------

def _rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    *,
    fill: str,
    outline: str,
    width: float = 1,
) -> None:
    """Draw a rounded rectangle as a smoothed polygon.

    tkinter has no arc-cornered rectangle primitive; a smoothed polygon with the
    corner points duplicated is the standard approximation. ``fill=""`` draws an
    outline only, which is how the 1 px border and the accent border are painted.
    """
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if r == 0:
        canvas.create_rectangle(x1, y1, x2, y2, fill=fill, outline=outline,
                                width=width)
        return
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    canvas.create_polygon(
        points, fill=fill, outline=outline, smooth=True, splinesteps=12,
        width=width,
    )


def _corner_inset(distance: float, radius: float) -> float:
    """How far a rounded rectangle's edge is inset ``distance`` below its top.

    Used to keep the accent tint's horizontal strips inside the rounded corners
    instead of painting little square ears over them. Pure, so it is unit-tested.
    """
    if radius <= 0 or distance <= 0:
        return 0.0
    if distance >= radius:
        return 0.0
    remaining = radius - distance
    return radius - math.sqrt(max(0.0, radius * radius - remaining * remaining))


def _accent_tint(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    base: str,
    accent: str,
    *,
    alpha: int = theme.ACTIVE_TINT_ALPHA,
    span: float = theme.ACTIVE_TINT_SPAN,
) -> None:
    """Paint RButton's active background tint.

    ``ActiveBgTopAlpha = 32`` at the very top fading out by 20 % of the height.
    Alpha compositing is not available on a Tk canvas, so the gradient is
    approximated with one horizontal strip per pixel row, each blended against
    the base fill -- at 32/255 maximum it is subtle enough that banding is not
    visible.
    """
    height = max(1.0, y2 - y1)
    rows = max(1, int(round(height * span)))
    for index in range(rows):
        strength = (alpha * (1.0 - index / rows)) / 255.0
        colour = _blend(base, accent, strength)
        y = y1 + 1 + index
        inset = _corner_inset(index + 1.0, radius)
        left = x1 + 1 + inset
        right = x2 - 1 - inset
        if right > left:
            canvas.create_line(left, y, right, y, fill=colour)


def _accent_border(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    accent: str,
    *,
    lighten: float = theme.ACTIVE_BORDER_LIGHTEN,
) -> None:
    """Paint RButton's active border: accent, with a lighter top edge.

    ``ActiveTopLighten = 0.15`` in the spec: the border is the accent colour and
    the top is drawn 15 % lighter, which is the visible part of its "light
    gradient at the top".
    """
    _rounded_rect(canvas, x1, y1, x2, y2, radius, fill="", outline=accent)
    top = _lighten(accent, lighten)
    if x2 - radius > x1 + radius:
        canvas.create_line(x1 + radius, y1, x2 - radius, y1, fill=top)


# ---------------------------------------------------------------------------
# ModeButton: the tile-style option button (G-Helper's table buttons)
# ---------------------------------------------------------------------------

class ModeButton(tk.Canvas):
    """A flat option tile: an icon above a centred caption.

    Stands in for a radio button. G-Helper's performance/charge tables use an
    ``RButton`` with ``TextImageRelation = ImageAboveText`` docked to fill a
    188 x 120 (or ~149 x 120) cell; the *border* carries the selected state,
    which is what makes the window readable at a glance.

    The compact window asks for a 135 x 84 tile with a 20 px glyph, so ``width``,
    ``height``, ``font_px``, ``icon_px`` and ``radius`` are all parameters; the
    defaults reproduce the roomy design-time control.

    ``set_pending`` is the instant-feedback state: it is applied the moment a
    click starts a write and cleared when the write finishes, before the
    firmware report has had a chance to say which option is actually active.
    It is deliberately distinct from ``selected`` -- only the firmware report
    may select a mode.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette: theme.Palette,
        title: str,
        accent: str,
        command: Callable[[], None],
        width: int = 188,
        height: int = 120,
        icon: str = "dot",
        state: str = "normal",
        font_px: int = theme.FONT_PX,
        icon_px: int | None = None,
        radius: int = theme.BUTTON_RADIUS,
    ) -> None:
        self._palette = palette
        self._title = str(title)
        self._accent = str(accent)
        self._command = command
        self._icon_spec = icon
        self._icon = _resolve_icon(icon, self._title)
        self._selected = False
        self._pending = False
        self._enabled = str(state).strip().lower() != "disabled"
        self._hover = False
        self._pressed = False
        self._width = int(width)
        self._height = int(height)
        self._font_px = max(6, int(font_px))
        self._icon_px = int(icon_px) if icon_px else None
        self._radius = max(0, int(radius))

        super().__init__(
            master,
            width=self._width,
            height=self._height,
            highlightthickness=0,
            bd=0,
            takefocus=0,
            bg=palette.form_back,
            cursor="hand2" if self._enabled else "arrow",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    # -- state ------------------------------------------------------------
    @property
    def selected(self) -> bool:
        return self._selected

    @selected.setter
    def selected(self, value: bool) -> None:
        self.set_selected(value)

    @property
    def pending(self) -> bool:
        """Whether a click on this tile is still waiting for its write."""
        return self._pending

    @property
    def title(self) -> str:
        return self._title

    @title.setter
    def title(self, value: str) -> None:
        self.set_title(value)

    @property
    def accent(self) -> str:
        return self._accent

    @accent.setter
    def accent(self, value: str) -> None:
        self.set_accent(value)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_selected(self, selected: bool) -> None:
        """Mark the option as active; only the border/accent changes."""
        selected = bool(selected)
        if selected != self._selected:
            self._selected = selected
            self._redraw()

    def set_pending(self, pending: bool) -> None:
        """Show that a click has been accepted and its write is on the way.

        Drawn as a tinted fill plus an accent-tinted border and a ``watch``
        cursor -- visibly different from both the resting and the selected look,
        so a click never appears to do nothing. A pending tile is always cleared
        by the write's completion callback, success or failure.
        """
        pending = bool(pending) and self._enabled
        if pending == self._pending:
            return
        self._pending = pending
        try:
            self.configure(
                cursor="watch" if pending else ("hand2" if self._enabled else "arrow")
            )
        except Exception:  # noqa: BLE001 - a display-less stand-in may lack configure
            pass
        self._redraw()

    def set_enabled(self, enabled: bool) -> None:
        """Enable/disable; a disabled tile never fires its command."""
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._hover = False
            self._pressed = False
            self._pending = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self._redraw()

    def set_title(self, title: str) -> None:
        title = str(title)
        if title == self._title:
            return
        self._title = title
        if str(self._icon_spec).strip().lower() in ("", "dot", "auto", "default"):
            self._icon = _resolve_icon(self._icon_spec, self._title)
        self._redraw()

    def set_accent(self, accent: str) -> None:
        accent = str(accent)
        if accent != self._accent:
            self._accent = accent
            self._redraw()

    def set_palette(self, palette: theme.Palette) -> None:
        """Restyle for a theme switch (the window normally builds one palette)."""
        self._palette = palette
        self.configure(bg=palette.form_back)
        self._redraw()

    # -- events -----------------------------------------------------------
    def _on_enter(self, _event=None) -> None:
        if self._enabled and not self._hover:
            self._hover = True
            self._redraw()

    def _on_leave(self, _event=None) -> None:
        if self._hover or self._pressed:
            self._hover = False
            self._pressed = False
            self._redraw()

    def _on_press(self, _event=None) -> None:
        if self._enabled and not self._pressed:
            self._pressed = True
            self._redraw()

    def _on_release(self, _event=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if was_pressed:
            self._redraw()
        if was_pressed:
            self._on_click()

    def _on_click(self, _event=None) -> None:
        """Activate the button. Guarded so a disabled tile cannot fire."""
        if not self._enabled or self._command is None:
            return
        try:
            self._command()
        except Exception as exc:  # noqa: BLE001 - a UI callback must not kill Tk
            log.warning("mode button callback failed: %s", exc)

    # -- painting ---------------------------------------------------------
    def _fill_and_border(self) -> tuple[str, str]:
        p = self._palette
        if not self._enabled:
            return p.button_second, p.border_second
        base = p.button_main
        if self._pressed:
            base = _hover_fill(base, p, theme.PRESS_SHIFT)
        elif self._hover:
            base = _hover_fill(base, p, theme.HOVER_SHIFT)
        if self._pending and not self._pressed:
            # A tint of the mode's own accent: enough to read at a glance, not
            # enough to be mistaken for the selected state.
            base = _blend(base, self._accent, 0.12)
        if self._selected:
            border = self._accent
        elif self._pending:
            border = _blend(p.border_main, self._accent, 0.6)
        else:
            border = p.border_main
        return base, border

    def _icon_size(self) -> int:
        """Glyph size: explicit, else the roomy 32 px or a compact scale."""
        if self._icon_px is not None:
            return self._icon_px
        if self._height >= 90:
            return 32
        return max(12, int(round(self._height * 0.24)))

    def _redraw(self) -> None:
        self.delete("all")
        fill, border = self._fill_and_border()
        p = self._palette
        foreground = p.fore_main if self._enabled else p.fore_dim
        highlighted = self._enabled and (self._selected or self._pending)
        icon_colour = self._accent if highlighted else foreground
        w, h = self._width, self._height
        radius = self._radius

        _rounded_rect(self, 1, 1, w - 1, h - 1, radius, fill=fill, outline=border)
        if self._selected and self._enabled:
            _accent_tint(self, 1, 1, w - 1, h - 1, radius, fill, self._accent)
            _accent_border(self, 1, 1, w - 1, h - 1, radius, self._accent)

        # ImageAboveText: glyph in the upper part, caption near the bottom. For a
        # short tile (the 104 x 40 charge row) the same two bands are squeezed
        # rather than letting the icon and caption collide.
        icon_size = self._icon_size()
        if h >= 56:
            icon_cy = h * 0.34
            caption_y = h - max(14.0, h * 0.16)
        else:
            icon_cy = max(icon_size / 2.0 + 1.0, h * 0.30)
            caption_y = h - max(7.0, self._font_px * 0.8) - 1
        _glyph(self, self._icon, w / 2.0, icon_cy, icon_size, icon_colour)
        self.create_text(w / 2.0, caption_y, text=self._title, fill=foreground,
                         font=_font(self._font_px))


# ---------------------------------------------------------------------------
# ActionButton: RButton's ordinary (icon + text) form
# ---------------------------------------------------------------------------

class ActionButton(tk.Canvas):
    """A flat RButton: 5 px radius, 1 px resting border, accent when activated.

    ``secondary`` picks the inset fill (``buttonSecond``) and border
    (``borderSecond``); ``activated`` is RButton's toggled/highlighted state
    (accent gradient border + subtle accent tint), not a click state. Hover and
    press shading are automatic and there is no focus ring.

    ``set_pending`` is the click's instant feedback: an accent-tinted fill and a
    ``watch`` cursor are painted before the write starts and cleared when it
    finishes. The compact window passes ``font_px``, ``icon_px`` and a 3 px
    ``radius`` so the footer/tool rows scale down with the rest of the form.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette: theme.Palette,
        text: str,
        command: Callable[[], None],
        width: int = 163,
        height: int = 40,
        accent: str | None = None,
        secondary: bool = False,
        icon: str | None = None,
        activated: bool = False,
        font_px: int = 12,
        icon_px: int | None = None,
        radius: int = theme.BUTTON_RADIUS,
    ) -> None:
        self._palette = palette
        self._text = str(text)
        self._command = command
        self._width = int(width)
        self._height = int(height)
        self._accent = str(accent) if accent else theme.ACCENT_STANDARD
        self._secondary = bool(secondary)
        self._icon = _resolve_icon(icon, self._text) if icon is not None else None
        self._activated = bool(activated)
        self._pending = False
        self._enabled = True
        self._hover = False
        self._pressed = False
        self._font_px = max(6, int(font_px))
        self._font = _font(self._font_px)
        self._icon_px = int(icon_px) if icon_px else None
        self._radius = max(0, int(radius))

        super().__init__(
            master,
            width=self._width,
            height=self._height,
            highlightthickness=0,
            bd=0,
            takefocus=0,
            bg=palette.form_back,
            cursor="hand2",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    # -- state ------------------------------------------------------------
    @property
    def activated(self) -> bool:
        return self._activated

    @property
    def pending(self) -> bool:
        """Whether a click on this button is still waiting for its write."""
        return self._pending

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def text(self) -> str:
        return self._text

    def set_activated(self, value: bool) -> None:
        value = bool(value)
        if value != self._activated:
            self._activated = value
            self._redraw()

    def set_pending(self, value: bool) -> None:
        """Mark the click as accepted (tinted fill + watch cursor).

        Painted before the write starts and cleared when its completion callback
        runs, so a button that is doing something never looks untouched.
        """
        value = bool(value) and self._enabled
        if value == self._pending:
            return
        self._pending = value
        try:
            self.configure(
                cursor="watch" if value else ("hand2" if self._enabled else "arrow")
            )
        except Exception:  # noqa: BLE001 - a display-less stand-in may lack configure
            pass
        self._redraw()

    def set_enabled(self, value: bool) -> None:
        """Enable/disable; a disabled button never fires its command."""
        value = bool(value)
        if value == self._enabled:
            return
        self._enabled = value
        if not value:
            self._hover = False
            self._pressed = False
            self._pending = False
        self.configure(cursor="hand2" if value else "arrow")
        self._redraw()

    def set_palette(self, palette: theme.Palette) -> None:
        self._palette = palette
        self.configure(bg=palette.form_back)
        self._redraw()

    # -- events -----------------------------------------------------------
    def _on_enter(self, _event=None) -> None:
        if self._enabled and not self._hover:
            self._hover = True
            self._redraw()

    def _on_leave(self, _event=None) -> None:
        if self._hover or self._pressed:
            self._hover = False
            self._pressed = False
            self._redraw()

    def _on_press(self, _event=None) -> None:
        if self._enabled and not self._pressed:
            self._pressed = True
            self._redraw()

    def _on_release(self, _event=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if was_pressed:
            self._redraw()
        if was_pressed:
            self._on_click()

    def _on_click(self, _event=None) -> None:
        if not self._enabled or self._command is None:
            return
        try:
            self._command()
        except Exception as exc:  # noqa: BLE001 - a UI callback must not kill Tk
            log.warning("action button callback failed: %s", exc)

    # -- painting ---------------------------------------------------------
    def _fill_and_border(self) -> tuple[str, str]:
        p = self._palette
        if not self._enabled:
            return p.button_second, p.border_second
        base = p.button_second if self._secondary else p.button_main
        if self._pressed:
            base = _hover_fill(base, p, theme.PRESS_SHIFT)
        elif self._hover:
            base = _hover_fill(base, p, theme.HOVER_SHIFT)
        if self._pending and not self._pressed:
            base = _blend(base, self._accent, 0.12)
        resting = p.border_second if self._secondary else p.border_main
        if self._activated:
            border = self._accent
        elif self._pending:
            border = _blend(resting, self._accent, 0.6)
        else:
            border = resting
        return base, border

    def _icon_size(self) -> int:
        """Glyph size: explicit, else the roomy 32 px or the compact 16 px."""
        if self._icon_px is not None:
            return self._icon_px
        return 32 if self._height >= 44 else 16

    def _redraw(self) -> None:
        self.delete("all")
        fill, border = self._fill_and_border()
        p = self._palette
        foreground = p.fore_main if self._enabled else p.fore_dim
        w, h = self._width, self._height
        radius = self._radius

        _rounded_rect(self, 1, 1, w - 1, h - 1, radius, fill=fill, outline=border)
        if self._activated and self._enabled:
            _accent_tint(self, 1, 1, w - 1, h - 1, radius, fill, self._accent)
            _accent_border(self, 1, 1, w - 1, h - 1, radius, self._accent)

        label = self.create_text(w / 2.0, h / 2.0, text=self._text, fill=foreground,
                                 font=self._font)
        if self._icon:
            icon_colour = self._accent if (self._pending and self._enabled) else foreground
            self._draw_with_icon(label, foreground, icon_colour)

    def _draw_with_icon(self, label: int, colour: str,
                        icon_colour: str | None = None) -> None:
        """Centre the icon+text group, icon before text (ImageBeforeText)."""
        bbox = self.bbox(label)
        if not bbox:
            return
        text_width = bbox[2] - bbox[0]
        w, h = self._width, self._height
        icon_size = self._icon_size()
        gap = 8 if self._icon_px is None else max(3, self._icon_px // 3)
        total = icon_size + gap + text_width
        left = max(2.0, (w - total) / 2.0)
        self.coords(label, left + icon_size + gap + text_width / 2.0, h / 2.0)
        _glyph(self, self._icon, left + icon_size / 2.0, h / 2.0, icon_size,
               icon_colour or colour)


# ---------------------------------------------------------------------------
# Slider: G-Helper's rounded track with an accent fill (no knob border)
# ---------------------------------------------------------------------------

class Slider(tk.Canvas):
    """A rounded slider track filled to ``value`` in the accent colour.

    G-Helper shows the number in the section header, not on the slider, so
    there is no value label here. The track spans the full widget width, the
    knob has no border, and ``command`` is called with no arguments on every
    value change caused by a click or drag (read :meth:`get` inside it). A
    programmatic :meth:`set` deliberately does **not** call ``command`` so
    syncing from firmware cannot echo a write back into the firmware.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette: theme.Palette,
        from_: int,
        to: int,
        value: int,
        command: Callable[[], None],
        width: int = 707,
        height: int = 40,
        step: int = 1,
        accent: str | None = None,
    ) -> None:
        self._palette = palette
        self._from = int(from_)
        self._to = int(to)
        if self._to <= self._from:
            raise ValueError("Slider 'to' must be greater than 'from_'")
        self._step = max(1, int(step))
        self._width = int(width)
        self._height = int(height)
        self._pad = min(theme.SLIDER_TRACK_PAD, max(0, self._width // 2 - 1))
        self._accent = str(accent) if accent else theme.ACCENT_STANDARD
        self._command = command
        self._value = self._clamp(value, self._from, self._to, self._step)
        self._enabled = True
        self._hover = False
        self._dragging = False

        super().__init__(
            master,
            width=self._width,
            height=self._height,
            highlightthickness=0,
            bd=0,
            takefocus=0,
            bg=palette.form_back,
            cursor="hand2",
        )
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    # -- pure maths (unit-tested without a display) ------------------------
    @staticmethod
    def _clamp(value, from_: int, to: int, step: int = 1) -> int:
        """Clamp ``value`` into ``[from_, to]`` and snap it to ``step``."""
        from_ = int(from_)
        to = int(to)
        step = max(1, int(step))
        try:
            number = int(round(float(value)))
        except (TypeError, ValueError):
            number = from_
        number = max(from_, min(to, number))
        offset = number - from_
        snapped = from_ + int(round(offset / step)) * step
        return int(max(from_, min(to, snapped)))

    @staticmethod
    def _x_for_value(value: int, from_: int, to: int, pad: float,
                     width: float) -> float:
        """Pixel x of ``value`` on a track inset by ``pad``."""
        span = max(1, int(to) - int(from_))
        ratio = (int(value) - int(from_)) / span
        return pad + ratio * (width - 2.0 * pad)

    @staticmethod
    def _value_for_x(x: float, from_: int, to: int, step: int, pad: float,
                     width: float) -> int:
        """Value under a pixel x, clamped and snapped."""
        track = max(1.0, width - 2.0 * pad)
        ratio = (float(x) - pad) / track
        ratio = max(0.0, min(1.0, ratio))
        raw = int(from_) + ratio * (int(to) - int(from_))
        return Slider._clamp(raw, from_, to, step)

    def _pointer_value(self, x: float) -> int:
        return self._value_for_x(x, self._from, self._to, self._step,
                                 self._pad, self._width)

    # -- state ------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self._enabled

    def get(self) -> int:
        return self._value

    def set(self, value: int) -> None:
        """Clamp/snap and redraw; does not call ``command``."""
        clamped = self._clamp(value, self._from, self._to, self._step)
        if clamped != self._value:
            self._value = clamped
            self._redraw()

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._hover = False
            self._dragging = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self._redraw()

    def set_palette(self, palette: theme.Palette) -> None:
        self._palette = palette
        self.configure(bg=palette.form_back)
        self._redraw()

    # -- events -----------------------------------------------------------
    def _on_enter(self, _event=None) -> None:
        if self._enabled and not self._hover:
            self._hover = True
            self._redraw()

    def _on_leave(self, _event=None) -> None:
        if self._hover:
            self._hover = False
            self._redraw()

    def _on_press(self, event=None) -> None:
        if not self._enabled:
            return
        self._dragging = True
        self._set_from_pointer(self._event_x(event))

    def _on_drag(self, event=None) -> None:
        if not self._enabled or not self._dragging:
            return
        self._set_from_pointer(self._event_x(event))

    def _on_release(self, _event=None) -> None:
        self._dragging = False

    @staticmethod
    def _event_x(event) -> float:
        return float(getattr(event, "x", 0))

    def _set_from_pointer(self, x: float) -> None:
        """Move to the value under ``x``; emits ``command`` on a real change."""
        if not self._enabled:
            return
        value = self._pointer_value(x)
        if value == self._value:
            return
        self._value = value
        self._redraw()
        self._emit()

    def _emit(self) -> None:
        if self._command is None:
            return
        try:
            self._command()
        except Exception as exc:  # noqa: BLE001 - a UI callback must not kill Tk
            log.warning("slider callback failed: %s", exc)

    # -- painting ---------------------------------------------------------
    def _redraw(self) -> None:
        self.delete("all")
        p = self._palette
        w, h = self._width, self._height
        pad = self._pad
        track_h = theme.SLIDER_TRACK_HEIGHT
        y1 = (h - track_h) / 2.0
        y2 = y1 + track_h
        radius = track_h / 2.0

        track = p.button_second
        if self._enabled:
            filled = self._accent
            knob = (_lighten(self._accent, 0.12)
                    if (self._hover or self._dragging) else self._accent)
        else:
            filled = p.fore_dim
            knob = p.fore_dim

        _rounded_rect(self, pad, y1, w - pad, y2, radius, fill=track, outline=track)
        x = self._x_for_value(self._value, self._from, self._to, pad, w)
        if x > pad + 1:
            # The right end of the fill sits under the knob, so only the left
            # cap needs to be rounded; drawing both is harmless and hidden.
            _rounded_rect(self, pad, y1, x, y2, radius, fill=filled,
                          outline=filled)
        knob_r = theme.SLIDER_KNOB_RADIUS
        self.create_oval(x - knob_r, h / 2.0 - knob_r, x + knob_r,
                         h / 2.0 + knob_r, fill=knob, outline="")


# ---------------------------------------------------------------------------
# PanelHeader: icon + title + right-aligned value (G-Helper's panel*Title)
# ---------------------------------------------------------------------------

class PanelHeader(tk.Frame):
    """A section header laid out at G-Helper's exact header coordinates.

    Standard variant (``panelCPUTitle`` / ``panelGPUTitle``): 787 x 40, 32 x 32
    icon at (8, 0), title left-aligned at (40, 0), value right-aligned in a
    400 x 36 label at (387, 0).

    ``variant="battery"`` (``panelBatteryTitle``): 787 x 44, icon at (8, 3),
    title at x = 43, value 324 x 36 at x = 455.

    The compact 600 x 400 window passes a smaller ``width`` / ``height`` with
    ``icon_px`` and ``font_pt``; the layout then scales from those (icon at
    (6, centred), title after it, value right-aligned with a width proportional
    to the header) instead of using G-Helper's design-time offsets, which only
    fit the 787 px form.
    """

    #: Width at which G-Helper's literal offsets are still correct.
    DESIGN_TIME_WIDTH = 787

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette: theme.Palette,
        title: str,
        width: int = 787,
        height: int = 40,
        variant: str = "standard",
        icon: str = "dot",
        icon_px: int = 32,
        font_pt: int = 9,
    ) -> None:
        variant = str(variant).strip().lower()
        battery = variant == "battery"
        if battery and int(height) == 40 and int(width) == self.DESIGN_TIME_WIDTH:
            height = 44

        super().__init__(
            master,
            width=int(width),
            height=int(height),
            bg=palette.form_back,
            highlightthickness=0,
            bd=0,
        )
        # A header is a fixed-size container; let the children place() freely.
        self.pack_propagate(False)
        self.grid_propagate(False)

        self._palette = palette
        self._title = str(title)
        self._variant = variant
        self._width = int(width)
        self._height = int(height)
        self._icon_px = max(8, int(icon_px))
        self._font = (theme.FONT_FAMILY, max(1, int(font_pt)))
        self._icon = _resolve_icon(icon, self._title)

        if self._width == self.DESIGN_TIME_WIDTH and self._icon_px == 32:
            # The roomy design-time geometry, pinned by the layout spec.
            icon_x = 8
            icon_y = 3 if battery else 0
            title_x = 43 if battery else 40
            value_x = 455 if battery else 387
            value_width = 324 if battery else 400
            value_height = 36
        else:
            # Compact geometry derived from the requested icon size. Everything
            # stays inside the header: 6 px gutter, 8 px icon-to-title gap, and
            # a right-aligned value block at most 38 % of the width.
            pad = 6
            icon_x = pad
            icon_y = max(0, (self._height - self._icon_px) // 2)
            title_x = pad + self._icon_px + 8
            value_width = max(160, min(280, int(self._width * 0.38)))
            value_x = self._width - pad - value_width
            value_height = min(36, self._height)
        # The title label stops where the value label starts, so a long title
        # can never paint over the value.
        title_width = value_x - title_x

        #: Geometry kept as attributes: the spec's coordinates are a contract.
        self.icon_x = icon_x
        self.icon_y = icon_y
        self.title_x = title_x
        self.value_x = value_x
        self.value_width = value_width
        self.title_width = title_width

        self._icon_canvas = tk.Canvas(
            self, width=self._icon_px, height=self._icon_px,
            highlightthickness=0, bd=0, bg=palette.form_back,
        )
        self._icon_canvas.place(x=icon_x, y=icon_y)
        self._draw_icon()

        self._title_label = tk.Label(
            self, text=self._title, bg=palette.form_back, fg=palette.fore_main,
            font=self._font, anchor="w",
        )
        self._title_label.place(x=title_x, y=0, width=title_width,
                                height=self._height)

        self._value_label = tk.Label(
            self, text="", bg=palette.form_back, fg=palette.fore_main,
            font=self._font, anchor="e",
        )
        self._value_label.place(
            x=value_x, y=max(0, (self._height - value_height) // 2),
            width=value_width, height=value_height,
        )

    def _draw_icon(self) -> None:
        """Paint the header glyph at the widget's own icon size."""
        self._icon_canvas.delete("all")
        half = self._icon_px / 2.0
        _glyph(self._icon_canvas, self._icon, half, half, self._icon_px,
               self._palette.fore_main)

    # -- API --------------------------------------------------------------
    @property
    def title(self) -> str:
        return self._title

    @property
    def value(self) -> str:
        return self._value_label.cget("text")

    def set_value(self, text: str) -> None:
        """Set the right-aligned value (temperature, charge config, ...)."""
        self._value_label.configure(text=str(text))

    def set_title(self, title: str) -> None:
        title = str(title)
        if title != self._title:
            self._title = title
            self._title_label.configure(text=title)

    def set_palette(self, palette: theme.Palette) -> None:
        self._palette = palette
        self.configure(bg=palette.form_back)
        self._icon_canvas.configure(bg=palette.form_back)
        self._title_label.configure(bg=palette.form_back, fg=palette.fore_main)
        self._value_label.configure(bg=palette.form_back, fg=palette.fore_main)
        self._draw_icon()


# ---------------------------------------------------------------------------
# Legacy widgets kept because app.py may still import them
# ---------------------------------------------------------------------------

class SectionHeader(tk.Frame):
    """A group heading on a contrasting strip, as G-Helper's header panels are."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        text: str,
        palette: theme.Palette,
    ) -> None:
        super().__init__(master, bg=palette.button_second)
        self._palette = palette
        self._label = tk.Label(
            self,
            text=text,
            bg=palette.button_second,
            fg=palette.fore_main,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self._label.pack(fill="x", padx=theme.BUTTON_PADX, pady=4)

    def set_palette(self, palette: theme.Palette) -> None:
        self._palette = palette
        self.configure(bg=palette.button_second)
        self._label.configure(bg=palette.button_second, fg=palette.fore_main)


class Hint(tk.Label):
    """A subdued hint line."""

    def __init__(self, master: tk.Misc, *, palette: theme.Palette,
                 text: str = "", font_px: int | None = None) -> None:
        super().__init__(
            master,
            text=text,
            bg=palette.form_back,
            fg=palette.fore_dim,
            font=_font(font_px) if font_px else ("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=430,
        )

    def set_palette(self, palette: theme.Palette) -> None:
        self.configure(bg=palette.form_back, fg=palette.fore_dim)

    def set_text(self, text: str) -> None:
        self.configure(text=text)
