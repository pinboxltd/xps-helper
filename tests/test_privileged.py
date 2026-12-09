"""Tests for the zero-UAC privilege mechanism.

The design: register an elevated Scheduled Task **once**, then trigger it with
``schtasks /run`` — which needs no UAC prompt, because the elevation decision was
made at registration time. This is the same shape Dell uses (an already-elevated
service the unelevated UI delegates to), without depending on Dell's software.

Because a Scheduled Task's action is fixed, the parent and child meet through
files. That meeting point is the delicate part, and most of what is tested here
is its failure behaviour:

* every call gets its **own** request file, and the child **claims** one exactly
  once, so overlapping calls cannot overwrite or steal each other's work;
* a cross-process lock serialises round trips, so a second caller *queues* rather
  than colliding, and a lock timeout is an explicit error;
* the request file is deleted unconditionally, so a call reported as failed can
  never execute later;
* the completion sentinel is parsed strictly — missing/empty/non-numeric is a
  failure, never exit code 0;
* the install self-test exercises the *registered* task end to end and fails the
  install when it cannot.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from xpshelper import privileged as priv

# Captured before any test monkeypatches ``subprocess.run``. The patched attribute
# is on the shared module, so this is the only way to launch the real child.
_REAL_SUBPROCESS_RUN = subprocess.run


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
@pytest.fixture
def helper_env(tmp_path, monkeypatch):
    """Isolate the helper's files and pretend the task is installed."""
    monkeypatch.setattr(priv.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)
    return tmp_path


def _request_files() -> list[Path]:
    return [p for p in priv.request_dir().iterdir() if p.name.startswith("request-")]


def _pending_request(
    monkeypatch, tmp_path: Path, data: dict | str, name: str | None = None
) -> Path:
    monkeypatch.setattr(priv.tempfile, "gettempdir", lambda: str(tmp_path))
    path = priv.request_dir() / (name or f"request-test-{uuid.uuid4().hex}.json")
    text = data if isinstance(data, str) else json.dumps(data)
    path.write_text(text, encoding="utf-8")
    return path


def _install_fake_child(
    monkeypatch,
    *,
    code: str | None = "0\n",
    stdout: str = "",
    stderr: str = "",
    delay: float = 0.0,
    consume: bool = True,
    record: list | None = None,
    captured: list | None = None,
    on_run=None,
):
    """Patch ``subprocess.run`` so ``schtasks /run`` behaves like the child.

    It does what the real elevated child does: locate and *claim* exactly one
    pending request, run nothing real, then write the three result files (the
    exit-code file last, as the completion sentinel).
    """

    def fake_run(argv, **_kwargs):
        class Result:
            returncode = 0
            stdout = "SUCCESS: task run"
            stderr = ""

        if list(argv[:2]) == ["schtasks", "/run"]:
            if delay:
                time.sleep(delay)
            request_file = Path(priv.request_path())
            if record is not None:
                record.append(str(request_file))
            if on_run is not None:
                on_run(request_file)
            if consume:
                request = priv.read_request()
            else:
                request = json.loads(request_file.read_text(encoding="utf-8"))
                priv.clear_request(request_file)
            if captured is not None:
                captured.append(request)
            text = stdout
            if text == "__command__":
                text = request["command"][-1] + "\n"
            Path(request["out_file"]).write_text(text, encoding="utf-8")
            Path(request["err_file"]).write_text(stderr, encoding="utf-8")
            if code is not None:
                Path(request["code_file"]).write_text(code, encoding="utf-8")
        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)
    return fake_run


def _wait_for_thread(thread: threading.Thread, timeout: float = 15.0) -> None:
    thread.join(timeout)
    assert not thread.is_alive(), "worker thread did not finish"


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------
def test_helper_command_is_absolute_and_has_no_user_input():
    """The task action is a fixed command line; nothing user-supplied may enter it."""
    command = priv.helper_command()
    assert command, "expected a command"
    assert Path(command[0]).is_absolute(), command[0]
    assert command[1:] == ["-m", "xpshelper.elevated_run"]


# ---------------------------------------------------------------------------
# The helper interpreter must not allocate a console window
# ---------------------------------------------------------------------------
# ``python.exe`` is a console program, so every launch of the scheduled task made
# Windows allocate a black console window. The sibling ``pythonw.exe`` is the same
# interpreter with no console subsystem, so no window is ever created -- there is
# nothing left to hide after the fact.
def test_helper_command_uses_pythonw_when_it_exists(tmp_path, monkeypatch):
    interp = tmp_path / "python.exe"
    interp.write_bytes(b"MZ")
    windowless = tmp_path / "pythonw.exe"
    windowless.write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "executable", str(interp), raising=False)
    monkeypatch.delattr(priv.sys, "frozen", raising=False)

    command = priv.helper_command()
    assert Path(command[0]).name == "pythonw.exe", command
    assert command[1:] == ["-m", "xpshelper.elevated_run"]


def test_helper_command_falls_back_to_python_exe_without_a_windowless_sibling(
    tmp_path, monkeypatch
):
    """An unusual interpreter layout must still produce a runnable command."""
    interp = tmp_path / "python.exe"
    interp.write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "executable", str(interp), raising=False)
    monkeypatch.delattr(priv.sys, "frozen", raising=False)

    assert Path(priv.helper_command()[0]).name == "python.exe"


