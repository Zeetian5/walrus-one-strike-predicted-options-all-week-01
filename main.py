"""Sandbox entrypoint for the predicted-options-all-week-01 entry.

The grader mounts this repository at /bot and scores the bind receipt the
program leaves at /output/PREDICTED.json, so the whole job here is a
byte-identical copy of the committed PREDICTED.json.  A local fallback
(next to this file, into ./output) keeps the same code runnable in a
plain checkout for a smoke test.
"""

import os
import shutil
import sys


def source_path():
    mounted = "/bot/PREDICTED.json"
    if os.path.exists(mounted):
        return mounted
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "PREDICTED.json")


def destination_path():
    if os.path.isdir("/output") or os.path.exists("/bot/PREDICTED.json"):
        return "/output/PREDICTED.json"
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "output", "PREDICTED.json")


def main():
    src = source_path()
    dst = destination_path()
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "rb") as fh:
        payload = fh.read()
    if not payload.strip():
        raise SystemExit("PREDICTED.json is empty")
    with open(dst, "wb") as fh:
        fh.write(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
