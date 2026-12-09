r"""Diagnose why the detached experiment's typeperf child produced no CSV.

Run ELEVATED (same way the experiment runs):
    & $p privileged-run -- $py docs\review\scripts\test_typeperf.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

OUTDIR = os.path.join(tempfile.gettempdir(), "xps-empirical")
os.makedirs(OUTDIR, exist_ok=True)
PATH = os.path.join(OUTDIR, "tp-diag-test.csv")

COUNTERS = [
    r"\Processor Information(_Total)\% Processor Performance",
    r"\Processor Information(_Total)\% of Maximum Frequency",
    r"\Processor Information(_Total)\Processor Frequency",
]


def main() -> int:
    print("TEMP =", tempfile.gettempdir())
    print("PATH contains system32:",
          any(p.lower().rstrip("\\") == r"c:\windows\system32" for p in os.environ.get("PATH", "").split(";")))

    if os.path.exists(PATH):
        os.unlink(PATH)

    cmd = ["typeperf", *COUNTERS, "-sc", "3", "-si", "1", "-f", "CSV", "-o", PATH]
    print("argv:", cmd)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        print("rc:", p.returncode)
        print("stdout:", (p.stdout or "")[:800].replace("\r", "\\r"))
        print("stderr:", (p.stderr or "")[:800].replace("\r", "\\r"))
    except Exception as exc:  # noqa: BLE001
        print("exception:", repr(exc))
    print("csv exists:", os.path.exists(PATH))
    if os.path.exists(PATH):
        with open(PATH, encoding="utf-8-sig", errors="replace") as fh:
            print(fh.read()[:600])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
