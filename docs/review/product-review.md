# XPS Helper 0.7.4 — Product Review vs Dell Command | Power Manager

Reviewer: product-review (independent review team)
Date: 2026-12-07
Repo: `C:\Users\Stark-Laptop\Desktop\XPS-Helper`, HEAD `f8f952bd` (= tag `v0.7.4`), worktree clean
Target: Dell XPS 13 7390 2-in-1, BIOS 1.35.0, Windows 11

**Method / constraints.** This was a read-only review: source, docs, git objects, read-only CLI
(`--version`, `--help`, `status`, `capabilities`, `doctor`, `thermal` read) and one unattended GUI
launch. No charge or thermal setting was changed by this reviewer, and no heavy CPU load was run.
The shipped `dist\xps-helper.exe` could not be executed in this session (its manifest requires
administrator rights and no UAC prompt is available), so packaged-app claims rely on the spec,
the CI smoke test, and binary inspection. During the review window another agent was exercising
the privileged helper; the helper's single-serialisation design was confirmed by the team lead and
by the source: `run_via_helper` uses one fixed request file and a 180 s wait
(`src/xpshelper/privileged.py:184-195`, `:513-587`). The GUI was launched **once**, without
clicking any control; findings about control behaviour are from source and a programmatic widget
state dump. Screenshot: `docs/review/screenshots/gui-source-unelevated.png`.

---

## Verdict

**Partial — a credible battery-charge/settings utility, not yet a credible replacement for Dell
Command | Power Manager, and not yet trustworthy enough for the user's complaint to be answered
with "yes".**

What is genuinely good and distinguishes the project:

- Battery charge control is real, uses Dell's own firmware interface (no Dell software needed), and
  the direct write path is verified by read-back on real hardware. The token set and the
  Custom start/stop rules match Dell's.
- Thermal-mode *transport* is reverse-engineered correctly and works through Dell's own ACPI-WMI
  interface; the 0.7.4 wording about unproven effect is the most honest text in the repo.
- A single self-contained exe, a real CLI/JSON interface, capability probing, and a doctor report
  are features Dell's app does not offer.
- Several past failure modes are now genuinely guarded (see §5), and the 0.7.1/0.7.2 version
  misreporting is verifiably fixed in the git tags.

What stops it being a Dell replacement:

1. **Three of Dell's five product areas are absent** (alerts/notifications, battery
   health/extended battery care, advanced charge scheduling), and system information is thin.
2. **The no-prompt privileged path is not concurrency-safe and can show a false 180 s failure
   while the firmware write actually happened** — the single worst trust failure mode for a tool
   that changes firmware settings.
3. **The helper charge path does not read the firmware back**, contradicting the repo's central
   safety promise; a silently declined write is reported as "applied".
4. **The repo still ships the disproven "Quiet caps CPU power / ~11 W" claim** even though the
   0.7.4 changelog says it was removed. That is the same failure mode the user describes, now
   repeated inside the "correction" release.
5. **First-run diagnostics contradict each other** (`capabilities` says thermal writes are not
   implemented; `doctor` says the thermal mode cannot be changed on this model while also saying
   the interface is present and used; the GUI disables charge controls that would work through
   the installed helper).

The product is closer to "a promising G-Helper-style experimental tool with excellent charge
control" than to "Dell Power Manager replacement".

---

## 1. Feature parity with Dell Command | Power Manager

Dell's UI areas used for comparison: Thermal Management (modes + descriptions), Battery Charge
Settings (Standard / ExpressCharge / Primarily AC Use / Adaptive / Custom), Battery
Health / Extended Battery Care, Alerts/Notifications, System Information.

