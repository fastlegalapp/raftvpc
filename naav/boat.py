"""Boat-compatible API (/api/v1), so agent clients such as OpenMausBot can use Naav PCs.

OpenMausBot drives "cloud computers" through the Boat v1 API. Point it at Naav with

    OMB_BOAT_API=https://naav.example.com/api/v1
    BOX_TOKEN=nv_live_...            (a Naav API key; or paste it in Settings)

A sandbox is a Naav agent PC: it is listed in the dashboard and billed like any PC.
States map as: creating/starting -> provisioning, running -> ready,
stopped -> archived, failed -> error; a deleted PC is a 404.
"""

import base64
import json
import posixpath
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .errors import ApiError
from .guest import HOME, SYNC_LIMIT, USER
from .service import now

SANDBOX = r"(?P<sandbox>bx_[23456789abcdefghjkmnpqrstuvwxyz]{8})"
ROUTES = [
    ("GET", r"/sandboxes", "list"),
    ("POST", r"/sandboxes", "create"),
    ("GET", rf"/sandboxes/{SANDBOX}", "get"),
    ("PATCH", rf"/sandboxes/{SANDBOX}", "rename"),
    ("DELETE", rf"/sandboxes/{SANDBOX}", "delete"),
    ("POST", rf"/sandboxes/{SANDBOX}/stop", "stop"),
    ("POST", rf"/sandboxes/{SANDBOX}/resume", "resume"),
    ("POST", rf"/sandboxes/{SANDBOX}/desktop", "desktop"),
    ("POST", rf"/sandboxes/{SANDBOX}/commands", "command"),
    ("GET", rf"/sandboxes/{SANDBOX}/commands/(?P<process>[0-9]{{1,15}})", "process"),
    ("DELETE", rf"/sandboxes/{SANDBOX}/commands/(?P<process>[0-9]{{1,15}})", "process_stop"),
    ("GET", rf"/sandboxes/{SANDBOX}/usage", "usage"),
    ("GET", rf"/sandboxes/{SANDBOX}/artifacts", "artifact"),
    ("GET", rf"/sandboxes/{SANDBOX}/files", "file_read"),
    ("PUT", rf"/sandboxes/{SANDBOX}/files", "file_write"),
    ("POST", rf"/sandboxes/{SANDBOX}/files/(?P<direction>download|upload)-url", "file_link"),
    ("GET", r"/deletion-operations/(?P<operation>bdop_[0-9a-f]{32})", "operation"),
]
COMPILED = [(m, re.compile(f"^/api/v1{p}$"), name) for m, p, name in ROUTES]
TRANSFER = re.compile(r"^/api/v1/transfer/([A-Za-z0-9_-]{20,64})$")
STATES = {
    "creating": "provisioning",
    "starting": "provisioning",
    "running": "ready",
    "stopped": "archived",
    "failed": "error",
}
ARTIFACT_LIMIT = 8 * 1024 * 1024
FILE_LIMIT = 5 * 1024 * 1024
OUTPUT_LIMIT = 4 * 1024 * 1024
ROOT_LIMIT = 600  # longest root command, as on boat.dev
# boat.dev machine types, so another Naav can ask for a size: type -> (CPU, GiB).
TYPES = {"small": (2, 4), "default": (4, 8), "large": (8, 16), "xlarge": (16, 32)}
UUID = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def guest_path(raw):
    """Resolve a client path the way Boat does: relative to /home/user."""
    if not isinstance(raw, str) or not raw or "\0" in raw or len(raw) > 4096:
        raise ApiError(400, "invalid_path", "path must be a non-empty string")
    path = posixpath.normpath(raw if raw.startswith("/") else posixpath.join(HOME, raw))
    return path.replace("//", "/")


def real_path(path):
    """/home/user is a link to the desktop user's home; Raft copies want the real path."""
    if path == HOME or path.startswith(HOME + "/"):
        return f"/home/{USER}" + path[len(HOME) :]
    return path


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clip(text):
    if len(text) <= OUTPUT_LIMIT:
        return text
    return text[-OUTPUT_LIMIT:]


