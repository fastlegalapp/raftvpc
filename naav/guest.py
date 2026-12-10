"""Inside an agent PC: the setup and command runner that Boat-style clients expect.

Agent clients such as OpenMausBot drive a computer with shell commands: they run
as an ordinary desktop user with HOME=/home/user, reach the screen through X with
xdotool, xclip and scrot, and start long work in the background. Raft boxes run
`raft exec` as root in /workspace with the desktop as `developer` on DISPLAY :99,
so Naav installs two small helpers that bridge the gap:

  naav-run  CMD          run a shell script as the desktop user with the expected env
  naav-proc start ID CMD run it in the background as a transient systemd unit
  naav-proc status ID N  JSON: running, exit code and the last N bytes of output

Bootstrapping is idempotent and runs after every create and resume, because
/run and the desktop session do not survive a stop.
"""

import json
import re
import shlex
import time

from .errors import ApiError

BOTS_LOG = "/var/log/naav-bots.log"
BOTS_DONE = "/var/lib/naav-bots.exit"

USER = "developer"
HOME = "/home/user"  # a link to /home/developer; clients assume /home/user
DISPLAY = ":99"
SYNC_LIMIT = 30  # seconds, like Boat: longer work must be detached
TOOLS = {
    "xdotool": "xdotool",
    "xclip": "xclip",
    "scrot": "scrot",
    "convert": "imagemagick",
    "xdg-open": "xdg-utils",
    "pgrep": "procps",
}

NAAV_RUN = f"""#!/bin/bash
# Run one shell script as the desktop user, the way agent clients expect.
uid=$(id -u {USER})
exec runuser -u {USER} -- env -i -C /home/{USER} HOME={HOME} USER={USER} LOGNAME={USER} \\
  SHELL=/bin/bash LANG=C.UTF-8 PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \\
  DISPLAY={DISPLAY} XDG_RUNTIME_DIR=/run/user/$uid \\
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus /bin/bash -c "$1"
"""

NAAV_PROC = r"""#!/usr/bin/python3
# Background commands for agent clients: start ID CMD | status ID TAILBYTES
import base64, json, os, subprocess, sys

ROOT = "/var/lib/naav-proc"


def tail(path, limit):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(max(0, size - limit))
            return handle.read().decode(errors="replace"), size > limit
    except FileNotFoundError:
        return "", False


action, ident = sys.argv[1], sys.argv[2]
if not ident.isdigit():
    sys.exit("bad id")
folder = os.path.join(ROOT, ident)
unit = "naav-proc-" + ident
if action == "start":
    os.makedirs(folder, mode=0o700)
    script = 'naav-run "$1"; echo $? > "$2/exit"'
    subprocess.run(
        ["systemd-run", "--quiet", "--collect", "--unit", unit, "-p", "Type=exec",
         "-p", f"StandardOutput=file:{folder}/out", "-p", f"StandardError=file:{folder}/err",
         "/bin/bash", "-c", script, "naav", sys.argv[3], folder],
        check=True,
    )
    print(ident)
elif action == "status":
    limit = int(sys.argv[3])
    if not os.path.isdir(folder):
        print(json.dumps({"known": False, "running": False, "status": "lost"}))
        sys.exit()
    out, out_cut = tail(folder + "/out", limit)
    err, err_cut = tail(folder + "/err", limit)
    record = {"known": True, "stdout": out, "stderr": err,
              "stdoutTruncated": out_cut, "stderrTruncated": err_cut, "exitCode": None, "signal": None}
    try:
        with open(folder + "/exit") as handle:
            code = int(handle.read().strip())
        record.update(running=False, status="exited", exitCode=code)
        if code > 128:
            record["signal"] = {137: "SIGKILL", 143: "SIGTERM", 130: "SIGINT"}.get(code)
    except (FileNotFoundError, ValueError):
        active = subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0
        record.update(running=active, status="running" if active else "lost")
    print(json.dumps(record))
"""


