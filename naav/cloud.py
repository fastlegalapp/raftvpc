"""PCs from other places, for when Naav's own servers are full: boat.dev, or other
servers that run Naav (and Raft) and answer the same API at /api/v1.

BoatBackend speaks the boat.dev v1 API (https://docs.boat.dev/api/v1.md) with Naav's
own boat.dev key, so people still see a Naav PC: Naav bills them, and the PC's id,
dashboard and API stay Naav's. Overflow puts a new PC on Naav's own Raft servers
first and on boat.dev when those are full or failing.

A boat.dev PC's handle is "boat:<sandbox id>" and another server's is
"srv_<id>:<sandbox id>", so every later call goes back to the place that made the PC. PCs with AI bots stay on Naav's servers: their bot app
is reached through a tunnel that only Raft can open.
"""

import base64
import json
import shlex
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .errors import ApiError

PREFIX = "boat:"
# boat.dev machine types, smallest first: (type, vCPU, memory GiB).
TYPES = [("small", 2, 4), ("default", 4, 8), ("large", 8, 16), ("xlarge", 16, 32)]
READY = {"ready", "idle", "running"}
STARTING = {"init", "provisioning", "provisioned", "cloning"}
STOPPED = {"archived", "archiving"}
GONE = {"cancelled"}
MAX_TTL = 2592000  # boat.dev refuses a longer auto-stop
COMMAND_LIMIT = 600  # longest synchronous command boat.dev runs


def is_boat(handle):
    return isinstance(handle, str) and handle.startswith(PREFIX)


def remote_id(handle):
    """'boat' or the server id for a PC made elsewhere, None for Naav's own."""
    if is_boat(handle):
        return "boat"
    if isinstance(handle, str) and handle.startswith("srv_") and ":" in handle:
        return handle.split(":", 1)[0]
    return None


def machine_type(cpu, memory_gib):
    for name, vcpu, memory in TYPES:
        if cpu <= vcpu and memory_gib <= memory:
            return name
    raise ApiError(400, "too_large", f"boat.dev has no machine with {cpu} CPU and {memory_gib} GiB")


