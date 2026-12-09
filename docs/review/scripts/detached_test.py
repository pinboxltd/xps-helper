"""Tiny probe: proves a detached elevated Python process works and can call the
thermal interface directly. Writes a JSON status file and exits."""

from __future__ import annotations

import ctypes
import datetime
import json
import os
import sys
import tempfile
import time

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

OUTDIR = os.path.join(tempfile.gettempdir(), "xps-empirical")
OUT = os.path.join(OUTDIR, "detached_test.json")


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def main() -> int:
    os.makedirs(OUTDIR, exist_ok=True)
    info: dict = {"pid": os.getpid(), "started": now(), "elevated": None}
    try:
        info["elevated"] = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception as exc:  # noqa: BLE001
        info["elevated"] = repr(exc)
    try:
        from xpshelper import thermal

        tables = thermal.read_thermal_mode()
        info["thermal"] = tables.as_dict()
    except Exception as exc:  # noqa: BLE001
        info["thermal_error"] = repr(exc)
    info["stage"] = "sleeping"
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    time.sleep(3)
    info["stage"] = "done"
    info["finished"] = now()
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
