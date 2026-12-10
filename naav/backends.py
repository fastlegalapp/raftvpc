"""PC backends. RaftBackend drives the Raft CLI; MockBackend runs nothing."""

import base64
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .errors import ApiError

OUTPUT_LIMIT = 1024 * 1024


class RaftBackend:
    """Every call is one `raft --json` process, like Raft's own MCP server."""

    def __init__(self, command, location, vm):
        self.command = command
        self.location = location
        self.vm = vm

    def call(self, argv, *, timeout=120):
        try:
            process = subprocess.run(
                [*self.command, "--json", *argv],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                env={**os.environ, "RAFT_NO_UPDATE_CHECK": "1"},
            )
        except subprocess.TimeoutExpired:
            raise ApiError(504, "timeout", f"command took longer than {timeout}s; use detach")
        out = {"stdout": bytearray(), "stderr": bytearray()}
        outcome = {"exitCode": None, "data": [], "errors": []}
        for line in process.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind in out:
                if len(out[kind]) < OUTPUT_LIMIT:
                    out[kind] += base64.b64decode(event["data"])
            elif kind == "data":
                outcome["data"].append(event["value"])
            elif kind == "error":
                outcome["errors"].append(event["message"])
            elif kind == "exit":
                outcome["exitCode"] = event["code"]
        if outcome["exitCode"] is None:
            outcome["exitCode"] = process.returncode or 1
        outcome["stdout"] = out["stdout"][:OUTPUT_LIMIT].decode(errors="replace")
        outcome["stderr"] = out["stderr"][:OUTPUT_LIMIT].decode(errors="replace")
        return outcome

    def must(self, argv, **kwargs):
        outcome = self.call(argv, **kwargs)
        if outcome["exitCode"] != 0:
            message = "; ".join(outcome["errors"]) or outcome["stderr"].strip() or "raft failed"
            lowered = message.lower()
            if "not found" in lowered or "no such" in lowered or "does not exist" in lowered:
                raise ApiError(404, "pc_gone", message)
            raise ApiError(502, "backend_error", message)
        return outcome

    def create(self, *, cpu, memory_gib, ttl, disposable, owner, purpose, kind=None):
        argv = ["new", "--ttl", str(ttl), "--cpu", str(cpu), "--memory", f"{memory_gib}GiB"]
        argv += ["--disposable" if disposable else "--persistent"]
        if self.location:
            argv += ["--location", self.location]
        if self.vm:
            argv += ["--vm"]
        argv += ["--purpose", purpose, "--owner", owner, "--next", "Deleted through Naav"]
        return self.must(argv, timeout=600)["stdout"].strip().splitlines()[-1]

    def info(self, handle):
        outcome = self.must(["info", handle])
        if outcome["data"]:
            return outcome["data"][-1]
        return json.loads(outcome["stdout"] or "{}")

    def states(self):
        """Map every Raft handle to its Incus state, for reconciliation."""
        argv = ["list"] + (["--location", self.location] if self.location else [])
        return {box["box"]: box["state"] for box in self.must(argv)["data"] if "box" in box}

    def exec(self, handle, command, *, detach=False, timeout=300):
        argv = ["exec", *(["--detach"] if detach else []), handle, "--", *command]
        outcome = self.call(argv, timeout=timeout)
        if detach:
            if outcome["exitCode"] != 0:
                message = "; ".join(outcome["errors"]) or outcome["stderr"]
                raise ApiError(502, "backend_error", message)
            return {"job": outcome["stdout"].strip().splitlines()[-1]}
        return {
            "exitCode": outcome["exitCode"],
            "stdout": outcome["stdout"],
            "stderr": outcome["stderr"],
        }

    def simple(self, *argv, timeout=300):
        outcome = self.must(list(argv), timeout=timeout)
        return outcome["data"][-1] if outcome["data"] else outcome["stdout"]

    def upload(self, handle, local, remote):
        self.must(["upload", handle, local, remote], timeout=600)

    def download(self, handle, remote, local):
        self.must(["download", handle, remote, local], timeout=600)

    def forward(self, handle, remote, port):
        """Open a private tunnel from 127.0.0.1:port to a guest port; returns the process."""
        return subprocess.Popen(
            [*self.command, "forward", handle, "--remote", str(remote), "--local", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env={**os.environ, "RAFT_NO_UPDATE_CHECK": "1"},
            start_new_session=True,
        )

    def desktop(self, handle, port):
        """Start the guest noVNC desktop and a tunnel to it on 127.0.0.1:port.

        `raft desktop` stays in the foreground for as long as the tunnel is open.
        """
        return subprocess.Popen(
            [*self.command, "desktop", handle, "--backend", "novnc", "--local", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env={**os.environ, "RAFT_NO_UPDATE_CHECK": "1"},
            start_new_session=True,
        )


MOCK_BOTS = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>AI bots</title></head>
<body style="margin:0;font:15px system-ui;background:#101418;color:#e7eaf0;display:grid;place-items:center;height:100vh">
<div><h2>AI bots</h2><p>Mock backend: a real PC serves the bot app here.</p><p>Host: %(host)s</p></div></body></html>"""

MOCK_DESKTOP = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Mock desktop</title>
<style>body{margin:0;height:100vh;font:14px system-ui;background:linear-gradient(135deg,#1d3b53,#0e1a26);
color:#dfe7ef;display:flex;flex-direction:column}.bar{background:#0b1219cc;padding:6px 12px;display:flex;gap:16px}
.win{margin:60px auto;width:560px;background:#111a;border:1px solid #fff2;border-radius:8px;overflow:hidden}
.win h3{margin:0;padding:8px 12px;background:#fff1;font-weight:500}.win pre{margin:0;padding:14px;color:#9fe0b0}
.note{margin:auto auto 16px;opacity:.6}</style></head><body><div class="bar"><b>Applications</b><span>Terminal</span>
<span>Files</span><span>Chromium</span><span style="margin-left:auto">%(clock)s</span></div><div class="win"><h3>
developer@%(box)s: /workspace</h3><pre>$ uname -a
Linux %(box)s 6.12.0 #1 SMP x86_64 GNU/Linux
$ ls
README.md  app.py  notebooks
$ _</pre></div><div class="note">Mock backend: a real Raft host streams the guest desktop here through noVNC.</div>
</body></html>"""


class MockBackend:
    """Pretends to be Raft. Runs nothing; for development, tests and demos."""

    def __init__(self):
        self.boxes = {}
        self.files = {}
        self.jobs = {}

    def create(self, **kwargs):
        handle = f"mock:{secrets.token_hex(4)}"
        self.boxes[handle] = {"status": "Running", **kwargs}
        return handle

    def known(self, handle):
        if handle not in self.boxes:
            raise ApiError(404, "pc_gone", f"{handle} not found")
        return self.boxes[handle]

    def info(self, handle):
        return {"name": handle, **self.known(handle)}

    def states(self):
        return {handle: box["status"] for handle, box in self.boxes.items()}

    def exec(self, handle, command, *, detach=False, timeout=300):
        box = self.known(handle)
        if detach:
            job = secrets.token_hex(4)
            self.jobs[job] = command
            return {"job": job}
        guest = self.guest(box, command)
        if guest is not None:
            return guest
        return {"exitCode": 0, "stdout": f"mock: {shlex.join(command)}\n", "stderr": ""}

    def guest(self, box, command):
        """Fake the agent helpers from guest.py so the Boat API can be tested."""
        ok = {"exitCode": 0, "stderr": ""}
        if command[:1] == ["timeout"] and command[6:8] == ["bash", "-c"]:
            command = command[6:]  # a root command through the Boat API (boat.py)
        if command[:2] == ["bash", "-c"] and "naav-ready" in command[2]:
            box["agent"] = True
            return {**ok, "stdout": "naav-ready\n"}
        if command[:1] == ["timeout"] and command[6:7] == ["naav-run"]:
            script, limit = command[7], int(command[5])
            asleep = re.search(r"\bsleep (\d+)", script)
            if asleep and int(asleep.group(1)) > limit:
                return {"exitCode": 124, "stdout": "", "stderr": ""}
            if "echo captured" in script:
                return {**ok, "stdout": "captured\n"}
            echo = re.fullmatch(r"echo (\w+)", script.strip())
            return {**ok, "stdout": f"{echo.group(1)}\n" if echo else f"mock: {script}\n"}
        if command[:2] == ["bash", "-c"] and "naav-bots-ready" in command[2]:
            box["bots"] = True
            return {**ok, "stdout": "naav-bots-ready\n"}
        if command[:2] == ["bash", "-c"] and "naav-bots.exit" in command[2] and box.get("bots"):
            return {**ok, "stdout": "0\nnaav-bots-ready\n"}
        if command[:2] == ["bash", "-c"] and "openmausbot pair" in command[2]:
            if not box.get("bots"):
                return {"exitCode": 1, "stdout": "", "stderr": "no such service: omb"}
            code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
            return {**ok, "stdout": f"Link https://example/pair#code={code}\n"}
        if command[:2] == ["naav-proc", "start"]:
            box.setdefault("procs", {})[command[2]] = command[3]
            return {**ok, "stdout": command[2] + "\n"}
        if command[:2] == ["naav-proc", "status"]:
            script = box.get("procs", {}).get(command[2])
            if script is None:
                return {
                    **ok,
                    "stdout": json.dumps({"known": False, "running": False, "status": "lost"}),
                }
            out = f"mock: {script}\n"[-int(command[3]) :]
            record = {"known": True, "running": False, "status": "exited", "exitCode": 0, "signal": None,
                      "stdout": out, "stderr": "", "stdoutTruncated": False, "stderrTruncated": False}  # fmt: skip
            return {**ok, "stdout": json.dumps(record)}
        if command[:1] in (["install"], ["chown"]):
            return {**ok, "stdout": ""}
        return None

    def simple(self, command, *args, **kwargs):
        if command == "destroy":
            self.known(args[0])
            del self.boxes[args[0]]
            return ""
        if command in ("stop", "resume", "extend"):
            box = self.known(args[-1])
            if command == "stop" and box.get("disposable"):
                del self.boxes[args[-1]]
            else:
                box["status"] = "Stopped" if command == "stop" else "Running"
        if command == "status":
            return {"job": args[-1], "state": "exited", "exitCode": 0}
        if command == "logs":
            return f"mock output of {shlex.join(self.jobs.get(args[-1], []))}\n"
        if command == "usage":
            return {"memoryBytes": 512 * 1024 * 1024, "cpuMicroseconds": 4_200_000}
        return ""

    def upload(self, handle, local, remote):
        self.known(handle)
        self.files[(handle, remote)] = Path(local).read_bytes()

    def download(self, handle, remote, local):
        if (handle, remote) not in self.files:
            raise ApiError(404, "not_found", f"{remote} does not exist")
        Path(local).write_bytes(self.files[(handle, remote)])

    def forward(self, handle, remote, port):
        self.known(handle)

        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/health":
                    body = b'{"app":"openmausbot"}'
                else:
                    body = (MOCK_BOTS % {"host": self.headers.get("Host", "")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Page)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return MockProcess(server)

    def desktop(self, handle, port):
        self.known(handle)
        box = handle.split(":")[1]

        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                import time

                body = (MOCK_DESKTOP % {"box": box, "clock": time.strftime("%H:%M")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Page)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return MockProcess(server)


class MockProcess:
    """Looks enough like Popen for the desktop manager."""

    def __init__(self, server):
        self.server = server
        self.returncode = None
        self.stderr = None

    def poll(self):
        return self.returncode

    def terminate(self):
        if self.returncode is None:
            self.server.shutdown()
            self.server.server_close()
            self.returncode = 0

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False
