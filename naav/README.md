# Naav — cloud Linux PCs for people and bots

Naav (नाव, "boat") is a multi-user service on top of Raft. People sign up, get
credit and API keys, and create Linux PCs from the web dashboard or from their
bots through a JSON REST API. Raft does the real work on your hosts: every PC
operation is one `raft --json` call.

```
browser / bot ──HTTPS──> Naav ──raft --json──SSH──> Incus host(s) ──> PCs (VMs)
                          ├─ accounts, email verification, password reset
                          ├─ API keys, quotas, rate limits
                          ├─ per-minute billing, Razorpay top-ups
                          ├─ browser desktop proxy (noVNC over a raft tunnel)
                          └─ admin panel and audit log
```

Standard library Python only, like the Raft CLI.

## What it has

| Area | Features |
| --- | --- |
| Accounts | signup, login, 7-day sessions, email verification, forgot/reset password, change password, sign out |
| Bots | API keys (`nv_live_…`), REST API, Python SDK (`naav/client.py`), Telegram bot example |
| PCs | create (CPU, RAM, lifetime, keep/throwaway disk), stop, start, extend, delete, live state |
| Inside a PC | run commands, background jobs with logs and cancel, upload/download files, usage counters |
| Desktop | one click opens the PC's graphical desktop (noVNC) through a signed-in proxy |
| Billing | prepaid credit, charged per minute while running, welcome credit, Razorpay (UPI/cards), out-of-credit stop with email |
| Admin | stats, users (add credit, disable), all PCs (delete), audit log; the first account is admin |
| Safety | PBKDF2 passwords, hashed keys, per-user isolation, quotas, rate limits, login throttling, VMs by default |
| Pages | landing page with live prices `/`, dashboard `/app`, API docs `/docs` |

## Run it

1. Set up Raft and at least one host: see [the setup guide](../docs/operations.mdx).
   For strangers use a KVM host with a pinned `vmImage`, because Naav creates
   VMs (`NAAV_VM=1`). Raft containers share the host kernel and suit trusted users only.
   The browser desktop needs an image built with the noVNC service.
2. Start Naav on the machine that has Raft's SSH access:

```bash
NAAV_LOCATION=lab NAAV_PUBLIC_URL=https://naav.example.com python3 -m naav
```

3. Open the dashboard and create the first account. **It becomes the admin.**
4. Put Caddy or nginx with HTTPS in front, with `NAAV_TRUST_PROXY=1`. Naav serves
   plain HTTP on localhost. WebSocket upgrade must pass through for the desktop.

Demo without any host (simulated PCs and payments):

```bash
NAAV_BACKEND=mock python3 -m naav
```

Tests:

```bash
python3 -m unittest naav.test_server
```

### Caddy example

```
naav.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

## Payments (Razorpay)

```bash
NAAV_PAYMENTS=razorpay \
NAAV_RAZORPAY_KEY_ID=rzp_live_... \
NAAV_RAZORPAY_KEY_SECRET=... \
NAAV_RAZORPAY_WEBHOOK_SECRET=... \
python3 -m naav
```

In the Razorpay dashboard add a webhook to `https://YOUR_HOST/v1/billing/webhook`
for `order.paid`. Credit is added once per order, whether the checkout callback or
the webhook arrives first. Without a provider (`NAAV_PAYMENTS=none`) the admin adds
credit by hand. `NAAV_BILLING=0` turns billing off entirely.

## Email

