r"""Map how the Dell USTT write path behaves for raw mode values.

Experiment 5 wants to know exactly what a rejected write looks like and to
separate "write works but has no effect" from "write is silently ignored". This
probe sends raw values through the SAME transport the app uses (DA_CLASS_THERMAL,
selector 19, cbArg1=1) and reads the stored mode back after each one.

Run ELEVATED:
    $p = (Resolve-Path '.venv\Scripts\xps-helper.exe').Path
    $py = (Resolve-Path '.venv\Scripts\python.exe').Path
    & $p privileged-run -- $py docs\review\scripts\probe_ustt_writes.py
"""

from __future__ import annotations

import json
import sys

REPO = r"C:\Users\Stark-Laptop\Desktop\XPS-Helper"
sys.path.insert(0, REPO + r"\src")

VALUES = [0x0, 0x1, 0x2, 0x3, 0x4, 0x5, 0x6, 0x7, 0xE, 0xF, 0x10, 0xFF]


def main() -> int:
    from xpshelper import thermal as T

    out: dict = {"raw_write_map": [], "repeat_writes": []}

    out["initial"] = T.read_thermal_mode().as_dict()

    for value in VALUES:
        entry: dict = {"arg2": value, "arg2_hex": f"0x{value:02x}"}
        try:
            reply = T._execute(T.DA_ARG_WRITE, value)  # noqa: SLF001
            entry["write_status"] = reply.error  # None == status 0 == Success
            entry["write_reply_decoded"] = reply.as_dict()
        except Exception as exc:  # noqa: BLE001
            entry["write_exception"] = repr(exc)
        try:
            entry["readback"] = T.read_thermal_mode().as_dict()
        except Exception as exc:  # noqa: BLE001
            entry["readback_exception"] = repr(exc)
        out["raw_write_map"].append(entry)
        print(json.dumps(entry), flush=True)

    # Determinism: write the same invalid value twice, then a valid one twice.
    for value in (0x10, 0x10, 0x4, 0x4):
        entry = {"arg2": value, "arg2_hex": f"0x{value:02x}"}
        try:
            reply = T._execute(T.DA_ARG_WRITE, value)  # noqa: SLF001
            entry["write_status"] = reply.error
        except Exception as exc:  # noqa: BLE001
            entry["write_exception"] = repr(exc)
        try:
            entry["readback"] = T.read_thermal_mode().as_dict()
        except Exception as exc:  # noqa: BLE001
            entry["readback_exception"] = repr(exc)
        out["repeat_writes"].append(entry)
        print(json.dumps(entry), flush=True)

    # Leave the machine in the review-start mode.
    try:
        out["restore_ultra"] = T.set_thermal_mode("Ultra").as_dict()
    except Exception as exc:  # noqa: BLE001
        out["restore_ultra_exception"] = repr(exc)

    print(json.dumps({"_done": True}))
    import os
    import tempfile

    path = os.path.join(tempfile.gettempdir(), "xps-empirical", "ustt-write-map.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