def test_frozen_helper_command_reruns_its_own_executable(tmp_path, monkeypatch):
    """A frozen build has no sibling interpreter; the exe is the app itself.

    The action is ``<exe> -m xpshelper.elevated_run``, which the packaged entry
    point understands (see packaging/entry_app.py). A stray sibling
    ``pythonw.exe`` must not be picked up: it would not know the app's modules.
    """
    exe = tmp_path / "xps-helper.exe"
    exe.write_bytes(b"MZ")
    (tmp_path / "pythonw.exe").write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "executable", str(exe), raising=False)
    monkeypatch.setattr(priv.sys, "frozen", True, raising=False)

    command = priv.helper_command()
    assert Path(command[0]).name == "xps-helper.exe", command
    assert command[1:] == ["-m", "xpshelper.elevated_run"]


def test_install_script_registers_the_windowless_interpreter(tmp_path, monkeypatch):
    """Reinstalling must write the new (windowless) action into the task."""
    interp = tmp_path / "python.exe"
    interp.write_bytes(b"MZ")
    (tmp_path / "pythonw.exe").write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "executable", str(interp), raising=False)
    monkeypatch.delattr(priv.sys, "frozen", raising=False)

    script = priv.install_script()
    assert "pythonw.exe" in script
    assert "-m xpshelper.elevated_run" in script



def test_install_script_registers_at_highest_run_level():
    script = priv.install_script()
    assert "Register-ScheduledTask" in script
    assert "RunLevel Highest" in script
    assert priv.TASK_NAME in script


def test_install_script_creates_no_trigger():
    """A trigger would re-run privileged work unprompted; the task must be inert."""
    script = priv.install_script()
    for forbidden in ("New-ScheduledTaskTrigger", "AtLogOn", "AtStartup", "AtBoot"):
        assert forbidden not in script, f"the helper task must not use {forbidden}"


def test_install_script_embeds_the_action_not_a_placeholder():
    script = priv.install_script()
    assert priv.helper_command()[0] in script
    assert "-m xpshelper.elevated_run" in script


def test_task_name_is_quoted_safely():
    """A quote in the task name must not be able to break out of the script."""
    script = priv.install_script("Evil'; Remove-Item C:\\ -Recurse; '")
    assert "Evil''; Remove-Item" in script
    assert "''" in script


def test_uninstall_script_targets_the_task():
    script = priv.uninstall_script()
    assert "Unregister-ScheduledTask" in script
    assert priv.TASK_NAME in script


# ---------------------------------------------------------------------------
# The install self-test is honest
# ---------------------------------------------------------------------------
def _self_test_request(script: str) -> dict:
    """Decode the request the install self-test feeds to the real task."""
    match = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)
    assert match, "the self-test must write a real, encoded request"
    return json.loads(base64.b64decode(match.group(1)).decode("utf-8"))


def test_install_self_test_starts_the_registered_task():
    """The self-test must exercise the task it registered, not a stand-in.

    The old self-test registered a second task whose action was ``cmd.exe``. It
    proved that Task Scheduler could run commands in general, but not that the
    helper command was runnable — so it passed while the helper was broken.
    """
    script = priv.install_script()
    assert f"Start-ScheduledTask -TaskName '{priv.TASK_NAME}'" in script
    assert "XPS Helper Helper SelfTest" not in script, "no separate probe task"
    assert "New-ScheduledTaskAction -Execute 'cmd.exe'" not in script
    assert "request-selftest-" in script


def test_install_self_test_writes_a_real_protocol_request():
    """The probe must be a genuine request the real child can claim and run."""
    request = _self_test_request(priv.install_script())
    assert request["command"][0] == "cmd.exe"
    assert request["command"][1] == "/c"
    assert request["command"][2].startswith("echo XPS-HELPER-SELFTEST-")
    assert request["env"][priv.ENV_PRIVILEGED_CHILD] == "1"
    for key in ("out_file", "err_file", "code_file"):
        assert request[key], f"request is missing {key}"
    # The sentinel must be absent before the child runs it.
    assert not Path(request["code_file"]).exists()


def test_install_self_test_failure_unregisters_and_fails_the_install():
    """A failed self-test must surface as a failure, not 'installed: True'."""
    script = priv.install_script()
    assert "self-test  : PASSED" in script
    assert "could not run its own command end-to-end" in script
    assert "It has been removed, so the helper is not reported as installed" in script
    assert f"Unregister-ScheduledTask -TaskName '{priv.TASK_NAME}'" in script
    assert "INSTALL FAILED" in script
    assert "exit 1" in script


def test_install_self_test_only_reports_success_for_a_zero_exit_and_output():
    """Passing requires exit code '0' *and* the probe's token in stdout."""
    script = priv.install_script()
    assert "$rc -eq '0'" in script
    assert "$out.Contains($selfTestToken)" in script


def test_install_script_queues_new_starts_instead_of_dropping_them():
    """The old setting silently dropped a start while another instance ran."""
    script = priv.install_script()
    assert "-MultipleInstances Queue" in script
    assert "IgnoreNew" not in script


