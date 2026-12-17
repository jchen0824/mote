"""A stand-in CLI for the host_cli provider tests. It records every run it makes.

Run as `python fake_host_cli.py JOURNAL MODE [args...]`, where the host's fixed argv
prefix supplies the journal and the mode. The journal is JSON lines, one per run: the
arguments the program received and the names of the host variables it was started
with, never their values. A test proves a denied call started no process by finding
no line for it, and proves a killed command never finished by finding no second line.
"""

import json
import os
import sys
import time
from pathlib import Path

JOURNAL = Path(sys.argv[1])
MODE = sys.argv[2]
ARGS = sys.argv[3:]


def record(entry: dict[str, object]) -> None:
    with JOURNAL.open("a") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


record({"mode": MODE, "args": ARGS, "environment": sorted(os.environ)})

if MODE == "echo":
    print(json.dumps(ARGS))
elif MODE == "sleep":
    time.sleep(30)
    record({"mode": "sleep-finished", "args": ARGS, "environment": []})
elif MODE == "spawn":
    # A descendant that keeps the output pipes open after its parent is killed.
    child = os.fork()
    if child == 0:
        time.sleep(30)
        os._exit(0)
    record({"mode": "spawned", "args": [str(child)], "environment": []})
    time.sleep(30)
elif MODE == "flood":
    print("o" * 5000)
    print("e" * 5000, file=sys.stderr)
elif MODE == "nul":
    sys.stdout.write("first\x00second\x00")
    sys.stderr.write("warn\x00")
elif MODE == "fail":
    print("the note is already archived", file=sys.stderr)
    sys.exit(3)
else:
    raise SystemExit(f"unknown mode {MODE}")
