"""Doing privileged work without a UAC prompt on every use.

The problem
-----------
Changing a BIOS setting needs administrator rights. The naive answer -- re-launch
elevated on each action -- shows a UAC prompt every single time, which makes the
GUI unusable for quick profile switching.

How this is solved (and how Dell solves it)
-------------------------------------------
`Dell.CommandPowerManager.Service` is a COM+ component that is *already running
elevated*; Dell's unelevated UI delegates to it over an authenticated pipe. Dell's
own code has a `UseComponentService` switch and `VerifyComponentServiceAccess()`
for exactly this, which is why Dell never prompts.

The same shape is used here, without depending on Dell's software:

1. **Install once, elevated.** A Scheduled Task is registered with
   ``RunLevel = Highest`` and a trigger that only the current user can fire.
2. **Trigger freely.** ``schtasks /run`` from an unelevated process starts that
   task *without* a UAC prompt, because the elevation decision was already made
   when the task was registered.
3. **Return the result.** The task runs the app's own ``elevated_run`` entry point,
   which writes stdout/stderr and an exit-code file. The exit-code file is written
   last and doubles as the completion sentinel.

Because the task action is fixed it cannot be handed a request path per
invocation. The parent therefore gives every call its own uniquely named request
file and the child *claims* one atomically (an exclusive ``request-*.json.claimed``
marker next to it), so no request can ever overwrite, or be read by the wrong
call. A cross-process lock around the whole round trip means only one
request exists at a time in the first place; the claim keeps that true even if a
stale scheduled-task instance from a crashed call starts late.

This is also why a Scheduled Task rather than a Startup shortcut: a shortcut
cannot elevate silently.

Security notes
--------------
The task runs a fixed, absolute command line -- not arbitrary user input -- and
this module never interpolates a caller-supplied string into it. Requests are
passed by file, claimed exactly once, validated before use, and deleted whether
the call succeeds, fails or times out.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import constants as C
from .procutil import hidden_process_kwargs, windowless_interpreter

log = logging.getLogger(__name__)

#: Name of the Scheduled Task that runs the privileged helper.
TASK_NAME = "XPS Helper Privileged Helper"

#: Set in the environment of the privileged child.
#:
#: This is a **recursion guard**, and it exists because a real defect shipped
#: without it: the elevated child ran the same high-level command, decided it
#: needed a privileged helper, and started another task -- which started another
#: child, and so on. The result was a pile of hung processes and a 180 s timeout
#: with no useful error. Relying on an elevation *check* to break that loop is
#: fragile (a failed token query silently reads as "not elevated"); an explicit
#: marker cannot be wrong.
ENV_PRIVILEGED_CHILD = "XPSHELPER_PRIVILEGED_CHILD"


def is_privileged_child() -> bool:
    """Whether this process was started by the privileged helper."""
    return os.environ.get(ENV_PRIVILEGED_CHILD) == "1"

#: How long to wait for the privileged helper to report back.
DEFAULT_TIMEOUT = 180.0

POLL_SECONDS = 0.15

#: How long a caller waits for an *earlier* privileged round trip to finish
#: before it gives up with an explicit error. The round trip itself is bounded by
#: ``DEFAULT_TIMEOUT``; this wait is deliberately longer, because the point of
#: the lock is that a second caller *queues* rather than colliding or failing.
LOCK_WAIT_SECONDS = DEFAULT_TIMEOUT + 30.0

#: How long an exit-code file may exist without containing a valid integer before
#: it is judged broken. The child opens the file and writes it in one go, so an
#: empty file can be observed for a few microseconds; anything still empty or
#: non-numeric after this grace period is a crashed or interrupted child and must
#: be reported as a failure, never as exit code 0.
SENTINEL_GRACE_SECONDS = 0.5


class HelperError(RuntimeError):
    """The privileged helper could not be used."""


class HelperNotInstalled(HelperError):
    """No privileged helper is registered yet."""


@dataclass
class HelperResult:
    """Outcome of one privileged run."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def __str__(self) -> str:  # pragma: no cover - display helper
        return f"exit={self.exit_code}"


# ---------------------------------------------------------------------------
# Cross-process serialisation
# ---------------------------------------------------------------------------
# Two privileged operations must never be in flight at once. The Scheduled Task
# is a single shared resource: while a helper child is starting, a second
# caller's request could be consumed by the first caller's child, or the second
# ``schtasks /run`` could be ignored because an instance of the task is already
# running. Either way work is silently dropped and the caller waits out its whole
# timeout -- the defect this lock exists to fix.
#
# The primitive is OS-owned, so a crashed process cannot leave it held: a Windows
# named mutex is released when its owner dies (and ``WaitForSingleObject`` reports
# WAIT_ABANDONED, which lets the next caller carry on), and a POSIX ``flock`` is
# released when the process exits and its descriptor is closed. A lock *file* with
# an msvcrt.locking record would work too; the named mutex is preferred because
# abandonment is detected explicitly rather than inferred from an error code.

