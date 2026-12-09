"""Tests for the G-Helper-style widget layer.

The rendering rules are in ``docs/ghelper-layout-spec.md`` (extracted from
G-Helper's ``RButton.cs`` / ``RForm.cs``), and this module pins both the API the
window depends on and the parts of the rendering that are actually checkable.

Two kinds of test live here, deliberately separated:

* **pure tests** (no Tk root): colour maths, value clamping/stepping, geometry
  maths, icon selection, the disabled-callback guards, and the API signatures.
  These run on every CI machine, display or not.
* **display tests**: real ``tk.Canvas`` widgets, skipped with ``pytest.skip``
  when ``tk.Tk()`` cannot be created (``ubuntu-latest`` CI has no display). They
  assert the selected/hover/pressed/disabled look and the exact header geometry.

The disabled-callback tests build instances with ``__new__`` and stub the two
Tk calls (``configure``/``_redraw``). That is not a fake Tk root -- no widget is
created -- and it lets the "disabled means no callback" rule be enforced
everywhere instead of only on a desktop.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path

import pytest

from xpshelper.gui import theme, widgets

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _bare(cls, **attributes):
    """An instance carrying only ``attributes``, bypassing Tk widget creation."""
    obj = cls.__new__(cls)
    for name, value in attributes.items():
        setattr(obj, name, value)
    return obj


def _clickable(cls, **attributes):
    """A Tk-free instance whose ``configure``/``_redraw`` calls are stubbed."""
    obj = _bare(cls, **attributes)
    obj._redraw = lambda: None
    obj.configure = lambda **_kwargs: None
    return obj


@pytest.fixture(scope="session")
def tk_root():
    """A withdrawn real Tk root, or a session-wide skip when there is no display.

    One root is shared by every rendering test: the widgets are created as its
    children and never packed, so they stay invisible. Creating and destroying a
    root per test is needlessly slow and, on a Tcl install that is missing parts
    of its library, can make individual tests fail to initialise Tk; a single
    root either works (all rendering tests run) or does not (all skip).
    """
    try:
        root = tk.Tk()
    except (tk.TclError, RuntimeError) as exc:  # no display / no Tcl library
        pytest.skip(f"no display available for Tk widgets: {exc}")
    root.withdraw()
    try:
        yield root
    finally:
        try:
            root.destroy()
        except tk.TclError:  # pragma: no cover - already torn down
            pass


def _items(widget, kind: str) -> list[int]:
    return [item for item in widget.find_all() if widget.type(item) == kind]


def _polygon_fills(widget) -> list[str]:
    return [widget.itemcget(item, "fill") for item in _items(widget, "polygon")]


def _outlines(widget) -> list[str]:
    return [
        widget.itemcget(item, "outline")
        for item in widget.find_all()
        if widget.type(item) in ("polygon", "rectangle", "oval")
    ]


# ---------------------------------------------------------------------------
# Colour maths (pure)
# ---------------------------------------------------------------------------
def test_hex_to_rgb_parses_a_colour():
    assert widgets._hex_to_rgb("#3aaeef") == (0x3A, 0xAE, 0xEF)
    assert widgets._hex_to_rgb("3aaEEF") == (0x3A, 0xAE, 0xEF)


@pytest.mark.parametrize("bad", ["#fff", "nonsense", ""])
def test_hex_to_rgb_rejects_junk(bad):
    with pytest.raises(ValueError):
        widgets._hex_to_rgb(bad)


def test_blend_interpolates_and_clamps():
    assert widgets._blend("#000000", "#ffffff", 0.0) == "#000000"
    assert widgets._blend("#000000", "#ffffff", 0.5) == "#808080"
    assert widgets._blend("#000000", "#ffffff", 1.0) == "#ffffff"
    # Out-of-range amounts are clamped rather than raising.
    assert widgets._blend("#000000", "#ffffff", -2.0) == "#000000"
    assert widgets._blend("#000000", "#ffffff", 2.0) == "#ffffff"


def test_lighten_and_darken():
    assert widgets._lighten("#000000", 0.15) == "#262626"
    assert widgets._darken("#ffffff", 0.08) == "#ebebeb"
    assert widgets._lighten("#ff2020", 0.0) == "#ff2020"


def test_hover_shift_lightens_dark_themes_and_darkens_light_themes():
    """G-Helper shifts 4 % "toward light/dark", not always toward light."""
    dark = widgets._hover_fill(theme.DARK.button_main, theme.DARK, theme.HOVER_SHIFT)
    light = widgets._hover_fill(theme.LIGHT.button_main, theme.LIGHT, theme.HOVER_SHIFT)
    assert dark == "#363636"
    assert light == "#f5f5f5"
    assert widgets._hover_fill(theme.DARK.button_main, theme.DARK, theme.PRESS_SHIFT) == "#3f3f3f"


def test_contrast_on_picks_legible_text():
    assert widgets._contrast_on("#1c1c1c") == "#ffffff"
    assert widgets._contrast_on("#ffffff") == "#101010"
    assert widgets._contrast_on("#a8a8a8") == "#101010"
    assert widgets._contrast_on("#ff2020") == "#ffffff"
    assert widgets._contrast_on("not-a-colour") == "#ffffff"


def test_corner_inset_follows_the_arc():
    assert widgets._corner_inset(0, 5) == 0
    assert widgets._corner_inset(5, 5) == 0
    assert widgets._corner_inset(10, 5) == 0
    assert widgets._corner_inset(2.5, 5) == pytest.approx(5 - (25 - 6.25) ** 0.5)


def test_rounded_rect_and_contrast_helpers_are_kept():
    """They are part of the widget layer's existing surface."""
    assert callable(widgets._rounded_rect)
    assert callable(widgets._contrast_on)


