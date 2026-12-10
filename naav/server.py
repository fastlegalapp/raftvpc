"""Naav HTTP server: JSON API, web pages and the desktop proxy.

python3 -m naav                         # real Raft backend
NAAV_BACKEND=mock python3 -m naav       # no hosts, for development and demos
"""

import html
import mimetypes
import json
import re
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config as settings
from . import payments
from .backends import MockBackend, RaftBackend
from .cloud import Overflow, Remotes, placement, remote_id
from .boat import SANDBOX, Boat
from .config import HERE, VERSION
from .desktop import STARTING_PAGE, Desktops, pipe
from .errors import ApiError
from .mail import Mailer
from .service import Service
from .store import Store

P = r"(?P<pc>pc_[0-9a-f]+)"
ROUTES = [
    ("POST", r"/v1/auth/signup", "signup"),
    ("POST", r"/v1/auth/login", "login"),
    ("POST", r"/v1/auth/logout", "logout"),
    ("POST", r"/v1/auth/verify", "verify"),
    ("POST", r"/v1/auth/resend", "resend"),
    ("POST", r"/v1/auth/forgot", "forgot"),
    ("POST", r"/v1/auth/reset", "reset"),
    ("POST", r"/v1/account/password", "password"),
    ("GET", r"/v1/pricing", "pricing"),
    ("GET", r"/v1/me", "me"),
    ("GET", r"/v1/keys", "keys"),
    ("POST", r"/v1/keys", "key_create"),
    ("DELETE", r"/v1/keys/(?P<key>key_[0-9a-f]+)", "key_delete"),
    ("GET", r"/v1/bots", "hub"),
    ("POST", r"/v1/bots/open", "hub_open"),
    ("GET", r"/v1/pcs", "pcs"),
    ("POST", r"/v1/pcs", "pc_create"),
    ("GET", rf"/v1/pcs/{P}", "pc_get"),
    ("DELETE", rf"/v1/pcs/{P}", "pc_delete"),
    ("POST", rf"/v1/pcs/{P}/exec", "pc_exec"),
    ("POST", rf"/v1/pcs/{P}/(?P<action>stop|resume|extend)", "pc_lifecycle"),
    ("GET", rf"/v1/pcs/{P}/usage", "pc_usage"),
    ("POST", rf"/v1/pcs/{P}/desktop", "desktop_open"),
    ("POST", rf"/v1/pcs/{P}/bots", "bots_open"),
    ("GET", r"/v1/tls/allowed", "tls_allowed"),
    ("DELETE", rf"/v1/pcs/{P}/desktop", "desktop_close"),
    ("GET", rf"/v1/pcs/{P}/jobs", "jobs"),
    ("GET", rf"/v1/pcs/{P}/jobs/(?P<job>job_[0-9a-f]+)", "job_status"),
    ("GET", rf"/v1/pcs/{P}/jobs/(?P<job>job_[0-9a-f]+)/logs", "job_logs"),
    ("POST", rf"/v1/pcs/{P}/jobs/(?P<job>job_[0-9a-f]+)/cancel", "job_cancel"),
    ("PUT", rf"/v1/pcs/{P}/files", "file_put"),
    ("GET", rf"/v1/pcs/{P}/files", "file_get"),
    ("GET", r"/v1/billing", "billing"),
    ("POST", r"/v1/billing/orders", "order_create"),
    ("POST", r"/v1/billing/verify", "payment_verify"),
    ("POST", r"/v1/billing/plan", "plan_subscribe"),
    ("POST", r"/v1/billing/plan/confirm", "plan_confirm"),
    ("POST", r"/v1/billing/webhook", "webhook"),
    ("GET", r"/v1/admin/stats", "admin_stats"),
    ("GET", r"/v1/admin/users", "admin_users"),
    ("POST", r"/v1/admin/users/(?P<target>usr_[0-9a-f]+)", "admin_user"),
    ("GET", r"/v1/admin/pcs", "admin_pcs"),
    ("DELETE", rf"/v1/admin/pcs/{P}", "admin_pc_delete"),
    ("GET", r"/v1/admin/audit", "admin_audit"),
    ("GET", r"/v1/admin/placement", "admin_placement"),
    ("POST", r"/v1/admin/placement", "admin_placement_set"),
    ("POST", r"/v1/admin/servers", "admin_server_add"),
    ("POST", r"/v1/admin/servers/(?P<server>srv_[0-9a-f]+)", "admin_server_update"),
    ("DELETE", r"/v1/admin/servers/(?P<server>srv_[0-9a-f]+)", "admin_server_delete"),
]
COMPILED = [(m, re.compile(f"^{p}$"), name) for m, p, name in ROUTES]
# Another Naav's AI bots on a PC here: its web edge, through this API (relay_remote).
PC_WEB = re.compile(rf"^/api/v1/sandboxes/{SANDBOX}/web(?P<rest>/.*)?$")
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
PUBLIC = {"pricing", "signup", "login", "verify", "forgot", "reset", "webhook", "tls_allowed"}
CREATED = {"signup", "key_create", "pc_create", "order_create"}
PAGES = {"/": "landing.html", "/app": "app.html", "/docs": "docs.html"}
STATIC = re.compile(r"^/static/([a-z0-9-]+\.(css|js))$")
DESKTOP = re.compile(r"^/d/([A-Za-z0-9_-]{20,64})(/.*)?$")
# Desktop link pages (/d/...) show inside the bot app's computer panel, as the PC's own noVNC page always
# could; the link's token is the access, so framing them adds nothing a holder of the link lacks.
FRAMABLE = {"X-Frame-Options": None}
NOVNC = re.compile(r"^/novnc/((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*)$")
NOVNC_TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json",
               ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon", ".mp3": "audio/mpeg",
               ".oga": "audio/ogg", ".ogg": "audio/ogg", ".woff": "font/woff", ".woff2": "font/woff2"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "SAMEORIGIN",
}