#: Windows kernel32 statuses returned by ``WaitForSingleObject``.
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF

#: Thread-local slot naming the request file of the round trip running in this
#: thread. It exists so that :func:`request_path` stays useful to callers (and
#: tests) that want "the request file for this operation" while the function is
#: no longer a single, shared, well-known path.
_ACTIVE_REQUEST = threading.local()


@functools.lru_cache(maxsize=1)
def _client_id() -> str:
    """A stable identifier for the current user, for lock and request filenames.

    The user's SID is used rather than the account name: SIDs are unique, stable,
    and contain nothing that needs quoting. Cached because every privileged call
    asks for it a few times and ``whoami`` is a subprocess.
    """
    sid = None
    if sys.platform == "win32":
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv
                ["whoami", "/user", "/fo", "csv", "/nh"],
                capture_output=True,
                text=True,
                timeout=20,
                **hidden_process_kwargs(),
            )
            # "DOMAIN\user","S-1-5-21-..."
            parts = [p.strip().strip('"') for p in (proc.stdout or "").split(",")]
            for part in parts:
                if part.startswith("S-1-"):
                    sid = part
                    break
        except (OSError, subprocess.TimeoutExpired):
            sid = None
    if not sid:
        sid = f"uid{os.getuid()}" if hasattr(os, "getuid") else "unknown"
    return "".join(ch for ch in sid if ch.isalnum() or ch == "-")


def _lock_name() -> str:
    """The cross-process mutex name.

    ``Local\\`` puts it in the per-session namespace, and the SID keeps different
    signed-in users from blocking each other. The elevated child and the
    install-time self-test share it with the unelevated parent because they all
    run in the same user session.
    """
    return f"Local\\XPSHelper.PrivilegedHelper.{_client_id()}"


def _lock_file() -> Path:
    """POSIX lock file. Deliberately outside the request directory.

    Keeping it out of the request directory means that directory contains only
    actual round-trip artefacts, which makes "is this call's request gone?" checks
    unambiguous.
    """
    return Path(tempfile.gettempdir()) / f"xps-helper-privileged-{_client_id()}.lock"


def _lock_timeout_error(wait: float) -> HelperError:
    return HelperError(
        "Another privileged operation is still in progress: the privileged-helper "
        f"lock was not released within {wait:.1f}s. This call was NOT run, so "
        "nothing was changed; retry once the other operation has finished."
    )


@contextlib.contextmanager
def _windows_mutex(wait: float) -> Iterator[None]:
    """Hold the Windows named mutex for the duration of the block.

    The ctypes import and ``WinDLL`` lookup are inside the function on purpose:
    this module is imported on POSIX (the unit tests run on Linux), where
    ``ctypes.WinDLL`` does not exist.
    """
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.ReleaseMutex.restype = ctypes.c_int
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.CreateMutexW(None, 0, _lock_name())
    if not handle:
        raise HelperError(
            "could not create the privileged-helper lock "
            f"(Windows error {ctypes.get_last_error()}); nothing was changed."
        )
    try:
        millis = max(0, min(int(wait * 1000), _INFINITE - 1))
        status = kernel32.WaitForSingleObject(handle, millis)
        if status == _WAIT_ABANDONED:
            # The previous owner died without releasing the mutex. The OS hands
            # ownership to us, which is exactly the crash-safety we need.
            log.warning(
                "the previous privileged operation exited without releasing its "
                "lock; continuing with the lock held."
            )
        elif status == _WAIT_TIMEOUT:
            raise _lock_timeout_error(wait)
        elif status != _WAIT_OBJECT_0:
            raise HelperError(
                "could not acquire the privileged-helper lock "
                f"(Windows status {status}); nothing was changed."
            )
        try:
            yield
        finally:
            kernel32.ReleaseMutex(handle)
    finally:
        kernel32.CloseHandle(handle)


@contextlib.contextmanager
def _posix_flock(wait: float) -> Iterator[None]:
    """Hold an ``flock`` on the lock file for the duration of the block.

    Only used off Windows (and by the test suite, so the serialisation behaviour
    is exercised on Linux CI too). ``flock`` locks belong to the open file
    description, so a second acquisition from anywhere -- another process, or
    another descriptor in this one -- waits, and process death releases the lock.
    """
    import fcntl

    path = _lock_file()
    try:
        handle = open(path, "a+b")  # noqa: SIM115 - closed in finally
    except OSError as exc:
        raise HelperError(
            f"could not open the privileged-helper lock file {path}: {exc}"
        ) from exc
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise _lock_timeout_error(wait) from None
                time.sleep(min(POLL_SECONDS, 0.05))
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextlib.contextmanager
def _helper_lock(wait: float) -> Iterator[None]:
    """Serialise privileged round trips across processes (and threads)."""
    if sys.platform == "win32":
        with _windows_mutex(wait):
            yield
    else:
        with _posix_flock(wait):
            yield