# ---------------------------------------------------------------------------
# Slider maths (pure)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value,expected",
    [
        (0, 0),
        (100, 100),
        (150, 100),
        (-25, 0),
        (53, 55),   # nearest multiple of 5
        (57, 55),
        (58, 60),
        (99, 100),  # snapped then clamped, never outside [from_, to]
    ],
)
def test_slider_clamps_and_snaps(value, expected):
    assert widgets.Slider._clamp(value, 0, 100, 5) == expected


def test_slider_clamp_step_one_is_identity():
    for value in range(0, 101, 7):
        assert widgets.Slider._clamp(value, 0, 100, 1) == value


def test_slider_clamp_handles_unusable_values():
    assert widgets.Slider._clamp(None, 60, 100, 5) == 60
    assert widgets.Slider._clamp("junk", 60, 100, 5) == 60
    # A zero/negative step must not divide by zero.
    assert widgets.Slider._clamp(52, 50, 100, 0) == 52


def test_slider_x_for_value_hits_the_track_ends():
    assert widgets.Slider._x_for_value(0, 0, 100, 10, 707) == pytest.approx(10)
    assert widgets.Slider._x_for_value(100, 0, 100, 10, 707) == pytest.approx(697)


def test_slider_value_and_x_round_trip():
    for value in (0, 25, 50, 75, 100):
        x = widgets.Slider._x_for_value(value, 0, 100, 10, 707)
        assert widgets.Slider._value_for_x(x, 0, 100, 1, 10, 707) == value


def test_slider_pointer_beyond_the_track_clamps():
    assert widgets.Slider._value_for_x(-500, 0, 100, 1, 10, 707) == 0
    assert widgets.Slider._value_for_x(5000, 0, 100, 1, 10, 707) == 100


def test_slider_pointer_respects_a_non_zero_minimum():
    slider = _bare(
        widgets.Slider, _from=50, _to=100, _step=5, _pad=10, _width=707,
    )
    assert slider._pointer_value(10) == 50
    assert slider._pointer_value(697) == 100
    assert slider._pointer_value(353) == 75


