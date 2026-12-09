# Code audit — XPS Helper

**Date:** 2026-12-07
**Auditor:** code-audit (team review)
**Scope:** `src/xpshelper` (thermal, service, privileged, backends), `tests/`, `scripts/`, plus the
user-facing claims in `README.md` / `CHANGELOG.md`.
**Method:** static reading plus read-only dynamic checks (unit tests, frame construction, helper
protocol simulations against monkeypatched subprocesses). No thermal/charge mutation, no firmware
write, no elevated/helper call, no CPU load: another agent was measuring the hardware concurrently.
**Baseline:** `.venv\Scripts\python.exe -m pytest -q` → **512 collected = 506 passed, 6 skipped**
(the summary line is not printed in this environment; the count was verified with
`--collect-only -q`, which reports 66 + … per file, summing to 512).

The question this audit exists to answer is: **can the tool show success for something that did not
happen?** The answer is yes, in several independent places. The single most important one is that
the thermal write is treated as "verified" by reading back the same byte the write just stored.

---

## Top 5 defects (most severe first)

1. **A thermal-mode readback is presented as proof the mode was *applied*, but it only proves the
   index was *stored*.** `thermal.py:463-485` (`set_thermal_mode`), especially the claim at
   `thermal.py:471` ("the only thing that actually proves the firmware took the value"), surfaced to
   users at `cli.py:429` ("Thermal mode applied: …") and `README.md:232-234` — while the same file's
   own caveat (`thermal.py:191-201`) says the mode reads back correctly yet nothing measurable
   changes.
2. **Every charge write performed through the privileged helper is explicitly sent with
   verification disabled and the child prints "applied" without reading anything back**
   (`service.py:497-498` appends `--no-verify`; `cli.py:384-410` is the child implementation; the
   parent then persists settings at `service.py:411-418`). This directly contradicts the module's
   own stated rule at `service.py:1-8` ("a write is not considered successful until it has been read
   back") and leaves `settings.json` able to disagree with firmware.
3. **The privileged helper is not concurrency-safe: one well-known request file plus
   `MultipleInstances IgnoreNew`, with a GUI read path that deliberately bypasses the busy slot.**
   `privileged.py:184-195` (single `request-{SID}.json`), `privileged.py:267`
   (`-MultipleInstances IgnoreNew`), `privileged.py:530,558-563`; `gui/app.py:845-871` (`_run_read`
   starts a helper-backed read without claiming `_busy`). Overlapping operations silently overwrite
   each other's request, the loser waits out the full 180 s and reports failure, and the request is
   **not** deleted on timeout (`privileged.py:601-609`), so a "failed" write can still execute later.
4. **The helper treats an empty or unparseable completion sentinel as exit code 0** —
   `privileged.py:596-599` (`int(_read("code_file").strip() or 0)` and `except ValueError: code = 0`).
   Demonstrated below: `ok=True, exit_code=0` for an empty file and for the text `tru`. Repeated
   success paths for a mechanism whose only job is to prove that a privileged write finished.
5. **The disproven "~11 W CPU cap" claim is still shipped in code and docs, and the documented write
   safety gate does not exist.** `model.py:123-142`, `cli.py:70-71,238-239`, `README.md:14` still say
   Quiet/Cool cap CPU power ≈11 W, while `CHANGELOG.md:69-72` says that claim "is gone, along with the
   wattage figures"; and `USTT_LAYOUT_CONFIRMED` is defined twice (`thermal.py:74` = `False`,
   `thermal.py:217` = `True`) but **never read by any production code**, so the write gate promised
   at `thermal.py:38-45` and `CHANGELOG.md:1087-1092` is documentation only.

Also confirmed and included below: the install self-test does not test the helper command it
installs (`privileged.py:284-313`), `build_ustt_request` silently ignores its `aac` parameter
(`thermal.py:220-241`), and `_execute`’s `cbArg1/cbArg2` rewrite after the builder is dead code
(`thermal.py:519-525`) guarded by a test that cannot fail (`tests/test_thermal.py:111-112`).

---

## 1. `src/xpshelper/thermal.py`

### 1.1 `build_ustt_request(..., aac=...)` accepts `aac` and never uses it — real gap, harmless today

`thermal.py:220-241` builds a 44-byte `DA_CALL_STANDARD_INTERFACE` and packs `cbArg2` as a plain
`u32` mode index:

```python
def build_ustt_request(mode_index: int, *, aac: int | None = None) -> bytes:
    ...
        DA_ARG_WRITE if mode_index else DA_ARG_READ,   # cbArg1
        mode_index,             # cbArg2
```

The recovered packing is documented in this repo itself: `tools/validate_ustt/Program.cs:190-191`
says Dell builds `cbArg2 = value | (aac << 8)`, and README/thermal docstrings `thermal.py:14` quote
`SetUsttInformation(UInt32 mode, Nullable<AAC> aac)`. `grep` confirms **no caller ever passes `aac`**
(the only occurrences of the token in `src/` are the two docstrings and the parameter), so:

* **Harmless today:** with `aac=None` the correct encoding is byte0 = mode, byte1 = 0, which is
  exactly what `struct.pack("<I", mode_index)` produces for every valid mode (1, 2, 4, 8). The frame
  is byte-identical to Dell's with a null AAC.
* **A real gap, latent:** the parameter is a silent no-op. A future caller (or a future Dell-behaviour
  reproduction) that passes `aac` gets success, a frame that differs from Dell's, and a mode write
  that may not carry the AAC part of the request — with no error. Since `mode_index` is only range
  checked to `0xFFFFFFFF` (`thermal.py:227-228`), a value > 0xFF would also silently land in the aac
  byte.
* **The parallel Dell-reference analysis in this repo resolves this** (`docs/review/dell-reference.md`,
  a review artifact, not shipped code): it disassembles `SystemInterop.SetUsttInformation` and shows
  that `aac == null` packs `cbArg2 = mode` (upper bytes zero, `dell-reference.md:102,146`), that
  `aac == 0` is *also* byte-identical to null (`:147`), and that every caller in the shipping Dell
  installation and `PolicySetup.exe` passes `default(Nullable<UInt32>)`, i.e. null (`:35-40,284-301`).
  So the emitted bytes are identical to Dell's own write and **a missing AAC cannot explain "succeeds
  but no effect" relative to Dell**. Verdict: not a bug today; only a silent-no-op parameter that
  should either be implemented (with the `aac | (value << 8)` packing) or removed. A *non-zero* AAC
  is the only case where bytes would differ; confirming whether firmware ever needs one would
  require reading the reply's AAC fields at offsets 25/29/30, which this code does not do
  (`thermal.py:131-135` only decodes 20/24/28/31).

### 1.2 Readback proves STORED, not APPLIED — this is the central defect

`thermal.py:463-485`:

```python
target = resolve_mode(mode)
write = _execute(DA_ARG_WRITE, target)
if write.error:
    raise ThermalWriteNotVerified(...)
tables = read_thermal_mode()
if tables.current_mode != target:
    raise ThermalWriteNotVerified(...)
return tables
```

What this **does** prove:

* The DA transport accepted the call: the write reply's `cbRes1` (offset 20) is 0, not the
  `0xFFFFFFFD` preseed (`thermal.py:127-129, 250-253`).