| Dell feature | Dell behaviour / UI | XPS Helper 0.7.4 | Evidence | Parity |
|---|---|---|---|---|
| Thermal modes | Four modes, selectable; each with a description. Dell's own copy says the mode adjusts **processor and fan** behaviour, and explicitly acknowledges **reduced performance** for Cool and Quiet | Works through Dell's ACPI-WMI USTT interface (`thermal` command + GUI "Thermal mode" row); descriptions say firmware accepts the mode but **no reproducible CPU-throughput difference was measured**, fan behaviour unreadable | `src/xpshelper/cli.py:413-485`; `src/xpshelper/thermal.py:163-201`; `src/xpshelper/gui/app.py:208-236`, `:635-683` | **Partial.** Control parity, but effect unproven on this chassis; no fan/noise/temperature feedback, so the user cannot tell it worked. Dell's UI makes a positive claim; this app says "unconfirmed" |
| Thermal settings UI | Tab/panel with mode list and per-mode description | One row of four buttons + one hint line; hint describes the active mode | `gui/app.py:208-236`; `:653-672` | **Partial** (form present, much less information and no fan/thermal detail) |
| Battery charge settings | Standard, ExpressCharge, Primarily AC Use, Adaptive, Custom start-stop | All five modes, CLI + GUI, firmware write verified by read-back on the direct path; custom thresholds validated with Dell's 50-95/55-100/≥5 gap rules | `src/xpshelper/model.py:145-243`; `src/xpshelper/service.py:391-444`, `:523-544`; `src/xpshelper/gui/app.py:238-292`, `:941-985` | **Yes** (strongest area) |
| Battery health / extended battery care | Health %, design vs full capacity, cycle count, battery-health care/extension guidance | Health is computed only if WMI supplies design capacity; **on this machine `design_capacity_mwh` was null, so health was absent** despite the README claiming it. No cycle count, no health report, no "extended battery care" feature | Elevated `status --json`: `"health_percent": null, "design_capacity_mwh": null`; `src/xpshelper/backends/wmi.py:192-202`; `README.md:347` claims ✅ | **No / partial** |
| Advanced charge scheduling (Dell "Advanced Charge", peak shift, extended battery care) | Weekday/weekend schedules, "Primarily AC Use" style long-term care | Capability probe advertises `advanced schedule: yes` (AdvBatteryChargeCfg is present) but **there is no read or write path for it in any CLI command or GUI control** | `src/xpshelper/backends/wmi_bios.py:731-733`; only other uses are `cli.py:724` and cctk/linux backend capability flags; no UI | **No** — capability advertised, feature absent |
| Alerts / notifications | Configurable alerts (battery health, thermal, etc.) | No alert settings at all. Only ad-hoc tray notifications after a charge change | `gui/tray.py:130-136`; no settings model for alerts (`service.py:38-52`) | **No** |
| System information | Model, service tag, BIOS, battery details, etc. | `doctor`/`status` show model, BIOS, OS, battery, backends; **no service tag**, no consolidated system-info view | `doctor.py:80-110` (platform block); `cli.py:58-127` | **Partial** |
| Install footprint | Dell service + UI, persistent background component, **no UAC prompt to open** | One exe, no service, no Dell software; **UAC prompt on every launch** (manifest) or a scheduled-task helper for source installs | `packaging/xpshelper_onefile.spec:93-107`; `README.md:395-411`; binary contains `requireAdministrator` | **Different trade-off**, arguably worse for a frequently-opened settings app |
| Scripting/automation | None | Full CLI + JSON, exit codes, mock backend, Linux sysfs backend | `cli.py` (commands table), `README.md:483-518` | **Better than Dell** |

Menu/CLI mapping (what a user actually gets):

- GUI: Thermal mode buttons (4), Charge buttons (5), Custom start/stop spinboxes + Apply,
  Refresh, Doctor report, Diagnose WMI, Apply saved, Check for updates, BIOS password field,
  two persist/re-apply checkboxes, status panel, tray menu.
- CLI: `status`, `thermal`, `profile`, `charge`, `update`, `sensors`, `doctor`, `capabilities`,
  `diagnose-wmi`, `settings`, `apply`, `gui`, `helper`, `privileged-run`
  (`src/xpshelper/cli.py:795-940`).
- There is no CLI or GUI command for alerts, battery health report, advanced charge schedule,
  service tag, or fan control. CLI `profile` is an extra path for the `ThermalManagement` BIOS
  attribute; it is not needed on this model (and prints misleading wattage text — see §2).

**Bottom line for parity:** the two features the user is most likely to compare against Dell
(thermal mode and charge limit) exist; the surrounding Dell product (health, alerts, advanced
charge, richer thermal feedback) does not. On the target model the thermal feature is also
unverifiable in daily use, which is why it "does not feel like it works".

---

## 2. Honesty of claims

### 2.1 The disproven numbers are still shipped (the 0.7.4 "correction" is incomplete)

The v0.7.4 changelog says:

> "The claim that Quiet 'limits sustained CPU power' came from the DPTF proxy and did not survive
> this test; **it is gone**, along with the wattage figures removed earlier." — `CHANGELOG.md:67-72`

It is not gone. Every remaining occurrence of the disproven numbers/claims found by grepping the
whole repo (excluding git objects, `build/`, `dist/`, `.venv`, `__pycache__`):

| file:line | text | reachable? |
|---|---|---|
| `src/xpshelper/model.py:127-128` | Quiet: "Fans run slower and **CPU power is capped (~11 W on XPS 13)**" | Yes — `ThermalProfile.description`; shown by `profile`/GUI paths on models that expose `ThermalManagement`; not shown on the target model |
| `src/xpshelper/model.py:129` | Cool: "…**also with a CPU power cap**" | same |
| `src/xpshelper/model.py:130-131` | UltraPerformance: "**Removes the CPU power cap** for sustained performance" | same |
| `src/xpshelper/model.py:135-141` | `caps_cpu_power` docstring: "Quiet and Cool hold **PL1 around 11 W with ~18 W boost**" | drives the two user-visible strings below |
| `src/xpshelper/cli.py:69-71` | `xps-helper status` appends "  **(CPU power capped)**" for Quiet/Cool | user-visible on any machine where a profile is readable |
| `src/xpshelper/cli.py:238-239` | `xps-helper profile quiet` prints "Note: this profile **caps sustained CPU power (~11 W on XPS 13)**." | user-visible |
| `README.md:14` | example `status` output: "Thermal profile : Quiet  **(CPU power capped)**" | front page of the repo |
| `README.md:364` | "**Quiet/Cool is the supported way to cap power**, where the firmware offers it." | front page |
| `CREDITS.md:114-117` | ArchWiki 9370 page cited as source of "the **~11 W CPU power cap** under Quiet/Cool" | credits |
| `CHANGELOG.md:484-502` | v0.4.0 section quoting "11W (18W boost)" as ArchWiki fact | historical section, explicitly framed as reported figures, but never marked superseded in place |
| `CHANGELOG.md:153-192` | v0.6.4 section asserting "**Quiet limits sustained CPU power** … So the modes are real." | historical; later contradicted by v0.7.4 |
| `src/xpshelper/thermal.py:148-162` | long comment still sells the 11 W/18 W ArchWiki figures and says "the UI says so"; the actual `THERMAL_MODE_DETAILS` no longer contain them | source-level doc rot; not directly printed |
| `src/xpshelper/gui/app.py:653-659` | `_set_thermal_detail` docstring: "what it does and what **it costs in watts**. The wattages are reported figures…" — the function no longer shows watts | source-level doc rot; not printed |

