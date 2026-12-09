"""Browser desktops: one `raft desktop` tunnel per PC, reached through Naav's proxy.

The tunnel listens only on 127.0.0.1. Naav authenticates each browser with a
short-lived cookie bound to one user and one PC, then pipes bytes (HTTP and the
noVNC WebSocket) to the tunnel.
"""

import secrets
import socket
import threading
import time

from .backends import port_open
from .errors import ApiError

TOKEN_TTL = 12 * 3600


class Desktops:
    def __init__(self, backend, config):
        self.backend = backend
        self.config = config
        self.sessions = {}  # pc_id -> {"process", "port", "used"}
        self.tokens = {}  # token -> (user_id, pc_id, expires)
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

    def open(self, user_id, pc_id, handle):
        with self.lock:
            session = self.sessions.get(pc_id)
            if session and session["process"].poll() is not None:
                self.sessions.pop(pc_id)
                session = None
            if not session:
                port = self.free_port()
                process = self.backend.desktop(handle, port)
                session = {"process": process, "port": port, "used": time.monotonic()}
                self.sessions[pc_id] = session
        deadline = time.monotonic() + 180
        while not port_open(session["port"]):
            if session["process"].poll() is not None:
                detail = ""
                if session["process"].stderr:
                    detail = (
                        session["process"].stderr.read().decode(errors="replace").strip()[-400:]
                    )
                self.close(pc_id)
                raise ApiError(502, "desktop_failed", detail or "the desktop did not start")
            if time.monotonic() > deadline:
                self.close(pc_id)
                raise ApiError(504, "desktop_timeout", "the desktop took too long to start")
            time.sleep(0.5)
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[token] = (user_id, pc_id, time.time() + TOKEN_TTL)
        return token

    def resolve(self, token, pc_id):
        """Return the tunnel port a cookie may use, or None."""
        with self.lock:
            entry = self.tokens.get(token or "")
            if not entry or entry[1] != pc_id or entry[2] < time.time():
                return None
            session = self.sessions.get(pc_id)
            if not session or session["process"].poll() is not None:
                return None
            session["used"] = time.monotonic()
            return session["port"]

    def close(self, pc_id):
        with self.lock:
            session = self.sessions.pop(pc_id, None)
            for token in [t for t, entry in self.tokens.items() if entry[1] == pc_id]:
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
        for pc in stale:
            self.close(pc)

    def active(self):
        with self.lock:
            return set(self.sessions)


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