class Handler(BaseHTTPRequestHandler):
    service: Service = None
    boat: Boat = None
    server_version = f"Naav/{VERSION}"
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        finally:
            self.service.store.close_thread()

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.client_ip()} {fmt % args}\n")

    def client_ip(self):
        if self.service and self.service.config["trust_proxy"]:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[-1].strip()
        return self.client_address[0]

    def respond(self, status, body, content_type, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # extra overrides these defaults; a value of None leaves that header out
        for name, value in {"Cache-Control": "no-store", **SECURITY_HEADERS, **(extra or {})}.items():
            if value is not None:
                self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, value, extra=None):
        self.respond(status, json.dumps(value).encode(), "application/json", extra)

    def read_body(self, limit):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            self.close_connection = True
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
        domain = self.service.config["bots_domain"]
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if domain and host.endswith("." + domain):
            return self.proxy_bots(host)
        if method == "GET" and url.path in PAGES:
            body = (HERE / "web" / PAGES[url.path]).read_bytes()
            return self.respond(200, body, "text/html; charset=utf-8")
        static = STATIC.match(url.path)
        if method == "GET" and static and (HERE / "web" / static.group(1)).is_file():
            kind = "text/css" if static.group(2) == "css" else "text/javascript"
            body = (HERE / "web" / static.group(1)).read_bytes()
            return self.respond(200, body, f"{kind}; charset=utf-8")
        if method == "GET" and url.path == "/healthz":
            return self.send_json(200, {"ok": True, "version": VERSION})
        novnc = NOVNC.match(url.path)
        if method == "GET" and novnc and self.novnc_file(novnc.group(1)):
            return self.serve_novnc(novnc.group(1))
        desktop = DESKTOP.match(url.path)
        if desktop:
            return self.proxy_desktop(desktop.group(1), desktop.group(2) or "/", url.query)
        web = PC_WEB.match(url.path)
        if web:
            return self.proxy_pc_web(web.group("sandbox"), web.group("rest") or "/", url.query)
        if url.path.startswith("/api/v1/"):
            return self.boat_dispatch(method, url)
        try:
            for route_method, pattern, name in COMPILED:
                match = pattern.match(url.path)
                if match and route_method == method:
                    user = None
                    if name not in PUBLIC:
                        user = self.service.authenticate(self.headers.get("Authorization"))
                    result = getattr(self, f"r_{name}")(
                        user, parse_qs(url.query), **match.groupdict()
                    )
                    if isinstance(result, bytes):
                        return self.respond(200, result, "application/octet-stream")
                    if isinstance(result, tuple):
                        return self.send_json(200, result[0], result[1])
                    return self.send_json(201 if name in CREATED else 200, result)
            raise ApiError(404, "no_route", f"no route for {method} {url.path}")
        except ApiError as error:
            self.close_connection = True  # the request body may be unread
            self.send_json(error.status, {"error": {"code": error.code, "message": error.message}})
        except Exception as error:  # noqa: BLE001 - never leak a traceback to clients
            self.close_connection = True
            sys.stderr.write(f"internal error on {method} {url.path}: {error!r}\n")
            self.send_json(500, {"error": {"code": "internal", "message": "internal server error"}})

    def boat_dispatch(self, method, url):
        """The Boat-compatible API for agent clients (see boat.py)."""
        try:
            status, result = self.boat.dispatch(
                method,
                url.path,
                parse_qs(url.query),
                self.headers,
                self.read_body,
                lambda: self.service.authenticate(self.headers.get("Authorization")),
            )
        except Exception as error:  # noqa: BLE001
            sys.stderr.write(f"internal error on {method} {url.path}: {error!r}\n")
            status, result = (
                500,
                {
                    "ok": False,
                    "code": "internal",
                    "message": "internal server error",
                    "error": {
                        "code": "internal",
                        "message": "internal server error",
                        "details": {},
                    },
                },
            )
        if status >= 400:
            self.close_connection = True
        if isinstance(result, bytes):
            return self.respond(status, result, "application/octet-stream")
        return self.send_json(status, result)

    def proxy_bots(self, host):
        """A PC's AI bots at https://<name>.<bots domain>: everything goes to the PC.

        The bot app does its own sign-in (pairing), so headers and cookies pass
        through unchanged; it trusts the PC's gateway, where this tunnel arrives,
        to vouch for HTTPS.
        """
        hub = self.service.hub_target(host)
        if hub:
            return self.relay(hub["port"], keep_headers=True)
        row = self.service.bots_target(host)
        if not row:
            body = b"<p>No running AI bots here. Open them by signing in to Naav.</p>"
            return self.respond(404, body, "text/html; charset=utf-8")
        if remote_id(row["handle"]):
            try:
                target = self.service.backend.web_endpoint(row["handle"])
            except ApiError as error:
                return self.respond(error.status, error.message.encode(), "text/plain")
            return self.relay_remote(target, host)
        tunnels = self.service.bots_tunnels
        try:
            tunnels.ensure(row["id"], row["handle"])
        except ApiError as error:
            return self.respond(error.status, error.message.encode(), "text/plain")
        if not tunnels.wait(row["id"], 20):
            tunnels.close(row["id"])
            return self.respond(200, STARTING_PAGE, "text/html; charset=utf-8")
        port = tunnels.sessions[row["id"]]["port"]
        self.relay(port, keep_headers=True)

    def relay(self, port, keep_headers=False, *, path=None, host=None, upstream=None, extra=()):
        """Send this request to 127.0.0.1:port (or an open `upstream`) and pipe the two
        connections together.

        `host` replaces the Host header (and moves any X-Naav-Authorization back into
        Authorization: the bot app's own, carried past another Naav); `extra` adds headers.
        """
        if upstream is None:
            try:
                upstream = socket.create_connection(("127.0.0.1", port), timeout=10)
            except OSError:
                return self.respond(502, b"not reachable", "text/plain")
        upstream.settimeout(None)
        lines = [f"{self.command} {path or self.path} HTTP/1.1"]
        upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
        carried = self.headers.get("X-Naav-Authorization")
        for name, value in self.headers.items():
            lowered = name.lower()
            if lowered.startswith("x-naav-"):
                continue  # only Naav sets these
            if not keep_headers:
                if lowered in ("cookie", "authorization", "x-forwarded-for"):
                    continue  # Naav credentials never reach the guest
                if lowered == "host":
                    value = f"127.0.0.1:{port}"
                if lowered == "origin":
                    value = f"http://127.0.0.1:{port}"
            if host is not None and lowered in ("host", "authorization"):
                continue
            if lowered == "connection" and not upgrade:
                continue
            lines.append(f"{name}: {value}")
        if host is not None:
            lines.append(f"Host: {host}")
            if carried:
                lines.append(f"Authorization: {carried}")
        lines.extend(f"{name}: {value}" for name, value in extra)
        if not upgrade:
            lines.append("Connection: close")
        try:
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                upstream.sendall(self.rfile.read(length))
        except OSError:
            upstream.close()
            return self.respond(502, b"not reachable", "text/plain")
        self.wfile.flush()
        self.close_connection = True
        pipe(self.connection, upstream)
        upstream.close()

    def relay_remote(self, target, host):
        """A bots PC on another Naav server: through that server's API, which relays to
        the PC's web edge. The bot app's own Authorization rides in X-Naav-Authorization."""
        url = urlparse(target["url"])
        try:
            upstream = socket.create_connection(
                (url.hostname, url.port or (443 if url.scheme == "https" else 80)), timeout=10
            )
            if url.scheme == "https":
                upstream = ssl.create_default_context().wrap_socket(
                    upstream, server_hostname=url.hostname
                )
        except OSError:
            return self.respond(
                502, b"the server running these AI bots is not reachable", "text/plain"
            )
        extra = [("Authorization", f"Bearer {target['key']}"), ("X-Naav-Host", host)]
        mine = self.headers.get("Authorization")
        if mine:
            extra.append(("X-Naav-Authorization", mine))
        return self.relay(
            None, keep_headers=True, path=url.path + self.path, host=url.netloc,
            upstream=upstream, extra=extra,
        )  # fmt: skip

    def proxy_pc_web(self, sandbox, rest, query):
        """For another Naav that runs AI bots on a PC here: its owner's key reaches the
        PC's web edge, as the browser's request, for the bots address it names."""
        try:
            user = self.service.authenticate(self.headers.get("Authorization"))
            row = self.boat.sandbox(user, sandbox)
            if row["status"] != "running":
                raise ApiError(409, "not_ready", "the PC is not running")
            host = (self.headers.get("X-Naav-Host") or "").lower()
            if not HOSTNAME.fullmatch(host):
                raise ApiError(400, "bad_request", "X-Naav-Host must name the bots address")
            tunnels = self.service.bots_tunnels
            tunnels.ensure(row["id"], row["handle"])
        except ApiError as error:
            self.close_connection = True
            body = {"error": {"code": error.code, "message": error.message}}
            return self.send_json(error.status, body)
        if not tunnels.wait(row["id"], 20):
            tunnels.close(row["id"])
            return self.respond(200, STARTING_PAGE, "text/html; charset=utf-8")
        port = tunnels.sessions[row["id"]]["port"]
        path = rest + (f"?{query}" if query else "")
        self.relay(port, keep_headers=True, path=path, host=host)

    def proxy_desktop(self, token, path, query):
        state, detail = self.service.desktops.resolve(token)
        if state is None:
            body = b"<p>This desktop link expired. Open the desktop again to get a new one.</p>"
            return self.respond(403, body, "text/html; charset=utf-8", FRAMABLE)
        if state == "starting":
            if self.headers.get("Upgrade", "").lower() == "websocket":
                return self.respond(503, b"desktop is starting", "text/plain")
            return self.respond(200, STARTING_PAGE, "text/html; charset=utf-8", FRAMABLE)
        if state == "failed":
            body = f"<p>The desktop could not start: {html.escape(detail)}</p>".encode()
            return self.respond(502, body, "text/html; charset=utf-8", FRAMABLE)
        port = detail
        if path in ("/", "/vnc.html") and self.command in ("GET", "HEAD") and self.novnc_file("vnc.html"):
            # The viewer page from Naav's own copy; its files load from /novnc/, shared and cached across
            # links, so only the WebSocket (path=d/<token>/websockify) goes through the PC's tunnel.
            page = self.novnc_file("vnc.html").read_bytes()
            page = page.replace(b"<head>", b'<head>\n    <base href="/novnc/">', 1)
            return self.respond(200, page, "text/html; charset=utf-8", FRAMABLE)
        self.path = f"{path}{'?' + query if query else ''}"
        self.relay(port)

    def novnc_file(self, rel):
        root = self.service.config.get("novnc_dir")
        if not root:
            return None
        base = Path(root).resolve()
        target = (base / rel).resolve()
        if base not in target.parents or not target.is_file():
            return None
        return target

    def serve_novnc(self, rel):
        target = self.novnc_file(rel)
        kind = NOVNC_TYPES.get(target.suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind == "application/json":
            kind += "; charset=utf-8"
        return self.respond(200, target.read_bytes(), kind, {"Cache-Control": "public, max-age=86400"})

    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def path_param(self, query):
        values = query.get("path")
        if not values:
            raise ApiError(400, "bad_request", "add ?path=/absolute/guest/path")
        return values[0]

    # Route handlers. Each gets (user, query, **path groups).
    def r_signup(self, user, query):
        return self.service.signup(self.json_body(), self.client_ip())

    def r_login(self, user, query):
        return self.service.login(self.json_body(), self.client_ip())

    def r_logout(self, user, query):
        return self.service.logout(user)

    def r_verify(self, user, query):
        return self.service.verify(self.json_body())

    def r_resend(self, user, query):
        return self.service.resend_verification(user)

    def r_forgot(self, user, query):
        return self.service.forgot(self.json_body(), self.client_ip())

    def r_reset(self, user, query):
        return self.service.reset(self.json_body())

    def r_password(self, user, query):
        return self.service.change_password(user, self.json_body())

    def r_pricing(self, user, query):
        return self.service.pricing()

    def r_me(self, user, query):
        return self.service.user_view(user["id"])

    def r_keys(self, user, query):
        return {"keys": self.service.list_keys(user)}

    def r_key_create(self, user, query):
        return self.service.create_key(user, self.json_body())

    def r_key_delete(self, user, query, key):
        return self.service.delete_key(user, key)

    def r_hub(self, user, query):
        return self.service.my_hub(user)

    def r_hub_open(self, user, query):
        return self.service.open_hub(user)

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

    def r_desktop_open(self, user, query, pc):
        return self.service.open_desktop(user, pc)

    def r_bots_open(self, user, query, pc):
        return self.service.open_bots(user, pc)

    def r_tls_allowed(self, user, query):
        """For Caddy's on-demand TLS `ask`: 200 only for a host Naav serves."""
        domain = (query.get("domain") or [""])[0].lower()
        if self.service.store.one(
            "SELECT 1 AS ok FROM pcs WHERE bots_host = ? AND status != 'deleted'", domain
        ) or self.service.store.one("SELECT 1 AS ok FROM hubs WHERE host = ?", domain):
            return {"ok": True}
        raise ApiError(404, "unknown_host", "not a Naav host")

    def r_desktop_close(self, user, query, pc):
        return self.service.close_desktop(user, pc)

    def r_jobs(self, user, query, pc):
        return {"jobs": self.service.list_jobs(user, pc)}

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

    def r_billing(self, user, query):
        return self.service.billing(user)

    def r_order_create(self, user, query):
        return self.service.create_order(user, self.json_body())

    def r_payment_verify(self, user, query):
        return self.service.verify_payment(user, self.json_body())

    def r_plan_subscribe(self, user, query):
        return self.service.subscribe(user, self.json_body())

    def r_plan_confirm(self, user, query):
        return self.service.confirm_plan(user, self.json_body())

    def r_webhook(self, user, query):
        raw = self.read_body(1024 * 1024)
        return self.service.webhook(raw, self.headers)

    def r_admin_stats(self, user, query):
        return self.service.admin_stats(user)

    def r_admin_users(self, user, query):
        return {"users": self.service.admin_users(user)}

    def r_admin_user(self, user, query, target):
        return self.service.admin_update_user(user, target, self.json_body())

    def r_admin_pcs(self, user, query):
        return {"pcs": self.service.admin_pcs(user)}

    def r_admin_pc_delete(self, user, query, pc):
        return self.service.admin_delete_pc(user, pc)

    def r_admin_placement(self, user, query):
        return self.service.admin_placement(user)

    def r_admin_placement_set(self, user, query):
        return self.service.admin_set_placement(user, self.json_body())

    def r_admin_server_add(self, user, query):
        return self.service.admin_add_server(user, self.json_body())

    def r_admin_server_update(self, user, query, server):
        return self.service.admin_update_server(user, server, self.json_body())

    def r_admin_server_delete(self, user, query, server):
        return self.service.admin_delete_server(user, server)

    def r_admin_audit(self, user, query):
        return {"audit": self.service.admin_audit(user)}


def build(config=None):
    config = config or settings.load()
    if config["backend"] == "mock":
        backend = MockBackend()
    else:
        backend = RaftBackend(config["raft"], config["location"], config["vm"])
    store = Store(config["db"])
    backend = Overflow(
        backend,
        Remotes(store, config),
        placement=lambda: placement(store, config),
        local_count=lambda: store.one(
            "SELECT COUNT(*) AS n FROM pcs WHERE status IN ('creating', 'starting', 'running') "
            "AND handle IS NOT NULL AND handle NOT LIKE 'boat:%' AND handle NOT LIKE 'srv\\_%' ESCAPE '\\'"
        )["n"],
    )
    return Service(
        store,
        backend,
        config,
        Mailer(config),
        payments.build(config),
        Desktops(backend, config),
    )


def background(service):
    """Metering every minute, reconciliation with Raft every few minutes."""
    last_reconcile = 0.0
    while True:
        time.sleep(service.config["meter_seconds"])
        for name, task in (
            ("meter", service.meter),
            ("desktops", service.desktops.reap),
            ("bots", service.bots_tunnels.reap),
        ):
            try:
                task()
            except Exception as error:  # noqa: BLE001
                sys.stderr.write(f"[{name}] {error!r}\n")
        if time.monotonic() - last_reconcile >= service.config["reconcile_seconds"]:
            last_reconcile = time.monotonic()
            try:
                service.reconcile()
            except Exception as error:  # noqa: BLE001
                sys.stderr.write(f"[reconcile] {error!r}\n")


def serve(service):
    handler = type("NaavHandler", (Handler,), {"service": service, "boat": Boat(service)})
    return ThreadingHTTPServer((service.config["host"], service.config["port"]), handler)


def main():
    service = build()
    server = serve(service)
    threading.Thread(target=background, args=(service,), daemon=True).start()
    config = service.config
    print(
        f"Naav {VERSION} on http://{config['host']}:{config['port']} "
        f"(backend={config['backend']}, vm={config['vm']}, payments={config['payments']}, "
        f"billing={config['billing']})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