# ---------------------------------------------------------------------------
# Icons (pure)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "title,expected",
    [
        ("Balanced", "gauge"),
        ("Cool", "gauge"),
        ("Quiet", "gauge"),
        ("Ultra", "gauge"),
        ("Performance Mode", "gauge"),
        ("Standard", "battery"),
        ("Express", "battery"),
        ("Primarily AC", "battery"),
        ("Adaptive", "battery"),
        ("Custom", "battery"),
        ("Battery Charge Limit", "battery"),
        ("Charge Mode", "battery"),
        ("Check for updates", "refresh"),
        ("Refresh", "refresh"),
        ("Quit", "power"),
        ("Reset to default", "dot"),
        ("", "dot"),
    ],
)
def test_icon_is_inferred_from_the_caption(title, expected):
    assert widgets._icon_for_title(title) == expected


@pytest.mark.parametrize("glyph", widgets.GLYPHS)
def test_every_glyph_token_is_accepted(glyph):
    assert widgets._resolve_icon(glyph, "") == glyph


def test_explicit_icon_tokens_win_over_the_caption():
    assert widgets._resolve_icon("battery", "Balanced") == "battery"
    assert widgets._resolve_icon("gauge", "Battery Charge Limit") == "gauge"
    assert widgets._resolve_icon("refresh", "") == "refresh"
    assert widgets._resolve_icon("power", "") == "power"


def test_icon_aliases_are_understood():
    assert widgets._resolve_icon("charge") == "battery"
    assert widgets._resolve_icon("speedometer") == "gauge"
    assert widgets._resolve_icon("update") == "refresh"
    assert widgets._resolve_icon("exit") == "power"


def test_dot_is_the_inferring_default():
    """The documented default still picks the right glyph from the caption."""
    assert widgets._resolve_icon("dot", "Balanced") == "gauge"
    assert widgets._resolve_icon(None, "Battery Charge Limit") == "battery"
    assert widgets._resolve_icon("auto", "Quiet") == "gauge"
    assert widgets._resolve_icon("dot", "Something else") == "dot"
    assert widgets._resolve_icon(None, "") == "dot"


def test_an_unknown_icon_degrades_to_dot_instead_of_raising():
    assert widgets._resolve_icon("no-such-icon", "Balanced") == "dot"
    assert widgets._resolve_icon(12345, "") == "dot"


# ---------------------------------------------------------------------------
# Disabled behaviour (pure: Tk calls stubbed, no root created)
# ---------------------------------------------------------------------------
def test_mode_button_disabled_never_calls_back():
    calls: list[int] = []
    button = _clickable(
        widgets.ModeButton, _enabled=False, _command=lambda: calls.append(1),
        _pressed=False,
    )
    button._on_click()
    button._on_release()
    assert calls == []


def test_mode_button_enabled_calls_back_once_per_click():
    calls: list[int] = []
    button = _clickable(
        widgets.ModeButton, _enabled=True, _command=lambda: calls.append(1),
    )
    button._on_click()
    assert calls == [1]


def test_mode_button_set_enabled_clears_hover_and_press():
    calls: list[int] = []
    button = _clickable(
        widgets.ModeButton, _enabled=True, _command=lambda: calls.append(1),
        _hover=True, _pressed=True,
    )
    button.set_enabled(False)
    assert button.enabled is False
    assert button._hover is False
    assert button._pressed is False
    button._on_click()
    assert calls == []


def test_action_button_disabled_never_calls_back():
    calls: list[int] = []
    button = _clickable(
        widgets.ActionButton, _enabled=False, _command=lambda: calls.append(1),
    )
    button._on_click()
    assert calls == []


def test_slider_disabled_ignores_the_pointer():
    calls: list[int] = []
    slider = _bare(
        widgets.Slider, _enabled=False, _value=50, _from=0, _to=100, _step=1,
        _pad=10, _width=707, _command=lambda: calls.append(1),
    )
    slider._redraw = lambda: None
    slider._set_from_pointer(690)
    assert slider._value == 50
    assert calls == []


def test_slider_pointer_emits_once_per_actual_change():
    calls: list[int] = []
    slider = _bare(
        widgets.Slider, _enabled=True, _value=0, _from=0, _to=100, _step=1,
        _pad=10, _width=707, _command=lambda: calls.append(1),
    )
    slider._redraw = lambda: None
    slider._set_from_pointer(697)
    assert slider._value == 100
    assert calls == [1]
    slider._set_from_pointer(697)  # same position, same value: no second emit
    assert calls == [1]