The important point: **the app's own code comments and the changelog say the numbers were removed,
while `model.py` still declares Quiet/Cool as power caps and `cli.py` prints the 11 W figure.**
An honest release would have deleted `caps_cpu_power`, the "CPU power capped" suffix, the 11 W
note, the README examples, and the CREDITS sentence. None of those are fixed in v0.7.4.

### 2.2 The new "no effect" claim is itself under-evidenced

v0.7.4 replaced the old overclaim with an underclaim, but the benchmark behind it is weak:

- `scripts/mode_benchmark.py` times a **single-thread, ~6 s** fixed workload per mode
  (`calibrate()` targets 6.0 s; `scripts/mode_benchmark.py:36-43`), after 3 s settle and 8 s
  cooldown. Its docstring claims this is "long enough for a sustained power limit to matter
  rather than the initial boost" (`:12-15`).
- Intel's PL2/boost window on 8th-gen U-series is ~28 s; a 6 s run is entirely inside the boost
  window, and a single thread may not reach a package-level PL1 at all. A real 11 W vs 15 W PL1
  difference could therefore be invisible in this test.
- Dell's own UI copy says Cool/Quiet adjust **processor** speed (with reduced performance
  acknowledged), not only fans.

So "no measurable throughput difference in a 6 s single-thread run" is a legitimate *observation*
but not a **disproof** of a package power limit. The UI wording ("unconfirmed", "no reproducible
difference") is defensible; the changelog's "nothing measurable changes in CPU performance"
(`CHANGELOG.md:59-65`) is stronger than the evidence. This matters because the user's distrust is
about claims outrunning evidence — in v0.7.4 the direction reversed but the habit did not.

### 2.3 User-visible self-contradictions

| Where | Contradiction | Evidence |
|---|---|---|
| `xps-helper capabilities` vs `doctor` vs `thermal` | `capabilities` prints "(what Dell Power Manager uses; **XPS Helper does not write it yet**)"; `doctor` also has a docstring saying writes are "not yet enabled", yet the same `doctor` report says XPS Helper "**reads and writes it directly**" and `xps-helper thermal Quiet` works | `src/xpshelper/cli.py:736-739`; `src/xpshelper/doctor.py:516-524` (`:523` "writes are not yet enabled"), `:563-570`; verified live: `thermal` read returned Ultra/available modes, and v0.3.0 CHANGELOG documents verified writes |
| `doctor` thermal sections | Report says "This BIOS does not list ThermalManagement … so **thermal profiles cannot be changed on this model**" and "Current thermal profile: **Not applicable**", then says the Dell thermal interface is present and is "the route the `xps-helper thermal` command and the window's thermal buttons use" | `doctor.py:483-497`, `:255-260`, `:563-570`; live elevated `doctor` output contained all three statements in one report |
| `doctor` temperatures | Always says "No temperature sensor… **Reading them needs administrator rights** … empty unelevated", even when running **elevated**, where the real cause is that no sensor provider exists | `doctor.py:301-309`; live elevated `doctor` still printed the elevation explanation; `README.md:80-82` correctly says there is no sensor source |
| README elevation | "**Reading status never needs elevation.** Changing a BIOS setting always does." (`README.md:107`) vs the troubleshooting row "the firmware refuses unelevated writes **and attribute reads**" (`README.md:639`), and vs live behaviour: unelevated `status` showed `Charge: (unavailable)`, elevated showed `Charge: Adaptive` | live runs; `README.md:107`, `:639` |
| README thermal availability | "Thermal-profile switching is therefore **not available** on an XPS 13 7390 2-in-1" (`:73-76`; feature table `:345`; troubleshooting "**Not fixable in software**", `:641`) vs "Status — thermal modes work" (`:220-245`) and the actual `thermal` command | `README.md:73-76`, `:220-245`, `:345`, `:641`; live `thermal` works |
| README read-back promise | "**A write is not successful until it is read back.**" (`:625-627`) and "four consecutive privileged charge writes … **each confirmed by reading the firmware back**" (`:312-314`) vs the helper path, which appends `--no-verify` and never reads back (`service.py:489-506`, `cli.py:384-410`) | see §3.3 |
| README GUI/tray promise | "Options your firmware does not support are **disabled** based on a live probe" (`:528-531`); "Icon colour reflects the active profile" (`:349`, `:536`) vs tray menu enabling all four profile actions when the probe is empty, and tray colour keyed off `status.profile` (which is `None` on this model, because the ACPI-WMI thermal mode is not mapped into the profile field) | `gui/tray.py:151-160`; `gui/app.py:758-759`; live elevated status: `"profile": null` |
| README version/examples | Example output is headed "**XPS Helper 0.2.0**" and shows a 76%/charging/health 91.3% battery and a "Quiet (CPU power capped)" profile — none of which 0.7.4 shows on the target machine (`status` prints profile `(unavailable)`, and health was null) | `README.md:10-20`; live `status` |
| README test count | "**325 automated tests**" (`:84`, `:657`) vs 512 collected in this checkout; CHANGELOG says 506 passed + 6 skipped | `pytest --collect-only` sum = 512; `CHANGELOG.md:82` |
| README console-window history | "A PowerShell window flashes up repeatedly — **Fixed in v0.2.0**" (`:643`) — the stray console was actually fixed in v0.6.2 and again in v0.7.2 (third attempt) | `CHANGELOG.md:226-239`, `:1-36` |
| README setup | "Check what this machine supports (**no elevation**, changes nothing). xps-helper.exe doctor" (`:252-255`) vs "It asks for administrator rights, **every time you launch it**" (`:395-398`) — the packaged exe cannot be run without elevation at all | `README.md:252-255`, `:395-398`; spec `uac_admin=True` |
| README duplicated text | The "Dell Power Manager still works and remains a fine alternative…" paragraph appears twice, back to back | `README.md:243-245` and `:274-276` |
| CHANGELOG structure | The file starts with a `## v0.7.2` section **before** the `# Changelog` title, then v0.7.4 → v0.7.3 → v0.7.0; **there is no v0.7.1 entry** even though tag `v0.7.1` exists. v0.7.2 text also says "504 passed" while v0.7.3/v0.7.4 say 506 | `CHANGELOG.md:1-36` (orphan), `:39`, `:84`, `:102`; tags verified in `.git/packed-refs` |

The most consequential of these are the two "safety" claims — read-back verification and
"reading status needs no elevation" — because they are the ones a user invokes to decide whether to
trust a write.

### 2.4 Version and history consistency (verified directly from git objects)

| Tag | Commit | `constants.APP_VERSION` | `pyproject version` | Changelog says |
|---|---|---|---|---|
| v0.7.0 | `f2ece301` | 0.7.0 | 0.7.0 | ok |
| v0.7.1 | `9866d58f` | **0.7.0** | **0.7.0** | tag exists; no changelog entry |
| v0.7.2 | `cec64ece` | **0.7.0** | **0.7.0** | orphan section at top of file |
| v0.7.3 | `97bbf9be` | 0.7.3 | 0.7.3 | ok |
| v0.7.4 | `f8f952bd` | 0.7.4 | 0.7.4 | ok |

This confirms the reported history rather than contradicting it: v0.7.1/v0.7.2 were tagged from
source that still declared 0.7.0. The current tree is internally consistent (0.7.4/0.7.4, HEAD
matches tag object `e874057e`). Worktree vs HEAD differs only by CRLF normalisation in the 22
`*.ps1` files (expected by `.gitattributes`) plus untracked caches/review artefacts.

---

## 3. GUI correctness (source review + one non-interactive launch)

The GUI is not a thin shell: it has a worker-thread model, capability-driven control states, a
write-verification service behind it, and clear error surfacing (`_report_error`,
`gui/app.py:1028-1038`). The good parts: writes never claim success on the direct path, the
thermal write path re-reads and reverts a failed click (`gui/app.py:611-633`,
`src/xpshelper/thermal.py:463-485`), and the elevation banner is offered when access is denied
(`gui/app.py:370-412`). The findings below are about the paths where that model breaks down.

### 3.1 HIGH — the helper is single-flight, the GUI is not, so a false failure is easy to produce

- The privileged helper has **one** fixed request file per user and one scheduled task; there is
  no locking, no per-call id, and a caller waits up to `DEFAULT_TIMEOUT = 180.0` s for the
  completion sentinel (`src/xpshelper/privileged.py:184-195`, `:75`, `:513-587`). Two overlapping
  calls overwrite each other's request/output files; one caller times out even though the child
  may have performed *some* write. The team lead independently confirmed this on hardware.
- The GUI deliberately lets **reads bypass the single worker slot** (`_run_read`,
  `gui/app.py:845-871`) so buttons remain responsive while a write is in flight. Reads and writes
  both go through the helper when the process is unelevated (`service._should_use_helper`,
  `service.py:301-343`).
- On launch the GUI chains a thermal read after the first status poll
  (`gui/app.py:764-774`), and that read costs ~5 s through the helper. A user who clicks a
  thermal-mode button in that window starts a write through the same helper while the read is
  running. The result is a spurious
  "*The privileged helper did not report back within 180s, so nothing can be confirmed as
  changed*" (`privileged.py:584-587`) — after a **three-minute freeze**, while the firmware
  write may already have succeeded in the background.

How likely in ordinary use: **moderate for a single GUI instance** (the vulnerable window is the
first ~5 s after launch, exactly when an impatient user clicks), **high for a source install with
the documented no-prompt helper** (every read and write shares the helper), **high for multiple
instances or CLI+GUI use**. For packaged-exe users the helper is not used when the app is already
elevated, so the bundled binary is mostly shielded — but the documentation promotes the helper as
the no-prompt route, and that is the route that breaks.

This is a product-severity issue, not just an engineering one: it is a **false failure message on
a control that changes firmware**, which is precisely the kind of experience that makes a user
say "I'm not sure this program is actually working as intended."

### 3.2 HIGH — automatic refresh can stop permanently and leave stale values on screen

`_refresh_async` sets `_refresh_in_flight = True` and only clears it in the completion callback
(`gui/app.py:873-899`). But `_run_async(..., background_poll=True)` returns `False` **without
calling the callback** when the worker slot is busy (`gui/app.py:810-819`). If a periodic poll
lands while a user action occupies the slot, the poll is dropped and `_refresh_in_flight` stays
`True` forever. Every later tick then takes the "already in flight" branch and only re-schedules
(`gui/app.py:876-878`), so **the status panel silently freezes at its last values** (battery %,
charge setting) until the window is restarted. Refresh button included. This is the classic
"stale state" failure: the display looks live but is not.

The same design also means two reads can overlap their helper calls (the thermal read is not
guarded by `_busy`), which feeds §3.1.

### 3.3 HIGH — a charge write through the helper reports success without verification

The README's central safety claim is that a write is not successful until read back. That is true
on the direct path (`service.py:434-444`, `:523-544`) but **not** when the helper performs it:
`_via_privileged_helper` appends `--no-verify` (`service.py:497-499`) and the child's
`internal-charge` handler writes the attribute and prints "applied …" with no read-back
(`cli.py:384-410`; the parent then persists the setting and returns success,
`service.py:411-418`). The GUI then shows "Charge setting applied: …" (`gui/app.py:976-982`).
If the firmware silently declines the write — the repo itself documents this happening with a
Thunderbolt dock attached (`README.md:625-628`) — the user is told it worked. That is the exact
inverse of the claim that is supposed to justify trusting the tool.

Additionally, when a charge write **fails** (including the helper timeout above), the error path
only reports the error and does not refresh or revert the charge buttons
(`gui/app.py:976-979`); the clicked button was already marked selected in
`_select_charge_mode` (`gui/app.py:953-957`), so the window shows the new mode as active even
though the write failed. The thermal path does revert (`gui/app.py:623-633`); the charge path does
not. Also, `_on_apply_charge` ignores `_run_async`'s return value (`gui/app.py:985`), so if the
slot is busy the write never starts and only the transient "Still finishing…" message appears.

### 3.4 MEDIUM — capability probing ignores the helper, so first-run state is self-contradictory

Live source-run state captured programmatically after 30 s (helper installed, process unelevated):

- privilege line: "administrator: NO — BIOS and thermal writes will be refused. Restart the app
  and accept the prompt." (`gui/app.py:481-484`)
- "Restart as administrator" banner shown (`_maybe_offer_elevation`, `gui/app.py:370-412`)
- thermal buttons **enabled**, Ultra selected (the read succeeded **through the helper**)
- charge buttons **all disabled** and charge shown "(unavailable)", because the capability probe
  ran unelevated and concluded `supports_charge = False` (`gui/app.py:538-542`;
  `service.py:216-222`), even though a charge write *would* succeed through the installed helper
  (`service.py:411-418` runs the helper before the capability/access checks).

So in the documented "install the privileged helper and run from source" configuration the GUI
tells the user writes will be refused (they will not), offers elevation (not needed), and disables
a feature that works. That is a first-run trust breaker for the no-prompt setup.

### 3.5 MEDIUM — the thermal mode is read once and never refreshed

`_thermal_read_done` makes the thermal read a one-shot (`gui/app.py:125-127`, `:764-774`).
If the mode is changed elsewhere — Dell Power Manager still installed, BIOS setup, another
instance of this app — the window continues to highlight the old mode indefinitely. The periodic
status poll does not re-read thermal tables. The README's "current mode is selected from the
firmware report" is only true at startup. (Direct charge state *is* refreshed each poll, so only
the thermal panel goes stale.)

