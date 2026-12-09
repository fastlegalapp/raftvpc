"""Naav Python client for bots and agents. Standard library only.

from naav.client import Naav
naav = Naav("https://naav.example.com", "nv_live_...")
pc = naav.create_pc(cpu=1, memory_gib=2, ttl=3600)
print(naav.run(pc["id"], "uname -a")["stdout"])
naav.delete_pc(pc["id"])
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request


class NaavError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code


class Naav:
    def __init__(self, url=None, api_key=None, timeout=900):
        self.url = (url or os.environ.get("NAAV_URL", "http://127.0.0.1:8080")).rstrip("/")
        self.api_key = api_key or os.environ.get("NAAV_API_KEY")
        self.timeout = timeout

    def request(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {
            "Content-Type": "application/octet-stream" if raw is not None else "application/json"
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                payload = res.read()
                if res.headers.get("Content-Type", "").startswith("application/json"):
                    return json.loads(payload)
                return payload
        except urllib.error.HTTPError as error:
            try:
                detail = json.loads(error.read())["error"]
            except Exception:
                detail = {"code": "http_error", "message": error.reason}
            raise NaavError(error.code, detail["code"], detail["message"]) from None

    # Accounts
    def signup(self, email, password):
        result = self.request("POST", "/v1/auth/signup", {"email": email, "password": password})
        self.api_key = result["apiKey"]
        return result

    def me(self):
        return self.request("GET", "/v1/me")

    # PCs
    def create_pc(self, *, cpu=1, memory_gib=2, ttl=3600, disposable=False, name="bot-pc"):
        body = {
            "cpu": cpu,
            "memoryGiB": memory_gib,
            "ttl": ttl,
            "disposable": disposable,
            "name": name,
        }
        return self.request("POST", "/v1/pcs", body)

    def list_pcs(self):
        return self.request("GET", "/v1/pcs")["pcs"]

    def get_pc(self, pc_id):
        return self.request("GET", f"/v1/pcs/{pc_id}")

    def run(self, pc_id, command, detach=False):
        """command: a shell string ("ls -la | wc -l") or an argv list (["ls", "-la"])."""
        return self.request("POST", f"/v1/pcs/{pc_id}/exec", {"command": command, "detach": detach})

    def job(self, pc_id, job_id):
        return self.request("GET", f"/v1/pcs/{pc_id}/jobs/{job_id}")

    def job_logs(self, pc_id, job_id):
        return self.request("GET", f"/v1/pcs/{pc_id}/jobs/{job_id}/logs")["output"]

    def stop(self, pc_id):
        return self.request("POST", f"/v1/pcs/{pc_id}/stop", {})

    def resume(self, pc_id, ttl=3600):
        return self.request("POST", f"/v1/pcs/{pc_id}/resume", {"ttl": ttl})

    def extend(self, pc_id, ttl=3600):
        return self.request("POST", f"/v1/pcs/{pc_id}/extend", {"ttl": ttl})

    def jobs(self, pc_id):
        return self.request("GET", f"/v1/pcs/{pc_id}/jobs")["jobs"]

    def cancel_job(self, pc_id, job_id):
        return self.request("POST", f"/v1/pcs/{pc_id}/jobs/{job_id}/cancel", {})

    def usage(self, pc_id):
        return self.request("GET", f"/v1/pcs/{pc_id}/usage")

    def desktop_url(self, pc_id):
        """Starts the desktop. The URL needs the cookie a browser gets from the dashboard."""
        return self.url + self.request("POST", f"/v1/pcs/{pc_id}/desktop", {})["url"]

    # Billing
    def billing(self):
        return self.request("GET", "/v1/billing")

    def delete_pc(self, pc_id):
        return self.request("DELETE", f"/v1/pcs/{pc_id}")

    def upload(self, pc_id, path, data):
        query = urllib.parse.urlencode({"path": path})
        return self.request("PUT", f"/v1/pcs/{pc_id}/files?{query}", raw=data)

    def download(self, pc_id, path):
        query = urllib.parse.urlencode({"path": path})
        return self.request("GET", f"/v1/pcs/{pc_id}/files?{query}")