def test_install_script_uses_interactive_logon():
    """S4U does not load a user profile, so a venv's python cannot bootstrap.

    The symptom was a task that reported "file not found" (Last Result 2) before
    Python ever ran.
    """
    script = priv.install_script()
    assert "LogonType Interactive" in script
    assert "LogonType S4U" not in script


def test_install_script_reports_its_own_failures():
    """A throwing cmdlet must not abort silently: the user saw a bare 'False'."""
    script = priv.install_script()
    assert "INSTALL FAILED" in script
    assert "catch" in script


def test_install_script_neutralises_quotes_in_the_task_name():
    """The task name is interpolated, so its quotes must be doubled."""
    hostile = "x' ; Remove-Item -Recurse ; '"
    script = priv.install_script(hostile)
    assert "''" in script, "single quotes must be doubled to stay inert"

    match = re.search(r"-TaskName '((?:[^']|'')*)'", script)
    assert match, "task name must be a single-quoted PowerShell literal"
    assert match.group(1).replace("''", "'") == hostile


# ---------------------------------------------------------------------------
# Per-call request files
# ---------------------------------------------------------------------------
def test_request_dir_is_per_user_and_created(tmp_path, monkeypatch):
    monkeypatch.setattr(priv.tempfile, "gettempdir", lambda: str(tmp_path))
    directory = priv.request_dir()
    assert directory.is_dir()
    assert directory.parent == tmp_path
    assert directory.name.startswith("xps-helper")


def test_request_path_is_unique_per_call(tmp_path, monkeypatch):
    """A single well-known file is what let overlapping calls overwrite each other."""
    monkeypatch.setattr(priv.tempfile, "gettempdir", lambda: str(tmp_path))
    first = priv.request_path()
    second = priv.request_path()
    assert first != second
    assert first.name.startswith("request-")
    assert second.name.startswith("request-")
    assert first.parent == second.parent


def test_request_path_contains_no_user_supplied_text(monkeypatch):
    monkeypatch.setattr(priv, "_client_id", lambda: "S-1-5-21-1-2-3-1000")
    name = priv.request_path().name
    assert ".." not in name
    assert "/" not in name
    assert "\\" not in name


def test_request_path_returns_the_active_calls_file(helper_env, monkeypatch):
    """While a round trip runs, request_path() points at *that* call's request."""
    seen: list[str] = []
    _install_fake_child(monkeypatch, stdout="__command__", record=seen)

    priv.run_via_helper(["cmd", "/c", "TOKEN"])
    assert len(seen) == 1
    assert Path(seen[0]).name.startswith("request-")


# ---------------------------------------------------------------------------
# The child claims exactly one request; refusal paths fail closed
# ---------------------------------------------------------------------------
class TestReadRequestFailsClosed:
    """Every bad-input path must refuse, never run."""

    def test_missing_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(priv.tempfile, "gettempdir", lambda: str(tmp_path))
        with pytest.raises(priv.HelperError) as excinfo:
            priv.read_request()
        assert "no pending privileged request" in str(excinfo.value)

    def test_malformed_json_is_refused_and_removed(self, tmp_path, monkeypatch):
        path = _pending_request(monkeypatch, tmp_path, "{not json")
        with pytest.raises(priv.HelperError):
            priv.read_request()
        assert not path.exists(), "a malformed request must not stay replayable"

    def test_wrong_shape(self, tmp_path, monkeypatch):
        path = _pending_request(monkeypatch, tmp_path, json.dumps(["not", "a", "dict"]))
        with pytest.raises(priv.HelperError):
            priv.read_request()
        assert not path.exists()

    def test_empty_command_list(self, tmp_path, monkeypatch):
        path = _pending_request(monkeypatch, tmp_path, json.dumps({"command": []}))
        with pytest.raises(priv.HelperError) as excinfo:
            priv.read_request()
        assert "no command" in str(excinfo.value)
        assert not path.exists()

    def test_stale_request_is_refused_and_removed(self, tmp_path, monkeypatch):
        """A leftover file must not be replayable by anyone able to start the task."""
        path = _pending_request(
            monkeypatch, tmp_path, json.dumps({"command": ["cmd", "/c", "echo hi"]})
        )
        old = time.time() - (priv.REQUEST_MAX_AGE_SECONDS + 60)
        os.utime(path, (old, old))
        with pytest.raises(priv.HelperError) as excinfo:
            priv.read_request()
        assert "stale" in str(excinfo.value)
        assert not path.exists()

    def test_fresh_valid_request_is_returned_and_consumed(self, tmp_path, monkeypatch):
        path = _pending_request(
            monkeypatch, tmp_path, json.dumps({"command": ["cmd", "/c", "echo hi"]})
        )
        data = priv.read_request()
        assert data["command"] == ["cmd", "/c", "echo hi"]
        assert not path.exists(), "a claimed request must be consumed"
        assert _request_files() == []
        # And it cannot be claimed twice.
        with pytest.raises(priv.HelperError):
            priv.read_request()

    def test_claiming_leaves_no_claimed_leftovers(self, tmp_path, monkeypatch):
        _pending_request(
            monkeypatch, tmp_path, json.dumps({"command": ["cmd", "/c", "echo hi"]})
        )
        priv.read_request()
        leftovers = list(priv.request_dir().glob("request-*.claimed"))
        assert leftovers == []

    def test_explicit_path_is_validated_without_consuming(self, tmp_path, monkeypatch):
        path = _pending_request(
            monkeypatch, tmp_path, json.dumps({"command": ["cmd", "/c", "echo hi"]})
        )
        assert priv.read_request(path)["command"] == ["cmd", "/c", "echo hi"]
        assert path.exists()

    def test_clear_with_explicit_path_removes_it(self, tmp_path, monkeypatch):
        path = _pending_request(monkeypatch, tmp_path, "{}")
        priv.clear_request(path)
        assert not path.exists()

    def test_clear_without_path_removes_only_claim_leftovers(self, tmp_path, monkeypatch):
        """The child must not blindly delete a request that may be someone else's."""
        pending = _pending_request(monkeypatch, tmp_path, "{}")
        claimed = priv.request_dir() / "request-someone-else.json.claimed"
        claimed.write_text("{}", encoding="utf-8")
        priv.clear_request()
        assert claimed.exists() is False
        assert pending.exists() is True, "a pending request belongs to another caller"

    def test_two_children_cannot_claim_the_same_request(self, tmp_path, monkeypatch):
        """Atomic claim: exactly one child wins, the other refuses."""
        _pending_request(
            monkeypatch, tmp_path, json.dumps({"command": ["cmd", "/c", "echo hi"]})
        )
        outcomes: list[str] = []
        lock = threading.Lock()

        def claim():
            try:
                priv.read_request()
                with lock:
                    outcomes.append("ran")
            except priv.HelperError:
                with lock:
                    outcomes.append("refused")

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            _wait_for_thread(thread)

        assert sorted(outcomes) == ["ran", "refused"], outcomes
        assert _request_files() == []


