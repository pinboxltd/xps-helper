# G-Helper layout port — exact specification

Source of truth: [seerge/g-helper](https://github.com/seerge/g-helper), `app/Settings.Designer.cs`
(the main window is `SettingsForm`), `app/UI/RForm.cs` (design tokens) and
`app/UI/ControlHelper.cs` (theming). Both projects are GPL-3.0, so porting is
compatible; attribution is recorded in `CREDITS.md`.

Everything below is extracted from that source, not eyeballed. Numbers are WinForms
device-independent pixels at 100 % DPI; tkinter pixels map 1:1 at the default
scaling.

## What "copy the layout" means here

G-Helper is for ASUS laptops: Silent/Balanced/Turbo modes, GPU switching, screen
refresh, keyboard light. This machine is a Dell XPS: four thermal modes, five charge
modes, no GPU switch, no fan control. So the **structure, geometry, styling and
proportions are copied exactly**, and our own controls are slotted into the same
slots. Nothing invented beyond that mapping.

## Global

| Property | Value |
|---|---|
| Client size | **849 × 836** (G-Helper is 849 wide; height trimmed to our content) |
| Form padding | **11** on every side |
| Panel width | **827** (849 − 2 × 11), at x = 11 |
| Panel gap | **0** — panels are docked flush; separation comes from internal padding |
| Background | `form_back` `#1c1c1c` |
| Text | `fore_main` `#f0f0f0` |
| Body font | Segoe UI 9 pt (≈12 px) |
| Title font | Segoe UI 9 pt |
| Button font (mode) | Segoe UI 9 pt, image above text |
| Small font (version, footer buttons) | Segoe UI 7.125 pt (≈9.5 px) |

Panels are stacked top-down, each 827 wide, in this order and height:

| # | Panel | y | Height | Internal padding (L,T,R,B) |
|---|---|---|---|---|
| 1 | `panelPerformance` | 11 | 208 | 20, 20, 20, 20 |
| 2 | `panelCharge` | 219 | 208 | 20, 20, 20, 20 |
| 3 | `panelBattery` | 427 | 160 | 20, 15, 20, 0 |
| 4 | `panelStartup` | 587 | 50 | 20, 0, 20, 0 |
| 5 | `panelOptions` | 637 | 50 | 20, 0, 20, 0 |
| 6 | `panelVersion` | 687 | 50 | 20, 5, 24, 5 |
| 7 | `panelFooter` | 737 | 88 | 20, 10, 20, 20 |

11 (top) + 208 + 208 + 160 + 50 + 50 + 50 + 88 + 11 (bottom) = **836**.

Verified on real Tk: client 849 × 836 and every panel at exactly the y above.

## Window placement

G-Helper does not centre its window; it docks it beside the notification area.
From Program.SettingsToggle and SettingsForm_Resize:

`
Left = screen.WorkingArea.Right - 10 - Width
Top  = IsTaskbarTop() ? screen.WorkingArea.Top + 10
                      : screen.WorkingArea.Bottom - 10 - Height
`

So: **10 px from the right edge, 10 px above the working-area bottom** (the work
area already excludes the taskbar, so this is 10 px above the taskbar). A top-docked
taskbar moves the tray to the top edge, and the window flips there too.

The working area comes from SPI_GETWORKAREA; off Windows, or if the query fails,
the full primary screen is used. Placement is recomputed on every show, not only at
launch, so the window returns to the corner after being hidden to the tray.

## Section header (used by panels 1, 2, 3)

G-Helper's `panelCPUTitle` / `panelGPUTitle` / `panelBatteryTitle`:

- container **787 × 40** at (20, 20) — i.e. panel padding 20, full inner width
- icon **32 × 32** at (8, 0)
- title label at **(40, 0)**, Segoe UI 9, left-aligned, vertical centre
- right-hand value label at **(387, 0)**, size **400 × 36**, **right-aligned**
  (this is where G-Helper prints "CPU Fan / CPU temp")

Battery section differs slightly: header container 787 × 44, icon at (8, 3),
title label at **(43, 0)**, value label at **(455, 0)** size **324 × 36**.

## Panel 1 — Performance Mode (thermal modes)

Mirrors G-Helper's `panelPerformance` / `tablePerf`:

- table: **787 × 128** at (20, 60), `Dock = Top`
- **4 equal columns** (`ColumnStyles` 25 % each), row height **128**
- each button: **188 × 120**, margin **4**, `Dock = Fill`, `TextImageRelation =
  ImageAboveText` (icon above the caption)

| Button | Caption | Accent |
|---|---|---|
| 1 | Balanced | `#3aaeef` (`ACCENT_STANDARD`) |
| 2 | Cool | `#22c1c3` |
| 3 | Quiet | `#06b48a` (`ACCENT_ECO`) |
| 4 | Ultra | `#ff2020` (`ACCENT_TURBO`) |

Header title: **"Performance Mode"**. Header right value: the hottest readable
temperature, e.g. `CPU 80 °C`, or `—` when no sensor source is available.

## Panel 2 — Charge Mode

Same geometry as panel 1 (this is G-Helper's `panelGPU` slot):

- table 787 × 128 at (20, 60), **5 equal columns** (20 % each), row height 128
- each button **≈149 × 120** (787/5 − 8 margin), icon above caption

| Button | Caption | Accent |
|---|---|---|
| 1 | Standard | `#3aaeef` |
| 2 | Express | `#ff2020` |
| 3 | Primarily AC | `#06b48a` |
| 4 | Adaptive | `#a8a8a8` (`ACCENT_GRAY`) |
| 5 | Custom | `#ff8000` (`ACCENT_CUSTOM`) |

Header title: **"Charge Mode"**. Header right value: current configuration, e.g.
`Custom 50–90 %`.

## Panel 3 — Battery Charge Limit

Mirrors `panelBattery`:

- header: 787 × 44 (see above), title **"Battery Charge Limit"**, right value shows
  the active configuration
- stop-limit slider: **707 × 40** at (20, 60)
- "100 %" button: **73 × 36** at (728, 62) — sets Standard/100 %, as G-Helper's
  `buttonBatteryFull`
- start-limit slider: **707 × 40** at (20, 104), enabled only in Custom mode
  (G-Helper has a single slider because its limit is one number; Dell's Custom mode
  needs a start and a stop, so the second row reuses the same geometry one row down)

## Panel 4 — Startup row

G-Helper's own panelStartup, which this window now mirrors:

- container 827 × 50, padding (20, 0, 20, 0)
- "Start with Windows" checkbox at (20, 0), **216 × 50** (G-Helper's checkStartup
  geometry)
- "Reapply on power change" checkbox at (250, 0), **240 × 50**

## Panel 5 — Options row

Carries the privilege/helper state and the message line:

- privilege label at (20, 0), 787 × 26
- message / error line at (20, 26), 787 × 24, severity-coloured

## Panel 6 — Version row

Mirrors panelVersion, which docks small buttons on the right:

- version label at (20, 5), **195 × 40**, Segoe UI 9, e.g. 0.9.0
- four right-docked buttons, **140 × 40**, y = 5, at inner x = **215, 359, 503, 647**:
  Doctor, Diagnose, BIOS pwd, Updates

G-Helper docks up to three (Energy Saver / OLED Saver / ArmouryCrate); the slot is
the same, the count differs because we have diagnostics to expose.

## Panel 7 — Footer

Mirrors panelFooter / 	ableButtons:

- table **787 × 58** at (20, 10), 3 equal columns (33.33 %), buttons **≈254 × 48**,
  margin 4
- hint strip at (20, 68), 787 × 20 (G-Helper leaves that 20 px empty; it carries the
  mode description here)

| Button | Caption |
|---|---|
| 1 | Reset to default |
| 2 | Apply saved |
| 3 | Quit |

## Button rendering (`RButton`)

From `app/UI/RButton.cs`:

- flat, **border radius 5 px**
- background `buttonMain` `#2e2e2e`; secondary controls `buttonSecond` `#242424`
- text `foreMain` `#f0f0f0`
- resting border: `borderMain` `#373737`, 1 px
- **active border**: the control's accent colour, drawn with a light gradient at the
  top (`ActiveTopLighten = 0.15`); the fill also gets a subtle accent tint from the
  top (`ActiveBgTopAlpha = 32`, fading out by 20 % of the height)
- hover shifts the background 4 % toward light/dark; press 8 %
- focus cues are hidden; no bevels, ever

## Slider (`app/UI/Slider.cs`)

Rounded track spanning the full width, filled to the current value in the accent
colour, no knob border, value shown in the section header (G-Helper shows the number
in `labelBattery`).

## Behaviour that must not regress

The layout port must keep everything the review just fixed working:

- thermal buttons apply **and verify** the mode; read-back failure reverts selection
- charge buttons select, then apply; Custom enables the threshold sliders; failure
  reverts to the firmware state
- the periodic thermal re-read still runs (~1 minute)
- async/busy handling, `_refresh_in_flight` lifecycle, error messages
- capability-driven enable/disable
- tray menu, update check, elevation/helper status line
- the privilege line reports the real write path
- honest wording: "stored and read back", never "applied"/"performance improved"