class BoatBackend:
    def __init__(
        self, api, key, *, prefix=PREFIX, label="boat.dev", wait=600, poll=2.0, opener=None
    ):
        self.api = api.rstrip("/")
        self.key = key
        self.prefix = prefix
        self.label = label
        self.wait = wait
        self.poll = poll
        self.open = opener or urllib.request.urlopen

    # ------------------------------------------------------------ HTTP

    def request(self, method, path, body=None, *, query=None, headers=None, raw=False, timeout=60):
        url = self.api + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method)
        key = (headers or {}).pop("_key", None) or (self.key() if callable(self.key) else self.key)
        if not key:
            raise ApiError(
                503, "cloud_unavailable", f"{self.label} is not connected; add its key under Admin"
            )
        request.add_header("Authorization", f"Bearer {key}")
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", "naav")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with self.open(request, timeout=timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            raise self.failure(error.code, error.read(), self.label)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError(502, "backend_error", f"{self.label} did not answer: {error}")
        if raw:
            return payload
        try:
            return json.loads(payload or b"{}")
        except ValueError:
            raise ApiError(502, "backend_error", f"{self.label} sent an answer that is not JSON")

    def check(self, key):
        """Whether the cloud accepts this key, before an admin saves it."""
        try:
            self.request("GET", "/sandboxes", query={"limit": 1}, headers={"_key": key}, timeout=20)
        except ApiError as error:
            if error.code == "cloud_unavailable":
                raise ApiError(400, "bad_key", f"{self.label} did not accept this key")
            raise
        return True

    @staticmethod
    def failure(status, payload, label="boat.dev"):
        try:
            body = json.loads(payload or b"{}")
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = error.get("code") or body.get("code") or f"http_{status}"
        message = error.get("message") or body.get("message") or f"{label} answered {status}"
        if status in (404, 410):
            return ApiError(404, "pc_gone", message)
        if status in (401, 403, 402):
            # Naav's own boat.dev account is the problem, not the person's.
            return ApiError(503, "cloud_unavailable", f"{label} refused Naav's account: {message}")
        if status == 429:
            return ApiError(503, "cloud_busy", f"{label} is busy: {message}")
        if status == 413:
            return ApiError(413, "file_too_large", message)
        if status == 409:
            return ApiError(409, "not_ready", message)
        if status == 400:
            return ApiError(400, "bad_request", message)
        return ApiError(502, "backend_error", f"{label}: {message} ({code})")

    def sandbox_id(self, handle):
        if not (isinstance(handle, str) and handle.startswith(self.prefix)):
            raise ApiError(500, "backend_error", f"{handle} is not a {self.label} PC")
        return handle[len(self.prefix) :]

    def path(self, handle, rest=""):
        return f"/sandboxes/{urllib.parse.quote(self.sandbox_id(handle))}{rest}"

    def get(self, handle):
        return self.request("GET", self.path(handle)).get("sandbox") or {}

    # ------------------------------------------------------------ lifecycle

    def create(self, *, cpu, memory_gib, ttl, disposable, owner, purpose, kind=None):
        body = {
            "type": machine_type(cpu, memory_gib),
            "ttlSeconds": max(1, min(int(ttl), MAX_TTL)),
            "noEnv": True,
            "name": purpose[:120],
            "labels": {"naav": "1", "naav-disposable": "1" if disposable else "0"},
        }
        answer = self.request(
            "POST", "/sandboxes", body, headers={"Idempotency-Key": str(uuid.uuid4())}, timeout=120
        )
        sandbox = answer.get("sandbox") or {}
        if not sandbox.get("id"):
            raise ApiError(502, "backend_error", f"{self.label} did not say which PC it made")
        handle = self.prefix + sandbox["id"]
        try:
            self.wait_ready(handle)
        except ApiError:
            self.destroy(handle)
            raise
        return handle

    def wait_ready(self, handle):
        deadline = time.monotonic() + self.wait
        while True:
            state = str(self.get(handle).get("state") or "")
            if state in READY:
                return
            if state in ("error", *GONE):
                raise ApiError(502, "backend_error", f"the {self.label} PC ended in state {state}")
            if time.monotonic() > deadline:
                raise ApiError(504, "timeout", f"the {self.label} PC did not start in time")
            time.sleep(self.poll)

    def info(self, handle):
        sandbox = self.get(handle)
        state = str(sandbox.get("state") or "")
        if state in GONE:
            raise ApiError(404, "pc_gone", f"the {self.label} PC was cancelled")
        status = "running" if state in READY | STARTING else "stopped"
        # People see a Naav PC; only admins see where it runs.
        return {"state": status}

    def states(self):
        """Every Naav PC there and whether it runs, for reconciliation."""
        states, cursor = {}, None
        for _ in range(100):
            query = {"label": "naav=1", "limit": 200}
            if cursor:
                query["cursor"] = cursor
            answer = self.request("GET", "/sandboxes", query=query)
            for sandbox in answer.get("sandboxes") or []:
                state = str(sandbox.get("state") or "")
                if state in GONE:
                    continue
                running = state in READY | STARTING
                states[self.prefix + sandbox["id"]] = "Running" if running else "Stopped"
            page = answer.get("pageInfo") or {}
            cursor = page.get("nextCursor")
            if not page.get("hasMore") or not cursor:
                return states
        raise ApiError(502, "backend_error", f"{self.label} listed too many pages")

    def stop(self, handle):
        sandbox = self.get(handle)
        if (sandbox.get("labels") or {}).get("naav-disposable") == "1":
            return self.destroy(handle)  # a throwaway PC ends when it stops, as on Raft
        try:
            self.request("POST", self.path(handle, "/stop"), {})
        except ApiError as error:
            if error.code != "not_ready":  # 409: already stopping or stopped
                raise
        return {"stopped": True}

    def resume(self, handle, ttl):
        try:
            self.request(
                "POST", self.path(handle, "/resume"),
                {"ttlSeconds": max(1, min(int(ttl), MAX_TTL)), "noEnv": True},
            )  # fmt: skip
        except ApiError as error:
            if error.code != "not_ready":  # 409: a wake is already under way
                raise
        self.wait_ready(handle)
        return {"resumed": True}

    def extend(self, handle, ttl):
        body = {"ttlSeconds": max(1, min(int(ttl), MAX_TTL))}
        self.request("PATCH", self.path(handle), body)
        return {"extended": True}

    def destroy(self, handle):
        sandbox = self.sandbox_id(handle)
        try:
            self.request(
                "DELETE",
                self.path(handle),
                headers={"X-Ascii-Confirm-Delete": sandbox},
                timeout=120,
            )
        except ApiError as error:
            if error.code != "pc_gone":
                raise
        return {"deleted": True}

    def usage(self, handle):
        return self.request("GET", self.path(handle, "/usage"))

    # ------------------------------------------------------------ commands

    def exec(self, handle, command, *, detach=False, timeout=300):
        body = {"command": shlex.join(command), "user": "root"}
        if detach:
            body["detached"] = True
        else:
            body["timeoutSeconds"] = max(1, min(int(timeout), COMMAND_LIMIT))
        answer = self.request(
            "POST", self.path(handle, "/commands"), body, timeout=COMMAND_LIMIT + 60
        )
        if detach:
            if not isinstance(answer.get("processId"), int):
                raise ApiError(502, "backend_error", f"{self.label} did not start the command")
            return {"job": str(answer["processId"])}
        return {
            "exitCode": answer.get("exitCode", 1),
            "stdout": answer.get("stdout") or "",
            "stderr": answer.get("stderr") or "",
        }

    def job(self, action, handle, process):
        rest = f"/commands/{urllib.parse.quote(str(process))}"
        if action == "cancel":
            return self.request("DELETE", self.path(handle, rest))
        answer = self.request("GET", self.path(handle, rest), query={"tailBytes": 262144})
        if action == "logs":
            return (answer.get("stdout") or "") + (answer.get("stderr") or "")
        return {
            "running": bool(answer.get("running")),
            "exitCode": answer.get("exitCode"),
        }

    def simple(self, *argv, timeout=300):
        """The few Raft verbs Naav uses, on this cloud."""
        action, rest = argv[0], list(argv[1:])
        ttl = None
        if rest[:1] == ["--ttl"]:
            ttl, rest = int(rest[1]), rest[2:]
        handle = rest[0]
        if action == "stop":
            return self.stop(handle)
        if action == "resume":
            return self.resume(handle, ttl or 3600)
        if action == "extend":
            return self.extend(handle, ttl or 3600)
        if action == "destroy":
            return self.destroy(handle)
        if action == "usage":
            return self.usage(handle)
        if action in ("status", "logs", "cancel"):
            return self.job(action, handle, rest[1])
        raise ApiError(400, "bad_request", f"{self.label} PCs cannot {action}")

    # ------------------------------------------------------------ files

    def upload(self, handle, local, remote):
        with open(local, "rb") as source:
            content = base64.b64encode(source.read()).decode()
        body = {"path": remote, "content": content, "encoding": "base64"}
        self.request("PUT", self.path(handle, "/files"), body, timeout=600)

    def download(self, handle, remote, local):
        data = self.request(
            "GET", self.path(handle, "/artifacts"), query={"path": remote}, raw=True, timeout=600
        )
        with open(local, "wb") as target:
            target.write(data)

    # ------------------------------------------------------------ desktop

    def desktop_url(self, handle):
        """The cloud serves the desktop itself: a private link, like Naav's own."""
        deadline = time.monotonic() + 60
        while True:
            answer = self.request("POST", self.path(handle, "/desktop"), {}, query={"vnc": "1"})
            if isinstance(answer.get("desktopUrl"), str) and answer["desktopUrl"]:
                return answer["desktopUrl"]
            if not answer.get("provisioning") or time.monotonic() > deadline:
                raise ApiError(502, "backend_error", f"{self.label} gave no desktop link")
            time.sleep(min(3.0, self.poll * 1.5))

    def desktop(self, handle, port):
        raise ApiError(400, "bad_request", f"a {self.label} PC opens its desktop by link")

    def forward(self, handle, remote, port):
        raise ApiError(400, "bad_request", f"a {self.label} PC is reached through its API")

    def web_endpoint(self, handle):
        """Where the PC's AI bots web app is reached: another Naav relays it at
        /sandboxes/{id}/web with this key. boat.dev has no such relay yet."""
        if self.prefix == PREFIX:
            raise ApiError(400, "bad_request", "AI bots do not run on boat.dev PCs yet")
        key = self.key() if callable(self.key) else self.key
        return {"url": self.api + self.path(handle, "/web"), "key": key}


