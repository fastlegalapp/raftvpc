"""PCs on boat.dev, for when Naav's own servers are full.

BoatBackend speaks the boat.dev v1 API (https://docs.boat.dev/api/v1.md) with Naav's
own boat.dev key, so people still see a Naav PC: Naav bills them, and the PC's id,
dashboard and API stay Naav's. Overflow puts a new PC on Naav's own Raft servers
first and on boat.dev when those are full or failing.

A boat.dev PC's handle is "boat:<sandbox id>", so every later call goes back to the
backend that made the PC. PCs with AI bots stay on Naav's servers: their bot app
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


def machine_type(cpu, memory_gib):
    for name, vcpu, memory in TYPES:
        if cpu <= vcpu and memory_gib <= memory:
            return name
    raise ApiError(400, "too_large", f"boat.dev has no machine with {cpu} CPU and {memory_gib} GiB")


class BoatBackend:
    def __init__(self, api, key, *, wait=600, poll=2.0, opener=None):
        self.api = api.rstrip("/")
        self.key = key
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
                503, "cloud_unavailable", "boat.dev is not connected; add its key under Admin"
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
            raise self.failure(error.code, error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ApiError(502, "backend_error", f"boat.dev did not answer: {error}")
        if raw:
            return payload
        try:
            return json.loads(payload or b"{}")
        except ValueError:
            raise ApiError(502, "backend_error", "boat.dev sent an answer that is not JSON")

    def check(self, key):
        """Whether boat.dev accepts this key, before an admin saves it."""
        try:
            self.request("GET", "/sandboxes", query={"limit": 1}, headers={"_key": key}, timeout=20)
        except ApiError as error:
            if error.code == "cloud_unavailable":
                raise ApiError(400, "bad_key", "boat.dev did not accept this key")
            raise
        return True

    @staticmethod
    def failure(status, payload):
        try:
            body = json.loads(payload or b"{}")
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = error.get("code") or body.get("code") or f"http_{status}"
        message = error.get("message") or body.get("message") or f"boat.dev answered {status}"
        if status in (404, 410):
            return ApiError(404, "pc_gone", message)
        if status in (401, 403, 402):
            # Naav's own boat.dev account is the problem, not the person's.
            return ApiError(503, "cloud_unavailable", f"boat.dev refused Naav's account: {message}")
        if status == 429:
            return ApiError(503, "cloud_busy", f"boat.dev is busy: {message}")
        if status == 413:
            return ApiError(413, "file_too_large", message)
        if status == 409:
            return ApiError(409, "not_ready", message)
        if status == 400:
            return ApiError(400, "bad_request", message)
        return ApiError(502, "backend_error", f"boat.dev: {message} ({code})")

    @staticmethod
    def sandbox_id(handle):
        if not is_boat(handle):
            raise ApiError(500, "backend_error", f"{handle} is not a boat.dev PC")
        return handle[len(PREFIX) :]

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
            raise ApiError(502, "backend_error", "boat.dev did not say which PC it made")
        handle = PREFIX + sandbox["id"]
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
                raise ApiError(502, "backend_error", f"the boat.dev PC ended in state {state}")
            if time.monotonic() > deadline:
                raise ApiError(504, "timeout", "the boat.dev PC did not start in time")
            time.sleep(self.poll)

    def info(self, handle):
        sandbox = self.get(handle)
        state = str(sandbox.get("state") or "")
        if state in GONE:
            raise ApiError(404, "pc_gone", "the boat.dev PC was cancelled")
        status = "running" if state in READY | STARTING else "stopped"
        # People see a Naav PC; only admins see where it runs.
        return {"state": status}

    def states(self):
        """Every Naav PC on boat.dev and whether it runs, for reconciliation."""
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
                states[PREFIX + sandbox["id"]] = "Running" if running else "Stopped"
            page = answer.get("pageInfo") or {}
            cursor = page.get("nextCursor")
            if not page.get("hasMore") or not cursor:
                return states
        raise ApiError(502, "backend_error", "boat.dev listed too many pages")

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
                raise ApiError(502, "backend_error", "boat.dev did not start the command")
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
        """The few Raft verbs Naav uses, on boat.dev."""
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
        raise ApiError(400, "bad_request", f"boat.dev PCs cannot {action}")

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
        """boat.dev serves the desktop itself: a private link, like Naav's own."""
        deadline = time.monotonic() + 60
        while True:
            answer = self.request("POST", self.path(handle, "/desktop"), {}, query={"vnc": "1"})
            if isinstance(answer.get("desktopUrl"), str) and answer["desktopUrl"]:
                return answer["desktopUrl"]
            if not answer.get("provisioning") or time.monotonic() > deadline:
                raise ApiError(502, "backend_error", "boat.dev gave no desktop link")
            time.sleep(min(3.0, self.poll * 1.5))

    def desktop(self, handle, port):
        raise ApiError(400, "bad_request", "a boat.dev PC opens its desktop by link")

    def forward(self, handle, remote, port):
        raise ApiError(400, "bad_request", "AI bots run only on Naav's own servers")