# ---------------------------------------------------------------------------
# API contract (pure: introspection only)
# ---------------------------------------------------------------------------
def _parameters(func) -> dict[str, inspect.Parameter]:
    return dict(inspect.signature(func).parameters)


def _assert_keyword_only(params, names) -> None:
    for name in names:
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name


def test_mode_button_signature_matches_the_contract():
    params = _parameters(widgets.ModeButton.__init__)
    assert list(params) == [
        "self", "master", "palette", "title", "accent", "command",
        "width", "height", "icon", "state", "font_px", "icon_px", "radius",
    ]
    _assert_keyword_only(params, list(params)[2:])
    # The defaults stay G-Helper's roomy design-time control; the compact window
    # passes 135 x 84 (plus font/icon/radius) explicitly instead.
    assert params["width"].default == 188
    assert params["height"].default == 120
    assert params["icon"].default == "dot"
    assert params["state"].default == "normal"
    assert params["command"].default is inspect.Parameter.empty
    assert params["font_px"].default == theme.FONT_PX
    assert params["icon_px"].default is None
    assert params["radius"].default == theme.BUTTON_RADIUS


def test_action_button_signature_matches_the_contract():
    params = _parameters(widgets.ActionButton.__init__)
    assert list(params) == [
        "self", "master", "palette", "text", "command", "width", "height",
        "accent", "secondary", "icon", "activated", "font_px", "icon_px",
        "radius",
    ]
    _assert_keyword_only(params, list(params)[2:])
    assert params["width"].default == 163
    assert params["height"].default == 40
    assert params["accent"].default is None
    assert params["secondary"].default is False
    assert params["icon"].default is None
    assert params["activated"].default is False
    assert params["font_px"].default == 12
    assert params["icon_px"].default is None
    assert params["radius"].default == theme.BUTTON_RADIUS


def test_slider_signature_matches_the_contract():
    params = _parameters(widgets.Slider.__init__)
    assert list(params) == [
        "self", "master", "palette", "from_", "to", "value", "command",
        "width", "height", "step", "accent",
    ]
    _assert_keyword_only(params, list(params)[2:])
    assert params["width"].default == 707
    assert params["height"].default == 40
    assert params["step"].default == 1
    assert params["accent"].default is None


def test_panel_header_signature_matches_the_contract():
    params = _parameters(widgets.PanelHeader.__init__)
    assert list(params) == [
        "self", "master", "palette", "title", "width", "height", "variant",
        "icon", "icon_px", "font_pt",
    ]
    _assert_keyword_only(params, list(params)[2:])
    assert params["width"].default == 787
    assert params["height"].default == 40
    assert params["variant"].default == "standard"
    assert params["icon"].default == "dot"
    assert params["icon_px"].default == 32
    assert params["font_pt"].default == 9


@pytest.mark.parametrize(
    "cls,name",
    [
        (widgets.ModeButton, "set_selected"),
        (widgets.ModeButton, "set_enabled"),
        (widgets.ModeButton, "set_pending"),
        (widgets.ActionButton, "set_activated"),
        (widgets.ActionButton, "set_enabled"),
        (widgets.ActionButton, "set_pending"),
        (widgets.Slider, "get"),
        (widgets.Slider, "set"),
        (widgets.Slider, "set_enabled"),
        (widgets.PanelHeader, "set_value"),
    ],
)
def test_contract_methods_exist(cls, name):
    method = getattr(cls, name)
    assert callable(method)


def test_mode_button_documented_attributes_exist():
    assert isinstance(widgets.ModeButton.selected, property)
    assert isinstance(widgets.ModeButton.title, property)
    assert isinstance(widgets.ModeButton.accent, property)


def test_widgets_are_the_expected_tk_subclasses():
    assert issubclass(widgets.ModeButton, tk.Canvas)
    assert issubclass(widgets.ActionButton, tk.Canvas)
    assert issubclass(widgets.Slider, tk.Canvas)
    assert issubclass(widgets.PanelHeader, tk.Frame)
    # Kept for app.py compatibility.
    assert issubclass(widgets.SectionHeader, tk.Frame)
    assert issubclass(widgets.Hint, tk.Label)