def bootstrap_script():
    checks = " ".join(f"{binary}:{package}" for binary, package in TOOLS.items())
    return f"""set -eu
id {USER} >/dev/null
[ -e {HOME} ] || ln -s /home/{USER} {HOME}
need=""
for pair in {checks}; do
  command -v "${{pair%%:*}}" >/dev/null 2>&1 || need="$need ${{pair#*:}}"
done
if [ -n "$need" ]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq >/dev/null
  apt-get install -y -qq --no-install-recommends $need >/dev/null
fi
install -d -m 700 -o {USER} -g {USER} /run/user/$(id -u {USER})
install -d -m 755 /var/lib/naav-proc
cat > /usr/local/bin/naav-run <<'NAAV_RUN_EOF'
{NAAV_RUN}NAAV_RUN_EOF
cat > /usr/local/bin/naav-proc <<'NAAV_PROC_EOF'
{NAAV_PROC}NAAV_PROC_EOF
chmod 755 /usr/local/bin/naav-run /usr/local/bin/naav-proc
runuser -u {USER} -- xdg-mime default chromium.desktop x-scheme-handler/http \\
  x-scheme-handler/https text/html >/dev/null 2>&1 || true
systemctl start raft-desktop
for _ in $(seq 50); do DISPLAY={DISPLAY} xdpyinfo >/dev/null 2>&1 && break; sleep 0.2; done
naav-run 'xdotool getdisplaygeometry' >/dev/null
echo naav-ready
"""


BOTS_DIR = "/opt/naav-bots"
BOTS_PORT = 8080  # the bot server's web edge (Caddy) on the guest's network


def hub_script(*, repo, ref, image, host, boat_api, token):
    """Set up the AI bot server inside a PC: its own Docker Compose stack.

    The stack's edge (Caddy) listens on BOTS_PORT and treats only the PC's gateway,
    where Naav's tunnel arrives, as the HTTPS proxy for `host`. The bot server
    itself trusts only its own loopback, so every browser has to pair first.
    """
    q = shlex.quote
    return f"""set -eu
export DEBIAN_FRONTEND=noninteractive
if ! docker compose version >/dev/null 2>&1; then
  apt-get update -qq >/dev/null
  apt-get install -y -qq --no-install-recommends docker-compose >/dev/null
fi
systemctl enable --now docker >/dev/null
if [ ! -d {BOTS_DIR}/.git ]; then
  git clone -q --depth 1 --branch {q(ref)} {q(repo)} {BOTS_DIR}
fi
cd {BOTS_DIR}
gateway=$(ip -4 route show default | awk '{{print $3; exit}}')
umask 077
cat > .env <<NAAV_ENV_EOF
OMB_BASE_IMAGE={image}
OMB_BIND_ADDRESS=0.0.0.0
OMB_HTTP_PORT={BOTS_PORT}
OMB_PUBLIC_URL=https://{host}
OMB_HTTPS_HOST={host}
OMB_TRUSTED_PROXY_CIDRS=$gateway/32
OMB_SERVER_NAME=Naav
NAAV_ENV_EOF
cat > compose.naav.yaml <<'NAAV_COMPOSE_EOF'
services:
  omb:
    environment:
      OMB_BOAT_API: {json.dumps(boat_api)}
      BOX_TOKEN: {json.dumps(token)}
NAAV_COMPOSE_EOF
docker compose -f compose.yaml -f compose.naav.yaml up -d --build --quiet-pull >/dev/null 2>&1 \
  || docker compose -f compose.yaml -f compose.naav.yaml up -d --build
for _ in $(seq 300); do
  curl -sf http://127.0.0.1:{BOTS_PORT}/api/health 2>/dev/null | grep -q openmausbot && echo naav-bots-ready && exit 0
  sleep 2
done
docker compose logs --tail 40 >&2
exit 1
"""