# ---------------------------------------------------------------------------
# Where the helper lives
# ---------------------------------------------------------------------------
def helper_command() -> list[str]:
    """The absolute command the Scheduled Task runs.

    The interpreter is deliberately the **windowless** sibling (``pythonw.exe``)
    when it exists. ``python.exe`` is a console program, so every launch of the
    scheduled task made Windows allocate a console window: a black rectangle
    flashing on screen for each privileged operation. ``pythonw.exe`` is the same
    interpreter with no console subsystem, so no window is created at all --
    nothing to hide after the fact. Frozen builds re-run their own executable
    (there is no sibling interpreter); a source checkout re-enters the package.
    Either way the target is an absolute path with no user input in it, which is
    what makes it safe to store in a task definition.

    A task registered by an older build keeps its old ``python.exe`` action until
    it is reinstalled; :func:`xpshelper.elevated_run.main` still hides that
    window, but only a reinstall removes the flash entirely.
    """
    return [windowless_interpreter(), "-m", "xpshelper.elevated_run"]


def self_invocation(args: Sequence[str]) -> list[str]:
    """An argv that re-enters this program with ``args``, frozen or not.

    Frozen builds dispatch through the executable's own entry point, which
    understands ``-m xpshelper``; a source checkout needs the interpreter and
    ``-m`` explicitly. Building this in one place keeps callers from hardcoding
    ``[sys.executable, "-c", ...]``, which silently breaks once packaged: in a
    frozen build ``sys.executable`` is the app, not Python.

    In a frozen build this deliberately prefers the **console** executable over
    whichever one is running. The GUI is built with ``console=False`` and has no
    subcommands at all, so having it re-invoke itself for CLI work fails with
    ``unrecognized arguments: internal-thermal`` and the thermal buttons silently
    stop working. Both executables ship side by side, so the sibling is used.
    """
    if getattr(sys, "frozen", False):
        return [str(_console_executable()), *args]
    return [str(Path(sys.executable).resolve()), "-m", "xpshelper", *args]


def _console_executable() -> Path:
    """The console build beside the running executable, if there is one."""
    running = Path(sys.executable).resolve()
    sibling = running.with_name(f"{C.APP_NAME}.exe")
    if running.name.lower() != sibling.name.lower() and sibling.exists():
        return sibling
    return running


def _quote_windows(parts: Sequence[str]) -> str:
    """Quote an argv for the Scheduled Task action's command line."""
    import subprocess as sp

    return sp.list2cmdline([str(p) for p in parts])


def request_dir() -> Path:
    """Directory holding the per-call request files the child claims from.

    It is per-user (``%TEMP%`` on Windows, the user's temp directory elsewhere)
    and contains only round-trip artefacts.
    """
    base = Path(tempfile.gettempdir()) / "xps-helper-privileged"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _new_request_path() -> Path:
    """A fresh, unique request path. Never returns the same path twice."""
    return request_dir() / (
        f"request-{_client_id()}-{os.getpid()}-{uuid.uuid4().hex}.json"
    )


def request_path() -> Path:
    """The request file of the privileged call running in this thread.

    A Scheduled Task's action is fixed, so it cannot be handed a per-invocation
    path; the parent therefore writes a *uniquely named* request file per call
    and the child claims one atomically (see :func:`read_request`). This helper
    returns the active call's file when called from inside
    :func:`run_via_helper`, and a new unique path otherwise -- it is never a
    single shared, well-known path, which is what made overlapping calls
    overwrite each other.
    """
    active = getattr(_ACTIVE_REQUEST, "path", None)
    if active is not None:
        return Path(active)
    return _new_request_path()


#: A request older than this is treated as stale and refused. Without it, a
#: leftover file could be replayed by anyone able to start the task.
REQUEST_MAX_AGE_SECONDS = 120.0


