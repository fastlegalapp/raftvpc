# Naav — cloud Linux PCs for people and bots

Naav (नाव, "boat") is a multi-user service on top of Raft. People sign up, get an
API key, and create Linux PCs from a web dashboard or from their bots through a
JSON REST API. Raft still does the real work on your hosts: every PC operation is
one `raft --json` call.

```
user / bot ──HTTPS──> Naav (accounts, API keys, quotas, ownership)
                        └── raft --json ──SSH──> Incus host(s) ──> PCs (VMs)
```

## Run it

1. Set up Raft and at least one host first: see [the setup guide](../docs/operations.mdx).
   For strangers, use a KVM host with a pinned `vmImage`, because Naav creates
   VMs by default (`NAAV_VM=1`). Raft containers share the host kernel and are
   only for trusted users.
2. Start Naav on the controller machine (the one with Raft's SSH access):

```bash
NAAV_LOCATION=lab python3 naav/server.py
```

3. Open `http://127.0.0.1:8080`, create an account. **The first account becomes admin.**
4. Put it behind HTTPS (Caddy or nginx) before anyone else uses it. Naav itself
   serves plain HTTP on localhost.

Try it without any host:

```bash
NAAV_BACKEND=mock python3 naav/server.py
```

Tests:

```bash
python3 -m unittest naav/test_server.py
```

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAAV_HOST` / `NAAV_PORT` | `127.0.0.1` / `8080` | listen address |
| `NAAV_DB` | `naav/naav.db` | SQLite file for users, keys, PCs |
| `NAAV_BACKEND` | `raft` | `raft`, or `mock` for development |
| `NAAV_RAFT` | `python3 raft.py` from this repo | command that runs the Raft CLI |
| `NAAV_LOCATION` | Raft default | Raft location for new PCs |
| `NAAV_VM` | `1` | create VMs (`raft new --vm`); `0` = containers, trusted users only |
| `NAAV_SIGNUP` | `1` | `0` closes public signup |
| `NAAV_MAX_PCS` | `3` | PCs per user |
| `NAAV_MAX_CPU` / `NAAV_MAX_MEMORY_GIB` | `2` / `4` | size limit per PC |
| `NAAV_MAX_TTL` | `86400` | longest lifetime in seconds |
| `NAAV_EXEC_TIMEOUT` | `300` | seconds for a synchronous command; use `detach` for longer |
| `NAAV_MAX_UPLOAD` | `52428800` | upload limit in bytes |
| `NAAV_RATE_PER_MINUTE` | `120` | API requests per user per minute |

## API

Send `Authorization: Bearer nv_live_...` on every call except signup and login.

| Method | Path | Body / notes |
| --- | --- | --- |
| POST | `/v1/auth/signup` | `{"email","password"}` → user + first API key |
| POST | `/v1/auth/login` | `{"email","password"}` → 7-day session token |
| GET | `/v1/me` | account and limits |
| GET / POST | `/v1/keys` | list keys / `{"name"}` new key for a bot |
| DELETE | `/v1/keys/{id}` | revoke a key |
| GET / POST | `/v1/pcs` | list / create `{"name","cpu","memoryGiB","ttl","disposable"}` |
| GET / DELETE | `/v1/pcs/{id}` | details / delete with its disk |
| POST | `/v1/pcs/{id}/exec` | `{"command": "ls -la"}` or `["ls","-la"]`, optional `"detach": true` |
| POST | `/v1/pcs/{id}/stop` | stop, keep disk (throwaway PCs are deleted) |
| POST | `/v1/pcs/{id}/resume` / `extend` | `{"ttl": 3600}` |
| GET | `/v1/pcs/{id}/usage` | CPU, memory and disk counters |
| GET | `/v1/pcs/{id}/jobs/{job}` (`/logs`) | background job status / output |
| POST | `/v1/pcs/{id}/jobs/{job}/cancel` | stop a background job |
| PUT / GET | `/v1/pcs/{id}/files?path=/workspace/x` | upload raw body / download |

```bash
curl -s -X POST $NAAV/v1/pcs -H "Authorization: Bearer $KEY" \
  -d '{"name":"agent","cpu":1,"memoryGiB":2,"ttl":3600}'
```

```bash
curl -s -X POST $NAAV/v1/pcs/pc_xxx/exec -H "Authorization: Bearer $KEY" \
  -d '{"command":"python3 --version"}'
```

Errors are `{"error": {"code", "message"}}`. A PC Raft already deleted
(expired throwaway PC) answers `410 pc_gone`.

## Bots

Python (`naav/client.py`, standard library only):

```python
from naav.client import Naav
naav = Naav("https://naav.example.com", "nv_live_...")
pc = naav.create_pc(cpu=1, memory_gib=2, ttl=3600)
print(naav.run(pc["id"], "uname -a")["stdout"])
naav.delete_pc(pc["id"])
```

Telegram bot: [`examples/telegram_bot.py`](examples/telegram_bot.py) gives each
allowed chat its own PC (`/new`, `/run ls`, `/stop`, `/delete`).

## Production checklist

- HTTPS in front, and `NAAV_HOST=127.0.0.1` so only the proxy reaches Naav.
- VMs (`NAAV_VM=1`) for anyone you do not fully trust.
- Raft host network policy (`deploy/raft-network.sh`) decides what PCs can reach.
  Review it before a public launch: people will try mining and spam.
- Back up `naav.db`. Keys and passwords are stored only as hashes.
- Run with [`naav.service`](naav.service) under a dedicated user that owns Raft's SSH key.

Not built yet: billing, email verification, password reset, browser desktop
(Raft has `raft desktop`, but it needs a public tunnel per user).
