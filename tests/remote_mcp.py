"""Run the fake MCP server over HTTP, as a remote server that wants a bearer token."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

SERVER = Path(__file__).resolve().parent / "fake_mcp_server.py"


class RemoteServer:
    """One server process on a port of its own. `restart` keeps the URL."""

    def __init__(self, journal, token, *mode):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.journal = journal
        self.token = token
        self.mode = mode
        self.process = None

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER), str(self.journal), str(self.port), *self.mode],
            env={"PATH": os.environ["PATH"], "MOTE_TEST_TOKEN": self.token},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "the fake server exited"
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise TimeoutError("the fake server did not start")

    def stop(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process = None

    def restart(self):
        self.stop()
        self.start()