def test_theme_state_constants_match_the_spec():
    assert theme.BUTTON_RADIUS == 5
    assert theme.BUTTON_RADIUS_COMPACT == 3
    assert theme.HOVER_SHIFT == 0.04
    assert theme.PRESS_SHIFT == 0.08
    assert theme.ACTIVE_BORDER_LIGHTEN == 0.15
    assert theme.ACTIVE_TINT_ALPHA == 32
    assert theme.ACTIVE_TINT_SPAN == 0.20


def test_compact_typography_constants_are_the_scaled_sizes():
    """The 600 x 400 form scales the type down with the controls."""
    assert theme.TITLE_FONT_PT == 8
    assert theme.CAPTION_FONT_PX == 9      # 7 pt at 96 DPI
    assert theme.SMALL_FONT_PX == 9        # 6.5 pt at 96 DPI
    assert theme.HEADER_ICON_PX == 20
    assert theme.MODE_ICON_PX == 20
    assert theme.ACTION_ICON_PX == 12


def test_widget_module_has_no_import_time_tk_root():
    """Importing the widget layer must stay display-free (it must not fake a root)."""
    code = (
        "import tkinter, xpshelper.gui.widgets as w;"
        "assert tkinter._default_root is None, 'a Tk root was created at import';"
        "assert callable(w._contrast_on) and callable(w._rounded_rect)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        env={**os.environ, "PYTHONPATH": "src"},
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Rendering (display-dependent: skipped without a Tk root)
# ---------------------------------------------------------------------------
def test_mode_button_geometry_and_icon_above_caption(tk_root):
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Balanced",
        accent=theme.ACCENT_STANDARD,
        command=lambda: None,
    )
    assert int(button.cget("width")) == 188
    assert int(button.cget("height")) == 120
    assert button.cget("takefocus") == "0", "G-Helper hides focus cues"
    assert button.cget("highlightthickness") == "0"
    assert button.title == "Balanced"
    assert button.accent == theme.ACCENT_STANDARD
    assert button.selected is False

    # A gauge glyph, not a dot: the caption implies it.
    assert _items(button, "arc")
    captions = _items(button, "text")
    assert len(captions) == 1
    assert button.itemcget(captions[0], "text") == "Balanced"
    caption_box = button.bbox(captions[0])
    assert caption_box[1] > 60, "the caption must sit below the 32 px icon"


def test_mode_button_selected_draws_accent_border_and_tint(tk_root):
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Ultra",
        accent=theme.ACCENT_TURBO,
        command=lambda: None,
    )
    assert theme.ACCENT_TURBO not in _outlines(button)

    button.set_selected(True)

    assert button.selected is True
    assert theme.ACCENT_TURBO in _outlines(button), "the active border is the accent"
    # The fill stays buttonMain (the tint is drawn on top of it, subtly).
    assert _polygon_fills(button)[0] == theme.DARK.button_main
    tint_rows = [
        item for item in _items(button, "line") if button.bbox(item)[1] <= 24
    ]
    assert len(tint_rows) >= 15, "the top 20 % accent tint is missing"
    tint_fills = {button.itemcget(item, "fill") for item in tint_rows}
    assert theme.ACCENT_TURBO not in tint_fills, "the tint must be subtle, not solid"


def test_mode_button_hover_and_press_shift_the_fill(tk_root):
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Quiet",
        accent=theme.ACCENT_ECO,
        command=lambda: None,
    )
    resting = _polygon_fills(button)[0]

    button._on_enter()
    hovered = _polygon_fills(button)[0]
    assert hovered == widgets._hover_fill(resting, theme.DARK, theme.HOVER_SHIFT)

    button._on_press()
    pressed = _polygon_fills(button)[0]
    assert pressed == widgets._hover_fill(resting, theme.DARK, theme.PRESS_SHIFT)

    button._on_leave()
    assert _polygon_fills(button)[0] == resting