* The frame was right enough to be accepted: class 17 / selector 19 / `cbArg1=1` /
  `cbArg2=<target>` (`thermal.py:229-239`). A wrong bit, wrong offset or wrong operation would fail
  the following read.
* A fresh DA read reports `CurrentThermalMode` (offset 28) equal to the requested value. So the
  *stored byte* changed and persisted at least until the next read.

What it **cannot** prove — the part the user is asking about:

* That the firmware loaded the USTT table corresponding to that index.
* That PL1/PL2, package power, the fan curve, temperatures, or throttling behaviour changed.
* That the value survives reboot, sleep, or dock/USB-C power events.
* It cannot distinguish **"applied"** from **"stored so Dell Power Manager / the OS can read it"**.
  If the firmware only records the index, the byte matches and nothing else changes — which is
  exactly what the project's own measurement observed (`CHANGELOG.md:41-72`: firmware accepts, reads
  back, ranking flips, no effect; "most plausibly the fan curve, which cannot be read on this model"
  at `CHANGELOG.md:63-65`).

The docstring overclaims this explicitly (`thermal.py:471`: "the only thing that actually proves the
firmware took the value"), and `ThermalWriteNotVerified`'s docstring (`thermal.py:108-110`,
"the response did not confirm the requested mode") describes a proof the code does not perform. The
class is also misnamed: the write is generally attempted and often succeeds; only the *effect* is
unverified.

What *would* prove application (and is absent from the code): a ring-0 provider for
PL1/PL2/package power (`vendorsensors` path only reports what another tool publishes), or readings
under a sustained load that actually reaches the limit, or fan RPM (unavailable on this model per
`thermal.py:198-199`, `wmi.py:470-474`).