### 3.6 MEDIUM — UI thread is blocked for ~8 s when a BIOS password is set

`_on_password_set` calls `self.service.capabilities(refresh=True)` synchronously on the Tk thread
(`gui/app.py:1013-1026`). That is the same full attribute enumeration the module docstring says
must never block the UI (`gui/app.py:9-14`). The window freezes; on slow firmware it can look hung.

### 3.7 LOW / hygiene findings

- `_disable_thermal_group` uses `button.configure(state="disabled")` on a `tk.Canvas`-based
  `ModeButton` (`gui/app.py:603-608`) instead of its own `set_enabled(False)`
  (`gui/widgets.py:87-91`). The widget's internal `_enabled` flag and Tk canvas state can then
  disagree, and the test double only models `configure` (`tests/test_gui_capabilities.py:26-91`).
  The "Thermal" test section in that file is an empty placeholder (`:114-117`), so this path is
  untested.
- Tray profile items are enabled when the capability list is empty
  (`gui/tray.py:151-160` returns `True`), so on this model the tray offers four profile actions
  that can only fail; this contradicts the README's "unsupported options are disabled" statement.
- Tray menu exposes only two of the five charge modes (`Primarily AC Use (80%)`, `Adaptive`,
  `gui/tray.py:86-87`) — a convenience limitation, not a bug.