def _unlink(path: Path | str | None) -> None:
    """Best-effort delete; cleanup paths must never raise."""
    if not path:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def _claim_request(source: Path) -> Path | None:
    """Mark one request as owned by this process, or None if someone beat us.

    The claim is a ``O_CREAT | O_EXCL`` marker file next to the request. Creating
    a file that must not already exist is atomic on both Windows and POSIX, so
    exactly one child can win even when several start at the same time. (A
    rename-based claim is *not* safe here: on some Windows filesystems two
    concurrent renames of the same source both report success.)

    The request itself is left in place for the caller to read and consume; the
    marker is removed by the caller once the request is handled.
    """
    claimed = source.with_name(source.name + ".claimed")
    try:
        handle = os.open(claimed, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    except OSError:
        return None
    os.close(handle)
    if not source.exists():
        # The parent deleted the request (timeout) between our directory scan and
        # the claim. Drop the marker so it cannot block a future call.
        _unlink(claimed)
        return None
    return claimed


def _load_request(target: Path, *, consume: bool) -> dict[str, Any]:
    """Validate a request file, refusing stale or malformed ones.

    ``consume`` removes the file once it has been read (the child path), so a
    consumed request cannot be replayed.
    """
    try:
        age = time.time() - target.stat().st_mtime
    except OSError as exc:
        raise HelperError(f"no pending privileged request at {target}: {exc}") from exc
    if age > REQUEST_MAX_AGE_SECONDS:
        _unlink(target)
        raise HelperError(
            f"the privileged request at {target} is {age:.0f}s old and was refused "
            "as stale."
        )
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        if consume:
            _unlink(target)
        raise HelperError(f"could not read the privileged request: {exc}") from exc
    if not isinstance(data, dict) or not data.get("command"):
        if consume:
            _unlink(target)
        raise HelperError("the privileged request contained no command.")
    if consume:
        _unlink(target)
    return data


def read_request(path: Path | None = None) -> dict[str, Any]:
    """Read and validate a privileged request (called by the elevated child).

    With an explicit ``path`` the file is only validated -- used by tests and for
    diagnostics. With no argument the child must *claim exactly one* pending
    request: an exclusive ``*.claimed`` marker is created next to the oldest
    ``request-*.json`` before it is read, so two children can never both execute
    the same request, and a leftover file cannot be replayed.
    """
    if path is not None:
        return _load_request(Path(path), consume=False)

    directory = request_dir()
    try:
        candidates = sorted(
            (entry for entry in directory.glob("request-*.json") if entry.is_file()),
            key=lambda entry: (entry.stat().st_mtime, entry.name),
        )
    except OSError as exc:
        raise HelperError(
            f"could not look for a pending privileged request in {directory}: {exc}"
        ) from exc
    if not candidates:
        raise HelperError(f"no pending privileged request in {directory}.")

    for candidate in candidates:
        claimed = _claim_request(candidate)
        if claimed is None:
            # Another child won the claim race and owns that request now.
            continue
        try:
            return _load_request(candidate, consume=True)
        finally:
            # The marker only claims the request; it is not needed once the
            # request itself has been read and consumed (or refused).
            _unlink(claimed)

    raise HelperError(
        f"no pending privileged request in {directory} that this process could "
        "claim: another child won the race."
    )


def clear_request(path: Path | None = None) -> None:
    """Remove a request so it cannot be replayed.

    With an explicit path, that file is deleted. With no argument -- the way the
    elevated child calls it after handling a request -- only claim leftovers from
    an interrupted child are removed; a *pending* request is never deleted
    blindly, because it could belong to another caller.
    """
    if path is not None:
        _unlink(path)
        return
    directory = request_dir()
    for leftover in list(directory.glob("request-*.claimed")):
        _unlink(leftover)


def _sweep_orphaned_requests() -> None:
    """Drop request artefacts left by a crashed caller.

    Only called while holding the cross-process lock, when no other caller can
    own any of these files: a file that exists there is an orphan from a process
    that died mid-round-trip. Removing it is what stops a timed-out write from
    being executed by a later task start.
    """
    directory = request_dir()
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.is_file():
            continue
        if entry.name.startswith("request-") or entry.name.startswith(
            "xps-helper-req-"
        ):
            log.warning(
                "removing an orphaned privileged-helper request file: %s", entry
            )
            _unlink(entry)



# ---------------------------------------------------------------------------
# Installing / removing the helper
# ---------------------------------------------------------------------------
def _ps_quote(value: str) -> str:
    """A single-quoted PowerShell literal; doubling is the only escaping needed."""
    return "'" + str(value).replace("'", "''") + "'"


def install_script(task_name: str = TASK_NAME) -> str:
    """PowerShell that registers the privileged helper. Requires elevation once.

    The action is a **fixed** command line pointing at the app's elevated runner
    with no arguments, because a Scheduled Task's action cannot vary per
    invocation. Each request therefore travels through a uniquely named file that
    the child claims -- see :func:`request_path` and :func:`read_request` -- which
    is also what keeps user input out of the task definition entirely.

    The script finishes with a **real self-test**: it writes a valid request for
    the task it just registered, starts *that* task, and requires the child to
    report a zero exit code and the probe's output. The old version started a
    second task that ran ``cmd.exe`` directly, so it passed even when the
    registered helper could not run at all, and its failure branch still printed
    ``installed: True``. A failed self-test now unregisters the task and fails the
    install.
    """
    exe = helper_command()[0]
    args = " ".join(helper_command()[1:])
    task = _ps_quote(task_name)
    mutex = _ps_quote(_lock_name())
    probe_dir = _ps_quote(str(request_dir()))

    # Build the self-test request now, in Python, using the same protocol the
    # parent uses. It is base64-encoded so no path or JSON character can break
    # out of the PowerShell literal that writes it, and it is written by the
    # install script only after the task is registered.
    probe_id = uuid.uuid4().hex
    token = f"XPS-HELPER-SELFTEST-{probe_id}"
    stem = Path(tempfile.gettempdir()) / f"xps-helper-selftest-{probe_id}"
    probe_request = request_dir() / f"request-selftest-{probe_id}.json"
    probe_out = stem.with_suffix(".out")
    probe_err = stem.with_suffix(".err")
    probe_code = stem.with_suffix(".code")  # must not exist yet: it is the sentinel
    payload = base64.b64encode(
        json.dumps(
            {
                "command": ["cmd.exe", "/c", f"echo {token}"],
                # The probe only needs the child to execute something harmless;
                # its working directory must not make a broken install look
                # broken, so use a directory every process can enter.
                "cwd": str(Path(tempfile.gettempdir())),
                # The probe proves the *child* executes work. Keep it marked so a
                # future probe command routed through the CLI cannot recurse.
                "env": {ENV_PRIVILEGED_CHILD: "1"},
                "out_file": str(probe_out),
                "err_file": str(probe_err),
                "code_file": str(probe_code),
            }
        ).encode("utf-8")
    ).decode("ascii")

    return rf"""
$ErrorActionPreference = 'Stop'
try {{
    $action = New-ScheduledTaskAction -Execute {_ps_quote(exe)} -Argument {_ps_quote(args)}
    # No trigger: the task exists to be *started*, never to run on its own. A
    # logon trigger would silently re-apply settings behind the user's back.
    #
    # Queue, not the old drop-new-starts setting: a start that arrives while the
    # previous instance is still finishing is queued and runs afterwards. The old
    # setting silently dropped that start, and the caller then waited out its
    # whole timeout for work that never ran.
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::FromMinutes(10)) `
        -MultipleInstances Queue
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    Write-Output "principal  : $me"
    # LogonType matters more than it looks. S4U does not load the user profile,
    # and a venv's python.exe cannot bootstrap without one -- the task then fails
    # with Last Result 2 (file not found) before Python ever runs. Interactive
    # loads the profile, which is what makes the venv (and any PATH-dependent
    # tooling) work.
    $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Highest
    Write-Output "logon type : Interactive (profile loaded; S4U would break a venv)"
    Register-ScheduledTask -TaskName {task} -Action $action -Settings $settings `
        -Principal $principal `
        -Description 'Runs XPS Helper privileged operations without a UAC prompt each time.' `
        -Force | Out-Null
    Write-Output ('registered : ' + {_ps_quote(task_name)})
    Write-Output ('action     : ' + {_ps_quote(exe)} + ' ' + {_ps_quote(args)})

    # Self-test: write a REAL request and start the REAL registered task. The
    # request is written while holding the same cross-process lock the parent
    # uses, so it cannot collide with a concurrent privileged operation.
    $selfTestRequest = {_ps_quote(str(probe_request))}
    $selfTestOut = {_ps_quote(str(probe_out))}
    $selfTestErr = {_ps_quote(str(probe_err))}
    $selfTestCode = {_ps_quote(str(probe_code))}
    $selfTestToken = {_ps_quote(token)}
    $selfTestPassed = $false
    $selfTestDetail = ''
    $selfTestMutex = [System.Threading.Mutex]::new($false, {mutex})
    $selfTestLocked = $false
    try {{
        try {{
            $selfTestLocked = $selfTestMutex.WaitOne(30000)
        }} catch [System.Threading.AbandonedMutexException] {{
            # A previous privileged operation died without releasing the lock;
            # Windows hands ownership to us, which is what we want.
            $selfTestLocked = $true
        }}
        if (-not $selfTestLocked) {{
            throw 'another privileged operation is still in progress, so the self-test could not run'
        }}
        # We hold the lock, so every request file here is an orphan from a
        # crashed process and is safe to clear.
        Get-ChildItem -LiteralPath {probe_dir} -Filter 'request-*' -File -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $selfTestOut, $selfTestErr, $selfTestCode -Force -ErrorAction SilentlyContinue
        [IO.File]::WriteAllBytes($selfTestRequest, [Convert]::FromBase64String('{payload}'))
        Start-ScheduledTask -TaskName {task}
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline -and -not (Test-Path -LiteralPath $selfTestCode)) {{
            Start-Sleep -Milliseconds 250
        }}
        if (Test-Path -LiteralPath $selfTestCode) {{
            $rc = ((Get-Content -LiteralPath $selfTestCode -Raw -ErrorAction SilentlyContinue) + '').Trim()
            $out = ''
            if (Test-Path -LiteralPath $selfTestOut) {{ $out = (Get-Content -LiteralPath $selfTestOut -Raw -ErrorAction SilentlyContinue) + '' }}
            $errText = ''
            if (Test-Path -LiteralPath $selfTestErr) {{ $errText = (Get-Content -LiteralPath $selfTestErr -Raw -ErrorAction SilentlyContinue) + '' }}
            if ($rc -eq '0' -and $out.Contains($selfTestToken)) {{
                $selfTestPassed = $true
            }} else {{
                $selfTestDetail = "exit code '" + $rc + "'; stdout '" + $out.Trim() + "'; stderr '" + $errText.Trim() + "'"
            }}
        }} else {{
            $ti = Get-ScheduledTaskInfo -TaskName {task} -ErrorAction SilentlyContinue
            $selfTestDetail = "the task never reported back within 30s (last task result " + $ti.LastTaskResult + ")"
        }}
    }} finally {{
        if ($selfTestLocked) {{
            try {{ [void]$selfTestMutex.ReleaseMutex() }} catch {{ }}
        }}
        $selfTestMutex.Dispose()
        Remove-Item -LiteralPath $selfTestRequest, ($selfTestRequest + '.claimed'), $selfTestOut, $selfTestErr, $selfTestCode -Force -ErrorAction SilentlyContinue
        if (-not $selfTestPassed) {{
            # A failure at any point after registration -- including an unexpected
            # exception while starting or checking the task -- must not leave a
            # helper that `is_installed` would report as working.
            Unregister-ScheduledTask -TaskName {task} -Confirm:$false -ErrorAction SilentlyContinue
        }}
    }}
    if (-not $selfTestPassed) {{
        throw ("the registered helper task could not run its own command end-to-end: " + $selfTestDetail + ". It has been removed, so the helper is not reported as installed.")
    }}
    Write-Output "self-test  : PASSED (the registered task ran a real request end-to-end)"
}} catch {{
    Write-Error ("INSTALL FAILED: " + $_.Exception.Message)
    exit 1
}}
"""


def uninstall_script(task_name: str = TASK_NAME) -> str:
    safe_name = task_name.replace("'", "''")
    return f"""
$ErrorActionPreference = 'Stop'
Unregister-ScheduledTask -TaskName '{safe_name}' -Confirm:$false
Write-Output "removed: {safe_name}"
"""


def _task_action_path(task_name: str = TASK_NAME) -> str | None:
    """The program a registered task runs, or None if it cannot be read.

    ``schtasks`` reports the action in a localised "Task To Run" field, so the
    line is matched by its executable rather than by a translated label: the
    action is the first token that looks like a Windows path.
    """
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["schtasks", "/query", "/tn", task_name, "/fo", "LIST", "/v"],
            capture_output=True,
            text=True,
            timeout=30,
            **hidden_process_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        for token in line.split():
            stripped = token.strip().strip('"')
            if len(stripped) > 3 and stripped[1:3] == ":\\":
                return stripped
    return None


def is_installed(task_name: str = TASK_NAME) -> bool:
    """Whether the privileged helper task exists **and can still run**.

    Needs no elevation to check.

    Existence alone is not enough. The task stores an absolute path to the
    executable, so a helper registered from one copy of the app is dead once that
    copy moves or is deleted -- and a copied-to-another-machine build would find
    the path of whoever installed it there. In both cases ``schtasks /run`` fails
    and the caller sees only a timeout, so a task whose target is missing reports
    as not installed and the caller is told to reinstall.
    """
    if sys.platform != "win32":
        return False
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["schtasks", "/query", "/tn", task_name],
            capture_output=True,
            text=True,
            timeout=30,
            **hidden_process_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    return action_target_exists(task_name)


def action_target_exists(task_name: str = TASK_NAME) -> bool:
    """Whether a registered task's action still points at something real.

    Split out from :func:`is_installed` so it can be tested without fighting the
    test suite's autouse "no helper installed" fixture.
    """
    if sys.platform != "win32":
        return False
    target = _task_action_path(task_name)
    if target is None:
        # Registered, but the action could not be read. Assume it works rather
        # than forcing a needless reinstall on a localised Windows.
        return True
    if not Path(target).exists():
        log.warning(
            "the privileged helper task points at %s, which no longer exists; "
            "reinstall it with 'xps-helper helper --install --force'",
            target,
        )
        return False
    return True


def run_elevated_once(script: str, *, timeout: int = 300) -> str:
    """Run a PowerShell script elevated **once**, to install the helper.

    This is the single UAC prompt the design requires. Note the deliberate use of
    ``elevate._shell_execute`` rather than ``spawn_elevated``: the latter exists to
    re-run *this application* and rewrites its arguments as ``-m xpshelper``, which
    would mangle a PowerShell command line. Here the intent is to elevate an
    unrelated program, so the caller supplies the whole argv.

    A **completion marker** is appended to the script and required afterwards.
    Without it, a declined UAC prompt or a script that dies early looks identical
    to success: ``cmd /c`` returns 0 even when the command inside it fails, so the
    exit code cannot be trusted on its own. The marker file is written by the
    script itself, so its presence proves the elevated work actually ran.
    """
    import tempfile as _tempfile

    from .elevate import ElevationDeclined, ElevationError, _shell_execute, is_elevated

    marker = str(Path(tempfile.gettempdir()) / f"xps-helper-install-done-{os.getpid()}.txt")
    try:
        os.unlink(marker)
    except OSError:
        pass

    # The marker is written on the last successful line; `-Encoding ascii` and a
    # fixed path keep this free of quoting hazards.
    marked_script = (
        script
        + "\n$ErrorActionPreference = 'Continue'\n"
        + f"[IO.File]::WriteAllText('{marker}', 'done')\n"
    )

    if is_elevated():
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", marked_script],
            capture_output=True,
            text=True,
            timeout=timeout,
            **hidden_process_kwargs(),
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        if not os.path.exists(marker):
            raise HelperError(
                "The install script ran but did not complete: "
                f"{output.strip()[:400] or 'no output'}"
            )
        return output

    handle, path = _tempfile.mkstemp(prefix="xps-helper-install-", suffix=".ps1")
    os.close(handle)
    out_handle, out_path = _tempfile.mkstemp(prefix="xps-helper-install-out-", suffix=".txt")
    os.close(out_handle)
    err_handle, err_path = _tempfile.mkstemp(prefix="xps-helper-install-err-", suffix=".txt")
    os.close(err_handle)
    rc_handle, rc_path = _tempfile.mkstemp(prefix="xps-helper-install-rc-", suffix=".txt")
    os.close(rc_handle)
    os.unlink(rc_path)  # the sentinel must be created by the child
    try:
        # Write without a BOM: a BOM turns into a stray character when PowerShell
        # parses the file, which is a trap worth avoiding explicitly.
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(marked_script)

        try:
            _shell_execute(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path],
                mode="console",
                out_path=out_path,
                err_path=err_path,
                code_path=rc_path,
                wait=True,
            )
        except ElevationError as exc:
            raise HelperError(str(exc)) from exc

        combined = ""
        for candidate in (out_path, err_path):
            try:
                with open(candidate, encoding="utf-8", errors="replace") as fh:
                    combined += fh.read()
            except OSError:
                pass

        if not os.path.exists(marker):
            raise HelperError(
                "Elevation did not complete, so the privileged helper was NOT "
                "installed. This normally means the UAC prompt was dismissed. "
                f"Details: {combined.strip()[:400] or 'no output from the elevated process'}"
            )
        return combined
    except (ElevationDeclined, ElevationError) as exc:
        raise HelperError(str(exc)) from exc
    finally:
        for candidate in (path, out_path, err_path, rc_path, marker):
            try:
                os.unlink(candidate)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Using the helper