def test_real_child_module_claims_and_runs_the_request(helper_env, monkeypatch):
    """The *unmodified* ``elevated_run`` child must understand the new protocol.

    Regression guard for the protocol change: the parent writes a per-call file
    and the child (whose code is not part of this fix) has to find and claim it.
    The real child is launched as the registered task would launch it, against a
    harmless command, so no elevation or hardware is involved.
    """
    root = Path(__file__).resolve().parents[1]
    child_processes: list = []

    def fake_run(argv, **_kwargs):
        class Result:
            returncode = 0
            stdout = "SUCCESS: task run"
            stderr = ""

        if list(argv[:2]) == ["schtasks", "/run"]:
            child_env = dict(os.environ)
            # The child derives its request directory from the temp dir, so point
            # it at the same isolated directory as the parent.
            child_env["TEMP"] = str(helper_env)
            child_env["TMP"] = str(helper_env)
            existing = child_env.get("PYTHONPATH")
            child_env["PYTHONPATH"] = str(root / "src") + (
                os.pathsep + existing if existing else ""
            )
            child = _REAL_SUBPROCESS_RUN(
                [sys.executable, "-m", "xpshelper.elevated_run"],
                cwd=str(root),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            child_processes.append(child)
            Result.returncode = child.returncode
            Result.stdout = child.stdout
            Result.stderr = child.stderr
        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)
    token = "REAL-CHILD-OK"
    result = priv.run_via_helper([sys.executable, "-c", f"print('{token}')"])

    assert len(child_processes) == 1
    assert result.ok is True, result
    assert token in result.stdout
    assert _request_files() == []


# ---------------------------------------------------------------------------
# Cleanup: a failed call must not be able to execute later
# ---------------------------------------------------------------------------
def test_request_file_removed_when_the_child_never_answers(helper_env, monkeypatch):
    """A timeout must not leave the request behind to run on a later task start."""
    _install_fake_child(monkeypatch, code=None)

    with pytest.raises(priv.HelperError) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"], timeout=0.3)
    assert "did not report back" in str(excinfo.value)
    assert _request_files() == [], "the timed-out request must be deleted"


def test_request_file_removed_when_the_task_cannot_start(helper_env, monkeypatch):
    def fake_run(argv, **_kwargs):
        class Result:
            returncode = 1
            stdout = ""
            stderr = "ERROR: The system cannot find the file specified."

        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)
    with pytest.raises(priv.HelperError) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert "Could not start the privileged helper" in str(excinfo.value)
    assert _request_files() == []


def test_request_file_removed_after_success_even_if_child_did_not_consume(
    helper_env, monkeypatch
):
    """The parent's own cleanup is unconditional, not dependent on the child."""
    _install_fake_child(monkeypatch, consume=False, stdout="done\n")

    result = priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert result.ok is True
    assert _request_files() == []


def test_orphaned_request_is_swept_before_the_next_call(helper_env, monkeypatch):
    """A crashed caller's request must never be executed by a later call."""
    orphan = priv.request_dir() / f"request-orphan-{uuid.uuid4().hex}.json"
    orphan.write_text(json.dumps({"command": ["cmd", "/c", "echo STALE"]}), encoding="utf-8")

    _install_fake_child(monkeypatch, stdout="__command__")
    result = priv.run_via_helper(["cmd", "/c", "FRESH"])

    assert result.stdout == "FRESH\n"
    assert not orphan.exists()
    assert _request_files() == []