- `_active_profile` is assigned but never read (`gui/app.py:746`); dead state.
- Stale comments referencing a removed "Performance profile" group or the old
  `GetConsoleProcessList` heuristic: `gui/app.py:208-213`, `:132-134`;
  `packaging/xpshelper_onefile.spec:27`; `doctor.py:523`.
- No control claims success while doing nothing on the *direct* path. The false-success/false-
  failure risk is concentrated in the helper path and in the stale-display paths above.

---

## 4. First-run experience on a clean machine

### Packaged exe (`xps-helper.exe` from Releases)

1. **UAC prompt** — unavoidable, baked into the manifest (`spec:93-107`; `requireAdministrator`
   confirmed present in `dist\xps-helper.exe` bytes). The user must accept before anything runs;
   there is no unelevated mode. Console window is allocated (console=True) and hidden by
   `entry_app.py` only on the no-argument GUI path (`entry_app.py:167-177`), with an
   `XPSHELPER_HIDE_CONSOLE` escape hatch (`entry_app.py:121-143`). The hide is a heuristic on
   process ownership and is not verified by CI on the real exe (§5).
2. **Window appears**, title "XPS Helper 0.7.4". Status probe starts in a worker thread (~3-8 s
   per the repo's own measurements). During that window the thermal buttons are enabled but
   unselected, so an early click is possible with unknown current state.
3. **Charge controls** populate after the probe (all five modes on this machine). **Thermal
   controls** populate after a second ~5 s read (all four modes). Both work on the packaged,
   elevated path (charge writes direct + verified; thermal writes direct + verified).
4. **Sensors**: temperature and fan show "unavailable". This is expected on a machine without
   Dell Command | Monitor or LibreHardwareMonitor. The UI labels them unavailable; `doctor`
   correctly notes fan RPM needs Dell Command | Monitor but **incorrectly blames elevation for
   missing temperatures even when elevated** (`doctor.py:301-309`).
5. **Battery health**: absent on this machine (`design_capacity_mwh = null`), so the README's
   "health %" capability is not delivered in practice (`README.md:347`).
6. **Update check**: hits GitHub, reports "could not check" as a failure rather than "up to date"
   (`gui/app.py:1058-1103`) — good.
7. **No Dell software installed**: charge and thermal control still work through WMI-ACPI; only
   sensors/health degrade. The core "no Dell software required" claim holds for control.
8. **No privileged helper installed**: irrelevant for the packaged exe (already elevated). For
   source installs, writes need `--elevate` or the helper; the GUI offers "Restart as
   administrator" when it detects access-denied.
9. **Helper installed but stale path** (folder moved): `xps-helper helper` reports the registered
   path and warns if it is missing (`privileged.py:612-630`); privileged actions fail with a
   "could not start" message. The user must know to re-run `--install --force` (README says so).

### Source install (the documented Option B)

- `pip install -e ".[gui]"` then `xps-helper doctor` — **run unelevated this is a red/failed
  report** (`[fail] Native BIOS interface`, `[fail] Verdict`, exit 1) because BIOS attribute reads
  are privilege-gated on the target. The README presents this as the first-run command without
  warning that it must be elevated (contradicting `README.md:107`).
- From an unelevated source run, `status` shows `Thermal profile: (unavailable)`,
  `Charge: (unavailable)`, no temperature; the GUI disables charge and shows the elevation banner
  — as observed. Installing the helper does not fix the charge controls (§3.4), although it does
  make thermal reads/writes work.
- If pystray/Pillow are missing, the app runs as a normal window and "close" quits (no tray);
  documented as optional, but the GUI section still says closing hides to tray unconditionally
  (`README.md:532-534`).

**First-run verdict:** on the packaged elevated exe the first run is workable but slow and
sensor-poor; on the source path the first documented command fails and the capability model
misreports what is possible. Neither path tells the user clearly "this model has no thermal effect
we can demonstrate" — the honest wording exists in `thermal`, but the window's headline is the
default "Ultra" hint, and the README front page still shows the old "Quiet (CPU power capped)"
example.

---

## 5. Packaging and release hygiene

### What is verified and working

| Check | Evidence |
|---|---|
| One-file build, `console=True` + self-hide (correct trade-off) | `packaging/xpshelper_onefile.spec:79-107` (`console=True` at `:92`); `packaging/entry_app.py:1-21`, `:76-143` |
| `requireAdministrator` manifest | `spec:107` (`uac_admin=True`); `dist\xps-helper.exe` contains `requireAdministrator`, no `asInvoker` |
| CI builds and verifies the exe actually runs | `.github/workflows/build.yml:58-94`: `--version`, mock `status`, mock `charge`, mock `doctor`, `-m` dispatch exit code, plus a size check |
| Tests on both OSes | `build.yml:16-39` matrix `windows-latest` + `ubuntu-latest`, `fail-fast: false`; build job `needs: test` (`:41-43`) |
| Release asset named correctly | `build.yml:96-109`: uploads `dist/xps-helper.exe`, attaches that file to the tag release |
| Version self-consistency guard | `tests/test_version.py:35-44` asserts `APP_VERSION == pyproject version`; 512 tests collected in this checkout (CHANGELOG's "506 passed, 6 skipped" matches) |
| Bump script fails loudly | `scripts/bump_version.py:27-55` rejects a missing pattern, updates both files, and errors unless both read back the requested version |
| Console-window fix guarded | `packaging/entry_app.py:76-143` process-ownership guard + escape hatch; `tests/test_entry_app.py` pins the ownership/shell/unknown-process cases |
| Windows-only tests no longer break Linux | platform branches/skips (`tests/test_thermal.py:216-252`, `tests/test_privileged.py:196-303` etc.); the matrix would catch regressions |

### Gaps and recurrence analysis for the four historical failure modes

| Historical failure | Guard now? | Can it recur? |
|---|---|---|
| Thermal wattages from ArchWiki for a different model | **No code/test guard.** Only the `thermal` detail table was corrected. `model.py`, `cli.py`, README, CREDITS still contain 11 W/18 W/power-cap text (§2.1). | **It has already recurred** in the sense that the correction claim is false. A grep-based test (assert no `11\s*W`, "power cap" in user-facing strings) does not exist. |
| Quiet "limits sustained CPU power" | **No guard.** `ThermalProfile.caps_cpu_power` still implements it; `cli.py:71/239` still print it. | Yes, on the `profile`/BIOS-attribute path. |
| Three failed console-window hides | **Good unit tests + escape hatch**, no end-to-end check on the built exe. | Low-moderate. The tests encode the same assumption the code makes (bootloader and child are both `xps-helper.exe`); if the real ownership situation differs again, unit tests would still pass. CI cannot double-click the exe on a runner. |
| Two releases misreported version (bump no-op) | **Good:** `test_version.py` + loud `bump_version.py`. **But no CI check that git tag == `APP_VERSION`**; the release job triggers on any `v*` tag (`build.yml:3-6`, `:103-109`). | Low, but not eliminated: tagging without bumping (or a bump committed after tagging) still publishes a release whose `--version` disagrees with its tag. |
| v0.7.1/v0.7.2 releases later deleted | Tags still exist in `.git/packed-refs`; CHANGELOG has no v0.7.1 entry and has an orphan v0.7.2 section above the title. | History remains confusing; a reader cannot reconstruct the release sequence from CHANGELOG alone. |

### Other packaging/release findings

- **PyInstaller is unpinned** in CI (`pip install pyinstaller`, `build.yml:54-56`) and the spec
  comment claims compatibility with PyInstaller 5 and 6 (`spec:74-75`). A future major version can
  break release builds with no code change; no lockfile/constraints file is committed.
- **CI does not verify the content** of `--version`, only exit code (`build.yml:72-73`); it does
  not compare against the tag or `pyproject`. Adding `$output -match $expectedVersion` would close
  the remaining version-guard hole.
- **The local build script skips runtime checks when not elevated** (`scripts/build_exe.ps1:44-83`);
  a developer's local build can be "built and verified" without ever being executed. CI is
  elevated, so release builds are covered; local ones are not.
- **`scripts/bump_version.py:18` hardcodes `C:\Users\Stark-Laptop\Desktop\XPS-Helper`** and
  `scripts/mode_benchmark.py:25` does the same. Both are dev tools, but they will fail on any
  other machine — inconsistent with a project aiming at reproducibility.
- **Minimum Python is claimed as 3.9+** (`pyproject.toml:11`) but CI only runs 3.12
  (`build.yml:30`, `:50`); no older-version job exists.
- **`hardware-verify.txt` is checked in** with a local user path (`user :
  desktop-595aum3\stark-laptop`) and no date/commit stamp; it can silently go stale.
- **Spec/docstring rot:** the spec references `packaging/xpshelper.spec` (does not exist;
  `spec:7`) and points to `GetConsoleProcessList` as the current mechanism (`spec:27`) though
  `entry_app.py` no longer uses that heuristic. Minor, but it is the same kind of drift that
  produced the false claims elsewhere.
- **No screenshots or docs directory are tracked**; the "stale screenshots" risk is moot, but the
  README's embedded example output is stale and is the de-facto screenshot (§2.3).

---

## 6. Top 5 product risks (most severe first)

1. **The privileged helper is single-flight while the GUI allows overlapping reads and writes, so
   a normal user action can produce a false "did not report back within 180s" failure while the
   firmware write may have succeeded** — destroying trust at exactly the moment the tool touches a
   firmware setting (`privileged.py:184-195`, `:513-587`; `gui/app.py:845-871`, `:764-774`).
2. **Charge writes routed through the helper are reported as applied without any read-back**, so a
   silently declined write (e.g. with a Thunderbolt dock attached) is presented as success, and a
   failed charge write leaves the GUI showing the new mode as selected
   (`service.py:411-418`, `:489-506`; `cli.py:384-410`; `gui/app.py:941-985`) — a direct violation
   of the repo's own "not successful until read back" promise.
3. **The disproven "Quiet caps CPU power / ~11 W" claim is still printed by the app** despite the
   v0.7.4 changelog saying it is gone (`model.py:123-142`; `cli.py:69-71`, `:236-239`;
   `README.md:14`, `:364`; `CREDITS.md:114-117`) — the exact claims-outrun-evidence failure the
   user distrusts, reproduced inside the release that claims to fix it.
4. **First-run diagnostics contradict themselves and misreport capability**: `capabilities` says
   thermal writes are not implemented, `doctor` says thermal profiles cannot be changed on this
   model while also saying the thermal interface is present and used, the temperature failure is
   blamed on elevation even when elevated, and the GUI disables charge controls that would work
   through the installed helper (`cli.py:736-739`; `doctor.py:255-260`, `:301-309`, `:483-497`,
   `:563-570`; `gui/app.py:481-484`, `:538-542`).
5. **The GUI can silently stop updating or show stale state**: `_refresh_in_flight` is never reset
   when a background poll is dropped, permanently freezing the status panel; the thermal mode is
   read once and never re-read, so external changes (including Dell Power Manager still installed)
   leave the window showing the wrong active mode (`gui/app.py:873-899`, `:764-774`, `:125-127`).

---

## Most misleading claim still in the repo

**`README.md:625-627` — "A write is not successful until it is read back."**

This is the sentence the whole trust story rests on, and it is false on the documented no-prompt
path: `service._via_privileged_helper` appends `--no-verify` (`src/xpshelper/service.py:497-499`)
and `_cmd_internal_charge` writes the value and reports success without reading it back
(`src/xpshelper/cli.py:384-410`), after which the GUI/CLI announce the setting as applied. The
companion claim at `README.md:312-314` ("four consecutive privileged charge writes … each
confirmed by reading the firmware back") is likewise not what the code does. For a user whose
complaint is "I'm not sure this program is actually working", a write-verification guarantee that
isn't implemented on the default delegated path is the most misleading sentence in the repository.

**Runner-up (same failure mode, meta-level):** `CHANGELOG.md:67-72` claims the disproven Quiet /
wattage text "is gone", while `model.py:127-142`, `cli.py:69-71`/`:236-239`, `README.md:14`/`:364`
and `CREDITS.md:114-117` still contain it. The honesty fix itself is overclaimed.

---

## Appendix — evidence inventory

- Repo: HEAD `f8f952bd` = tag object `e874057e` ("v0.7.4: thermal modes measured, claims
  corrected"); `APP_VERSION`/`pyproject` both `0.7.4`; worktree == HEAD except CRLF-only diffs on
  22 `.ps1` files and untracked artefacts.
- Historic tags (read from git objects): v0.7.1 (`9866d58f`) and v0.7.2 (`cec64ece`) contain
  `APP_VERSION = "0.7.0"` — the deleted-release/version story is confirmed, not folklore.
- Test suite: 512 collected (506 passed + 6 skipped per CHANGELOG); README still says 325.
- Live read-only CLI on target: `--version` → `xps-helper 0.7.4`; unelevated `status` shows
  profile/charge/temperature unavailable; elevated (via helper) `status` shows `Charge: Adaptive`,
  battery 100% on AC, `health_percent: null`, no temperatures/fans; `capabilities` prints the
  false "does not write it yet" line; elevated `doctor` contains the thermal self-contradiction and
  the elevation-blamed temperature note; `thermal` read returns `Ultra` with the honest
  "no measurable throughput change" detail text.
- GUI: one unattended launch (no clicks) via source, unelevated, helper installed. Widget-state
  dump after 30 s: privilege "administrator: NO … writes will be refused", elevation banner shown,
  thermal buttons enabled/Ultra selected, all charge buttons disabled, charge hint empty,
  status "Battery: 100% - on AC / Temperature: unavailable / Charge setting: unavailable".
  Screenshot: `docs/review/screenshots/gui-source-unelevated.png`. No GUI process left running.
- The shipped `dist\xps-helper.exe` could not be started here (requireAdministrator + no UAC);
  manifest presence verified from bytes; runtime behaviour of the packaged exe is covered only by
  the CI smoke test.
