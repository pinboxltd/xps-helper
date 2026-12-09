"""Run one XPS Helper command elevated and report the result.

This is deliberately a *file*, not an inline ``cmd /c "..."`` command line.

Why
---
Passing a quoted command through ``ShellExecuteW(..., "runas", ...)`` means cmd
receives something like::

    cmd /c ""C:\\path with spaces\\python.exe" -m xpshelper profile quiet" > out 2> err

cmd's quoting rules then strip the outer pair of quotes, and because the
remainder still holds a space it resolves the *whole* first token as a filename,
fails with "The system cannot find the file specified", and exits 0. The result
is a write that never happened being reported as success -- the single most
dangerous outcome for a tool that changes firmware settings.

Putting the same command in a script file removes the ambiguity entirely: the
launcher only ever has to run one unquoted, space-free path, so redirection and
the exit code behave predictably.

Console windows
---------------
This module must produce **no** console window, because it runs in the
background on every privileged operation. Two separate things used to appear:

1. The interpreter itself. The Scheduled Task used to run ``python.exe``, a
   console program, so Windows allocated a console window at process creation.
   :func:`xpshelper.privileged.helper_command` now uses the sibling
   ``pythonw.exe``, which has no console at all. This module must therefore not
   assume ``sys.stdout``/``sys.stderr`` exist: under ``pythonw.exe`` they are
   ``None``, and a bare ``print()`` raises ``AttributeError``. Diagnostics go to
   a real stream when there is one and into the request's error file otherwise
   (see :func:`_diagnose`).
2. The command this module runs. Without ``hidden_process_kwargs()`` the child
   inherited the assumption that a console was appropriate and got its own
   window. The flags are now passed exactly as every other spawn site does.

Usage (from the elevated bootstrap):

    pythonw -m xpshelper.elevated_run <request.json>

The request file holds the command plus the files to write output and the exit
code to. The exit-code file is written **last**, so its appearance is proof the
child finished rather than merely started.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

from .procutil import hidden_process_kwargs

#: Diagnostics that could not be written to a stream.
#:
#: ``pythonw.exe`` gives a process no ``stdout``/``stderr`` (both are ``None``),
#: so there is nothing to print to. Keeping the text and appending it to the
#: request's error file at the end means the caller still sees *why* the child
#: refused, instead of a silent non-zero exit.
_PENDING_DIAGNOSTICS: list[str] = []


def _diagnose(message: str) -> None:
    """Report a diagnostic without assuming this process has console streams."""
    if sys.stderr is not None:
        try:
            sys.stderr.write(message + "\n")
            sys.stderr.flush()
            return
        except (AttributeError, ValueError, OSError):
            # A closed or otherwise unusable stream: fall through and keep the
            # text for the request's error file.
            pass
    _PENDING_DIAGNOSTICS.append(message + "\n")


def _flush_diagnostics(err_path: Any) -> None:
    """Persist diagnostics to the request's error file, or nowhere, safely.

    ``os.devnull`` is the destination when there is no request (the argument was
    unusable, so there is no ``err_file`` field to write to). A diagnostic must
    never be able to crash the helper, hence the swallowed ``OSError``.
    """
    if not _PENDING_DIAGNOSTICS:
        return
    text = "".join(_PENDING_DIAGNOSTICS)
    _PENDING_DIAGNOSTICS.clear()
    destination = str(err_path) if err_path else os.devnull
    try:
        with open(destination, "a", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
    except OSError:
        pass


def _console_is_ours() -> bool:
    """Whether every process attached to this console is this executable.

    A console can be shared with the shell that started us -- a developer running
    the module by hand -- and hiding that would blank their terminal. A console
    allocated for this program alone (a Scheduled Task launch, or a one-file
    build's bootloader plus child) can be hidden safely. The question is
    deliberately "is anything attached that is not us?" rather than a process
    count: a one-file build has two processes, a planned console has one, and
    counting already proved unreliable elsewhere in this project.
    """
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        pids = (ctypes.c_uint * 32)()
        count = kernel32.GetConsoleProcessList(pids, 32)
        if count <= 0:
            return False
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        own = os.path.basename(sys.executable).lower()
        for pid in pids[:count]:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                size = wintypes.DWORD(1024)
                image = ctypes.create_unicode_buffer(size.value)
                if not kernel32.QueryFullProcessImageNameW(
                    handle, 0, image, ctypes.byref(size)
                ):
                    return False
                if os.path.basename(image.value).lower() != own:
                    return False
            finally:
                kernel32.CloseHandle(handle)
        return True
    except Exception:  # noqa: BLE001 - a probe, never fatal
        return False


def _detach_console() -> None:
    """Remove the console window this process was given, if it owns one.

    The normal helper path now uses ``pythonw.exe`` and has no console at all,
    so this is a no-op there. It still matters for the two cases that can hand
    this module a console:

    * a task registered by an older build still runs ``python.exe``;
    * a frozen one-file build is a *console* executable (CLI output must remain
      possible), and its bootloader parent also owns the window.

    A plain ``FreeConsole`` is not enough in those cases: it only *detaches* this
    process, and the window survives while another process (the shell, or the
    one-file bootloader parent) is still attached. So the window is hidden first,
    and only when :func:`_console_is_ours` proves the console was allocated for
    this program -- never when the user's terminal is attached.

    Safe to call when there is no console at all, and harmless if it fails.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        window = kernel32.GetConsoleWindow()
        if window and _console_is_ours():
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.ShowWindow(window, 0)  # SW_HIDE
            except Exception:  # noqa: BLE001 - hiding is best-effort
                pass
        kernel32.FreeConsole()
    except Exception:  # noqa: BLE001 - non-Windows, or no console at all
        pass


def main(argv: list[str] | None = None) -> int:
    _detach_console()

    argv = list(sys.argv[1:] if argv is None else argv)

    if len(argv) > 1:
        _diagnose("usage: python -m xpshelper.elevated_run [request.json]")
        _flush_diagnostics(None)
        return 2

    request: dict[str, Any] | None = None
    if argv:
        try:
            with open(argv[0], encoding="utf-8") as handle:
                request = json.load(handle)
        except (OSError, ValueError) as exc:
            _diagnose(f"could not read the elevation request: {exc}")
            _flush_diagnostics(None)
            return 2
    else:
        # No argument: this is the Scheduled Task path. A task action is a fixed
        # command line, so the request is picked up from the location both halves
        # derive. Validation (including a staleness check) lives there.
        from .privileged import HelperError, clear_request, read_request

        try:
            request = read_request()
        except HelperError as exc:
            _diagnose(f"no usable privileged request: {exc}")
            _flush_diagnostics(None)
            return 2
        finally:
            # Clear it regardless, so a failed run cannot be replayed.
            clear_request()

    if not isinstance(request, dict):
        _diagnose("the elevation request was not a JSON object")
        _flush_diagnostics(None)
        return 2

    command = [str(part) for part in request.get("command") or []]
    if not command:
        _diagnose("the elevation request contained no command")
        _flush_diagnostics(request.get("err_file"))
        return 2

    workdir = request.get("cwd") or None
    environment = dict(os.environ)
    for key, value in (request.get("env") or {}).items():
        environment[str(key)] = str(value)

    try:
        completed = subprocess.run(  # noqa: S603 - argv list, no shell
            command,
            cwd=workdir,
            env=environment,
            capture_output=True,
            text=True,
            errors="replace",
            # The command is a console program too (often Python itself). Without
            # these flags it would allocate a console window of its own for every
            # privileged operation -- a console window appearing even though the
            # parent is now windowless.
            **hidden_process_kwargs(),
        )
        code, out, err = completed.returncode, completed.stdout or "", completed.stderr or ""
    except OSError as exc:
        # The command could not even be started. Report it as a failure rather
        # than letting the caller conclude the work succeeded.
        code, out, err = 127, "", f"could not start {command[0]}: {exc}"

    _write(request.get("out_file"), out)
    _write(request.get("err_file"), err)
    # Diagnostics that had no stream (pythonw) are appended after the command's
    # own stderr, so the caller still sees them in the error file it reads.
    _flush_diagnostics(request.get("err_file"))
    # Written last: this file is the completion sentinel.
    _write(request.get("code_file"), f"{code}\n")
    return code


def _write(path: Any, text: str) -> None:
    if not path:
        return
    try:
        with open(str(path), "w", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
    except OSError:
        pass


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
