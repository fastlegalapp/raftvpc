"""Browser desktops: one `raft desktop` tunnel per PC, reached through Naav's proxy.

The tunnel listens only on 127.0.0.1. A desktop link carries a random token in its
path (/d/TOKEN/vnc.html), like a Boat desktop link: whoever holds it can use that
one PC's screen until it expires, so it can open in any browser or app window.
Starting a desktop takes a while, so links are handed out at once and the proxy
shows a "starting" page until the tunnel answers.
"""

import secrets
import socket
import threading
import time

from .backends import port_open
from .errors import ApiError

TOKEN_TTL = 12 * 3600


class Desktops:
    def __init__(self, backend, config, start=None):
        self.backend = backend
        self.config = config
        self.start = start or backend.desktop  # (handle, local port) -> process
        self.sessions = {}  # pc_id -> {"process", "port", "used", "error"}
        self.tokens = {}  # token -> (pc_id, expires)
        self.lock = threading.Lock()

    def free_port(self):
        low, high = self.config["desktop_ports"]
        taken = {s["port"] for s in self.sessions.values()}
        for port in range(low, high + 1):
            if port in taken:
                continue
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    continue
            return port
        raise ApiError(503, "desktop_busy", "no free desktop slots; try again later")

    def ensure(self, pc_id, handle):
        """Start the tunnel if it is not running. Does not wait for it."""
        with self.lock:
            session = self.sessions.get(pc_id)
            if session and session["process"].poll() is None:
                session["used"] = time.monotonic()
                return session
            port = self.free_port()
            process = self.start(handle, port)
            session = {"process": process, "port": port, "used": time.monotonic(), "error": None}
            self.sessions[pc_id] = session
            return session

    def link(self, pc_id, handle):
        """Start the desktop and return a fresh bearer token for it."""
        self.ensure(pc_id, handle)
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.tokens[token] = (pc_id, time.time() + TOKEN_TTL)
        return token

    @staticmethod
    def url(token):
        return (
            f"/d/{token}/vnc.html?autoconnect=1&resize=scale&reconnect=1&path=d/{token}/websockify"
        )

    def resolve(self, token):
        """('ready', port) | ('starting', None) | ('failed', message) | (None, None)."""
        with self.lock:
            entry = self.tokens.get(token or "")
            if not entry or entry[1] < time.time():
                return None, None
            session = self.sessions.get(entry[0])
            if not session:
                return None, None
            session["used"] = time.monotonic()
            port, process = session["port"], session["process"]
        if process.poll() is not None:
            detail = ""
            if getattr(process, "stderr", None):
                try:
                    detail = process.stderr.read().decode(errors="replace").strip()[-300:]
                except (OSError, ValueError):
                    pass
            return "failed", detail or "the desktop stopped"
        return ("ready", port) if port_open(port) else ("starting", None)

    def wait(self, pc_id, seconds=180):
        """Block until the tunnel answers; used by tests and the API's wait option."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            with self.lock:
                session = self.sessions.get(pc_id)
            if not session or session["process"].poll() is not None:
                return False
            if port_open(session["port"]):
                return True
            time.sleep(0.3)
        return False

    def close(self, pc_id):
        with self.lock:
            session = self.sessions.pop(pc_id, None)
            for token in [t for t, entry in self.tokens.items() if entry[0] == pc_id]:
                del self.tokens[token]
        if session:
            session["process"].terminate()
            try:
                session["process"].wait(timeout=5)
            except Exception:  # noqa: BLE001
                session["process"].kill()

    def reap(self):
        idle = self.config["desktop_idle"]
        with self.lock:
            stale = [
                pc
                for pc, s in self.sessions.items()
                if s["process"].poll() is not None or time.monotonic() - s["used"] > idle
            ]
            expired = [t for t, entry in self.tokens.items() if entry[1] < time.time()]
            for token in expired:
                del self.tokens[token]
        for pc in stale:
            self.close(pc)

    def active(self):
        with self.lock:
            return set(self.sessions)


STARTING_PAGE = b"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="3">
<title>Starting desktop</title></head><body style="margin:0;height:100vh;display:grid;place-items:center;
background:#0d1015;color:#e7eaf0;font:16px system-ui">
<div style="text-align:center"><div style="font-size:20px;margin-bottom:8px">Starting the desktop\xe2\x80\xa6</div>
<div style="color:#98a2b3">This page reloads by itself. It usually takes under a minute.</div></div></body></html>"""


def pipe(client, upstream):
    """Copy bytes both ways until either side closes."""

    def copy(src, dst):
        try:
            while chunk := src.recv(65536):
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            for sock in (src, dst):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    other = threading.Thread(target=copy, args=(upstream, client), daemon=True)
    other.start()
    copy(client, upstream)
    other.join()