Set `NAAV_SMTP_HOST`, `NAAV_SMTP_PORT`, `NAAV_SMTP_USER`, `NAAV_SMTP_PASSWORD` and
`NAAV_SMTP_FROM`. With SMTP set, new users must confirm their email before creating
PCs (`NAAV_REQUIRE_VERIFY`). Without SMTP, emails are written to the server log.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAAV_HOST` / `NAAV_PORT` | `127.0.0.1` / `8080` | listen address |
| `NAAV_PUBLIC_URL` | `http://127.0.0.1:8080` | used in email links |
| `NAAV_DB` | `naav/naav.db` | SQLite database |
| `NAAV_BACKEND` | `raft` | `raft` or `mock` |
| `NAAV_RAFT` | `python3 raft.py` from this repo | command that runs the Raft CLI |
| `NAAV_LOCATION` | Raft default | Raft location for new PCs |
| `NAAV_VM` | `1` | VMs (`raft new --vm`); `0` = containers, trusted users only |
| `NAAV_SIGNUP` | `1` | `0` closes signup |
| `NAAV_REQUIRE_VERIFY` | `1` when SMTP is set | email confirmation before creating PCs |
| `NAAV_MAX_PCS` / `NAAV_MAX_CPU` / `NAAV_MAX_MEMORY_GIB` / `NAAV_MAX_TTL` | `3` / `2` / `4` / `86400` | per-user limits |
| `NAAV_EXEC_TIMEOUT` | `300` | seconds for a synchronous command |
| `NAAV_MAX_UPLOAD` | 50 MiB | upload limit |
| `NAAV_RATE_PER_MINUTE` / `NAAV_LOGIN_PER_MINUTE` | `120` / `10` | API and login throttles |
| `NAAV_TRUST_PROXY` | `0` | read the client IP from `X-Forwarded-For` |
| `NAAV_BILLING` | `1` | per-minute billing |
| `NAAV_CURRENCY` | `INR` | currency |
| `NAAV_PRICE_CPU_HOUR` / `NAAV_PRICE_GIB_HOUR` | `1.0` / `0.5` | price per running hour |
| `NAAV_SIGNUP_CREDIT` / `NAAV_MIN_TOPUP` | `20` / `100` | welcome credit, smallest top-up |
| `NAAV_PAYMENTS` | `none` (`fake` with mock) | `razorpay`, `fake` or `none` |
| `NAAV_METER_SECONDS` / `NAAV_RECONCILE_SECONDS` | `60` / `300` | billing tick, sync with `raft list` |
| `NAAV_DESKTOP_IDLE` | `1800` | close idle desktops after this many seconds |
| `NAAV_DESKTOP_PORT_MIN` / `_MAX` | `47000` / `47999` | local ports for desktop tunnels |

## API

Full reference at `/docs` on a running server. Send `Authorization: Bearer nv_live_...`.

```bash
curl -s -X POST $NAAV/v1/pcs -H "Authorization: Bearer $KEY" \
  -d '{"name":"agent","cpu":1,"memoryGiB":2,"ttl":3600}'
```

```bash
curl -s -X POST $NAAV/v1/pcs/pc_xxx/exec -H "Authorization: Bearer $KEY" \
  -d '{"command":"python3 --version"}'
```

```python
from naav.client import Naav

naav = Naav("https://naav.example.com", "nv_live_...")
pc = naav.create_pc(cpu=1, memory_gib=2, ttl=3600)
print(naav.run(pc["id"], "uname -a")["stdout"])
naav.delete_pc(pc["id"])
```

Telegram: [`examples/telegram_bot.py`](examples/telegram_bot.py) gives each
allowed chat its own PC (`/new`, `/run ls`, `/stop`, `/delete`).

## How it fits Raft

- PCs are Raft boxes with a note naming the Naav user and PC.
- Lifetime is Raft's TTL. Raft's host timer stops the PC at the deadline; Naav stops
  charging at the same moment and syncs with `raft list` every few minutes.
- The desktop is `raft desktop --backend novnc`, a tunnel on Naav's 127.0.0.1,
  reached only through Naav's proxy with a per-PC cookie.

## Production checklist

- HTTPS in front, `NAAV_TRUST_PROXY=1`, Naav bound to 127.0.0.1.
- VMs for anyone you do not fully trust.
- Review Raft's network policy (`deploy/raft-network.sh`): expect mining and spam attempts.
- Back up `naav.db`. Passwords and keys are stored only as hashes.
- Run [`naav.service`](naav.service) under a dedicated user that owns Raft's SSH key.
- One Naav process only: metering runs inside it.
