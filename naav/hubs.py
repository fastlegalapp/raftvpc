"""Each person's Naav bot app, run on this server instead of inside a PC.

The bot app (the bot server and its web app) runs in a small Docker Compose
stack per person on the Naav server itself, so signing in can open it at once.
Its bots get cloud PCs only when they need a computer: the bot server asks
Naav's Boat-compatible API (/api/v1) with a key made for it, and those PCs are
billed like any other.

Each stack listens on 127.0.0.1 only, at a port of its own; Naav's proxy is the
only way in, at https://<name>.<bots domain>, and the bot app makes every
browser pair first.
"""

import http.server
import json
import re
import secrets
import socket
import subprocess
import threading
from pathlib import Path

from .errors import ApiError

STACK_PREFIX = "naavhub-"
LOCAL_IMAGE = "naav-bots-local:latest"


def free(port):
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


class DockerHubs:
    """Bot app stacks run with Docker Compose on this server."""

    def __init__(self, config):
        self.config = config
        self.root = Path(config["hub_dir"])
        self.source = self.root / "source"
        self.lock = threading.Lock()  # one clone or build at a time

    def project(self, hub_id):
        return STACK_PREFIX + hub_id.split("_", 1)[-1]

    def compose(self, hub_id):
        folder = self.root / hub_id
        return [
            "docker", "compose", "--project-directory", str(self.source),
            "-p", self.project(hub_id), "--env-file", str(folder / ".env"),
            "-f", str(self.source / "compose.yaml"), "-f", str(folder / "compose.naav.yaml"),
        ]  # fmt: skip

    def run(self, argv, timeout, input=None):
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, input=input
            )
        except FileNotFoundError:
            raise ApiError(503, "hub_unavailable", "Docker is not installed on this Naav server")
        except subprocess.TimeoutExpired:
            raise ApiError(504, "hub_timeout", f"{argv[0]} {argv[1]} took too long")
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-400:]
            raise ApiError(502, "hub_failed", f"the bot app could not start: {detail}")
        return result.stdout

    def checkout(self):
        config = self.config
        if not (self.source / ".git").is_dir():
            self.root.mkdir(parents=True, exist_ok=True)
            self.run(
                ["git", "clone", "-q", "--depth", "1", "--branch", config["bots_ref"],
                 config["bots_repo"], str(self.source)],
                timeout=600,
            )  # fmt: skip

    def start(self, hub_id, *, port, host, boat_api, token):
        """Write the stack's settings and bring it up; returns when it answers."""
        with self.lock:
            self.checkout()
        folder = self.root / hub_id
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        settings = {
            "OMB_BASE_IMAGE": self.config["bots_image"],
            "OMB_LOCAL_IMAGE": LOCAL_IMAGE,
            "OMB_BIND_ADDRESS": "127.0.0.1",
            "OMB_HTTP_PORT": str(port),
            "OMB_PUBLIC_URL": f"https://{host}",
            "OMB_HTTPS_HOST": host,
            "OMB_SERVER_NAME": "Naav",
        }
        env = folder / ".env"
        env.write_text("".join(f"{k}={v}\n" for k, v in settings.items()))
        env.chmod(0o600)
        extra = folder / "compose.naav.yaml"
        extra.write_text(
            "services:\n  omb:\n    environment:\n"
            f"      OMB_BOAT_API: {json.dumps(boat_api)}\n"
            f"      BOX_TOKEN: {json.dumps(token)}\n"
        )
        extra.chmod(0o600)
        with self.lock:  # builds share one image: one at a time
            self.run([*self.compose(hub_id), "up", "-d", "--build", "--quiet-pull"], timeout=1800)
        command = (
            f"for _ in $(seq 150); do curl -sf http://127.0.0.1:{port}/api/health 2>/dev/null"
            " | grep -q openmausbot && exit 0; sleep 2; done; exit 1"
        )
        try:
            self.run(["bash", "-c", command], timeout=360)
        except ApiError:
            raise ApiError(502, "hub_failed", "the bot app started but does not answer yet")

    def pairing_code(self, hub_id):
        out = self.run(
            [*self.compose(hub_id), "exec", "-T", "omb", "openmausbot", "pair", "--label", "Naav"],
            timeout=120,
        )
        found = re.search(r"code=([A-Z0-9-]{6,40})", out)
        if not found:
            raise ApiError(502, "hub_failed", "the bot app did not give a sign-in code")
        return found.group(1)

    def alive(self, hub_id, port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                return True
        except OSError:
            return False

    def stop(self, hub_id):
        """Stop the stack and keep its data, so the person's bots are there next time."""
        if (self.root / hub_id).is_dir():
            self.run([*self.compose(hub_id), "stop"], timeout=300)


class MockHubs:
    """For tests and local runs: a tiny web server stands in for each bot app."""

    def __init__(self, config):
        self.servers = {}

    def start(self, hub_id, *, port, host, boat_api, token):
        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"openmausbot" if self.path == "/api/health" else b"<h1>Naav bots</h1>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Page)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers[hub_id] = (server, {"boat_api": boat_api, "token": token})

    def pairing_code(self, hub_id):
        return secrets.token_hex(6).upper()

    def alive(self, hub_id, port):
        return hub_id in self.servers

    def stop(self, hub_id):
        server = self.servers.pop(hub_id, None)
        if server:
            server[0].shutdown()
            server[0].server_close()


def build(config):
    return MockHubs(config) if config["backend"] == "mock" else DockerHubs(config)