def test_mode_button_disabled_dims_the_caption_and_ignores_clicks(tk_root):
    calls: list[int] = []
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Cool",
        accent=theme.ACCENT_STANDARD,
        command=lambda: calls.append(1),
    )
    button.set_enabled(False)

    assert button.enabled is False
    assert button.cget("cursor") == "arrow"
    captions = _items(button, "text")
    assert button.itemcget(captions[0], "fill") == theme.DARK.fore_dim
    button._on_click()
    assert calls == []

    button.set_enabled(True)
    assert button.cget("cursor") == "hand2"
    button._on_click()
    assert calls == [1]


def test_mode_button_constructor_state_disabled(tk_root):
    calls: list[int] = []
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Quiet",
        accent=theme.ACCENT_ECO,
        command=lambda: calls.append(1),
        state="disabled",
    )
    assert button.enabled is False
    button._on_click()
    assert calls == []


def test_action_button_rests_flat_with_the_resting_border(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Check for updates",
        command=lambda: None,
    )
    assert int(button.cget("width")) == 163
    assert int(button.cget("height")) == 40
    assert button.cget("takefocus") == "0", "G-Helper hides focus cues"
    assert _polygon_fills(button)[0] == theme.DARK.button_main
    assert theme.DARK.border_main in _outlines(button)
    assert not _items(button, "arc"), "no icon requested, so no glyph"


def test_action_button_activated_draws_the_accent_border_and_tint(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Apply",
        command=lambda: None,
        accent=theme.ACCENT_CUSTOM,
    )
    button.set_activated(True)

    assert button.activated is True
    assert theme.ACCENT_CUSTOM in _outlines(button)
    assert _polygon_fills(button)[0] == theme.DARK.button_main
    assert len(_items(button, "line")) >= 5


def test_action_button_secondary_uses_the_inset_fill(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Doctor report",
        command=lambda: None,
        secondary=True,
    )
    assert _polygon_fills(button)[0] == theme.DARK.button_second
    assert theme.DARK.border_second in _outlines(button)


def test_action_button_draws_its_icon_before_the_text(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Refresh",
        command=lambda: None,
        width=254,
        height=48,
        icon="refresh",
    )
    texts = _items(button, "text")
    arcs = _items(button, "arc")
    assert len(texts) == 1 and arcs, "a refresh icon must be drawn"
    icon_box = button.bbox(arcs[0])
    text_box = button.bbox(texts[0])
    assert icon_box[2] <= text_box[0], "the icon must be left of the caption"


def test_action_button_disabled_dims_and_ignores_clicks(tk_root):
    calls: list[int] = []
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Quit",
        command=lambda: calls.append(1),
    )
    button.set_enabled(False)

    assert button.enabled is False
    texts = _items(button, "text")
    assert button.itemcget(texts[0], "fill") == theme.DARK.fore_dim
    assert button.cget("cursor") == "arrow"
    button._on_click()
    assert calls == []
    assert button.activated is False


def test_slider_set_clamps_and_get_returns_an_int(tk_root):
    slider = widgets.Slider(
        tk_root,
        palette=theme.DARK,
        from_=50,
        to=100,
        value=60,
        command=lambda: None,
        step=5,
    )
    assert slider.get() == 60
    assert slider.cget("takefocus") == "0", "G-Helper hides focus cues"
    slider.set(120)
    assert slider.get() == 100
    slider.set(10)
    assert slider.get() == 50
    slider.set(52)
    assert slider.get() == 50, "values snap to the step"
    assert isinstance(slider.get(), int)


def test_slider_drag_emits_the_command(tk_root):
    seen: list[int] = []
    slider = widgets.Slider(
        tk_root,
        palette=theme.DARK,
        from_=0,
        to=100,
        value=50,
        command=lambda: seen.append(slider.get()),
    )

    slider._set_from_pointer(697)  # the far right of the 707 px track
    assert slider.get() == 100
    assert seen == [100]

    slider._set_from_pointer(slider._x_for_value(0, 0, 100, 10, 707))
    assert slider.get() == 0
    assert seen == [100, 0]


