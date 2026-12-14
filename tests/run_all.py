#!/usr/bin/env python3
"""Run every offline test in this folder. No network, no X calls, never touches /workspace/slop-block."""
import os, shutil, subprocess, sys, tempfile
from pathlib import Path

here = Path(__file__).resolve().parent
tmp_dir = tempfile.mkdtemp(prefix="slop-selfcheck-")
env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SLOP_BLOCK_DIR=tmp_dir)
env.pop("SLOP_MODE", None)
bad = 0
try:
    for t in sorted(here.glob("test_*.py")):
        r = subprocess.run([sys.executable, str(t)], env=env, capture_output=True, text=True, timeout=300)
        last = (r.stdout.strip().splitlines() or ["(no output)"])[-1]
        print(("ok   " if r.returncode == 0 else "FAIL ") + t.name + ": " + last)
        if r.returncode:
            bad += 1
            print(r.stdout[-1500:] + r.stderr[-1500:])
finally:
    shutil.rmtree(tmp_dir, ignore_errors=True)
print("selfcheck passed" if not bad else f"selfcheck FAILED ({bad} test file(s))")
sys.exit(1 if bad else 0)