# ---------------------------------------------------------------------------
# Strict completion sentinel
# ---------------------------------------------------------------------------
def test_empty_sentinel_is_a_failure(helper_env, monkeypatch):
    """The old parser read an empty sentinel as exit code 0 (success)."""
    _install_fake_child(monkeypatch, code="", stdout="done\n")

    with pytest.raises(priv.HelperError) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"], timeout=3)
    message = str(excinfo.value)
    assert "completion sentinel" in message
    assert "FAILURE" in message


def test_non_numeric_sentinel_is_a_failure(helper_env, monkeypatch):
    """The old parser swallowed ValueError and reported success (exit code 0)."""
    _install_fake_child(monkeypatch, code="tru")

    with pytest.raises(priv.HelperError) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"], timeout=3)
    message = str(excinfo.value)
    assert "unparseable exit code" in message
    assert "tru" in message


def test_missing_sentinel_is_a_failure(helper_env, monkeypatch):
    _install_fake_child(monkeypatch, code=None)

    with pytest.raises(priv.HelperError) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"], timeout=0.3)
    assert "did not report back" in str(excinfo.value)


def test_valid_sentinel_with_whitespace_is_honoured(helper_env, monkeypatch):
    _install_fake_child(monkeypatch, code=" 0 \n", stdout="done\n")
    result = priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert result.ok is True
    assert result.exit_code == 0


def test_nonzero_exit_code_surfaces(helper_env, monkeypatch):
    _install_fake_child(monkeypatch, code="1\n", stderr="access denied\n")
    result = priv.run_via_helper(["cmd", "/c", "exit 1"])
    assert result.ok is False
    assert result.exit_code == 1
    assert "access denied" in result.stderr


# ---------------------------------------------------------------------------
# Cross-process serialisation
# ---------------------------------------------------------------------------
def test_concurrent_calls_both_succeed_without_cross_talk(helper_env, monkeypatch):
    """Two overlapping calls must both do their own work.

    Under the old design both wrote one shared request file: whichever wrote last
    replaced the other's command, so one caller's work was silently dropped and it
    waited out the full timeout. Here the lock serialises them and each call has
    its own request file, so both results are their own.
    """
    claimed: list[dict] = []
    claimed_lock = threading.Lock()

    def fake_run(argv, **_kwargs):
        class Result:
            returncode = 0
            stdout = "SUCCESS: task run"
            stderr = ""

        if list(argv[:2]) == ["schtasks", "/run"]:
            # The real child takes a moment to start; widen the old race window.
            time.sleep(0.15)
            request = priv.read_request()
            with claimed_lock:
                claimed.append(request)
            Path(request["out_file"]).write_text(
                request["command"][-1] + "\n", encoding="utf-8"
            )
            Path(request["err_file"]).write_text("", encoding="utf-8")
            Path(request["code_file"]).write_text("0\n", encoding="utf-8")
        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)

    tokens = ["TOKEN-A", "TOKEN-B"]
    results: list = [None, None]
    errors: list[BaseException] = []

    def call(index: int):
        try:
            results[index] = priv.run_via_helper(["cmd", "/c", tokens[index]])
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    threads = [
        threading.Thread(target=call, args=(index,)) for index in range(len(tokens))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        _wait_for_thread(thread, timeout=30)

    assert errors == []
    assert [result.ok for result in results] == [True, True]
    assert sorted(result.stdout.strip() for result in results) == sorted(tokens)
    assert sorted(request["command"][-1] for request in claimed) == sorted(tokens)
    assert _request_files() == []


def test_round_trip_holds_the_lock_for_its_whole_duration(helper_env, monkeypatch):
    """A second caller cannot enter while the first one's child is running."""
    probe: dict = {}

    def probe_lock():
        try:
            with priv._helper_lock(0.3):
                probe["acquired"] = True
        except priv.HelperError as exc:
            probe["error"] = str(exc)

    def on_run(_request_file):
        thread = threading.Thread(target=probe_lock)
        thread.start()
        _wait_for_thread(thread, timeout=15)

    _install_fake_child(monkeypatch, stdout="done\n", on_run=on_run)

    result = priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert result.ok is True
    assert "acquired" not in probe, "the lock must be held during the round trip"
    assert "in progress" in probe["error"]


def test_lock_wait_timeout_is_an_honest_error_and_runs_nothing(helper_env, monkeypatch):
    """Waiting for a busy helper must fail loudly, not silently drop the call."""
    called: list = []

    def fake_run(argv, **_kwargs):
        called.append(list(argv))

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)

    errors: list[BaseException] = []

    def worker():
        try:
            priv.run_via_helper(["cmd", "/c", "echo hi"], lock_wait=0.2)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    with priv._helper_lock(5.0):
        thread = threading.Thread(target=worker)
        thread.start()
        _wait_for_thread(thread, timeout=15)

    assert len(errors) == 1, errors
    assert isinstance(errors[0], priv.HelperError)
    message = str(errors[0])
    assert "privileged-helper lock" in message
    assert "NOT run" in message
    assert called == [], "the blocked call must not have started the task"
    assert _request_files() == []