def test_slider_set_does_not_echo_the_command(tk_root):
    seen: list[int] = []
    slider = widgets.Slider(
        tk_root,
        palette=theme.DARK,
        from_=0,
        to=100,
        value=50,
        command=lambda: seen.append(slider.get()),
    )
    slider.set(80)  # programmatic sync must not look like a user change
    assert slider.get() == 80
    assert seen == []


def test_slider_disabled_dims_and_ignores_the_pointer(tk_root):
    seen: list[int] = []
    slider = widgets.Slider(
        tk_root,
        palette=theme.DARK,
        from_=0,
        to=100,
        value=50,
        command=lambda: seen.append(slider.get()),
    )
    slider.set_enabled(False)

    assert slider.enabled is False
    assert slider.cget("cursor") == "arrow"
    slider._set_from_pointer(697)
    assert slider.get() == 50
    assert seen == []
    fills = {slider.itemcget(item, "fill") for item in slider.find_all()}
    assert theme.DARK.fore_dim in fills, "a disabled slider is drawn dimmed"

    slider.set_enabled(True)
    slider._set_from_pointer(697)
    assert seen == [100]


def test_panel_header_standard_geometry(tk_root):
    header = widgets.PanelHeader(
        tk_root, palette=theme.DARK, title="Performance Mode"
    )
    assert int(header.cget("width")) == 787
    assert int(header.cget("height")) == 40
    assert (header.icon_x, header.icon_y) == (8, 0)
    assert header.title_x == 40
    assert header.value_x == 387
    assert header.value_width == 400
    assert header._title_label.place_info()["x"] == "40"
    assert header._value_label.place_info()["x"] == "387"
    assert header._value_label.place_info()["width"] == "400"
    assert header._title_label.cget("anchor") == "w"
    assert header._value_label.cget("anchor") == "e"
    # "Performance Mode" implies a gauge, not a dot.
    assert _items(header._icon_canvas, "arc")


def test_panel_header_battery_variant_geometry(tk_root):
    header = widgets.PanelHeader(
        tk_root,
        palette=theme.DARK,
        title="Battery Charge Limit",
        variant="battery",
    )
    assert int(header.cget("height")) == 44
    assert (header.icon_x, header.icon_y) == (8, 3)
    assert header.title_x == 43
    assert header.value_x == 455
    assert header.value_width == 324
    assert header._title_label.place_info()["x"] == "43"
    assert header._value_label.place_info()["x"] == "455"
    assert header._value_label.place_info()["width"] == "324"


def test_panel_header_set_value_updates_the_right_label(tk_root):
    header = widgets.PanelHeader(
        tk_root, palette=theme.DARK, title="Battery Charge Limit", variant="battery"
    )
    assert header.value == ""
    header.set_value("Custom 50-90 %")
    assert header.value == "Custom 50-90 %"
    assert header._value_label.cget("text") == "Custom 50-90 %"
    header.set_value("")
    assert header.value == ""


# ---------------------------------------------------------------------------
# The compact 600 x 400 control sizes
# ---------------------------------------------------------------------------
def test_compact_mode_button_is_135x84_with_a_20px_icon(tk_root):
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Balanced",
        accent=theme.ACCENT_STANDARD,
        command=lambda: None,
        width=135,
        height=84,
        icon_px=theme.MODE_ICON_PX,
        font_px=theme.CAPTION_FONT_PX,
        radius=theme.BUTTON_RADIUS_COMPACT,
    )
    assert int(button.cget("width")) == 135
    assert int(button.cget("height")) == 84

    captions = _items(button, "text")
    assert len(captions) == 1
    caption_box = button.bbox(captions[0])
    assert caption_box[1] > 40, "the caption sits under the 20 px icon"
    assert caption_box[3] <= 84

    arcs = _items(button, "arc")
    assert arcs, "a gauge glyph is drawn"
    icon_box = button.bbox(arcs[0])
    assert 12 <= icon_box[2] - icon_box[0] <= 26
    assert icon_box[3] < caption_box[1], "the icon is above the caption"

    # The compact radius is the scaled-down 3 px, not the 5 px roomy one.
    top_left = button.find_all()[0]
    points = button.coords(top_left)
    assert abs(points[0] - 4) < 1.5  # x1 + radius