MODES = ("auto", "local", "boat")  # where new PCs go; admins choose in the dashboard


class Overflow:
    """Naav's own servers first, boat.dev when they are full or failing.

    `placement()` gives (mode, local limit) at the time of each create:
    "local" keeps every PC on Naav's servers, "boat" puts new PCs on boat.dev,
    "auto" uses boat.dev only when Naav's servers are full (the limit) or failing.
    """

    def __init__(self, local, cloud, *, placement=None, local_count=None, connected=None):
        self.local = local
        self.cloud = cloud
        self.placement = placement or (lambda: ("auto", 0))
        self.local_count = local_count or (lambda: 0)
        self.connected = connected or (lambda: True)

    def pick(self, handle):
        return self.cloud if is_boat(handle) else self.local

    def create(self, *, kind=None, **kwargs):
        mode, limit = self.placement()
        if kind == "bots" or mode == "local" or not self.connected():
            return self.local.create(**kwargs)
        if mode == "boat" or (limit and self.local_count() >= limit):
            return self.cloud.create(**kwargs)
        try:
            return self.local.create(**kwargs)
        except ApiError as error:
            if error.status < 500:
                raise
        return self.cloud.create(**kwargs)

    def __getattr__(self, name):
        return getattr(self.local, name)  # anything else the local backend offers

    def states(self):
        if not self.connected():
            return self.local.states()
        # Both or neither: a missing list would make reconciliation forget PCs.
        return {**self.local.states(), **self.cloud.states()}

    def desktop_url(self, handle):
        return self.cloud.desktop_url(handle) if is_boat(handle) else None

    def info(self, handle):
        return self.pick(handle).info(handle)

    def exec(self, handle, command, **kwargs):
        return self.pick(handle).exec(handle, command, **kwargs)

    def simple(self, *argv, **kwargs):
        handle = next((a for a in argv if is_boat(a)), None)
        return (self.cloud if handle else self.local).simple(*argv, **kwargs)

    def upload(self, handle, local, remote):
        return self.pick(handle).upload(handle, local, remote)

    def download(self, handle, remote, local):
        return self.pick(handle).download(handle, remote, local)

    def forward(self, handle, remote, port):
        return self.pick(handle).forward(handle, remote, port)

    def desktop(self, handle, port):
        return self.pick(handle).desktop(handle, port)


def boat_key(store, config):
    """The key an admin saved in the dashboard, else the server's NAAV_BOAT_KEY."""
    return store.setting("boat_key") or config.get("boat_key") or ""


def placement(store, config):
    """The admin's choice, else the server's settings."""
    mode = store.setting("placement", config.get("boat_mode") or "auto")
    limit = store.setting("local_limit", config.get("local_limit") or 0)
    return (mode if mode in MODES else "auto"), int(limit)