class Guest:
    """Command operations on one PC, through the backend's `raft exec`."""

    def __init__(self, backend):
        self.backend = backend

    def bootstrap(self, handle):
        result = self.backend.exec(handle, ["bash", "-c", bootstrap_script()], timeout=600)
        if result["exitCode"] != 0 or "naav-ready" not in result["stdout"]:
            detail = (result["stderr"] or result["stdout"]).strip()[-400:]
            raise ApiError(502, "bootstrap_failed", f"agent setup failed: {detail}")

    def run(self, handle, command, limit=SYNC_LIMIT):
        """Synchronous command, Boat style: 200 with exit code; SIGTERM after the limit."""
        argv = ["timeout", "-s", "TERM", "-k", "5", str(limit), "naav-run", command]
        result = self.backend.exec(handle, argv, timeout=limit + 30)
        if result["exitCode"] == 124:
            return {**result, "exitCode": 143, "signal": "SIGTERM", "timedOut": True}
        return result

    def start(self, handle, process_id, command):
        result = self.backend.exec(
            handle, ["naav-proc", "start", str(process_id), command], timeout=60
        )
        if result["exitCode"] != 0:
            raise ApiError(
                502, "start_failed", (result["stderr"] or "could not start").strip()[-300:]
            )

    def set_up_bots(self, handle, *, remote=False, poll=10, limit=1800, **settings):
        script = hub_script(**settings)
        if not remote:
            result = self.backend.exec(handle, ["bash", "-c", script], timeout=limit)
            out, err, code = result["stdout"], result["stderr"], result["exitCode"]
        else:
            # Another server's API runs one command for 10 minutes at most: run the setup in
            # the background there and look at it until it is done.
            job = f"({script}) > {BOTS_LOG} 2>&1; echo $? > {BOTS_DONE}"
            start = (
                f"rm -f {BOTS_DONE}; systemctl reset-failed naav-bots-setup 2>/dev/null; "
                f"systemd-run --quiet --collect --unit naav-bots-setup bash -c {shlex.quote(job)}"
            )
            result = self.backend.exec(handle, ["bash", "-c", start], timeout=60)
            if result["exitCode"] != 0:
                detail = (result["stderr"] or result["stdout"]).strip()[-400:]
                raise ApiError(502, "bots_setup_failed", f"AI bots setup did not start: {detail}")
            look = (
                f"cat {BOTS_DONE} 2>/dev/null || echo running; tail -c 2000 {BOTS_LOG} 2>/dev/null"
            )
            deadline = time.monotonic() + limit
            while True:
                result = self.backend.exec(handle, ["bash", "-c", look], timeout=60)
                first, _, out = result["stdout"].partition("\n")
                if first.strip() != "running":
                    code, err = int(first) if first.strip().isdigit() else 1, ""
                    break
                if time.monotonic() > deadline:
                    raise ApiError(504, "bots_setup_failed", "AI bots setup took too long")
                time.sleep(poll)
        if code != 0 or "naav-bots-ready" not in out:
            detail = (err or out).strip()[-400:]
            raise ApiError(502, "bots_setup_failed", f"AI bots setup failed: {detail}")

    def pairing_code(self, handle):
        """A one-time code that signs one browser in to the PC's bot server."""
        command = f"cd {BOTS_DIR} && docker compose exec -T omb openmausbot pair --label Naav"
        result = self.backend.exec(handle, ["bash", "-c", command], timeout=120)
        found = re.search(r"code=([A-Z0-9-]{6,40})", result["stdout"])
        if result["exitCode"] != 0 or not found:
            detail = (result["stderr"] or result["stdout"]).strip()[-300:]
            raise ApiError(502, "bots_unavailable", f"the AI bots are not answering yet: {detail}")
        return found.group(1)

    def status(self, handle, process_id, tail_bytes):
        result = self.backend.exec(
            handle, ["naav-proc", "status", str(process_id), str(tail_bytes)], timeout=60
        )
        try:
            return json.loads(result["stdout"])
        except ValueError:
            raise ApiError(502, "status_failed", (result["stderr"] or "no status").strip()[-300:])
