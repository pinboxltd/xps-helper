"""Tests for the windowless privileged child and console-window suppression.

The black console windows the user saw came from two places, both covered here:

1. **The helper interpreter itself.** The Scheduled Task ran ``python.exe``, a
   console program, so Windows allocated a console window for every privileged
   operation. ``privileged.helper_command()`` now prefers the sibling
   ``pythonw.exe``, which has no console subsystem at all. This module must then
   work with ``sys.stdout``/``sys.stderr`` being ``None`` -- a bare ``print()``
   under ``pythonw`` raises, and would turn a reportable failure into a crash.
   Its diagnostics are routed to the request's error file instead.

2. **The command the helper runs.** ``elevated_run`` spawned it without
   ``hidden_process_kwargs()``, so the child allocated a *new* console window.
   The flags must be passed, exactly as every other spawn site does.

The last section is a source-level audit: every ``subprocess.run`` in ``src/``
must hide its child's window, so a future spawn site cannot reintroduce the
flash.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xpshelper import elevated_run


def _write_request(tmp_path: Path, command: list[str], **overrides) -> tuple[Path, dict]:
    """Write a request file the way the parent does; return it and its paths."""
    paths = {
        key: str(tmp_path / f"{key}.txt")
        for key in ("out_file", "err_file", "code_file")
    }
    # The sentinel must be absent before the child runs, exactly like the parent
    # creates it.
    Path(paths["code_file"]).unlink(missing_ok=True)
    data = {
        "command": list(command),
        "cwd": str(tmp_path),
        **paths,
        **overrides,
    }
    request = tmp_path / "request.json"
    request.write_text(json.dumps(data), encoding="utf-8")
    return request, paths


@pytest.fixture(autouse=True)
def _clean_diagnostics():
    """The diagnostic buffer is module state; never leak it between tests."""
    elevated_run._PENDING_DIAGNOSTICS.clear()
    yield
    elevated_run._PENDING_DIAGNOSTICS.clear()


# ---------------------------------------------------------------------------
# pythonw: no stdout/stderr at all
# ---------------------------------------------------------------------------
def test_diagnose_never_assumes_a_stream_exists(monkeypatch):
    """Under pythonw both streams are None; a bare print would raise."""
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)

    elevated_run._diagnose("something went wrong")

    assert elevated_run._PENDING_DIAGNOSTICS == ["something went wrong\n"]


def test_diagnose_uses_stderr_when_there_is_one(capsys):
    elevated_run._diagnose("visible")
    assert "visible" in capsys.readouterr().err
    assert elevated_run._PENDING_DIAGNOSTICS == []


def test_flush_diagnostics_writes_to_the_requests_error_file(tmp_path):
    err_file = tmp_path / "err.txt"
    elevated_run._PENDING_DIAGNOSTICS.append("why it failed\n")

    elevated_run._flush_diagnostics(str(err_file))

    assert err_file.read_text(encoding="utf-8") == "why it failed\n"
    assert elevated_run._PENDING_DIAGNOSTICS == []


def test_flush_diagnostics_without_a_stream_or_a_request_does_not_crash():
    """os.devnull is the destination when nothing can report the failure."""
    elevated_run._PENDING_DIAGNOSTICS.append("nowhere to go\n")
    elevated_run._flush_diagnostics(None)  # must not raise
    assert elevated_run._PENDING_DIAGNOSTICS == []


def test_usage_error_survives_pythonw(tmp_path, monkeypatch):
    """The old code did print(..., file=sys.stderr) -- None under pythonw."""
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)

    assert elevated_run.main(["one", "too", "many"]) == 2


def test_unreadable_request_survives_pythonw(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)

    assert elevated_run.main([str(tmp_path / "missing.json")]) == 2


def test_request_without_a_command_reports_into_the_error_file(tmp_path, monkeypatch):
    """pythonw cannot print, so the refusal must reach the caller's err file."""
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    request, paths = _write_request(tmp_path, [])

    assert elevated_run.main([str(request)]) == 2
    assert "no command" in Path(paths["err_file"]).read_text(encoding="utf-8")
    assert not Path(paths["code_file"]).exists(), "no sentinel: nothing ran"


def test_a_real_request_runs_under_pythonw_streams(tmp_path, monkeypatch):
    """End-to-end: None streams must not interfere with captured child output."""
    monkeypatch.setattr(sys, "stdout", None, raising=False)
    monkeypatch.setattr(sys, "stderr", None, raising=False)
    request, paths = _write_request(
        tmp_path, [sys.executable, "-c", "print('WINDOWLESS-OK')"]
    )

    assert elevated_run.main([str(request)]) == 0
    assert "WINDOWLESS-OK" in Path(paths["out_file"]).read_text(encoding="utf-8")
    assert Path(paths["err_file"]).read_text(encoding="utf-8") == ""
    assert Path(paths["code_file"]).read_text(encoding="utf-8").strip() == "0"