**In fairness, the readback is stricter than Dell's own writer**, which does no post-write check at
all (per the IL analysis in `docs/review/dell-reference.md:1003-1004,1025-1026: "Post-write verify:
none (Dell) / read-back required (ours)"); and the transport-level silent-success paths that exist in
Dell's managed code (`InterfaceBufferSize <= 0` returning 0, unsupported DA class leaving the `-3`
seed) are converted into a raised error here because the code inspects `cbRes1`
(`thermal.py:475-478`). The problem is not that the check is absent — it is that the check is
*described and displayed as proof of effect* when it only proves storage.

Secondary problems in the same function:

* The readback can itself fail to be a readback: `read_thermal_mode()` does not check
  `tables.error`. If the second DA call returns a non-zero status, `parse_ustt_response` yields
  `current_mode` from an unreliable buffer and `set_thermal_mode` reports "the thermal mode did not
  change" (`thermal.py:480-484`) — a false *failure* with a misleading cause (the changelog records
  the same trap at `CHANGELOG.md:732-737`). It should distinguish "read-back failed" from "value
  differs".
* There is no delay/retry between write and readback, so an asynchronous adoption would be invisible
  (this cannot be confirmed without hardware).
* The readback is immediate, so even a firmware that applies asynchronously would look "verified".

### 1.3 Stale / contradictory documentation in the file

* **Module docstring, `thermal.py:38-45`:** "the write path is gated behind an explicit, verified
  buffer layout … and refuses to run until that layout has been confirmed on real hardware."
  No such gate exists: the module writes unconditionally once a mode is resolved.
* **`thermal.py:72-74`:** comment "the USTT mode payload inside the interface buffer is NOT yet
  confirmed, so no write is attempted" followed by `USTT_LAYOUT_CONFIRMED = False`; the same module
  redefines it as `True` at `thermal.py:214-217`. Two definitions, one comment that contradicts the
  code, and `grep USTT_LAYOUT_CONFIRMED` shows the symbol is **read nowhere in `src/`** — only
  defined twice and asserted in one test. The "safety net" documented in
  `CHANGELOG.md:1087-1092` would not stop a write even if set back to `False`.
* **`THERMAL_MODE_DETAILS` comment block, `thermal.py:148-162`:** says "What each mode actually
  does, with the power limits marked for what they are", then quotes ArchWiki: "'Quiet' and 'Cool
  Bottom' profiles limit CPU power to 11W (18W boost) …", and claims "Every value here is therefore
  *reported*, not measured". The actual values at `thermal.py:163-189` say "no measurable throughput
  change in testing" for all four modes and "no reproducible performance difference was measured",
  and the caveat at `thermal.py:191-201` says the wattage claims "did not survive measurement". The
  comment describes a version of the data that no longer exists and contradicts the data below it.
* **`THERMAL_MODE_CAVEAT` vs `set_thermal_mode`:** the caveat (`thermal.py:191-201`) is honest that
  the effect is unconfirmed, but it is only rendered on the *read* path (`cli.py:473`,
  `_render_thermal_modes`). The *write* path prints only "Thermal mode applied: …" (`cli.py:429`).
* **`read_thermal_mode` docstring, `thermal.py:457-458`:** "Under the privileged helper this costs
  no UAC prompt" — true only via `service.py:329-335`; `thermal.py` itself never uses the helper.
* **`THERMAL_MODE_DETAILS["Ultra"]["effect"]`** (`thermal.py:185-187`) says "reads back correctly,
  but it did not make this machine measurably faster" — which is the honest version; it is
  inconsistent with the 11 W comment above it and with `model.py`/`cli.py`/`README` (see §6).
* **`ThermalTables.current_mode_name`** returns the name of the stored byte (`thermal.py:278-284`);
  callers display it as the "active/applied" mode (`cli.py:428-429`, README). That is the same
  stored-vs-applied conflation in display form.

### 1.4 `_execute()` overwrites `cbArg1`/`cbArg2` after `build_ustt_request` derived them

`thermal.py:519-525`:

```python
frame = bytearray(build_ustt_request(arg2 if arg1 else 0))
# build_ustt_request derives cbArg1 from whether the mode is non-zero, which is
# wrong for a write of mode 0. Set both fields explicitly.
struct.pack_into("<I", frame, 4, arg1)
struct.pack_into("<I", frame, 8, arg2)
```

For every call the module can make, **both rewrites are exact no-ops**:

* read: `arg1=0`, so the builder gets `mode_index=0` → `cbArg1=0`, `cbArg2=0`; rewriting writes the
  same values.
* write: `arg1=1`, `arg2=target∈{1,2,4,8}` → builder already sets `cbArg1=1`, `cbArg2=target`.

The comment's justification — a "write of mode 0" — is unreachable: `resolve_mode` rejects 0
(`thermal.py:297-307`) and `set_thermal_mode` always resolves first. So the rewrite is defensive
dead code; the real risk is that it hides which piece of code owns `cbArg1`, and it is not tested
(see §6: the test that claims to pin it asserts `... or True`). `_execute` is correct today; it is
fragile, not broken.

### 1.5 Timeouts, temp-file handling and the "last JSON line" heuristic in `_execute()`

* **`subprocess.TimeoutExpired` is not converted to `ThermalError`.** `thermal.py:537-543` uses
  `timeout=90` and does not catch it (contrast `_run_capability_script`, which does at
  `thermal.py:404-405`). Consequences: `cli._cmd_thermal` only catches `ThermalError` and
  `XpsHelperError` (`cli.py:432-437`), so a timeout escapes as a raw traceback through
  `_dispatch` (`cli.py:1002-1023`); `_cmd_internal_thermal` (`cli.py:258-260`) likewise lets the
  child die with a traceback instead of a clean `error:` message.
* **The worst-case child duration equals the parent timeout.** `set_thermal_mode` performs two
  `_execute` calls (write + read), each allowed 90 s = up to 180 s (`thermal.py:474,479,541`), while
  the helper parent allows `DEFAULT_TIMEOUT = 180.0` (`privileged.py:75`) *plus* interpreter start-up
  and task-scheduling latency. A slow-but-successful thermal set can therefore time out in the
  parent and be reported as failure.
* **Temp-file path is interpolated unescaped into a PowerShell single-quoted literal**:
  `thermal.py:503-505` (`-LiteralPath '__PAYLOAD_FILE__'`) and `thermal.py:536`
  (`script.replace("__PAYLOAD_FILE__", payload_path)`). A `%TEMP%` path containing a single quote
  (e.g. a profile directory `C:\Users\O'Brien\…`) breaks the script / could alter it. `mkstemp`
  creates the file 0600-style and it is removed in `finally` (`thermal.py:544-548`), so the
  confidentiality/leak side is fine; the quoting is the issue.
* **"Last JSON-looking line" heuristic** (`thermal.py:555-559`): takes the last line whose
  `lstrip()` starts with `{`, else the whole stdout. It works for the current script, but any
  trailing PowerShell warning/error record that starts with `{` would be parsed instead of the
  reply, and `proc.returncode` is never checked (`thermal.py:537-543`) — stderr is only consulted
  when stdout is empty (`thermal.py:550-554`). A child exiting 1 after printing a partial reply is
  not distinguished from success. Low probability, but this is an unverified-success surface in
  the transport itself.
* `_run_capability_script` is fine: it checks output shape, converts timeouts, and slices the JSON
  between the first `{` and last `}` (`thermal.py:407-417`); note it uses a different, stricter
  strategy than `_execute`, so the two transports disagree on how replies are parsed.

### 1.6 The buffer length is hardcoded while the docstring claims it is read from the descriptor

`thermal.py:138` sets `INTERFACE_BUFFER_SIZE = 32768` and `build_ustt_request` pads every frame to
that size (`thermal.py:241`). But the module docstring's recovered call chain
(`thermal.py:14-16`) says `SetUsttInformation` reads `InterfaceBufferSize`
(`WmiDescriptor.BufferLength`) — and the code never queries `WMI_Query`/`WmiDescriptor` for it; the
capability probe only reads SMBIOS (`thermal.py:316-379`). The parallel Dell analysis
(`docs/review/dell-reference.md:1001,1007-1014`) reports that Dell validates strictly: `MakeBiosCall`
throws if `buffer.Length != InterfaceBufferSize`, and `MINIMUM_INTERFACE_BUFFER_SIZE = 36`. So if
this machine's descriptor declared a length other than 32768, Dell would refuse the frame while
`xps-helper` would still send 32768 bytes, and the outcome would depend on the firmware's tolerance.
*Possible*; on the tested BIOS the frame is accepted, so 32768 is at least not rejected. What would
confirm: read `WmiDescriptor.BufferLength` (or `WMI_Query` instance properties) on the target machine
and compare — a read-only observation. Fix (not implemented) would be to use the descriptor value
with 32768 as a fallback; the docstring should not claim the size is queried when it is not.

---

## 2. `src/xpshelper/service.py`

### 2.1 The helper path disables the one verification the module exists to enforce

The module docstring (`service.py:1-8`) states the rule: "a write is not considered successful until
it has been read back". It holds for the in-process path, and not for the helper path:

* `set_charge` delegates first and returns immediately on success:
  `service.py:411-418` → persists `charge_mode/charge_start/charge_stop` and logs
  "charge configuration set … (via helper)".
* `_via_privileged_helper` appends `--no-verify` (`service.py:497-498`) with the comment "The child
  applies the same command; no need to verify twice."
* The child command is `cli._cmd_internal_charge` (`cli.py:384-410`): it skips the capability probe
  by design and calls `service.control.set_charge_config(config)`; on no exception it prints
  `applied {config.describe}` (`cli.py:409`) and exits 0. **No readback of any kind.** The only
  signal is `SetAttribute`'s per-attribute `Status` (see §4), which is the firmware's *claim*, not a
  read-back.
* So a firmware that accepts the attribute write but does not change the effective configuration
  (the exact silent-decline class `service.py:4-7` cites: "a profile change while a Thunderbolt dock
  is attached") is reported as success, persisted into `settings.json`, and then contradicted by the
  next status refresh (`service.set_charge`'s own in-process `_verify_charge` at
  `service.py:523-544` would have caught it; it is bypassed). The GUI then re-renders the old
  firmware value on the 5-second poll (`gui/app.py:747-754`), so the user sees "Charge setting
  applied: …" followed by the button reverting.

### 2.2 Verification that silently passes when it cannot verify

`_verify_profile` (`service.py:508-521`) and `_verify_charge` (`service.py:523-544`) return quietly
when the read-back raises (`service.py:512-514`, `526-528`) or when the read returns `None`
(`service.py:529-530`). Those code paths exist precisely because a read can fail (unelevated,
transient, password-protected). When it does, the call still returns success and the caller prints:

* `cli.py:237` "Thermal profile set to {label}."
* `gui/app.py:933` "Applied thermal profile: {label}."

This is a deliberate "best-effort" decision, but it means the same message means "verified" or
"could not check" with no distinction; there is no `verified: bool` in the result.

### 2.3 A failed/timed-out helper write can leave `settings.json` and firmware disagreeing

Because the parent only persists on success (`service.py:411-418`, `438-442`) and only *retries* on
success, the two sides can diverge in either direction:

* Helper runs but parent times out (`privileged.py:578-587`) → exception → no persist, but the child
  may already have written firmware. `settings.json` keeps the old value; `apply_saved`
  (`service.py:547-566`, when `apply_*_on_startup` is set) will silently re-apply the old value at
  the next start, undoing the user's change.
* In-process write succeeds, read-back verifies but persistence fails (disk full/permission):
  firmware changed, settings stale (`ConfigStore.save` raises at `service.py:160-166`).
* In-process write succeeds, read-back mismatch → exception → no persist, firmware changed.

There is no reconciliation step (e.g. re-read firmware and store the observed state) anywhere.

### 2.4 Helper routing edge cases

* `_should_use_helper` (`service.py:301-327`) correctly avoids delegating when already elevated, and
  treats probe failures as "do it in-process". `_via_privileged_helper` (`service.py:446-506`) has
  the same recursion guard first and unconditionally (good, and tested).
* Asymmetry: `set_thermal_mode` (`service.py:337-343`) returns whatever `_thermal_via_helper`
  reports and **does not compare it to the requested mode**, unlike `set_profile`'s `_verify_profile`.
  The child does verify today (`cli.py:243-262` → `thermal.set_thermal_mode`), so the parent trusts
  the child's self-report. If a stale/older helper build (the task points at an absolute path,
  `privileged.py:107-116`) returns a mismatched `current_mode` with exit 0, the parent will report
  success with no check. Adding `tables.current_mode != resolve_mode(mode) → raise` at the service
  layer would make the facade robust regardless of which child version runs.
* `_should_use_helper` for *reads* (`service.py:329-335`) means every GUI status poll can spawn a
  privileged task on a source run; see §5.2 for the consequence.

---

## 3. `src/xpshelper/privileged.py` — including the confirmed concurrency defect

### 3.1 The helper protocol and the collision mechanism (lead's report) — confirmed from code

**A. One well-known request file, no per-call identity.**

`privileged.py:184-195`:

```python
base = Path(tempfile.gettempdir()) / "xps-helper-privileged"
...
return base / f"request-{_client_id()}.json"
```

The path is derived from the user's SID only: **one path for the whole user**, not per process, thread
or operation. `run_via_helper` writes it (atomically, `privileged.py:556-563`) and then triggers the
task:

```python
os.replace(tmp_path, request_file)
proc = subprocess.run(["schtasks", "/run", "/tn", task_name], ...)
```

The per-call `out_file`/`err_file`/`code_file` paths *are* unique (`privileged.py:530-545`,
`tempfile.mkstemp`), so results cannot be misattributed — but the request itself has no identity.

**B. The task allows only one instance and ignores new starts.**

`privileged.py:265-267` (inside `install_script`):

```powershell
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::FromMinutes(10)) `
    -MultipleInstances IgnoreNew
```

`schtasks /run` returns success and the second start is **dropped**, not queued, while a child is
running. The parent then waits for a sentinel that will never be written.

**C. The child reads "the" file, not "its" file.**

`elevated_run.py:74-87` (no argument, the scheduled-task path) calls
`privileged.read_request()` (`privileged.py:203-226`) which opens the single known path, validates
age ≤ `REQUEST_MAX_AGE_SECONDS = 120` (`privileged.py:198-200`), and clears it in a `finally` *before
running the command*. Whichever request happens to be on disk is the one that executes.

**D. The parent does not clean up the request on failure — contradicting its own comment.**

`privileged.py:601-609`:

```python
finally:
    # The child removes the request itself once it has read it, so there is no
    # window where the parent deletes it out from under a starting child. We
    # only clear it here if the child never got that far.
    for path in paths.values():
        try:
            os.unlink(path)
        except OSError:
            pass
```

`paths` contains only `out_file/err_file/code_file`. The request file is **never** deleted here, and
there is no `clear_request()` call on the timeout/`schtasks`-failure paths — so the comment's "we only
clear it here if the child never got that far" is not implemented.

**E. The GUI makes collisions reachable in normal use.**

`gui/app.py:845-871` (`_run_read`):

```python
"""Run a read-only job without claiming the action slot.
...
Reads therefore do not serialise against anything; only writes and settings changes claim the slot.
"""
```

It neither checks nor sets `self._busy`; it just starts a thread (`gui/app.py:871`). The thermal read
is started with it (`gui/app.py:683`: `self._run_read(self.service.read_thermal_mode, done)`), and
`service.read_thermal_mode` routes through the helper on an unelevated process
(`service.py:329-335`). Meanwhile writes use `_run_async` (`gui/app.py:785-843`), and the periodic
status poll (`gui/app.py:873-899` → `service.status()` → `wmi.py:381-416`) can spawn a helper call for
ESIF readings too. Therefore:

* startup: `_apply_status` starts a helper-backed thermal read (`gui/app.py:764-774`); the next 5 s
  poll can start a helper-backed ESIF read while it is still running;
* a user clicks a thermal mode while such a read is in flight → write + read overlap;
* a charge write + a status poll overlap through the `--no-verify` child.

This matches the lead's observed "two overlapping `privileged-run` invocations both hung and timed out
at 180 s" exactly.

**F. Deterministic reproduction (protocol only; no hardware, no task launched).**
With `subprocess.run` and `request_path` monkeypatched to a scratch dir, two concurrent
`run_via_helper` calls produced:

```
requests seen at /run: [['cmd','/c','echo A'], ['cmd','/c','echo B']]
commands actually executed by the child(s): [['cmd','/c','echo B']]
callers: {'B': ('ok', 0),
          'A': ('error', 'HelperError',
                'The privileged helper did not report back within 2s, so nothing can be '
                'confirmed as changed.')}
```

A's request was overwritten before any child read it, A's command **never ran**, and A reported a
timeout. The same run also shows the parent does not delete its request on timeout.

### 3.2 Answers to the lead's (a)/(b)/(c)

**(a) Confirm or refute:** confirmed for every element above — single path (`privileged.py:184-195,
530,558-563`), `IgnoreNew` (`privileged.py:267`), child reads the shared file (`elevated_run.py:74-87`,
`privileged.py:203-226`), parent never removes it on failure (`privileged.py:601-609`), GUI read path
bypasses the serialisation slot (`gui/app.py:845-871`) and both reads and writes go through the
helper (`service.py:301-343,446-506`, `wmi.py:400-402`). Severity: **high** — it is reachable from two
ordinary UI interactions, and the failure mode is a 3-minute hang plus "nothing can be confirmed as
changed" for an operation that may have partially executed.

**(b) Severity and whether a partial/corrupted *result* is possible:**
* *Results are not misattributed.* The child writes each result into the paths carried by the request
  it read (`elevated_run.py:114-117`), so a parent can only see a sentinel for its own request. The
  worst case is a lost result (timeout), not another operation's output.
* *Commands can be swapped.* The executed command is "whatever JSON is on disk when the child reads
  it", which may belong to a different parent's operation; the parent that triggered that task run may
  have its own request skipped. In practice both are legitimate app commands, but the association
  parent→task→command is broken, so a write can be silently dropped while a read executes.
* *State can be corrupted in the "failed then applied later" direction.* On timeout the request file
  survives (it is only cleared by a child that reads it) and stays valid for
  `REQUEST_MAX_AGE_SECONDS = 120` (`privileged.py:198-200`). Any subsequent task start — another app
  call that writes its request first would overwrite it, but an *external* `schtasks /run`
  (documented as possible: `schtasks /run` on the task succeeds unelevated, `README.md:210-218`) or a queued start
  can execute the "failed" request. Net effect: user is told the write failed and the machine changes
  anyway (or the reverse), and `settings.json` is not updated because the parent already raised. This
  is a genuine partial/corrupted *state*, not just a timeout.
* *No duplicate execution:* `elevated_run` clears the request before running the command
  (`elevated_run.py:80-87` then `89-107`), so a second child finds nothing.
* Additional non-security damage: on timeout the parent deletes the sentinel paths
  (`privileged.py:605-609`) while a late child will happily re-create them via `_write`
  (`elevated_run.py:121-128`), leaking files in `%TEMP%`.

**(c) Minimal correct fix (not implemented here):**
1. **Give every operation its own request file** — `request-{sid}-{pid}-{uuid}.json` — and make the
   child *claim* it atomically rather than reading "the" file. The scheduled-task action is fixed and
   cannot take an argument (`privileged.py:240-247`), so the child must either scan the directory and
   `os.replace`/`CreateFile`-claim the oldest unclaimed request, or the parent must atomically swap a
   stable pointer file under a mutex. Per-call names also protect against a crashed or stale
   lock-holder.
2. **Serialise the round trip** with a per-user cross-process lock (named mutex via
   `CreateMutexW`, or an exclusive lock file) held from request write to sentinel read, so two app
   operations never share the channel. `IgnoreNew` can then stay (it becomes harmless).
3. **Delete our own request in `finally` on every exit path** (`privileged.py:601-609`), matching the
   comment that is already there.
4. **Parse the sentinel fail-closed** — empty/non-integer ⇒ `HelperError`, never `0` (see §3.3).
5. Optionally shorten the ESIF helper call timeout (`wmi.py:400`) and/or move it off the 5 s poll
   (`gui/app.py:873-899`), because a 180 s helper wait inside a 5 s poll is what holds the GUI busy
   slot long enough for the next click to collide.

### 3.3 False success: an empty or unparseable completion sentinel becomes exit code 0

`privileged.py:589-600`:

```python
def _read(key): ...
try:
    code = int(_read("code_file").strip() or 0)
except ValueError:
    code = 0
return HelperResult(exit_code=code, ...)
```

The completion sentinel is written by `elevated_run._write(request.get("code_file"), f"{code}\n")`
(`elevated_run.py:116-117`), where `_write` swallows `OSError` (`elevated_run.py:127-128`) — so a
failed write (e.g. disk full) leaves an **empty** file that is indistinguishable from the "child
finished successfully" sentinel. Demonstrated with a monkeypatched subprocess:

```
EMPTY-SENTINEL RESULT:  ok=True exit_code=0
GARBAGE-SENTINEL RESULT: ok=True exit_code=0
```

This is a false-success path in the one mechanism whose stated purpose is "the exit-code file …
proves the child finished rather than merely started" (`elevated_run.py:26-28`). The tests cover the
missing-file case (`tests/test_privileged.py:261-279`) but not the empty/garbage case.

### 3.4 The install self-test does not test the helper command it installs

`install_script`'s comment (`privileged.py:284-286`) says:

> "Self-test: prove the task can actually start the helper before declaring success. Registering a
> task that cannot run its own command is worse than not registering one, because it looks installed."

But the probe task is:

```powershell
$pa = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c echo ok > "' + $probe + '"')
```

(`privileged.py:290`). It creates a **second** task that runs `cmd.exe`, so it proves only that the
principal can start *some* task — never that `-Execute '<app>' -Argument '-m
xpshelper.elevated_run'` (`privileged.py:249-250,259-262`) works. The app-exe failure mode this is
meant to catch (GUI exe without `-m` dispatch — the bug documented at `privileged.py:126-132` and
`CHANGELOG.md:585-607`) is not exercised at all. `is_installed()` only checks that the action's
executable path exists (`privileged.py:357-406`), so a registered-but-nonfunctional helper reports
as installed.

Worse, the self-test's own error path reports success: `privileged.py:308-310`

```powershell
}} catch {{
    Write-Output ("self-test  : ERROR " + $_.Exception.Message)
}}
```

swallows the failure, leaves the main task registered, lets the completion marker be written
(`run_elevated_once`, `privileged.py:436-440`) and returns to `_cmd_helper`
(`cli.py:613-627`), which checks only `priv.is_installed()` and prints "installed: True" and
"Privileged actions now run without a UAC prompt." So an exception during the self-test still
produces an installed-looking, unverified helper.

The only test for this (`tests/test_privileged.py:421-430`) asserts that certain strings appear in
the script — it cannot catch either problem.

### 3.5 Command construction / quoting / injection

* `install_script` interpolates `exe` (an absolute app path) and `args` into single-quoted
  PowerShell literals without doubling embedded quotes (`privileged.py:249-262`), while the *task
  name* is properly escaped (`privileged.py:251`). A path containing `'` (a profile such as
  `C:\Users\O'Brien\…`) breaks the registration or splices PowerShell. Edge case, but the escaping
  is inconsistent with the careful `safe_name` handling two lines below.
* `_quote_windows` (`privileged.py:148-152`) is **dead code** — never called (`grep`); the actual
  quoting is `spawn_elevated` in `elevate.py:424`.
* The security note at `privileged.py:30-34` says "The task runs a fixed, absolute command line -- not
  arbitrary user input -- and this module never interpolates a caller-supplied string into it.
  Requests are passed by file, and the request file is validated before use." The file *does* carry an
  arbitrary argv (`privileged.py:547-554` copies `command` verbatim; `elevated_run.py:89-107` executes
  it), which is exactly what `xps-helper privileged-run -- <any command>` exposes (`cli.py:653-683`).
  So the helper is by design a prompt-free *arbitrary* elevated execution primitive for the installing
  user. Validation (`privileged.py:224-225`) only checks "is a dict with a non-empty command"; it does
  not constrain what the command is. The note should say this plainly — as written it invites a
  reviewer to conclude the opposite. (Design risk, labeled *possible* for the threat model: anything
  running as the same user can write `request-{sid}.json` in `%TEMP%` and start the task; whether that
  is acceptable is a product decision, but the documentation currently denies it.)
* `_task_action_path` (`privileged.py:330-354`) returns the first token anywhere in `schtasks /query
  /v /fo LIST` that looks like a drive path. Localised field labels are handled by matching the path
  shape, which is reasonable, but "first path-ish token in the whole output" can pick up a path from
  another field (e.g. an `Author` or `Start In` value) — *possible*, low impact; and when parsing
  fails it fails **open** (`privileged.py:395-398`, "Assume it works"), which is the deliberate
  trade-off but means a broken registered task still counts as installed (§3.4).
* `run_elevated_once`'s completion-marker check is sound (`privileged.py:490-498`), and the
  install/uninstall scripts genuinely fail loudly at the top level (`privileged.py:314-317`).

---

## 4. `src/xpshelper/backends/wmi_bios.py`

### 4.1 A partial multi-attribute write can leave Custom thresholds inconsistent with the mode

`set_charge_config` (`wmi_bios.py:831-866`) writes Custom as a three-attribute batch:

```python
writes = [
    (CUSTOM_START_ATTRIBUTE, str(config.start)),
    (CUSTOM_STOP_ATTRIBUTE, str(config.stop)),
    (attribute, config.mode.token),
]
```

The comment claims the ordering makes a partial failure safe:

> "Thresholds first, mode last: the mode write is what makes the firmware adopt them, so a failure
> part-way through cannot leave the machine in Custom mode with stale thresholds."
> (`wmi_bios.py:843-846`)

That is not true in two ways:

1. **The firmware applies attributes independently and keeps going after a refusal.**
   `WRITE_SCRIPT` loops over every write and catches per item (`wmi_bios.py:244-279`); there is no
   break. `_write_attributes` only inspects the collected results afterwards and raises on the first
   bad status (`wmi_bios.py:806-823`). So `start=60` can be applied and `stop=80` refused (status 4),
   leaving the firmware with a new start and the **old** stop — possibly `start > stop` or a gap
   `< 5`, i.e. an invalid Custom configuration — while the function raises and the caller reports
   failure.
2. **If the machine is already in Custom mode, the threshold writes are themselves live
   configuration.** No mode write is needed for them to take effect, so "mode last" does not make a
   partial threshold update harmless. The test
   `tests/test_wmi_bios.py:470-483` actually encodes this scenario (`write_statuses={"CustomChargeStart": 0,
   "CustomChargeStop": 4}`) but asserts only that the exception is raised — not that the state is
   safe.

There is also no rollback attempt: the retry path (`wmi_bios.py:855-866`) re-sends the whole batch
after an exception, which re-writes any attributes that already succeeded and repeats a firmware
round trip that may prompt for a BIOS password; if `_resolve_charge_attribute()` returns the same
name it re-raises the original error (`wmi_bios.py:860-862`).

### 4.2 No write in this backend is verified before success is reported

`set_profile`/`set_charge_config` trust the per-attribute `SetAttribute` `Status`
(`wmi_bios.py:806-823`, `status_to_exception` at `447-490`). There is no read-back here and none in
`base.collect_status`; the only read-back lives in `service._verify_charge`/`_verify_profile`, which
are skipped on the helper path (§2.1) and fail-open on read errors (§2.2). `status_to_exception(None)`
correctly raises (`wmi_bios.py:456-460`), so a missing status is not treated as success — that part
is right.

### 4.3 Optimistic attribute name then fallback

`_charge_attribute_name` returns the cached name or `ATTR_PRIMARY_BATT` without probing
(`wmi_bios.py:868-871`); on any failure the whole batch is retried after enumerating the attribute
table (`wmi_bios.py:855-866`). Consequences: (a) the first attempt can partially apply the threshold
writes before discovering the mode attribute name is wrong (see 4.1); (b) `except Exception` also
catches `BiosPasswordRequired`/transport errors and performs a multi-second attribute enumeration
before re-raising, which turns a clear error into a slower one; (c) the retry re-sends writes that
already succeeded. The "optimistic name" optimisation is defensible, but it makes the partial-write
window wider, not narrower.

---

## 5. `src/xpshelper/backends/wmi.py`

### 5.1 ESIF elevation fallback: recursion is guarded; results are consistent; cost is not

`_fill_esif_if_missing` (`wmi.py:381-416`):

* Guards recursion correctly: it returns early if elevated, if no helper is installed, **or if this
  process is the privileged child** (`priv.is_privileged_child()`, `wmi.py:398`). The child sets that
  marker via the request env (`privileged.py:552`), so the helper cannot re-enter itself.
* Cache coherence: `refresh()` does not cache (`wmi.py:352-379`); `_snapshot()` does
  (`wmi.py:418-425`); `service.status()` invalidates first (`service.py:239-244`). So a status
  refresh sees fresh data, and battery/temperature/fan readers share one snapshot, so they cannot
  disagree within a refresh.
* Temperatures are neither duplicated nor stale across sources: `temperatures_from_telemetry` returns
  the first source that produces readings (DCIM → LHM → DPTF → ACPI, `wmi.py:236-334`), and the DPTF
  zone list is replaced, not appended (`wmi.py:414`).

Problems:

* **The helper is called on the 5-second GUI poll.** When unelevated (the normal source-run case)
  `EsifDeviceInformation` returns nothing, so every poll invokes the privileged helper with the
  default 180 s timeout (`wmi.py:400-402`). One slow run holds the GUI worker slot for up to three
  minutes, which is the collision partner described in §3.1E.
* **`--esif-only` performs two full telemetry queries per invocation.** `cli.py:274-282` does
  `backend.refresh()` (line 278) and then `backend._snapshot()` (line 281); because `refresh()` never
  stores `self._cache`, `_snapshot()` calls `refresh()` again. Verified dynamically: one `--esif-only`
  invocation ran `refresh()` **twice**. The first result is discarded, so the child (and every poll
  that uses it) pays double PowerShell latency for one value. The comment at `cli.py:279-281` ("may
  have used the helper already; read the cache directly so `--esif-only` cannot recurse") is wrong on
  both counts: `_snapshot()` is not a cache read, and recursion is prevented by the child marker, not
  by this call.
* `--esif-only` also runs the **entire** `TELEMETRY_SCRIPT` (battery, DCIM, LHM, ACPI) although it
  only prints `esif_zones`, so the stated goal of "keeps the helper's job to one query"
  (`cli.py:270-272` region) is not met even before the double query.
* **Unconfirmed unit shown as confirmed:** DPTF zone labels append `f" ({power:.0f} mW)"`
  (`wmi.py:311-314`) while `CHANGELOG.md:46-49` says exactly that field's units "were never
  confirmed -- which is not evidence at all". The label presents the discredited value as milliwatts
  in the UI. *Possible* stale claim; confirming would need the DPTF ACPI spec/participant docs or a
  cross-check against a ring-0 power reading.

---

## 6. Stale/contradictory claims outside `thermal.py` (they explain the user's expectation)

| Claim still shipped | Where | Contradicted by |
|---|---|---|
| "Quiet: … CPU power is capped (~11 W on XPS 13)" | `model.py:123-132` | `thermal.py:163-201`, `CHANGELOG.md:67-72` |
| "Quiet and Cool hold PL1 around 11 W with ~18 W boost, so 'Quiet' is a real performance decision" | `model.py:134-142` | `CHANGELOG.md:41-72`; the PL1/PL2 actually observed on this machine are 46 W (`CHANGELOG.md:104-108`) |
| status line "Thermal profile : Quiet (CPU power capped)" and note "this profile caps sustained CPU power (~11 W on XPS 13)" | `cli.py:70-71`, `cli.py:238-239` | same |
| README example output "Thermal profile : Quiet (CPU power capped)" | `README.md:14` | same |
| "Status — thermal modes work … a write is confirmed by reading the value back out of firmware" | `README.md:220-234` | readback ≠ effect (§1.2); `CHANGELOG.md:62-65` |
| "The claim that Quiet 'limits sustained CPU power' … is gone, along with the wattage figures" | `CHANGELOG.md:67-72` | it is *not* gone: `model.py`, `cli.py`, `README.md` above |

`ThermalProfile.description` (`model.py:123-132`) is **never rendered anywhere in `src/`** (grep:
only `ChargeMode.description` is used, at `gui/app.py:702`), so the 11 W description is dead code,
but `caps_cpu_power` (`model.py:134-142`) *is* rendered by `cli.py:70-71,238-239` on models where the
`ThermalManagement` attribute exists. On this 7390 it never is (the attribute is absent), which is
why the claim is only latent here — and exactly why a test that "locks" it (§7) is doubly harmful.

The measurement that replaced the claim is itself weak, which matters for the audit's conclusion:
`scripts/mode_benchmark.py` runs **one** 6-second single-threaded integer loop per mode
(`scripts/mode_benchmark.py:46-80`), with 3 s settle, and the changelog reports 4 runs total with the
ranking flipping (`CHANGELOG.md:51-60`). A single core may never approach a 46 W PL1 (observed
`CHANGELOG.md:104-108`), so a PL1/PL2 change **cannot** show up in this test unless it is below
single-core power; it also cannot see fan-curve or temperature behaviour, which the docs then call
"most plausibly" the real effect (`CHANGELOG.md:63-65`). So "no measurable throughput change" is a
valid null result for *throughput*, but it is not evidence that the modes are inert, and vice versa
the 11 W claim is not evidence they work. What would confirm either: repeated/interleaved trials on a
multi-threaded load sized to exceed PL1, plus PL1/PL2 or fan-RPM reads (a ring-0 provider or an
external monitor). Also note `scripts/mode_benchmark.py:25` hardcodes
`C:\Users\Stark-Laptop\Desktop\XPS-Helper\src`, so the "kept so the measurement can be repeated"
script only runs on the developer's machine, and line 57 calls `thermal.set_thermal_mode` directly,
so it needs an already-elevated shell (no helper routing).

---

## 7. Test quality

### 7.1 Assertions that cannot fail (or cannot catch the bug they claim to guard)

* **`tests/test_thermal.py:101-112`** — `test_write_frame_of_mode_zero_still_sets_the_write_flag`
  ends with:
  ```python
  src = thermal._execute.__doc__ or ""
  assert "cbArg1" in src or True  # behaviour is covered by the hardware run
  ```
  The `or True` makes it literally unfailable, and `_execute`'s docstring is "Send one DA command and
  decode the reply." (contains no `cbArg1`). The body before it asserts
  `build_ustt_request(0)` has `cbArg1 == 0` — i.e. asserts a **read** frame is a read frame, in a test
  named "write frame of mode zero". The override at `thermal.py:519-525` has no test at all.
* **`tests/test_thermal.py:158`** — `assert thermal.USTT_LAYOUT_CONFIRMED is True` sits inside
  `test_thermal_table_modes_match_dells_flags_enum`. It asserts a module constant; the constant is
  never read by production code (§1.3), so the "test" guards nothing — and it would *fail* if someone
  correctly re-enabled the documented write gate by setting it `False`.
* **`tests/test_privileged.py:62-67`** — `test_task_name_is_quoted_safely`:
  `assert "Remove-Item C:\\ -Recurse" not in script or "''" in script`. The hostile input itself is
  `"Evil'; Remove-Item C:\\ -Recurse; '"`, which on insertion becomes `Evil''; …`, so `"''" in script`
  is true *because of the attack string*. The first assertion can never fail for this input. The
  second assertion later in the test (`assert "Evil''; Remove-Item" in script`) does the real work.
* **`tests/test_doctor.py:142-145`** — `test_doctor_reports_platform_line` uses `check_named()`,
  which already raises unless it finds a check whose name contains the needle (`tests/test_doctor.py:28-32`),
  then asserts `needle in check_named(report, needle).name`. The final assertion is guaranteed by the
  helper it calls; the parametrisation has a single value.
* **Source-text "regression guards"** — these assert that a line exists, not that the behaviour works:
  `tests/test_elevate.py:390-393` ("CompositeControlBackend"/"selected()"/"access_denied" in source),
  `tests/test_elevate.py:396-409` (`"self._busy = False" in source`; that string also appears in a
  different method, and the test cannot detect a wrong-but-present assignment),
  `tests/test_elevate.py:412-420` (`'"gui"' in source`), `tests/test_wmi_bios.py:539-553`
  (`"Cannot express" in WRITE_SCRIPT or "System.Array" in WRITE_SCRIPT` — a comment substring),
  `tests/test_thermal.py:263-272` (asserts `"$m.IsStatic"` and `"returned no tables"` appear in the
  script), `tests/test_thermal.py:255-260` (asserts strings are absent — cannot detect a write added
  as `$x.SetAttribute(...)`, and the capability probe *does* load and reflectively invoke Dell's
  assemblies, `thermal.py:328-350`, so "read-only" is a property of Dell's parser, not something this
  test checks).
* **`tests/test_thermal.py:216-230`** — the only test that exercises `probe()` against real firmware
  is `skipif(sys.platform != "win32")` and its first assertion is the tri-state tautology
  `assert cap.acpi_wmi_supported in (True, False, None)`; everything else is conditional, so on a
  machine where Dell's assemblies are absent it asserts almost nothing.
* **`tests/test_wmi_bios.py:779-808`** — the hidden-window test asserts `creationflags` (which the
  monkeypatched runner receives) and only conditionally checks `startupinfo`
  (`if hasattr(subprocess, "STARTUPINFO")`), so on Linux CI it silently asserts less than its name
  implies.

### 7.2 Tests that lock in the wrong behaviour

* **`tests/test_model.py:113-117`** — `test_power_capping_profiles` asserts
  `ThermalProfile.QUIET.caps_cpu_power` / `COOL` are true. That property is the implementation of the
  disproven "~11 W cap" claim (§6); the test will fail if the claim is corrected, so it actively
  guards the bug. This is the clearest example in the suite of a test whose purpose has inverted.

### 7.3 Broken/duplicated test bodies (merge damage, currently harmless)

* `tests/test_privileged.py:567-582` — the body of `test_an_unreadable_task_action_is_treated_as_valid`
  continues after its final `assert` with a dangling docstring and three statements
  (`monkeypatch.delattr(... "frozen")`, `argv = priv.self_invocation(...)`, assertion on the source
  form) that clearly belonged to a separate test whose `def` line was lost. It runs by accident; no
  test name describes it.
* `tests/test_privileged.py:628-681` — `test_write_routing_raises_when_the_helper_fails` contains
  three near-identical copies of its own body, separated by docstrings, with one copy missing the
  `monkeypatch.delenv(ENV_PRIVILEGED_CHILD)` line. Passes, but suggests botched automated editing.
* `tests/test_gui_capabilities.py:114-118` — duplicate empty `# Thermal` section header with no
  thermal tests under it (the thermal tests are further down at 188+).

### 7.4 Behaviour with no test at all (priority order)

1. **`thermal.set_thermal_mode` / `read_thermal_mode` / `_execute`** — zero unit tests. The central
   user-facing feature is covered only by "verified on real hardware" prose. No test that a mismatch
   raises, no test of the write-then-read sequence, no test of `write.error` handling, no test of the
   `TimeoutExpired` path, no test of the reply-parsing heuristic.
2. **`build_ustt_request(..., aac=…)`** — no test; one would immediately show the parameter is
   ignored.
3. **`cli._cmd_internal_thermal` / `cli._cmd_internal_charge`** — the privileged child implementations
   (the code that actually performs the elevated write) have **zero** tests. Only the argv that
   reaches them is asserted (`tests/test_privileged.py:320-348`).
4. **`service.set_thermal_mode` / `_thermal_via_helper` write path** — only `read_only=True` is
   tested (`tests/test_privileged.py:600-625`); nothing asserts the parent checks the requested mode,
   and nothing asserts the target-vs-readback relationship.
5. **Helper concurrency** — no test drives two overlapping `run_via_helper` calls; the confirmed
   defect (§3.1) is outside the suite's model of the protocol. GUI `_run_read`-vs-`_busy` has no test
   either.
6. **Empty/garbage completion sentinel → exit 0** — untested; only the missing-file timeout is tested
   (`tests/test_privileged.py:261-279`).
7. **`wmi._fill_esif_if_missing` and `--esif-only`** — no test; the double-refresh (§5.1) is
   unguarded.
8. **`wmi_bios.set_charge_config` partial-failure state** — `tests/test_wmi_bios.py:470-483` asserts
   only that an exception is raised, not the resulting firmware state (which is the actual risk).
9. **Thermal success messages** — no test of `cli.py:429` (`Thermal mode applied: …`) or of
   `internal-charge`'s `applied …` line; nothing in the CLI test file touches the `thermal`
   subcommand at all (`tests/test_cli.py` covers profile/charge/doctor/settings only).

### 7.5 Platform dependence

The suite is currently clean on Windows: 512 collected, 6 skipped, and each skip is a deliberate
platform branch (`tests/test_cctk_backend.py:263-264`, `tests/test_gui_helpers.py:160-161`,
`tests/test_wmi_backend.py:217-219`, `tests/test_wmi_bios.py:282-285`,
`tests/test_wmi_diagnose.py:23-24,131-132`). Symmetrically, 8 Windows-only tests skip elsewhere
(`tests/test_thermal.py:216`; `tests/test_privileged.py:196,233,261,282,684,710,730`). That is the
post-fix shape, and the comments at `tests/test_thermal.py:236-239` and
`tests/test_wmi_bios.py:284-285` document the two CI breaks. The residual risk is that the *only*
real end-to-end coverage of the request-file/schtasks protocol, the install/uninstall flow and the
predicate `probe()` are Windows-only, so Linux CI (the usual CI runner) validates almost none of the
privileged machinery; and the tests that do run on Linux that touch `sys.platform` do so by
monkeypatching a global (`tests/test_privileged.py:551,562,574`;
`tests/test_wmi_bios.py:785`; `tests/test_wmi_diagnose.py:34`), which is process-global state in a
test session — safe today only because `pytest` runs sequentially.

---

## 8. Inventory: places that can show success without a verified effect

| Message / claim | Site | What is actually verified |
|---|---|---|
| "Thermal mode applied: X" | `cli.py:429` | stored byte equals X (§1.2) |
| GUI mode buttons re-render as applied | `gui/app.py:635-651` | stored byte via `current_mode_name` |
| "Thermal profile set to X" / "Applied thermal profile" | `cli.py:237`, `gui/app.py:933` | read-back, but silently skipped if the read raises (`service.py:512-514`) |
| "Charge setting applied" (GUI), "Battery charge setting applied" (CLI, helper path) | `gui/app.py:980`, `cli.py:507` | **nothing** on the helper path (`--no-verify`, §2.1) |
| child "applied {config.describe}" | `cli.py:409` | `SetAttribute` status only; no read-back |
| "installed: True" / "Privileged actions now run without a UAC prompt" | `cli.py:613-627` | task exists + exe path exists; self-test does not test the action (§3.4) |
| README "a write is confirmed by reading the value back out of firmware" | `README.md:232-234` | stored byte (§1.2) |
| status/`profile` "CPU power capped (~11 W)" | `cli.py:70-71,238-239`, `model.py:123-142`, `README.md:14` | nothing; claim disproven by the project's own doc (`CHANGELOG.md:67-72`) |
| DPTF "(NNN mW)" zone label | `wmi.py:311-314` | unit never confirmed (`CHANGELOG.md:46-49`) |

---

## 9. What specifically explains "works but no effect"

1. **The write is real; the effect is not verified.** The tool changes a firmware byte
   (`thermal.py:474`) and confirms the byte (`thermal.py:479-485`). Nothing in the codebase reads
   a power limit, fan speed or temperature to confirm the firmware *acted* on the index. If the
   firmware stores the index for Dell's software/the OS but does not apply it (or applies it only as
   a fan curve that this model cannot read, `thermal.py:198-199`), every visible signal in XPS Helper
   is still a success.
2. **The project's own measurement agrees with the user.** `CHANGELOG.md:41-72` records that the
   modes read back correctly and produce no measurable throughput difference; the honest text exists
   in `thermal.py:163-201`. Yet the set path prints an unqualified "Thermal mode applied"
   (`cli.py:429`) and the shipped docs still advertise an 11 W CPU cap (§6). The user experience is
   therefore "the app says it worked, the machine feels the same" — which is precisely the reported
   complaint.
3. **On the charge path the success can be even less grounded**, because the helper path disables the
   read-back entirely (§2.1) and persists the requested value (§2.3); the next status refresh then
   shows the firmware's unchanged value.
4. **Several failures are reported as success and several successes as failure** (empty sentinel §3.3;
   concurrency timeouts §3.1; read-back misdiagnosis §1.2) which makes the tool's own output
   unreliable as evidence either way.
5. **The measurement that "proved" no effect is not strong enough to support the stronger claim**
   (single-thread 6 s loop, n≈2 per mode, no power/fan telemetry, §6). So the current state is: the
   tool demonstrably stores the mode; whether the firmware applies it is still an open question that
   this code cannot answer.

---

## 10. Severity summary

| # | Defect | File:line | Severity |
|---|---|---|---|
| 1 | Readback presented as proof of application | `thermal.py:463-485`, `cli.py:429`, `README.md:232-234` | High (core user question) |
| 2 | Charge write via helper unverified (`--no-verify`, child prints "applied", parent persists) | `service.py:497-498`, `cli.py:384-410`, `service.py:411-418` | High |
| 3 | Privileged helper concurrency (shared request file + IgnoreNew + GUI read bypass) | `privileged.py:184-195,267,530,558-563,601-609`, `gui/app.py:845-871` | High |
| 4 | Empty/garbage sentinel ⇒ exit 0 success | `privileged.py:596-599` | Medium-High |
| 5 | Install self-test tests `cmd.exe`, not the helper; catch path reports success | `privileged.py:284-313` | Medium-High |
| 6 | Stale 11 W/cap claims + dead `USTT_LAYOUT_CONFIRMED` gate | `model.py:123-142`, `cli.py:70-71,238-239`, `README.md:14`, `thermal.py:38-45,72-74,217` | Medium |
| 7 | Partial Custom-threshold write can leave inconsistent firmware state | `wmi_bios.py:843-853`, `244-279`, `806-823` | Medium |
| 8 | Thermal read-back failure misreported as "mode did not change" | `thermal.py:479-484` | Medium |
| 9 | Helper install quoting not escaped for `exe`/`args` | `privileged.py:249-262` | Low-Medium |
| 10 | `--esif-only` double full telemetry refresh | `cli.py:274-282`, `wmi.py:352-379,418-421` | Low-Medium (latency) |
| 11 | `aac` parameter silently ignored (identical wire bytes to Dell's null-AAC path — not the cause of "no effect") | `thermal.py:220-241` | Low (latent) |
| 12 | `_execute` post-builder rewrite is dead code | `thermal.py:519-525` | Low (maintainability) |
| 13 | `TimeoutExpired` escapes as non-`ThermalError`; 90 s×2 vs 180 s parent timeout | `thermal.py:537-543`, `privileged.py:75` | Low-Medium |
| 14 | Hardcoded 32768 buffer vs descriptor-declared `BufferLength` claimed in docstring | `thermal.py:14-16,138,241` | Low (possible) |
| 15 | Dead code / stale comments (`_quote_windows`, `_package_root`, duplicate flag) | `privileged.py:148-152`, `service.py:169-175`, `thermal.py:74,217` | Low |
| 16 | Test suite: tautologies, wrong-claim lock-in, missing coverage, merge damage | §7 | Medium |

**Uncertainty labels.** Everything in §1-§5 is confirmed by reading the code (and where noted, by a
monkeypatched simulation that never touched firmware). Items explicitly marked *possible* are:
whether the single-thread benchmark can see a PL1 change (§6), whether the descriptor's buffer length
differs from the hardcoded 32768 (§1.6), whether DPTF "Power" is milliwatts (§5.1), and whether
`_task_action_path` can pick a path from the wrong field (§3.5). Each says what would confirm it.
The `aac` question is not left open: the repo's own Dell-IL analysis
(`docs/review/dell-reference.md:35-40,146-147,284-301`) proves the emitted bytes match Dell's
null-AAC write, so it is not a "no effect" cause — only unused API surface (§1.1).