# ---------------------------------------------------------------------------
def _read_result_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _invalid_sentinel_error(code_file: Path, raw: str) -> HelperError:
    text = raw.strip()
    if not text:
        return HelperError(
            "The privileged helper created its completion sentinel "
            f"({code_file}) but wrote no exit code. A run with no exit code "
            "cannot be confirmed, so it is reported as a FAILURE."
        )
    return HelperError(
        "The privileged helper wrote an unparseable exit code "
        f"{text[:60]!r} to {code_file}. That is not a success indicator, so the "
        "run is reported as a FAILURE."
    )


def _wait_for_exit_code(code_file: Path, timeout: float) -> int:
    """Wait for the child's completion sentinel and return a *validated* code.

    The sentinel is written last, so a valid integer in it means the child
    finished. It is never parsed leniently: a missing, empty or non-numeric
    sentinel is a failure, never exit code 0. An empty file can be observed for
    the microseconds between the child opening and writing it, so an invalid
    file gets a short grace period before it is judged broken.
    """
    deadline = time.monotonic() + timeout
    invalid_since: float | None = None
    last_raw = ""
    while True:
        if code_file.exists():
            try:
                last_raw = code_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                last_raw = ""
            stripped = last_raw.strip()
            if stripped:
                try:
                    return int(stripped)
                except ValueError:
                    pass
            if invalid_since is None:
                invalid_since = time.monotonic()
            elif time.monotonic() - invalid_since >= SENTINEL_GRACE_SECONDS:
                raise _invalid_sentinel_error(code_file, last_raw)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))
    if invalid_since is not None:
        raise _invalid_sentinel_error(code_file, last_raw)
    raise HelperError(
        f"The privileged helper did not report back within {timeout:.0f}s, so "
        "nothing can be confirmed as changed."
    )


