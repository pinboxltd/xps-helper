# G-Helper layout port — exact specification

Source of truth: [seerge/g-helper](https://github.com/seerge/g-helper), `app/Settings.Designer.cs`
(the main window is `SettingsForm`), `app/UI/RForm.cs` (design tokens),
`app/UI/RButton.cs` (button rendering) and `app/UI/ControlHelper.cs` (theming). Both
projects are GPL-3.0, so porting is compatible; attribution is in `CREDITS.md`.

Numbers are WinForms device-independent pixels at 100 % DPI; tkinter pixels map 1:1
at default scaling. All coordinates below are **client coordinates** (relative to the
window), which is what the tests assert.

## What "copy the layout" means here

G-Helper is for ASUS laptops: Silent/Balanced/Turbo, GPU switching, screen refresh,
keyboard light. This machine is a Dell XPS: four thermal modes, five charge modes,
no GPU switch, no fan control. The **structure, styling and proportions are copied**,
and our controls sit in the same slots.

## Sizing

G-Helper's designer canvas is 849 × 2075, but its form is
`AutoSize = GrowAndShrink` and it hides every panel the machine does not support
(`panelGPU.Visible = gpuExists`, …), so the real window is only as tall as the
sections that apply. Copying the canvas height produced a 849 × 574 window that was
**half the screen** on this display — the mistake this document now corrects.

This machine is a 3840 × 2400 panel at 225 % scaling: 1707 × 1067 logical. The
window is therefore sized for a compact utility, not for G-Helper's full feature
set:

| Property | Value |
|---|---|
| Client size | **600 × 400** (1350 × 900 physical) |
| Form padding | **10** |
| Panel width | **580** (600 − 2 × 10), at x = 10 |
| Panel gap | 0 — docked flush |
| Background / text | `form_back` `#1c1c1c` / `fore_main` `#f0f0f0` |
| Title font | 8 pt |
| Caption font | 9 px (≈7 pt) |
| Small text | 9 px (≈6.5 pt) |
| Icon sizes | 20 px in mode cards, 12 px in footer/action buttons |
| Button radius | 3 px (5 px scaled down) |

Panel stack (580 wide at x = 10, flush):

| # | Panel | y | Height |
|---|---|---|---|
| 1 | `panelPerformance` | 10 | 140 |
| 2 | `panelCharge` | 150 | 96 |
| 3 | `panelBattery` | 246 | 76 |
| 4 | `panelFooter` | 322 | 68 |

10 + 140 + 96 + 76 + 68 + 10 = **400**.

## Window placement

G-Helper docks its window beside the notification area rather than centring it
(`Program.SettingsToggle` / `SettingsForm_Resize`):

```
Left = screen.WorkingArea.Right - 10 - Width
Top  = IsTaskbarTop() ? screen.WorkingArea.Top + 10
                      : screen.WorkingArea.Bottom - 10 - Height
```

The working area comes from `SPI_GETWORKAREA` (so the taskbar is already excluded);
off Windows, or if the query fails, the full primary screen is used. Placement is
recomputed on every show, so the window returns to the corner after being hidden to
the tray and follows a moved taskbar.

Verified on this machine: work area 1707 × 1019, geometry `600x400+1097+609`.

## Panel 1 — Performance Mode (10, 10, 580, 140)

- header `(20, 20, 560, 28)`: 20 px icon, title "Performance Mode", right value =
  hottest readable temperature
- four mode cards **135 × 84** at y = 54, x = 20 / 150 / 280 / 410

| Card | Caption | Accent |
|---|---|---|
| 1 | Balanced | `#3aaeef` |
| 2 | Cool | `#22c1c3` |
| 3 | Quiet | `#06b48a` |
| 4 | Ultra | `#ff2020` |

## Panel 2 — Charge Mode (10, 150, 580, 96)

- header `(20, 158, 560, 26)`: title "Charge Mode", right value = active
  configuration
- five buttons **104 × 40** at y = 190, x = 20 / 128 / 236 / 344 / 452

| Button | Caption | Accent |
|---|---|---|
| 1 | Standard | `#3aaeef` |
| 2 | Express | `#ff2020` |
| 3 | Primarily AC | `#06b48a` |
| 4 | Adaptive | `#a8a8a8` |
| 5 | Custom | `#ff8000` |

## Panel 3 — Battery Charge Limit (10, 246, 580, 76)

- header `(20, 252, 560, 28)`: title "Battery Charge Limit", right value =
  `85% · on AC · health 90.4%`
- stop slider **380 × 22** at `(20, 284)` — commits once on drag release
- "100 %" button **52 × 20** at `(408, 286)`
- Custom start stepper **52 × 14** at `(408, 304)`, disabled outside Custom, steps
  by 5 and wraps rather than breaking Dell's `stop − start ≥ 5`

## Panel 4 — Footer (10, 322, 580, 68)

- four buttons **136 × 30** at y = 330, x = 20 / 161 / 302 / 443:
  **Reset to default**, **Apply saved**, **Extra…**, **Quit**
- message strip `(20, 366, 560, 18)`: mode description, click feedback
  ("Applying Quiet…"), errors

## Extra window (G-Helper's `Extra` form)

Client **600 × 420**, same language, opened from the footer's "Extra…" button; one
reusable `Toplevel` (reopening focuses it, closing hides it, it hides with the main
window).

| Panel | y | Height | Contents |
|---|---|---|---|
| startup | 10 | 110 | header; "Start with Windows" checkbox `(20, 54, 260, 34)`, "Reapply on power change" `(290, 54, 290, 34)` |
| diagnostics | 120 | 150 | header; four **134 × 36** buttons at x = 20 / 162 / 304 / 446, y = 76: Doctor, Diagnose WMI, BIOS pwd, Check for updates |
| about | 270 | 140 | version label `(20, 314, 195, 28)`; privilege/helper line `(20, 346, 560, 56)` |

## Button rendering (`RButton`)

- flat, **3 px radius** at this size
- fill `buttonMain` `#2e2e2e` (`buttonSecond` `#242424` when secondary)
- text `foreMain` `#f0f0f0`
- resting border `borderMain` `#373737`
- **active**: accent border with the top edge lightened 15 %, plus a fading accent
  tint over the top 20 % of the height
- **pending** (a click in flight, not yet confirmed): accent-tinted fill, accent
  border and glyph, `watch` cursor — deliberately distinct from the confirmed
  selected state, and cleared on success or failure
- hover shifts the fill 4 %, press 8 %; no focus ring, no bevels

G-Helper's 32 px PNG artwork is not copied; the icons are our own vector glyphs at
the same size and placement.

## Responsiveness contract

- warm `service.status()` is cache-only (~1 ms); the one-time capability probe runs
  off the UI thread and never on the poll path
- poll interval minimum 12 s; thermal mode re-read every 5 polls (~60 s)
- every click paints its pending state and message **before** any work starts
- writes queue; polls pause while a write is in flight and can never take the write
  slot
- no console windows: the privileged task runs `pythonw.exe`, and every subprocess
  uses the hidden-window flags

## Behaviour that must not regress

- thermal buttons apply and verify; selection follows the firmware's report, and a
  failed write reverts
- charge selection changes only after a verified write; failure reverts
- capability gating and the privileged-helper write path
- honest wording: "stored and read back", never "applied" or a performance claim
- tray menu, update check, elevation banner