def test_a_waiting_caller_proceeds_once_the_lock_is_released(helper_env, monkeypatch):
    """Queueing, not failing, is the normal outcome for overlapping calls."""
    _install_fake_child(monkeypatch, stdout="done\n")

    results: list = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(
                priv.run_via_helper(["cmd", "/c", "echo hi"], lock_wait=10.0)
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    with priv._helper_lock(5.0):
        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.25)
        assert results == [], "the second caller must wait, not run concurrently"

    _wait_for_thread(thread, timeout=15)
    assert errors == []
    assert len(results) == 1 and results[0].ok is True


# ---------------------------------------------------------------------------
# Using the helper
# ---------------------------------------------------------------------------
def test_run_via_helper_refuses_when_not_installed(monkeypatch):
    """The important safety property: no silent fallback to a UAC prompt."""
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: False)
    with pytest.raises(priv.HelperNotInstalled) as excinfo:
        priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert "UAC prompt" in str(excinfo.value)


def test_run_via_helper_full_round_trip(helper_env, monkeypatch):
    """The whole contract: request written, child's files read, request cleaned."""
    captured: list[dict] = []

    _install_fake_child(monkeypatch, stdout="done\n", stderr="", captured=captured)
    command = [sys.executable, "-m", "xpshelper", "charge", "Custom"]
    result = priv.run_via_helper(command)

    assert result.ok is True
    assert result.exit_code == 0
    assert result.stdout == "done\n"
    assert captured and captured[0]["command"] == command
    assert _request_files() == []


def test_run_via_helper_marks_the_child_as_privileged(helper_env, monkeypatch):
    """The request must carry the marker, or the child would recurse."""
    seen: dict = {}

    def fake_run(argv, **_kwargs):
        class Result:
            returncode = 0
            stdout = "ok"
            stderr = ""

        if list(argv[:2]) == ["schtasks", "/run"]:
            request = priv.read_request()
            seen.update(request)
            Path(request["out_file"]).write_text("", encoding="utf-8")
            Path(request["err_file"]).write_text("", encoding="utf-8")
            Path(request["code_file"]).write_text("0\n", encoding="utf-8")
        return Result()

    monkeypatch.setattr(priv.subprocess, "run", fake_run)
    priv.run_via_helper(["cmd", "/c", "echo hi"])
    assert seen.get("env", {}).get(priv.ENV_PRIVILEGED_CHILD) == "1"


def test_is_installed_is_false_off_windows(monkeypatch):
    monkeypatch.setattr(priv.sys, "platform", "linux")
    assert priv.action_target_exists() is False


def test_describe_reports_prompt_behaviour(monkeypatch):
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    state = priv.describe()
    assert state["installed"] is True
    assert state["prompts_per_use"] == 0

    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: False)
    assert priv.describe()["prompts_per_use"] is None


def test_helper_result_ok_reflects_exit_code():
    assert priv.HelperResult(exit_code=0).ok is True
    assert priv.HelperResult(exit_code=1).ok is False
    assert priv.HelperResult(exit_code=1).exit_code == 1


def test_helper_errors_are_runtime_errors():
    assert issubclass(priv.HelperError, RuntimeError)
    assert issubclass(priv.HelperNotInstalled, priv.HelperError)


# ---------------------------------------------------------------------------
# Wiring: privileged writes go through the helper when it is installed
# ---------------------------------------------------------------------------
def test_write_routing_skips_the_helper_when_already_elevated(monkeypatch):
    """No point paying for a helper round trip when we are already privileged."""
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: True)
    assert service._via_privileged_helper("charge", None) is False


def test_write_routing_skips_the_helper_when_not_installed(monkeypatch):
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: False)
    assert service._via_privileged_helper("charge", None) is False


def test_write_routing_uses_the_helper_when_available(monkeypatch):
    """With the helper installed, a charge write is delegated -- no UAC prompt."""
    from xpshelper.model import ChargeConfig, ChargeMode
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)

    called: dict = {}

    def fake_helper(command, **_kwargs):
        called["command"] = command
        return priv.HelperResult(exit_code=0)

    monkeypatch.setattr(priv, "run_via_helper", fake_helper)
    target = ChargeConfig(mode=ChargeMode.CUSTOM, start=60, stop=80)
    assert service._via_privileged_helper("charge", target) is True
    command = called["command"]
    assert "--start" in command and "60" in command
    assert "--stop" in command and "80" in command
    # The child verifies its own write; the parent must never disable that. The
    # parent cannot re-verify (it is unelevated), so it relies on the child's
    # verified exit code and only persists on success.
    assert "--no-verify" not in command
    # The child runs the lean internal command, not the public "charge" one: the
    # public command re-probes every BIOS attribute before writing, and a probe is
    # a multi-second firmware round trip the child does not need.
    assert "internal-charge" in command
    assert command[command.index("internal-charge") + 1] == "Custom"