def test_mode_button_pending_look_is_visible_and_clears(tk_root):
    calls: list[int] = []
    button = widgets.ModeButton(
        tk_root,
        palette=theme.DARK,
        title="Quiet",
        accent=theme.ACCENT_ECO,
        command=lambda: calls.append(1),
        width=135,
        height=84,
        icon_px=theme.MODE_ICON_PX,
        font_px=theme.CAPTION_FONT_PX,
        radius=theme.BUTTON_RADIUS_COMPACT,
    )
    resting_border = theme.DARK.border_main
    assert resting_border in _outlines(button)
    assert button.pending is False

    button.set_pending(True)

    assert button.pending is True
    assert button.cget("cursor") == "watch"
    expected_border = widgets._blend(resting_border, theme.ACCENT_ECO, 0.6)
    assert expected_border in _outlines(button), "pending changes the border at once"
    # The glyph is drawn in the accent while pending, so the change is obvious.
    assert theme.ACCENT_ECO in [
        button.itemcget(item, "outline")
        for item in _items(button, "arc")
    ]
    # It must not masquerade as a firmware-confirmed selection.
    assert button.selected is False

    button.set_pending(False)
    assert button.pending is False
    assert button.cget("cursor") == "hand2"
    assert resting_border in _outlines(button)
    assert calls == []  # set_pending is not a click


def test_disabling_a_button_clears_its_pending_state(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Apply saved",
        command=lambda: None,
        width=136,
        height=30,
        font_px=theme.CAPTION_FONT_PX,
        radius=theme.BUTTON_RADIUS_COMPACT,
    )
    button.set_pending(True)
    assert button.pending is True
    button.set_enabled(False)
    assert button.pending is False
    assert button.cget("cursor") == "arrow"


def test_compact_action_button_pending_tints_fill_and_border(tk_root):
    button = widgets.ActionButton(
        tk_root,
        palette=theme.DARK,
        text="Apply saved",
        command=lambda: None,
        width=136,
        height=30,
        icon="refresh",
        font_px=theme.CAPTION_FONT_PX,
        icon_px=theme.ACTION_ICON_PX,
        radius=theme.BUTTON_RADIUS_COMPACT,
    )
    assert int(button.cget("width")) == 136
    assert int(button.cget("height")) == 30

    resting = _polygon_fills(button)[0]
    assert resting == theme.DARK.button_main

    button.set_pending(True)
    pending_fill = _polygon_fills(button)[0]
    assert pending_fill == widgets._blend(
        theme.DARK.button_main, theme.ACCENT_STANDARD, 0.12
    )
    assert widgets._blend(
        theme.DARK.border_main, theme.ACCENT_STANDARD, 0.6
    ) in _outlines(button)
    assert button.cget("cursor") == "watch"

    button.set_pending(False)
    assert _polygon_fills(button)[0] == resting


def test_compact_panel_header_scales_its_offsets(tk_root):
    header = widgets.PanelHeader(
        tk_root,
        palette=theme.DARK,
        title="Performance Mode",
        width=560,
        height=28,
        icon="gauge",
        icon_px=theme.HEADER_ICON_PX,
        font_pt=theme.TITLE_FONT_PT,
    )
    assert int(header.cget("width")) == 560
    assert int(header.cget("height")) == 28
    assert (header.icon_x, header.icon_y) == (6, 4)
    assert header.title_x == 34
    # The value block is right-aligned inside the 560 px header.
    assert header.value_x + header.value_width == 560 - 6
    assert header._value_label.place_info()["x"] == str(header.value_x)
    assert header._value_label.cget("anchor") == "e"
    assert header._title_label.cget("anchor") == "w"
    # The icon is the compact 20 px glyph, not the 32 px one.
    assert int(header._icon_canvas.cget("width")) == theme.HEADER_ICON_PX
    assert int(header._icon_canvas.cget("height")) == theme.HEADER_ICON_PX
    assert _items(header._icon_canvas, "arc")
