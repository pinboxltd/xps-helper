# G-Helper layout port — exact specification

Source of truth: [seerge/g-helper](https://github.com/seerge/g-helper), `app/Settings.Designer.cs`
(the main window is `SettingsForm`), `app/UI/RForm.cs` (design tokens) and
`app/UI/ControlHelper.cs` (theming). Both projects are GPL-3.0, so porting is
compatible; attribution is recorded in `CREDITS.md`.

Everything below is measured from that source, not eyeballed. Numbers are WinForms
device-independent pixels at 100 % DPI; tkinter pixels map 1:1 at default scaling.

## What "copy the layout" means here

G-Helper is for ASUS laptops: Silent/Balanced/Turbo, GPU switching, screen refresh,
keyboard light. This machine is a Dell XPS: four thermal modes, five charge modes,
no GPU switch, no fan control. The **structure, geometry, styling and proportions
are copied**, and our controls are slotted into the same slots.

## Why the window is 574 tall and not 2075

G-Helper's designer canvas is 849 × 2075, but its form is `AutoSize =
GrowAndShrink` and it sets `Visible = false` on every panel the machine does not
support (`panelGPU.Visible = gpuExists`, `panelMatrix`, `panelScreen`,
`panelPeripherals`, …). The real window is therefore only as tall as the sections
that apply. Porting the canvas height produced a window that filled 82 % of a
1019 px work area — the mistake this document's first revision made.

We do the same thing G-Helper does for the rest: advanced settings live in a
separate **Extra** window (`Extra.cs` in G-Helper), opened from a button, so the
main window stays compact.

## Global

| Property | Value |
|---|---|
| Client size | **849 × 574** |
| Form padding | **11** on every side |
| Panel width | **827** (849 − 2 × 11), at x = 11 |
| Panel gap | **0** — docked flush; separation comes from internal padding |
| Background | `form_back` `#1c1c1c` |
| Text | `fore_main` `#f0f0f0` |
| Body / title font | Segoe UI 9 pt (≈12 px) |
| Small font | Segoe UI 7.125 pt (≈9.5 px) |

Panel stack (827 wide, at x = 11, flush):

| # | Panel | y | Height | Padding (L,T,R,B) |
|---|---|---|---|---|
| 1 | `panelPerformance` | 11 | 208 | 20, 20, 20, 20 |
| 2 | `panelCharge` | 219 | 144 | 20, 16, 20, 16 |
| 3 | `panelBattery` | 363 | 112 | 20, 12, 20, 12 |
| 4 | `panelFooter` | 475 | 88 | 20, 10, 20, 20 |

11 + 208 + 144 + 112 + 88 + 11 = **574**. Verified on real Tk: client 849 × 574
and every panel at the y above.

## Window placement

G-Helper does not centre its window; it docks it beside the notification area.
From `Program.SettingsToggle` and `SettingsForm_Resize`:

```
Left = screen.WorkingArea.Right - 10 - Width
Top  = IsTaskbarTop() ? screen.WorkingArea.Top + 10
                      : screen.WorkingArea.Bottom - 10 - Height
```

10 px from the right edge and 10 px above the working-area bottom (the work area
already excludes the taskbar). A top-docked taskbar moves the tray to the top edge
and the window flips there too. The work area comes from `SPI_GETWORKAREA`; off
Windows, or if the query fails, the full primary screen is used. Placement is
recomputed on every show, so the window returns to the corner after being hidden to
the tray.

Verified here: work area 1707 × 1019, window geometry `849x574+848+435` — 10 px
right gap, 10 px bottom gap.

## Section header

- container **787 × 40** at (20, 20)
- icon **32 × 32** at (8, 0)
- title label at **(40, 0)**, Segoe UI 9, left-aligned
- right-hand value label at **(387, 0)**, **400 × 36**, right-aligned

Battery variant: container **787 × 44** at (20, 12), icon at (8, 3), title at
**(43, 0)**, value at **(455, 0)** size **324 × 36**.

## Panel 1 — Performance Mode

Mirrors G-Helper's `panelPerformance` / `tablePerf`:

- header 787 × 40 at (20, 20), title "Performance Mode", right value = hottest
  readable temperature (`CPU 80 °C`) or `—`
- table **787 × 128** at (20, 60), **4 equal columns**
- each button **188 × 120**, margin 4, caption under the icon, at x = 24/221/418/615

| Button | Caption | Accent |
|---|---|---|
| 1 | Balanced | `#3aaeef` |
| 2 | Cool | `#22c1c3` |
| 3 | Quiet | `#06b48a` |
| 4 | Ultra | `#ff2020` |

## Panel 2 — Charge Mode

G-Helper's `panelGPU` slot, compacted to one row:

- header 787 × 40 at (20, 16), title "Charge Mode", right value = active
  configuration (`Custom 50–90 %`)
- table **787 × 72** at (20, 56), **5 equal columns**
- each button **149 × 64** at x = 24/182/340/497/654, y = 60

| Button | Caption | Accent |
|---|---|---|
| 1 | Standard | `#3aaeef` |
| 2 | Express | `#ff2020` |
| 3 | Primarily AC | `#06b48a` |
| 4 | Adaptive | `#a8a8a8` |
| 5 | Custom | `#ff8000` |

## Panel 3 — Battery Charge Limit

Mirrors `panelBattery`, one row:

- battery-variant header 787 × 44 at (20, 12), title "Battery Charge Limit", right
  value = `85% · on AC · health 90.4%`
- stop slider **707 × 36** at (20, 56) — the charge limit; commits once on drag
  release, not per pixel
- "100 %" button **73 × 32** at (728, 58)
- start threshold for Dell's Custom mode: compact **73 × 18** button at (728, 92),
  captioned `Start NN %`, disabled outside Custom; it steps by 5 (wrapping when the
  next step would break Dell's `stop − start ≥ 5`)

G-Helper has a single slider because its limit is one number; Dell's Custom mode
needs two, hence the small stepper rather than a second 707 px slider.

## Panel 4 — Footer

Mirrors `panelFooter` / `tableButtons`:

- table **787 × 58** at (20, 10), **4 equal columns**, buttons **196 × 48**, y = 15
- shared hint/status strip **787 × 20** at (20, 68): mode descriptions and the
  transient message line

| Button | Caption |
|---|---|
| 1 | Reset to default |
| 2 | Apply saved |
| 3 | Extra… |
| 4 | Quit |

## Extra window (G-Helper's `Extra` form)

Client **849 × 520**, same palette, same panel/header language, opened from the
footer's "Extra…" button; a single reusable `Toplevel` that is deiconified and
focused rather than recreated, hidden when closed, and hidden with the main window.

| Panel | y | Height | Contents |
|---|---|---|---|
| `panelExtraStartup` | 11 | 168 | header 787 × 40 at (20, 20); "Start with Windows" checkbox 216 × 50 at (20, 76); "Reapply on power change" 240 × 50 at (250, 76) |
| `panelExtraDiagnostics` | 179 | 168 | header 787 × 40 at (20, 20); four **180 × 40** buttons at x = 20/222/424/626, y = 76: Doctor, Diagnose WMI, BIOS pwd, Check for updates |
| `panelExtraAbout` | 347 | 162 | version label 195 × 40 at (20, 20), Segoe UI 9; the full privilege/helper state line 787 × 60 at (20, 72) |

11 + 168 + 168 + 162 + 11 = 520.

## Button rendering (`RButton`)

From `app/UI/RButton.cs`:

- flat, **border radius 5 px**
- background `buttonMain` `#2e2e2e`; secondary `buttonSecond` `#242424`
- text `foreMain` `#f0f0f0`
- resting border `borderMain` `#373737`, 1 px
- **active border**: the control's accent, with a light gradient at the top
  (`ActiveTopLighten = 0.15`), and a subtle accent tint fading out by 20 % of the
  height (`ActiveBgTopAlpha = 32`)
- hover shifts the fill 4 %, press 8 %; focus cues hidden; no bevels

G-Helper's 32 px PNG artwork is **not** copied; the icons are our own vector glyphs
at the same size and placement.

## Behaviour that must not regress

- thermal buttons apply **and verify**; selection follows the firmware's own report,
  and a failed write reverts
- charge selection changes only after a verified write; failure reverts
- the periodic thermal re-read (~1 minute)
- async/busy handling and the `_refresh_in_flight` lifecycle
- capability gating, and the privileged-helper write path
- honest wording: "stored and read back", never "applied" or any performance claim
- tray menu, update check, elevation banner