# ---------------------------------------------------------------------------
# The child command must not allocate a console of its own
# ---------------------------------------------------------------------------
def test_child_spawn_passes_the_hidden_process_kwargs(tmp_path, monkeypatch):
    """Regression guard: the elevated child used to spawn with no flags.

    The flags themselves are platform-specific, so the function is replaced with
    a sentinel: what is pinned here is that ``subprocess.run`` receives whatever
    ``hidden_process_kwargs()`` says. (On Linux it returns {}, so asserting on the
    real flags would prove nothing there.)
    """
    request, _paths = _write_request(tmp_path, [sys.executable, "-c", "print('hi')"])
    startupinfo = object()
    monkeypatch.setattr(
        elevated_run,
        "hidden_process_kwargs",
        lambda: {"creationflags": 0x08000000, "startupinfo": startupinfo},
    )
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "hi\n", "")

    monkeypatch.setattr(elevated_run.subprocess, "run", fake_run)

    assert elevated_run.main([str(request)]) == 0
    assert captured["kwargs"]["creationflags"] == 0x08000000
    assert captured["kwargs"]["startupinfo"] is startupinfo
    assert captured["kwargs"]["capture_output"] is True


def test_cctk_runner_passes_the_hidden_process_kwargs(monkeypatch):
    """``cctk.exe`` is a console program too; its runner must hide it."""
    from xpshelper.backends import cctk

    sentinel = object()
    captured: dict = {}
    monkeypatch.setattr(
        cctk,
        "hidden_process_kwargs",
        lambda: {"creationflags": 0x08000000, "startupinfo": sentinel},
    )

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "ThermalManagement=Quiet", "")

    monkeypatch.setattr(cctk.subprocess, "run", fake_run)

    result = cctk.default_runner([str(Path("cctk.exe")), "--ThermalManagement"], 30)
    assert captured["kwargs"]["creationflags"] == 0x08000000
    assert captured["kwargs"]["startupinfo"] is sentinel
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Console detaching / hiding
# ---------------------------------------------------------------------------
def test_detach_console_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    elevated_run._detach_console()  # must not raise


def test_console_is_not_claimed_when_it_cannot_be_inspected(monkeypatch):
    """Fail closed: an unreadable console might be the user's terminal."""
    monkeypatch.setattr(sys, "platform", "win32")
    # On a Linux test host ctypes.WinDLL does not exist, which is exactly the
    # "cannot inspect" path; on Windows / no attached console it also returns
    # False. Either way nothing is hidden.
    assert elevated_run._console_is_ours() is False


def _fake_windows_ctypes(monkeypatch, calls: list) -> None:
    import ctypes

    class FakeKernel:
        @staticmethod
        def GetConsoleWindow():
            return 1234

        @staticmethod
        def FreeConsole():
            calls.append("FreeConsole")

    class FakeUser:
        @staticmethod
        def ShowWindow(window, command):
            calls.append(("ShowWindow", window, command))

    def fake_windll(name, **kwargs):
        return FakeKernel if "kernel32" in name else FakeUser

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)


def test_our_own_console_window_is_hidden(monkeypatch):
    """A task-launched console is ours: hide the window and detach."""
    calls: list = []
    _fake_windows_ctypes(monkeypatch, calls)
    monkeypatch.setattr(elevated_run, "_console_is_ours", lambda: True)

    elevated_run._detach_console()

    assert calls == [("ShowWindow", 1234, 0), "FreeConsole"]


def test_a_shared_console_is_not_hidden(monkeypatch):
    """Never blank the user's terminal: detach only, do not hide."""
    calls: list = []
    _fake_windows_ctypes(monkeypatch, calls)
    monkeypatch.setattr(elevated_run, "_console_is_ours", lambda: False)

    elevated_run._detach_console()

    assert calls == ["FreeConsole"]


# ---------------------------------------------------------------------------
# Source-level audit: every spawn site must hide its window
# ---------------------------------------------------------------------------
def test_every_subprocess_run_in_src_hides_the_childs_window():
    """A new spawn site that forgets the flags would flash a black window.

    Walks the AST rather than the text, so a mention in a docstring cannot pass
    the check and the flags must genuinely be part of the call (``**kwargs`` from
    ``hidden_process_kwargs()``).
    """
    root = Path(__file__).resolve().parents[1] / "src"
    offenders: list[str] = []

    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr in {"run", "Popen", "call", "check_output", "check_call"}
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
            ):
                continue
            hides_console = any(
                keyword.arg is None
                and isinstance(keyword.value, ast.Call)
                and getattr(keyword.value.func, "id", None) == "hidden_process_kwargs"
                for keyword in node.keywords
            )
            if not hides_console:
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")

    assert offenders == [], (
        "these subprocess spawn sites do not use hidden_process_kwargs(), so they "
        f"can allocate a console window: {offenders}"
    )