class Boat:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.links = {}  # token -> {"user", "pc", "path", "method", "expires"}
        self.operations = {}  # bdop_ id -> sandbox id
        self.lock = threading.Lock()

    # ------------------------------------------------------------ helpers

    def sandbox(self, user, sandbox_id):
        row = self.store.one(
            "SELECT * FROM pcs WHERE boat_id = ? AND user_id = ? AND status != 'deleted'",
            sandbox_id,
            user["id"],
        )
        if not row:
            raise ApiError(404, "not_found", f"no sandbox {sandbox_id}")
        return row

    def view(self, row):
        return {
            "id": row["boat_id"],
            "name": row["boat_name"] or "",
            "state": STATES.get(row["status"], "error"),
            "desktopAvailable": row["status"] == "running",
            "createdAt": iso(row["created_at"]),
            "labels": json.loads(row["boat_labels"] or "{}"),
            "vcpu": row["cpu"],
            "memoryGB": row["memory_gib"],
            "naavPc": row["id"],
        }

    def running(self, row):
        if row["status"] != "running":
            state = STATES.get(row["status"], "error")
            raise ApiError(409, "not_ready", f"the sandbox is {state}; it must be ready")

    def billing_url(self):
        return self.service.config["public_url"] + "/app#billing"

    def copy_out(self, row, path, limit):
        with tempfile.TemporaryDirectory() as scratch:
            local = Path(scratch) / "file"
            try:
                self.service.guarded(
                    row,
                    lambda: self.service.backend.download(
                        row["handle"], real_path(path), str(local)
                    ),
                )
            except ApiError as error:
                if error.status >= 500 or error.code == "not_found":
                    raise ApiError(404, "not_found", f"{path} is not on the cloud computer")
                raise
            if local.stat().st_size > limit:
                raise ApiError(413, "file_too_large", f"{path} is larger than {limit} bytes")
            return local.read_bytes()

    def copy_in(self, row, path, data):
        backend = self.service.backend
        target = real_path(path)
        folder = posixpath.dirname(target)
        backend.exec(row["handle"], ["install", "-d", "-o", USER, "-g", USER, folder], timeout=60)
        with tempfile.TemporaryDirectory() as scratch:
            local = Path(scratch) / "file"
            local.write_bytes(data)
            self.service.guarded(row, lambda: backend.upload(row["handle"], str(local), target))
        backend.exec(row["handle"], ["chown", f"{USER}:{USER}", target], timeout=60)

    # ------------------------------------------------------------ endpoints

    def r_list(self, user, query, body, headers):
        rows = self.store.all(
            "SELECT * FROM pcs WHERE user_id = ? AND kind = 'agent' AND boat_id IS NOT NULL "
            "AND status != 'deleted' ORDER BY created_at",
            user["id"],
        )
        for wanted in query.get("label") or []:
            name, _, value = wanted.partition("=")
            rows = [r for r in rows if json.loads(r["boat_labels"] or "{}").get(name) == value]
        return 200, {
            "ok": True,
            "type": "sandbox.list",
            "sandboxes": [self.view(r) for r in rows],
            "pageInfo": {"nextCursor": None},
        }

    def r_create(self, user, query, body, headers):
        key = (headers.get("Idempotency-Key") or "").strip()
        if key and not UUID.match(key):
            raise ApiError(400, "bad_request", "Idempotency-Key must be a UUID")
        if key:
            try:
                self.store.run(
                    "INSERT INTO boat_creates (user_id, idem_key, pc_id, created_at) VALUES (?, ?, NULL, ?)",
                    user["id"], key, now(),
                )  # fmt: skip
            except sqlite3.IntegrityError:
                earlier = self.store.one(
                    "SELECT * FROM boat_creates WHERE user_id = ? AND idem_key = ?", user["id"], key
                )
                if not earlier["pc_id"]:
                    raise ApiError(
                        409, "idempotency_in_progress", "the first create is still running"
                    )
                row = self.store.one("SELECT * FROM pcs WHERE id = ?", earlier["pc_id"])
                return 202, {"ok": True, "type": "sandbox.created", "sandbox": self.view(row)}
        limits = self.service.limits(user)
        ttl = body.get("ttlSeconds", limits["maxTtl"])
        if not isinstance(ttl, int) or isinstance(ttl, bool):
            ttl = limits["maxTtl"]
        ttl = max(600, min(ttl, limits["maxTtl"]))
        request = {"agent": True, "ttl": ttl}
        if body.get("type") in TYPES:
            cpu, memory = TYPES[body["type"]]
            request.update(
                cpu=min(cpu, limits["maxCpu"]), memoryGiB=min(memory, limits["maxMemoryGiB"])
            )
        labels = body.get("labels") or {}
        if (
            not isinstance(labels, dict)
            or len(labels) > 20
            or not all(
                isinstance(k, str) and isinstance(v, str) and len(k) <= 63 and len(v) <= 256
                for k, v in labels.items()
            )
        ):
            raise ApiError(400, "bad_request", "labels must be up to 20 short text values")
        try:
            pc = self.service.create_pc(user, request)
        except BaseException:
            if key:
                self.store.run(
                    "DELETE FROM boat_creates WHERE user_id = ? AND idem_key = ?", user["id"], key
                )
            raise
        name = body.get("name")
        self.store.run(
            "UPDATE pcs SET boat_labels = ?, boat_name = COALESCE(?, boat_name) WHERE id = ?",
            json.dumps(labels), name[:100] if isinstance(name, str) and name.strip() else None, pc["id"],
        )  # fmt: skip
        if key:
            self.store.run(
                "UPDATE boat_creates SET pc_id = ? WHERE user_id = ? AND idem_key = ?",
                pc["id"], user["id"], key,
            )  # fmt: skip
        row = self.store.one("SELECT * FROM pcs WHERE id = ?", pc["id"])
        return 202, {"ok": True, "type": "sandbox.created", "sandbox": self.view(row)}

    def r_get(self, user, query, body, headers, sandbox):
        return 200, {"ok": True, "sandbox": self.view(self.sandbox(user, sandbox))}

    def r_rename(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        name = body.get("name")
        if name is not None:
            if (
                not isinstance(name, str)
                or not 1 <= len(name) <= 100
                or "\n" in name
                or "\r" in name
            ):
                raise ApiError(400, "bad_request", "name must be 1 to 100 characters on one line")
            label = re.sub(r"[^\w .-]", "", name)[:48] or "agent-pc"
            self.store.run(
                "UPDATE pcs SET boat_name = ?, name = ?, updated_at = ? WHERE id = ?",
                name, label, now(), row["id"],
            )  # fmt: skip
        ttl = body.get("ttlSeconds")
        if ttl is not None:
            if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 1:
                raise ApiError(400, "bad_request", "ttlSeconds must be a whole number of seconds")
            if row["status"] == "running":
                limit = self.service.limits(user)["maxTtl"]
                self.service.lifecycle(user, row["id"], "extend", {"ttl": max(60, min(ttl, limit))})
        return 200, {"ok": True, "sandbox": self.view(self.sandbox(user, sandbox))}

    def r_delete(self, user, query, body, headers, sandbox):
        confirm = headers.get("X-Ascii-Confirm-Delete")
        if confirm is not None and confirm != sandbox:
            raise ApiError(400, "bad_request", "X-Ascii-Confirm-Delete must name the sandbox")
        row = self.sandbox(user, sandbox)
        self.service.destroy(row, user["id"])
        operation = "bdop_" + secrets.token_hex(16)
        with self.lock:
            self.operations[operation] = (user["id"], sandbox)
        return 202, {
            "ok": True,
            "type": "sandbox.deleting",
            "operation": self.operation(operation, sandbox),
        }

    @staticmethod
    def operation(operation, sandbox):
        return {
            "id": operation,
            "kind": "sandbox",
            "targetId": sandbox,
            "status": "completed",
            "stage": "completed",
        }

    def r_operation(self, user, query, body, headers, operation):
        with self.lock:
            entry = self.operations.get(operation)
        if not entry or entry[0] != user["id"]:
            raise ApiError(404, "not_found", "no such operation")
        return 200, {"ok": True, "operation": self.operation(operation, entry[1])}

    def r_stop(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        if row["status"] == "stopped":
            return 200, {"ok": True, "sandbox": self.view(row)}
        if row["status"] != "running":
            raise ApiError(409, "not_ready", f"the sandbox is {STATES.get(row['status'])}")
        self.service.lifecycle(user, row["id"], "stop", {})
        return 200, {"ok": True, "sandbox": self.view(self.sandbox(user, sandbox))}

    def r_resume(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        if row["status"] == "stopped":
            ttl = body.get("ttlSeconds")
            wanted = {}
            if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0:
                wanted["ttl"] = max(60, min(ttl, self.service.limits(user)["maxTtl"]))
            self.service.lifecycle(user, row["id"], "resume", wanted)
        elif row["status"] in ("creating", "starting"):
            raise ApiError(409, "already_starting", "the sandbox is already starting")
        elif row["status"] != "running":
            raise ApiError(409, "not_resumable", "this sandbox cannot be resumed")
        return 202, {"ok": True, "sandbox": self.view(self.sandbox(user, sandbox))}

    def r_desktop(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        if row["status"] in ("creating", "starting"):
            return 200, {"ok": True, "provisioning": True}
        self.running(row)
        return 200, {"ok": True, "desktopUrl": self.service.desktop_link(row, absolute=True)}

    def r_command(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        command = body.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ApiError(400, "bad_request", "command must be a non-empty string")
        if len(command) > 256 * 1024:
            raise ApiError(413, "request_too_large", "command is too long")
        self.running(row)
        guest = self.service.guest
        if body.get("detached"):
            with self.store.tx():
                process = self.store.one("SELECT next_proc FROM pcs WHERE id = ?", row["id"])[
                    "next_proc"
                ]
                self.store.run("UPDATE pcs SET next_proc = ? WHERE id = ?", process + 1, row["id"])
            self.service.guarded(row, lambda: guest.start(row["handle"], process, command))
            return 200, {"ok": True, "processId": process}
        if body.get("user") == "root":
            # The PC's owner may run as root: Naav's own setup does, like boat.dev's.
            limit = body.get("timeoutSeconds")
            limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else SYNC_LIMIT
            limit = max(1, min(limit, ROOT_LIMIT))
            result = self.service.guarded(
                row,
                lambda: self.service.backend.exec(
                    row["handle"],
                    ["timeout", "-s", "TERM", "-k", "5", str(limit), "bash", "-c", command],
                    timeout=limit + 30,
                ),
            )
            if result["exitCode"] == 124:
                result = {**result, "exitCode": 143, "signal": "SIGTERM", "timedOut": True}
        else:
            result = self.service.guarded(row, lambda: guest.run(row["handle"], command))
        answer = {
            "ok": True,
            "exitCode": result["exitCode"],
            "stdout": clip(result["stdout"]),
            "stderr": clip(result["stderr"]),
        }
        if result.get("timedOut"):
            answer.update(timedOut=True, signal=result.get("signal", "SIGTERM"))
        return 200, answer

    def r_process_stop(self, user, query, body, headers, sandbox, process):
        row = self.sandbox(user, sandbox)
        self.running(row)
        self.service.guarded(
            row,
            lambda: self.service.backend.exec(
                row["handle"], ["systemctl", "stop", f"naav-proc-{int(process)}"], timeout=60
            ),
        )
        return 200, {"ok": True, "processId": int(process), "running": False, "signaled": True}

    def r_usage(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        usage = self.service.lifecycle(user, row["id"], "usage", {})
        return 200, {"ok": True, "usage": usage}

    def r_process(self, user, query, body, headers, sandbox, process):
        row = self.sandbox(user, sandbox)
        self.running(row)
        try:
            tail = int((query.get("tailBytes") or ["12000"])[0])
        except ValueError:
            raise ApiError(400, "bad_request", "tailBytes must be a number")
        tail = max(1, min(tail, OUTPUT_LIMIT))
        status = self.service.guarded(
            row, lambda: self.service.guest.status(row["handle"], int(process), tail)
        )
        if not status.get("known"):
            raise ApiError(404, "not_found", f"no process {process}")
        return 200, {"ok": True, "processId": int(process), "oomKilled": False, **status}

    def r_artifact(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        self.running(row)
        path = guest_path((query.get("path") or [""])[0])
        return 200, self.copy_out(row, path, ARTIFACT_LIMIT)

    def r_file_read(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        self.running(row)
        path = guest_path((query.get("path") or [""])[0])
        data = self.copy_out(row, path, FILE_LIMIT)
        return 200, {
            "ok": True,
            "path": path,
            "content": base64.b64encode(data).decode(),
            "encoding": "base64",
            "size": len(data),
        }

    def r_file_write(self, user, query, body, headers, sandbox):
        row = self.sandbox(user, sandbox)
        self.running(row)
        path = guest_path(body.get("path"))
        if body.get("encoding", "base64") != "base64" or not isinstance(body.get("content"), str):
            raise ApiError(400, "bad_request", "send content as base64 with encoding 'base64'")
        try:
            data = base64.b64decode(body["content"], validate=True)
        except ValueError:
            raise ApiError(400, "bad_request", "content is not valid base64")
        if len(data) > FILE_LIMIT:
            raise ApiError(
                413, "file_too_large", f"files over {FILE_LIMIT} bytes need an upload link"
            )
        self.copy_in(row, path, data)
        return 200, {"ok": True, "path": path}

    def r_file_link(self, user, query, body, headers, sandbox, direction):
        row = self.sandbox(user, sandbox)
        self.running(row)
        path = guest_path(body.get("path"))
        ttl = body.get("ttlSeconds", 300)
        if not isinstance(ttl, int) or isinstance(ttl, bool):
            ttl = 300
        ttl = max(30, min(ttl, 3600))
        token = secrets.token_urlsafe(32)
        method = "GET" if direction == "download" else "PUT"
        expires = now() + ttl
        with self.lock:
            self.links[token] = {
                "user": user["id"],
                "pc": row["id"],
                "path": path,
                "method": method,
                "expires": expires,
            }
        return 200, {
            "ok": True,
            "type": f"file.{direction}_url",
            "url": f"{self.service.config['public_url']}/api/v1/transfer/{token}",
            "method": method,
            "path": path,
            "expiresAt": iso(expires),
        }

    # ------------------------------------------------------------ transfer links

    def transfer(self, token, method, read_body):
        """GET or PUT one file through a link from r_file_link; no API key needed."""
        with self.lock:
            self.links = {t: v for t, v in self.links.items() if v["expires"] > time.time()}
            link = self.links.get(token)
        if not link:
            raise ApiError(410, "link_expired", "this link expired; ask for a new one")
        if link["method"] != method:
            raise ApiError(405, "wrong_method", f"use {link['method']} with this link")
        row = self.store.one("SELECT * FROM pcs WHERE id = ? AND status = 'running'", link["pc"])
        if not row:
            raise ApiError(410, "link_expired", "the cloud computer is not running")
        if method == "GET":
            return 200, self.copy_out(row, link["path"], self.service.config["max_upload"])
        data = read_body(self.service.config["max_upload"])
        self.copy_in(row, link["path"], data)
        with self.lock:
            self.links.pop(token, None)  # an upload link is used once
        return 200, {"ok": True, "path": link["path"], "size": len(data)}

    def dispatch(self, method, path, query, headers, read_body, authenticate):
        """Return (status, dict-or-bytes). Errors come back in the Boat error envelope."""
        try:
            link = TRANSFER.match(path)
            if link:
                return self.transfer(link.group(1), method, read_body)
            for route_method, pattern, name in COMPILED:
                match = pattern.match(path)
                if match and route_method == method:
                    user = authenticate()
                    body = {}
                    if method in ("POST", "PATCH", "PUT"):
                        raw = read_body(8 * 1024 * 1024)
                        if raw:
                            try:
                                body = json.loads(raw)
                            except ValueError:
                                raise ApiError(400, "bad_json", "body must be JSON")
                            if not isinstance(body, dict):
                                raise ApiError(400, "bad_json", "body must be a JSON object")
                    return getattr(self, f"r_{name}")(
                        user, query, body, headers, **match.groupdict()
                    )
            raise ApiError(404, "not_found", f"no route for {method} {path}")
        except ApiError as error:
            return self.error(error)

    def error(self, error):
        status, code, details = error.status, error.code, {}
        if status == 402:
            details["billingUrl"] = self.billing_url()
        elif status == 403 and code not in ("disabled", "unauthorized"):
            status = 409  # to a Boat client a 403 means "your key was rejected"
        if code == "pc_gone":
            status, code = 404, "not_found"
        message = error.message
        if status == 402:
            message += f" Add credit at {details['billingUrl']}"
        return status, {
            "ok": False,
            "code": code,
            "message": message,
            "error": {"code": code, "message": message, "details": details},
        }
