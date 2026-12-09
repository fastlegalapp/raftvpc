"""Naav: a multi-user cloud Linux PC service on top of Raft.

Users sign up, get an API key, and create Linux PCs ("boxes") through a JSON
REST API. Bots and agents use the same API with `Authorization: Bearer nv_...`.
Every PC operation is one `raft --json` child process, the same way the Raft MCP
server drives the CLI, so Raft keeps owning hosts, locking and lifecycle.

Only the Python standard library is used, like the Raft CLI itself.

    python3 naav/server.py                         # real Raft backend
    NAAV_BACKEND=mock python3 naav/server.py      # no hosts, for development
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
HERE = Path(__file__).resolve().parent


def env_int(name, default):
    return int(os.environ.get(name, default))


CONFIG = {
    "host": os.environ.get("NAAV_HOST", "127.0.0.1"),
    "port": env_int("NAAV_PORT", 8080),
    "db": os.environ.get("NAAV_DB", str(HERE / "naav.db")),
    "backend": os.environ.get("NAAV_BACKEND", "raft"),
    # Command that runs the Raft CLI, e.g. "raft" or "python3 /opt/raft/raft.py".
    "raft": shlex.split(os.environ.get("NAAV_RAFT", f"{sys.executable} {HERE.parent / 'raft.py'}")),
    "location": os.environ.get("NAAV_LOCATION", ""),
    # Raft containers share the host kernel. Strangers must get VMs: keep this on
    # for a public service unless every user is trusted.
    "vm": os.environ.get("NAAV_VM", "1") == "1",
    "signup_open": os.environ.get("NAAV_SIGNUP", "1") == "1",
    "max_pcs": env_int("NAAV_MAX_PCS", 3),
    "max_cpu": env_int("NAAV_MAX_CPU", 2),
    "max_memory_gib": env_int("NAAV_MAX_MEMORY_GIB", 4),
    "max_ttl": env_int("NAAV_MAX_TTL", 86400),
    "exec_timeout": env_int("NAAV_EXEC_TIMEOUT", 300),
    "max_upload": env_int("NAAV_MAX_UPLOAD", 50 * 1024 * 1024),
    "rate_per_minute": env_int("NAAV_RATE_PER_MINUTE", 120),
}

OUTPUT_LIMIT = 1024 * 1024


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def now():
    return int(time.time())


def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    max_pcs INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    prefix TEXT NOT NULL,
    hash TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,            -- 'api' (long-lived) or 'session' (dashboard login)
    expires_at INTEGER,
    last_used_at INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pcs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    handle TEXT UNIQUE,
    status TEXT NOT NULL,          -- creating, running, stopped, deleted, failed
    cpu INTEGER NOT NULL,
    memory_gib INTEGER NOT NULL,
    ttl INTEGER NOT NULL,
    disposable INTEGER NOT NULL,
    vm INTEGER NOT NULL,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    pc_id TEXT NOT NULL REFERENCES pcs(id) ON DELETE CASCADE,
    raft_job TEXT NOT NULL,
    command TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    at INTEGER NOT NULL,
    user_id TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        self.local = threading.local()
        with self.db() as db:
            db.executescript(SCHEMA)

    def db(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self.local.conn = conn
        return conn

    def one(self, sql, *args):
        row = self.db().execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql, *args):
        return [dict(row) for row in self.db().execute(sql, args).fetchall()]

    def run(self, sql, *args):
        return self.db().execute(sql, args)

    def audit(self, user_id, action, detail=None):
        self.run(
            "INSERT INTO audit VALUES (?, ?, ?, ?)",
            now(),
            user_id,
            action,
            json.dumps(detail) if detail is not None else None,
        )


# ---------------------------------------------------------------- auth

PBKDF2_ROUNDS = 310_000


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def check_password(password, stored):
    try:
        _, rounds, salt, digest = stored.split("$")
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(candidate.hex(), digest)
    except ValueError:
        return False


def token_hash(token):
    # API keys are 256-bit random values, so a fast hash is enough to store them.
    return hashlib.sha256(token.encode()).hexdigest()


EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class RateLimiter:
    def __init__(self, per_minute):
        self.per_minute = per_minute
        self.buckets = {}
        self.lock = threading.Lock()

    def allow(self, key):
        if self.per_minute <= 0:
            return True
        with self.lock:
            tokens, last = self.buckets.get(key, (self.per_minute, time.monotonic()))
            current = time.monotonic()
            tokens = min(self.per_minute, tokens + (current - last) * self.per_minute / 60)
            if tokens < 1:
                self.buckets[key] = (tokens, current)
                return False
            self.buckets[key] = (tokens - 1, current)
            return True


# ---------------------------------------------------------------- backends


class RaftBackend:
    """Drives the Raft CLI. Every call is one `raft --json` process."""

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
            if "not found" in message.lower() or "no such" in message.lower():
                raise ApiError(404, "pc_gone", message)
            raise ApiError(502, "backend_error", message)
        return outcome

    def create(self, *, cpu, memory_gib, ttl, disposable, owner, purpose):
        argv = ["new", "--ttl", str(ttl), "--cpu", str(cpu), "--memory", f"{memory_gib}GiB"]
        argv += ["--disposable" if disposable else "--persistent"]
        if self.location:
            argv += ["--location", self.location]
        if self.vm:
            argv += ["--vm"]
        argv += ["--purpose", purpose, "--owner", owner, "--next", "Deleted through Naav"]
        handle = self.must(argv, timeout=600)["stdout"].strip().splitlines()[-1]
        return handle

    def info(self, handle):
        outcome = self.must(["info", handle])
        if outcome["data"]:
            return outcome["data"][-1]
        return json.loads(outcome["stdout"] or "{}")

    def exec(self, handle, command, *, detach=False, timeout=300):
        argv = ["exec", *(["--detach"] if detach else []), handle, "--", *command]
        outcome = self.call(argv, timeout=timeout)
        if detach:
            if outcome["exitCode"] != 0:
                raise ApiError(502, "backend_error", "; ".join(outcome["errors"]) or outcome["stderr"])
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


class MockBackend:
    """Pretends to be Raft. Runs nothing; for development and tests only."""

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

    def exec(self, handle, command, *, detach=False, timeout=300):
        self.known(handle)
        if detach:
            job = secrets.token_hex(4)
            self.jobs[job] = command
            return {"job": job}
        return {"exitCode": 0, "stdout": f"mock: {shlex.join(command)}\n", "stderr": ""}

    def simple(self, command, *args, **kwargs):
        if command == "destroy":
            self.known(args[0])
            del self.boxes[args[0]]
            return ""
        if command in ("stop", "resume"):
            self.known(args[-1])["status"] = "Stopped" if command == "stop" else "Running"
        if command in ("status", "logs", "cancel"):
            return {"job": args[-1], "state": "exited", "exitCode": 0} if command == "status" else ""
        if command == "usage":
            return {"memory": 0, "cpu": 0}
        return ""

    def upload(self, handle, local, remote):
        self.known(handle)
        self.files[(handle, remote)] = Path(local).read_bytes()

    def download(self, handle, remote, local):
        if (handle, remote) not in self.files:
            raise ApiError(404, "not_found", f"{remote} does not exist")
        Path(local).write_bytes(self.files[(handle, remote)])


# ---------------------------------------------------------------- service


class Service:
    def __init__(self, store, backend, config):
        self.store = store
        self.backend = backend
        self.config = config
        self.limiter = RateLimiter(config["rate_per_minute"])
        self.create_lock = threading.Lock()

    # Accounts

    def signup(self, body):
        if not self.config["signup_open"]:
            raise ApiError(403, "signup_closed", "signup is closed on this server")
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        if not EMAIL.match(email):
            raise ApiError(400, "bad_email", "a valid email is required")
        if len(password) < 8:
            raise ApiError(400, "weak_password", "password must have at least 8 characters")
        if self.store.one("SELECT 1 FROM users WHERE email = ?", email):
            raise ApiError(409, "email_taken", "an account with this email exists")
        user_id = new_id("usr")
        first = self.store.one("SELECT COUNT(*) AS n FROM users")["n"] == 0
        self.store.run(
            "INSERT INTO users (id, email, password, is_admin, created_at) VALUES (?, ?, ?, ?, ?)",
            user_id,
            email,
            hash_password(password),
            1 if first else 0,
            now(),
        )
        self.store.audit(user_id, "signup")
        key = self.issue_key(user_id, "default", "api")
        return {"user": self.user_view(user_id), "apiKey": key}

    def login(self, body):
        email = str(body.get("email", "")).strip().lower()
        user = self.store.one("SELECT * FROM users WHERE email = ?", email)
        if not user or not check_password(str(body.get("password", "")), user["password"]):
            raise ApiError(401, "bad_login", "wrong email or password")
        self.store.audit(user["id"], "login")
        token = self.issue_key(user["id"], "dashboard", "session", ttl=7 * 86400)
        return {"user": self.user_view(user["id"]), "token": token}

    def issue_key(self, user_id, name, kind, ttl=None):
        prefix = "nv_live_" if kind == "api" else "nv_sess_"
        token = prefix + secrets.token_urlsafe(32)
        self.store.run(
            "INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)",
            new_id("key"),
            user_id,
            name[:64],
            token[:14],
            token_hash(token),
            kind,
            now() + ttl if ttl else None,
            now(),
        )
        return token

    def authenticate(self, header):
        if not header or not header.startswith("Bearer "):
            raise ApiError(401, "unauthorized", "send Authorization: Bearer <api key>")
        token = header[7:].strip()
        key = self.store.one("SELECT * FROM api_keys WHERE hash = ?", token_hash(token))
        if not key or (key["expires_at"] and key["expires_at"] < now()):
            raise ApiError(401, "unauthorized", "invalid or expired key")
        if not self.limiter.allow(key["user_id"]):
            raise ApiError(429, "rate_limited", "too many requests; slow down")
        self.store.run("UPDATE api_keys SET last_used_at = ? WHERE id = ?", now(), key["id"])
        user = self.store.one("SELECT * FROM users WHERE id = ?", key["user_id"])
        user["key_id"] = key["id"]
        return user

    def user_view(self, user_id):
        user = self.store.one("SELECT id, email, is_admin, max_pcs, created_at FROM users WHERE id = ?", user_id)
        return {
            "id": user["id"],
            "email": user["email"],
            "admin": bool(user["is_admin"]),
            "createdAt": user["created_at"],
            "limits": self.limits(user),
        }

    def limits(self, user):
        return {
            "maxPcs": user.get("max_pcs") or self.config["max_pcs"],
            "maxCpu": self.config["max_cpu"],
            "maxMemoryGiB": self.config["max_memory_gib"],
            "maxTtl": self.config["max_ttl"],
        }

    def list_keys(self, user):
        rows = self.store.all(
            "SELECT id, name, prefix, kind, created_at, last_used_at, expires_at FROM api_keys "
            "WHERE user_id = ? ORDER BY created_at",
            user["id"],
        )
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "prefix": r["prefix"],
                "kind": r["kind"],
                "createdAt": r["created_at"],
                "lastUsedAt": r["last_used_at"],
                "expiresAt": r["expires_at"],
            }
            for r in rows
        ]

    def create_key(self, user, body):
        name = str(body.get("name") or "bot")
        token = self.issue_key(user["id"], name, "api")
        self.store.audit(user["id"], "key.create", {"name": name})
        return {"apiKey": token, "note": "store it now; it is not shown again"}

    def delete_key(self, user, key_id):
        cursor = self.store.run("DELETE FROM api_keys WHERE id = ? AND user_id = ?", key_id, user["id"])
        if cursor.rowcount == 0:
            raise ApiError(404, "not_found", "no such key")
        self.store.audit(user["id"], "key.delete", {"id": key_id})
        return {"deleted": key_id}

    # PCs

    def pc(self, user, pc_id):
        row = self.store.one(
            "SELECT * FROM pcs WHERE id = ? AND user_id = ? AND status != 'deleted'", pc_id, user["id"]
        )
        if not row:
            raise ApiError(404, "not_found", "no such pc")
        if not row["handle"]:
            raise ApiError(409, "not_ready", f"pc is {row['status']}")
        return row

    @staticmethod
    def pc_view(row):
        return {
            "id": row["id"],
            "name": row["name"],
            "status": row["status"],
            "cpu": row["cpu"],
            "memoryGiB": row["memory_gib"],
            "ttl": row["ttl"],
            "disposable": bool(row["disposable"]),
            "vm": bool(row["vm"]),
            "error": row["error"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def bounded(self, body, field, default, low, high):
        value = body.get(field, default)
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ApiError(400, "bad_request", f"{field} must be a whole number from {low} to {high}")
        return value

    def create_pc(self, user, body):
        limits = self.limits(user)
        cpu = self.bounded(body, "cpu", 1, 1, limits["maxCpu"])
        memory = self.bounded(body, "memoryGiB", 2, 1, limits["maxMemoryGiB"])
        ttl = self.bounded(body, "ttl", 3600, 60, limits["maxTtl"])
        disposable = bool(body.get("disposable", False))
        name = re.sub(r"[^\w .-]", "", str(body.get("name") or "my-pc"))[:48] or "my-pc"
        pc_id = new_id("pc")
        # The count and the insert must not interleave, or two requests pass one slot.
        with self.create_lock:
            active = self.store.one(
                "SELECT COUNT(*) AS n FROM pcs WHERE user_id = ? AND status NOT IN ('deleted', 'failed')",
                user["id"],
            )["n"]
            if active >= limits["maxPcs"]:
                raise ApiError(403, "quota", f"you can keep at most {limits['maxPcs']} PCs; delete one first")
            self.store.run(
                "INSERT INTO pcs (id, user_id, name, status, cpu, memory_gib, ttl, disposable, vm, "
                "created_at, updated_at) VALUES (?, ?, ?, 'creating', ?, ?, ?, ?, ?, ?, ?)",
                pc_id, user["id"], name, cpu, memory, ttl, int(disposable),
                int(self.config["vm"]), now(), now(),
            )  # fmt: skip
        try:
            handle = self.backend.create(
                cpu=cpu,
                memory_gib=memory,
                ttl=ttl,
                disposable=disposable,
                owner=f"naav user {user['id']}",
                purpose=f"Naav PC {pc_id} ({name})",
            )
        except ApiError as error:
            self.store.run(
                "UPDATE pcs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                error.message[:500], now(), pc_id,
            )  # fmt: skip
            raise
        self.store.run(
            "UPDATE pcs SET handle = ?, status = 'running', updated_at = ? WHERE id = ?", handle, now(), pc_id
        )
        self.store.audit(user["id"], "pc.create", {"pc": pc_id, "handle": handle})
        return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", pc_id))

    def list_pcs(self, user):
        rows = self.store.all(
            "SELECT * FROM pcs WHERE user_id = ? AND status != 'deleted' ORDER BY created_at", user["id"]
        )
        return [self.pc_view(r) for r in rows]

    def set_status(self, pc_id, status):
        self.store.run("UPDATE pcs SET status = ?, updated_at = ? WHERE id = ?", status, now(), pc_id)

    def gone(self, row):
        # Raft deleted it (disposable expiry or retention): reflect that and say so.
        self.set_status(row["id"], "deleted")
        raise ApiError(410, "pc_gone", "this pc no longer exists (it expired or was deleted)")

    def guarded(self, row, action):
        try:
            return action()
        except ApiError as error:
            if error.code == "pc_gone":
                self.gone(row)
            raise

    def get_pc(self, user, pc_id):
        row = self.pc(user, pc_id)
        info = self.guarded(row, lambda: self.backend.info(row["handle"]))
        state = str(info.get("status") or info.get("state") or "").lower()
        if state:
            status = "running" if state == "running" else "stopped"
            if status != row["status"]:
                self.set_status(row["id"], status)
                row["status"] = status
        return {**self.pc_view(row), "raft": info}

    def exec_pc(self, user, pc_id, body):
        row = self.pc(user, pc_id)
        command = body.get("command")
        if isinstance(command, str):
            command = ["bash", "-lc", command]
        if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
            raise ApiError(400, "bad_request", "command must be a string or a list of strings")
        detach = bool(body.get("detach", False))
        result = self.guarded(
            row,
            lambda: self.backend.exec(
                row["handle"], command, detach=detach, timeout=self.config["exec_timeout"]
            ),
        )
        if detach:
            job_id = new_id("job")
            self.store.run(
                "INSERT INTO jobs VALUES (?, ?, ?, ?, ?)",
                job_id, row["id"], result["job"], json.dumps(command), now(),
            )  # fmt: skip
            return {"job": job_id}
        return result

    def job(self, user, pc_id, job_id, action):
        row = self.pc(user, pc_id)
        job = self.store.one("SELECT * FROM jobs WHERE id = ? AND pc_id = ?", job_id, row["id"])
        if not job:
            raise ApiError(404, "not_found", "no such job")
        result = self.backend.simple(action, row["handle"], job["raft_job"])
        if action == "logs":
            return {"job": job_id, "output": result}
        if action == "cancel":
            return {"job": job_id, "cancelled": True}
        return {"job": job_id, **(result if isinstance(result, dict) else {"raw": result})}

    def lifecycle(self, user, pc_id, action, body):
        row = self.pc(user, pc_id)
        if action == "stop":
            self.guarded(row, lambda: self.backend.simple("stop", row["handle"]))
            self.set_status(row["id"], "deleted" if row["disposable"] else "stopped")
        elif action in ("resume", "extend"):
            ttl = self.bounded(body, "ttl", row["ttl"], 60, self.limits(user)["maxTtl"])
            self.guarded(row, lambda: self.backend.simple(action, "--ttl", str(ttl), row["handle"]))
            self.store.run("UPDATE pcs SET ttl = ?, updated_at = ? WHERE id = ?", ttl, now(), row["id"])
            self.set_status(row["id"], "running")
        elif action == "usage":
            return self.guarded(row, lambda: self.backend.simple("usage", row["handle"]))
        self.store.audit(user["id"], f"pc.{action}", {"pc": pc_id})
        return self.pc_view(self.store.one("SELECT * FROM pcs WHERE id = ?", row["id"]))

    def delete_pc(self, user, pc_id):
        row = self.store.one(
            "SELECT * FROM pcs WHERE id = ? AND user_id = ? AND status != 'deleted'", pc_id, user["id"]
        )
        if not row:
            raise ApiError(404, "not_found", "no such pc")
        if row["handle"]:
            try:
                self.backend.simple("destroy", row["handle"], timeout=600)
            except ApiError as error:
                if error.code != "pc_gone":
                    raise
        self.set_status(row["id"], "deleted")
        self.store.audit(user["id"], "pc.delete", {"pc": pc_id})
        return {"deleted": pc_id}

    def upload(self, user, pc_id, path, data):
        row = self.pc(user, pc_id)
        if not path.startswith("/"):
            raise ApiError(400, "bad_request", "path must be absolute, e.g. /workspace/app.py")
        with tempfile.TemporaryDirectory() as scratch:
            local = os.path.join(scratch, "upload")
            Path(local).write_bytes(data)
            self.guarded(row, lambda: self.backend.upload(row["handle"], local, path))
        return {"uploaded": path, "bytes": len(data)}

    def download(self, user, pc_id, path):
        row = self.pc(user, pc_id)
        if not path.startswith("/"):
            raise ApiError(400, "bad_request", "path must be absolute")
        with tempfile.TemporaryDirectory() as scratch:
            local = os.path.join(scratch, "download")
            self.guarded(row, lambda: self.backend.download(row["handle"], path, local))
            return Path(local).read_bytes()


# ---------------------------------------------------------------- http

ROUTES = [
    ("POST", r"/v1/auth/signup", "signup"),
    ("POST", r"/v1/auth/login", "login"),
    ("GET", r"/v1/me", "me"),
    ("GET", r"/v1/keys", "keys"),
    ("POST", r"/v1/keys", "key_create"),
    ("DELETE", r"/v1/keys/(?P<key>[\w-]+)", "key_delete"),
    ("GET", r"/v1/pcs", "pcs"),
    ("POST", r"/v1/pcs", "pc_create"),
    ("GET", r"/v1/pcs/(?P<pc>[\w-]+)", "pc_get"),
    ("DELETE", r"/v1/pcs/(?P<pc>[\w-]+)", "pc_delete"),
    ("POST", r"/v1/pcs/(?P<pc>[\w-]+)/exec", "pc_exec"),
    ("POST", r"/v1/pcs/(?P<pc>[\w-]+)/(?P<action>stop|resume|extend)", "pc_lifecycle"),
    ("GET", r"/v1/pcs/(?P<pc>[\w-]+)/usage", "pc_usage"),
    ("GET", r"/v1/pcs/(?P<pc>[\w-]+)/jobs/(?P<job>[\w-]+)", "job_status"),
    ("GET", r"/v1/pcs/(?P<pc>[\w-]+)/jobs/(?P<job>[\w-]+)/logs", "job_logs"),
    ("POST", r"/v1/pcs/(?P<pc>[\w-]+)/jobs/(?P<job>[\w-]+)/cancel", "job_cancel"),
    ("PUT", r"/v1/pcs/(?P<pc>[\w-]+)/files", "file_put"),
    ("GET", r"/v1/pcs/(?P<pc>[\w-]+)/files", "file_get"),
]
COMPILED = [(m, re.compile(f"^{p}$"), name) for m, p, name in ROUTES]
PUBLIC = {"signup", "login"}


class Handler(BaseHTTPRequestHandler):
    service: Service = None
    server_version = f"Naav/{VERSION}"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    def send_json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self, limit):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ApiError(413, "too_large", f"body is larger than {limit} bytes")
        return self.rfile.read(length) if length else b""

    def json_body(self):
        raw = self.read_body(1024 * 1024)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError:
            raise ApiError(400, "bad_json", "body must be JSON")
        if not isinstance(value, dict):
            raise ApiError(400, "bad_json", "body must be a JSON object")
        return value

    def dispatch(self, method):
        url = urlparse(self.path)
        if method == "GET" and url.path in ("/", "/index.html"):
            return self.static("dashboard.html", "text/html; charset=utf-8")
        if method == "GET" and url.path == "/healthz":
            return self.send_json(200, {"ok": True, "version": VERSION})
        try:
            for route_method, pattern, name in COMPILED:
                match = pattern.match(url.path)
                if match and route_method == method:
                    user = None
                    if name not in PUBLIC:
                        user = self.service.authenticate(self.headers.get("Authorization"))
                    result = getattr(self, f"r_{name}")(user, query=parse_qs(url.query), **match.groupdict())
                    if isinstance(result, bytes):
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(result)))
                        self.end_headers()
                        self.wfile.write(result)
                        return
                    return self.send_json(201 if method == "POST" and name.endswith("create") else 200, result)
            raise ApiError(404, "no_route", f"no route for {method} {url.path}")
        except ApiError as error:
            self.send_json(error.status, {"error": {"code": error.code, "message": error.message}})
        except Exception as error:  # noqa: BLE001 - never leak a traceback to clients
            sys.stderr.write(f"internal error: {error!r}\n")
            self.send_json(500, {"error": {"code": "internal", "message": "internal server error"}})

    def static(self, name, content_type):
        body = (HERE / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def path_param(self, query):
        values = query.get("path")
        if not values:
            raise ApiError(400, "bad_request", "add ?path=/absolute/guest/path")
        return values[0]

    # Route handlers
    def r_signup(self, user, query):
        return self.service.signup(self.json_body())

    def r_login(self, user, query):
        return self.service.login(self.json_body())

    def r_me(self, user, query):
        return self.service.user_view(user["id"])

    def r_keys(self, user, query):
        return {"keys": self.service.list_keys(user)}

    def r_key_create(self, user, query):
        return self.service.create_key(user, self.json_body())

    def r_key_delete(self, user, query, key):
        return self.service.delete_key(user, key)

    def r_pcs(self, user, query):
        return {"pcs": self.service.list_pcs(user)}

    def r_pc_create(self, user, query):
        return self.service.create_pc(user, self.json_body())

    def r_pc_get(self, user, query, pc):
        return self.service.get_pc(user, pc)

    def r_pc_delete(self, user, query, pc):
        return self.service.delete_pc(user, pc)

    def r_pc_exec(self, user, query, pc):
        return self.service.exec_pc(user, pc, self.json_body())

    def r_pc_lifecycle(self, user, query, pc, action):
        return self.service.lifecycle(user, pc, action, self.json_body())

    def r_pc_usage(self, user, query, pc):
        return self.service.lifecycle(user, pc, "usage", {})

    def r_job_status(self, user, query, pc, job):
        return self.service.job(user, pc, job, "status")

    def r_job_logs(self, user, query, pc, job):
        return self.service.job(user, pc, job, "logs")

    def r_job_cancel(self, user, query, pc, job):
        return self.service.job(user, pc, job, "cancel")

    def r_file_put(self, user, query, pc):
        data = self.read_body(self.service.config["max_upload"])
        return self.service.upload(user, pc, self.path_param(query), data)

    def r_file_get(self, user, query, pc):
        return self.service.download(user, pc, self.path_param(query))


def build(config=CONFIG):
    if config["backend"] == "mock":
        backend = MockBackend()
    else:
        backend = RaftBackend(config["raft"], config["location"], config["vm"])
    return Service(Store(config["db"]), backend, config)


def main():
    service = build()
    Handler.service = service
    server = ThreadingHTTPServer((CONFIG["host"], CONFIG["port"]), Handler)
    print(
        f"Naav {VERSION} on http://{CONFIG['host']}:{CONFIG['port']} "
        f"(backend={CONFIG['backend']}, vm={CONFIG['vm']})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