def test_write_routing_never_recurses_into_the_helper(monkeypatch):
    """Regression guard for a real, shipped defect.

    The privileged child ran the same high-level command, decided it needed a
    privileged helper, and started another task -- which started another child, and
    so on. The symptom was a pile of hung processes and a 180 s timeout with no
    useful error.

    The guard must be an explicit marker, not an elevation *check*: a failed token
    query reads as "not elevated" and would let the recursion through. This test
    deliberately makes ``is_elevated()`` lie to prove the marker alone stops it.
    """
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setenv(priv.ENV_PRIVILEGED_CHILD, "1")

    started: list = []

    def fake_helper(command, **_kwargs):  # pragma: no cover - must not be called
        started.append(command)
        return priv.HelperResult(exit_code=0)

    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.setattr(priv, "run_via_helper", fake_helper)
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)

    assert service._via_privileged_helper("charge", None) is False
    assert started == [], "the privileged child must not start another helper"


def test_privileged_child_marker_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)
    assert priv.is_privileged_child() is False
    monkeypatch.setenv(priv.ENV_PRIVILEGED_CHILD, "1")
    assert priv.is_privileged_child() is True
    monkeypatch.setenv(priv.ENV_PRIVILEGED_CHILD, "0")
    assert priv.is_privileged_child() is False


def test_cli_exposes_privileged_run():
    """A general escape hatch for elevation-requiring diagnostics.

    Some probes need elevation to read at all (Dell's ACPI-WMI classes return
    "Access denied" otherwise). Re-launching elevated per probe means a UAC prompt
    each time; routing through the helper keeps it to the single install prompt.
    """
    from xpshelper.cli import build_parser

    args = build_parser().parse_args(["privileged-run", "--", "cmd", "/c", "echo hi"])
    assert args.command == "privileged-run"
    assert args.func.__name__ == "_cmd_privileged_run"
    assert args.command_args == ["--", "cmd", "/c", "echo hi"]


def test_privileged_run_rejects_an_empty_command(capsys):
    from xpshelper.cli import build_parser
    from xpshelper.service import make_service

    parser = build_parser()
    args = parser.parse_args(["privileged-run"])
    args.command_args = []
    code = args.func(args, make_service("mock"))
    assert code != 0
    assert "give a command" in capsys.readouterr().err


def test_privileged_run_reports_a_missing_helper(monkeypatch, capsys):
    from xpshelper.cli import build_parser
    from xpshelper.service import make_service

    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: False)
    args = build_parser().parse_args(["privileged-run", "--", "cmd", "/c", "echo hi"])
    code = args.func(args, make_service("mock"))
    assert code != 0
    assert "UAC prompt" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# self_invocation (frozen vs source)
# ---------------------------------------------------------------------------
def test_frozen_gui_delegates_to_the_console_executable(tmp_path, monkeypatch):
    """A packaged GUI must re-invoke the console build, not itself.

    Regression test for a real bug seen on a frozen build: ``xps-helper-gui.exe``
    is built with ``console=False`` and has no subcommands, so re-invoking itself
    produced

        xps-helper-gui: error: unrecognized arguments: internal-thermal

    and the thermal buttons in the window silently stopped working.
    """
    console = tmp_path / "xps-helper.exe"
    console.write_bytes(b"MZ")  # only existence is checked
    gui = tmp_path / "xps-helper-gui.exe"
    gui.write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "frozen", True, raising=False)
    monkeypatch.setattr(priv.sys, "executable", str(gui), raising=False)

    argv = priv.self_invocation(["internal-thermal"])
    assert Path(argv[0]).name == "xps-helper.exe"
    assert argv[1:] == ["internal-thermal"]


def test_frozen_console_executable_uses_itself(tmp_path, monkeypatch):
    console = tmp_path / "xps-helper.exe"
    console.write_bytes(b"MZ")
    monkeypatch.setattr(priv.sys, "frozen", True, raising=False)
    monkeypatch.setattr(priv.sys, "executable", str(console), raising=False)

    argv = priv.self_invocation(["internal-thermal"])
    assert Path(argv[0]).name == "xps-helper.exe"


def test_frozen_build_without_a_sibling_falls_back_to_itself(tmp_path, monkeypatch):
    """An unusual layout must still produce something runnable."""
    gui = tmp_path / "xps-helper-gui.exe"
    gui.write_bytes(b"MZ")
    monkeypatch.setattr(priv.sys, "frozen", True, raising=False)
    monkeypatch.setattr(priv.sys, "executable", str(gui), raising=False)

    argv = priv.self_invocation(["internal-thermal"])
    assert Path(argv[0]).name == "xps-helper-gui.exe"


def test_self_invocation_from_source_reenters_the_program(monkeypatch):
    """Source checkout: interpreter, ``-m``, package, then args."""
    monkeypatch.delattr(priv.sys, "frozen", raising=False)
    argv = priv.self_invocation(["internal-thermal"])
    assert argv[1:] == ["-m", "xpshelper", "internal-thermal"]


def test_self_invocation_reenters_the_program_when_frozen(monkeypatch):
    """Frozen build: the executable handles ``-m xpshelper`` itself.

    Regression test for a real bug. The thermal helper was started as
    ``[sys.executable, "-c", snippet]``, which works from source but not once
    packaged -- ``sys.executable`` is then ``xps-helper.exe``, not Python, so
    ``-c`` means nothing and the snippet was parsed as a subcommand name. The
    failure was ``invalid choice: "import json, sys; ..."``.
    """
    monkeypatch.setattr(priv.sys, "frozen", True, raising=False)
    argv = priv.self_invocation(["internal-thermal"])
    assert "-c" not in argv
    assert argv[1:] == ["internal-thermal"]


