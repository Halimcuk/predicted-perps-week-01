#!/usr/bin/env python3
"""Offline entrypoint for Barito Perps Desk (predicted-perps-week-01).

Copies the PREDICTED.json bind file that sits beside this file into the
output directory (OUTPUT_DIR env var, default /output), creating the
directory if needed. The output directory is never deleted or cleaned.
Standard library only; runs under `python3 -P -s`.
"""

import os
import shutil
import sys


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    out_dir = os.environ.get("OUTPUT_DIR") or "/output"
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    # Byte-identical copy of the bind file; nothing else is written.
    shutil.copyfile(src, dst)
    print(f"copied {src} -> {dst} ({os.path.getsize(dst)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