MODES = ("auto", "local", "boat")  # or a server id: where new PCs go, chosen by admins


class Overflow:
    """Naav's own servers first, then other servers, then boat.dev.

    `placement()` gives (mode, local limit) at each create: "local" keeps PCs on
    Naav's own servers; "boat" or a server id sends new PCs there; "auto" uses Naav's
    own servers until they hold `limit` PCs (0: no limit) or fail, then each other
    server in turn, then boat.dev. `remotes()` lists the other places, in that order,
    as dicts with id, name, backend and enabled.
    """

    def __init__(self, local, remotes=None, *, placement=None, local_count=None):
        self.local = local
        self.remotes = remotes or (lambda: [])
        self.placement = placement or (lambda: ("auto", 0))
        self.local_count = local_count or (lambda: 0)

    def __getattr__(self, name):
        return getattr(self.local, name)  # anything else the local backend offers

    def remote(self, place):
        for entry in self.remotes():
            if entry["id"] == place:
                return entry
        return None

    def pick(self, handle):
        place = remote_id(handle)
        if place is None:
            return self.local
        entry = self.remote(place)
        if entry is None:
            raise ApiError(
                503, "cloud_unavailable", "the server this PC runs on was removed from Naav"
            )
        return entry["backend"]

    def where(self, handle):
        place = remote_id(handle)
        if place is None:
            return "This server"
        entry = self.remote(place)
        return entry["name"] if entry else place

    def create(self, *, kind=None, **kwargs):
        mode, limit = self.placement()
        ready = [e for e in self.remotes() if e["enabled"]]
        if kind == "bots":
            # AI bots run on this server or another Naav server, never on boat.dev yet.
            ready = [e for e in ready if e["id"] != "boat"]
            if mode == "boat" or (
                mode != "local" and mode != "auto" and not any(e["id"] == mode for e in ready)
            ):
                mode = "auto"
        if mode == "local" or not ready:
            return self.local.create(**kwargs)
        if mode != "auto":
            entry = next((e for e in ready if e["id"] == mode), None)
            if entry is None:
                raise ApiError(
                    503, "cloud_unavailable", "the chosen place for new PCs is not connected"
                )
            return entry["backend"].create(**kwargs)
        places = [e["backend"] for e in ready if e["id"] != "boat"]
        places += [e["backend"] for e in ready if e["id"] == "boat"]
        if not (limit and self.local_count() >= limit):
            places.insert(0, self.local)
        failure = None
        for backend in places:
            try:
                return backend.create(**kwargs)
            except ApiError as error:
                if error.status < 500:
                    raise
                failure = error
        raise failure

    def states(self):
        # All or none: a missing list would make reconciliation forget PCs.
        states = dict(self.local.states())
        for entry in self.remotes():
            states.update(entry["backend"].states())
        return states

    def desktop_url(self, handle):
        return None if remote_id(handle) is None else self.pick(handle).desktop_url(handle)

    def info(self, handle):
        return self.pick(handle).info(handle)

    def exec(self, handle, command, **kwargs):
        return self.pick(handle).exec(handle, command, **kwargs)

    def simple(self, *argv, **kwargs):
        handle = next((a for a in argv if remote_id(a)), None)
        return (self.pick(handle) if handle else self.local).simple(*argv, **kwargs)

    def upload(self, handle, local, remote):
        return self.pick(handle).upload(handle, local, remote)

    def download(self, handle, remote, local):
        return self.pick(handle).download(handle, remote, local)

    def forward(self, handle, remote, port):
        return self.pick(handle).forward(handle, remote, port)

    def web_endpoint(self, handle):
        return self.pick(handle).web_endpoint(handle)

    def desktop(self, handle, port):
        return self.pick(handle).desktop(handle, port)