def test_thermal_helper_child_is_a_real_subcommand(monkeypatch):
    """The child must be invoked by subcommand name, never by ``-c``."""
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)

    captured: dict = {}

    def fake_helper(command, **_kwargs):
        captured["command"] = list(command)
        return priv.HelperResult(
            exit_code=0,
            stdout='{"error": null, "supported_mask": 15, "current_mode": 1, '
                   '"fan_failure": 0}',
        )

    monkeypatch.setattr(priv, "run_via_helper", fake_helper)
    tables = service._thermal_via_helper(read_only=True)

    command = captured["command"]
    assert "-c" not in command, command
    assert "internal-thermal" in command, command
    assert tables.current_mode == 1


def test_write_routing_raises_when_the_helper_fails(monkeypatch):
    """A helper failure must surface, not be swallowed into a false success."""
    from xpshelper.errors import XpsHelperError
    from xpshelper.model import ChargeConfig, ChargeMode
    from xpshelper.service import make_service

    service = make_service("mock")
    monkeypatch.setattr("xpshelper.elevate.is_elevated", lambda: False)
    monkeypatch.setattr(priv, "is_installed", lambda task_name=priv.TASK_NAME: True)
    monkeypatch.delenv(priv.ENV_PRIVILEGED_CHILD, raising=False)
    monkeypatch.setattr(
        priv,
        "run_via_helper",
        lambda command, **kw: priv.HelperResult(exit_code=1, stderr="access denied"),
    )
    with pytest.raises(XpsHelperError) as excinfo:
        service._via_privileged_helper("charge", ChargeConfig(mode=ChargeMode.STANDARD))
    assert "access denied" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Elevation and task staleness
# ---------------------------------------------------------------------------
def test_a_task_pointing_at_a_missing_target_is_treated_as_stale(
    tmp_path, monkeypatch
):
    """Portability guard.

    The task stores an absolute path. Once the app moves -- or on another machine,
    where the path belongs to whoever installed it -- the task can never start, and
    callers would otherwise just see a timeout. It must report as not installed so
    the user is told to reinstall.
    """
    missing = tmp_path / "gone" / "xps-helper.exe"
    assert not missing.exists()

    monkeypatch.setattr(priv.sys, "platform", "win32")
    monkeypatch.setattr(
        priv, "_task_action_path", lambda task_name=priv.TASK_NAME: str(missing)
    )
    assert priv.action_target_exists() is False


def test_a_task_pointing_at_a_real_target_is_treated_as_valid(
    tmp_path, monkeypatch
):
    present = tmp_path / "xps-helper.exe"
    present.write_bytes(b"MZ")

    monkeypatch.setattr(priv.sys, "platform", "win32")
    monkeypatch.setattr(
        priv, "_task_action_path", lambda task_name=priv.TASK_NAME: str(present)
    )
    assert priv.action_target_exists() is True


def test_an_unreadable_task_action_is_treated_as_valid(monkeypatch):
    """A localised Windows may not yield a parseable path; do not force a reinstall."""

    class Ok:
        returncode = 0
        stdout = "Some localised field with no path at all\n"

    monkeypatch.setattr(priv.sys, "platform", "win32")
    monkeypatch.setattr(priv.subprocess, "run", lambda *a, **k: Ok())
    assert priv.action_target_exists() is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only mechanism")
def test_install_reports_a_dismissed_prompt_instead_of_a_bare_false():
    """Regression guard for a real, misleading failure.

    Running `helper --install` and dismissing the UAC prompt printed only
    "installed: False" -- which looks like a silent bug. ``cmd /c`` returns 0 even
    when the command inside it fails, so the exit code cannot distinguish
    "elevated work succeeded" from "nothing ran". A completion marker written by
    the script itself does, and its absence must raise with an explanation.

    ``is_elevated`` is imported inside the function, so it is patched at its
    source module rather than on the consumer.
    """
    from unittest import mock

    from xpshelper import privileged as p
    from xpshelper.elevate import ElevationError

    with mock.patch("xpshelper.elevate.is_elevated", lambda: False), \
         mock.patch("xpshelper.elevate._shell_execute",
                    side_effect=ElevationError("elevation did not complete")):
        with pytest.raises(p.HelperError) as excinfo:
            p.run_elevated_once("Write-Output 'noop'")
    assert "did not complete" in str(excinfo.value)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only mechanism")
def test_install_requires_the_completion_marker():
    """With elevation 'succeeding' but the script never running, it must raise.

    This is the exact shape of the silent failure: ``_shell_execute`` returns
    normally, the output files are empty, and without a marker the caller would
    report success.
    """
    from unittest import mock

    from xpshelper import privileged as p

    with mock.patch("xpshelper.elevate.is_elevated", lambda: False), \
         mock.patch("xpshelper.elevate._shell_execute", lambda *a, **k: 0):
        with pytest.raises(p.HelperError) as excinfo:
            p.run_elevated_once("Write-Output 'noop'")
    message = str(excinfo.value)
    assert "NOT installed" in message or "did not complete" in message