def run_via_helper(
    command: Sequence[str],
    *,
    task_name: str = TASK_NAME,
    timeout: float = DEFAULT_TIMEOUT,
    lock_wait: float | None = None,
) -> HelperResult:
    """Run ``command`` privileged through the installed helper, without a prompt.

    Overlapping calls are serialised on a cross-process lock and each writes its
    own uniquely named request, so they queue instead of overwriting each other.
    A caller that cannot get the lock within ``lock_wait`` raises
    :class:`HelperError` without running anything -- a clear failure, never a
    silent drop.

    Raises :class:`HelperNotInstalled` if the helper has not been registered, and
    :class:`HelperError` if the helper did not report back or wrote an unusable
    completion sentinel.
    """
    if not is_installed(task_name):
        raise HelperNotInstalled(
            "No privileged helper is installed, so this would need a UAC prompt. "
            "Install it once with 'xps-helper helper --install'."
        )

    wait = LOCK_WAIT_SECONDS if lock_wait is None else float(lock_wait)
    with _helper_lock(wait):
        # Holding the lock means no other call can legitimately own a request
        # file, so anything left in the directory is an orphan from a crashed
        # process. Deleting it here closes the replay window the timeout path
        # used to leave open.
        _sweep_orphaned_requests()

        # Unique per invocation: two calls can never write over each other, and
        # the child claims exactly one file (see read_request).
        request_file = request_path()
        _ACTIVE_REQUEST.path = request_file
        tmp_path: str | None = None
        paths: dict[str, str] = {}
        try:
            for key, prefix in (
                ("out_file", "xps-helper-out-"),
                ("err_file", "xps-helper-err-"),
                ("code_file", "xps-helper-rc-"),
            ):
                handle, path = tempfile.mkstemp(prefix=prefix, suffix=".txt")
                os.close(handle)
                # The exit-code file is the completion sentinel. mkstemp creates
                # it empty, so remove it and let the child create it when the
                # command has actually finished -- an empty sentinel is never
                # accepted as success anyway.
                if key == "code_file":
                    os.unlink(path)
                paths[key] = path

            request = {
                "command": [str(part) for part in command],
                "cwd": os.getcwd(),
                # Tells the child it is already the privileged copy, so it must do
                # the work itself rather than starting another helper (see
                # ENV_PRIVILEGED_CHILD).
                "env": {ENV_PRIVILEGED_CHILD: "1"},
                **paths,
            }

            # Write to a temporary file and move it into place, so the child can
            # never observe a half-written request. The destination is unique to
            # this call.
            handle_tmp, tmp_path = tempfile.mkstemp(
                prefix="xps-helper-req-", suffix=".tmp", dir=str(request_file.parent)
            )
            try:
                with os.fdopen(handle_tmp, "w", encoding="utf-8") as fh:
                    json.dump(request, fh)
                os.replace(tmp_path, request_file)
                tmp_path = None
            finally:
                _unlink(tmp_path)

            proc = subprocess.run(  # noqa: S603 - fixed argv
                ["schtasks", "/run", "/tn", task_name],
                capture_output=True,
                text=True,
                timeout=60,
                **hidden_process_kwargs(),
            )
            if proc.returncode != 0:
                raise HelperError(
                    "Could not start the privileged helper: "
                    f"{(proc.stderr or proc.stdout or '').strip()[:200]}"
                )

            code = _wait_for_exit_code(Path(paths["code_file"]), timeout)
            return HelperResult(
                exit_code=code,
                stdout=_read_result_file(paths["out_file"]),
                stderr=_read_result_file(paths["err_file"]),
            )
        finally:
            # Unconditional cleanup on every path -- success, error, timeout and
            # BaseException. Once this call has returned or raised, its request
            # must not be able to run: the pending name *and* the child's claimed
            # name are removed, so a "failed" write cannot execute later.
            _unlink(tmp_path)
            _unlink(request_file)
            claimed = request_file.with_name(request_file.name + ".claimed")
            _unlink(claimed)
            for path in paths.values():
                _unlink(path)
            _ACTIVE_REQUEST.path = None


def describe() -> dict[str, Any]:
    """State for `doctor` and `capabilities`."""
    installed = is_installed()
    # Report what the task is *actually* registered to run, not what installing
    # now would produce. Those differ as soon as the app is copied elsewhere, and
    # the registered path is the one that decides whether the helper works.
    registered = _task_action_path() if installed else None
    stale = bool(registered) and not Path(registered).exists()
    return {
        "task_name": TASK_NAME,
        "installed": installed,
        "command": helper_command(),
        "registered_command": registered,
        "stale": stale,
        "prompts_per_use": 0 if installed else None,
        "note": (
            "Privileged operations run through the registered Scheduled Task, so no "
            "UAC prompt appears per use."
            if installed
            else "No privileged helper yet; each privileged action would prompt."
        ),
    }