def boat_key(store, config):
    """The key an admin saved in the dashboard, else the server's NAAV_BOAT_KEY."""
    return store.setting("boat_key") or config.get("boat_key") or ""


def placement(store, config):
    """The admin's choice, else the server's settings."""
    mode = store.setting("placement", config.get("boat_mode") or "auto")
    limit = store.setting("local_limit", config.get("local_limit") or 0)
    return mode, int(limit)


def api_base(url):
    """Accept https://host, https://host/ or https://host/api/v1 for another Naav server."""
    parsed = urllib.parse.urlparse((url or "").strip())
    local = parsed.hostname in ("127.0.0.1", "localhost")
    if parsed.scheme not in ("https",) + (("http",) if local else ()) or not parsed.hostname:
        raise ApiError(400, "bad_request", "the server's URL must start with https://")
    path = parsed.path.rstrip("/")
    if not path.endswith("/api/v1"):
        path += "/api/v1"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


class Remotes:
    """boat.dev and the other servers an admin added, as Overflow wants them."""

    def __init__(self, store, config, *, poll=2.0):
        self.store = store
        self.config = config
        self.poll = poll
        self.cache = {}

    def backend(self, place, api, key, label):
        found = self.cache.get(place)
        if not found or (found.api, found.key) != (api.rstrip("/"), key):
            prefix = "boat:" if place == "boat" else f"{place}:"
            found = BoatBackend(api, key, prefix=prefix, label=label, poll=self.poll)
            self.cache[place] = found
        return found

    def __call__(self):
        entries = []
        for row in self.store.all("SELECT * FROM servers ORDER BY created_at"):
            backend = self.backend(row["id"], row["api"], row["api_key"], row["name"])
            entries.append({"id": row["id"], "name": row["name"], "backend": backend,
                            "enabled": bool(row["enabled"])})  # fmt: skip
        key = boat_key(self.store, self.config)
        if key:
            backend = self.backend("boat", self.config["boat_api"], key, "boat.dev")
            entries.append({"id": "boat", "name": "boat.dev", "backend": backend, "enabled": True})
        return entries

    @staticmethod
    def check_key(api, key, label):
        return BoatBackend(api, key, label=label).check(key)
