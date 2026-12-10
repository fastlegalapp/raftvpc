# Naav — cloud Linux PCs for people and bots

Naav (नाव, "boat") is a multi-user service on top of Raft. People sign up, get
credit and API keys, and create Linux PCs from the web dashboard or from their
bots through a JSON REST API. Raft does the real work on your hosts: every PC
operation is one `raft --json` call.

```
browser / bot ──HTTPS──> Naav ──raft --json──SSH──> Incus host(s) ──> PCs (VMs)
                          ├─ accounts, email verification, password reset
                          ├─ API keys, quotas, rate limits
                          ├─ per-minute billing in USD, Stripe (or Razorpay) top-ups
                          ├─ browser desktop proxy (noVNC over a raft tunnel)
                          ├─ Boat-compatible API for OpenMausBot (/api/v1)
                          ├─ PCs with AI bots (OpenMausBot server at <name>.<bots domain>)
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
| Desktop | one click opens the PC's graphical desktop (noVNC) through Naav's proxy, with an expiring private link |
| AI bots | a PC that runs its own bot app (our OpenMausBot fork) in the browser, each bot with its own cloud computer |
| OpenMausBot | bots get a full computer (desktop, mouse/keyboard, screenshots, terminal, files, browser) through a Boat-compatible API |
| Billing | prepaid USD credit, charged per minute while running, welcome credit, Stripe Checkout (or Razorpay), out-of-credit stop with email |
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

## AI bots (PC with bots)

A user can create a **PC with AI bots**: Naav creates a PC, runs the bot server
from [our OpenMausBot fork](https://github.com/fastlegalapp/OpenMausBot) on it
with Docker Compose, and serves it at its own address,
`https://<random name>.<bots domain>`. The bots' own cloud computers are more
Naav PCs on the same account (through the Boat-compatible API below, with a key
Naav makes for that PC and deletes with it). Users sign in to their own AI
provider (Claude, ChatGPT, Grok and others) inside the bot app; Naav does not
pay for AI.

"Open AI bots" in the dashboard asks the bot server for a one-time pairing code
and opens `https://<name>.<bots domain>/pair#code=…`. The bot app signs that
browser in; any other visitor of the address has to pair, so the address alone
is not access.

### Bot app on the Naav server (optional)

By default each person's bot app runs in their own PC: signing in opens it,
starting their bots PC or making one first (2 CPU, 4 GiB). With
`NAAV_BOTS_HUB=server` instead, each person's bot app runs on the
Naav server itself, not in a PC, so signing in opens it at once (from the home
page's Sign in, the sign-in form, or "Open Naav" in the dashboard). Nothing is
made until then: the first sign-in starts that person's bot app (a few minutes
the very first time, while the image builds), and later ones open it straight
away. **A PC is made only when a bot needs a computer**: the bot app asks Naav's
Boat-compatible API with the key "Naav bots", and those PCs are billed like any
other. The bot app itself is not billed.

Each bot app is a Docker Compose stack (`naavhub-<id>`) bound to `127.0.0.1` at
a port from `NAAV_HUB_PORT_BASE` (default 9400) up; its settings live in
`NAAV_HUB_DIR` (default `naav/hubs/`, readable by the Naav user only) and its data
in the stack's own Docker volume. Disabling an account stops its bot app and
keeps the data.

Needs on the Naav server: Docker with the Compose plugin and git, usable by
Naav's user (`usermod -aG docker naav`; `naav.service` already points
`NAAV_HUB_DIR` at `/var/lib/naav/hubs`), and memory for the bot apps (plan on about 0.5–1 GB each while
running).

Setup:

1. Wildcard DNS: `*.bots.example.com` → the Naav machine.
2. HTTPS for every name, with Caddy's on-demand TLS (Naav answers Caddy's
   `ask` only for names it serves):

```
{
    on_demand_tls {
        ask http://127.0.0.1:8080/v1/tls/allowed
    }
}
naav.example.com {
    reverse_proxy 127.0.0.1:8080
}
*.bots.example.com {
    tls {
        on_demand
    }
    reverse_proxy 127.0.0.1:8080
}
```

3. Start Naav with `NAAV_BOTS_DOMAIN=bots.example.com` (and `NAAV_TRUST_PROXY=1`).

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAAV_BOTS_DOMAIN` | empty (feature off) | parent domain of the bot addresses |
| `NAAV_BOTS_REPO` / `NAAV_BOTS_REF` | our fork / `main` | source of the bot server's Compose files |
| `NAAV_BOTS_HUB` | `pc` | where each person's bot app runs: `pc` (their own PC) or `server` |
| `NAAV_HUB_DIR` / `NAAV_HUB_PORT_BASE` | `naav/hubs` / `9400` | bot app settings folder and first port |
| `NAAV_BOTS_IMAGE` | `ghcr.io/milind-soni/openmausbot:latest` | base image of the bot server |

The PC needs internet access for the first setup (image pull, engine install);
it takes a few minutes, and the PC reads `creating` until the bot server
answers. Under the hood the PC's Caddy treats only its gateway (where Naav's
tunnel arrives) as the HTTPS proxy. The upstream image includes OpenMausBot's
`enterprise/` folder, whose features need a licence to run in production and a
partner agreement to host for others; build and point `NAAV_BOTS_IMAGE` at an
image of the fork without `enterprise/` before offering this to customers.

## OpenMausBot

[OpenMausBot](https://github.com/milind-soni/OpenMausBot) gives each bot a "cloud
computer" through the Boat v1 API. Naav answers that API at `/api/v1`, so a bot's
computer becomes a Naav PC: the person can watch it, take over its desktop from the
dashboard, and pays for it per minute like any PC.

1. In the Naav dashboard open **OpenMausBot** and create a key.
2. With our fork (Naav is its default provider, set in `shared/naav.ts`), just
   paste the key in **Settings → AI → Other services**. With upstream
   OpenMausBot, start it with:

```bash
OMB_BOAT_API=https://naav.example.com/api/v1
BOX_TOKEN=nv_live_...
```

   and paste the key in the same place.

What Naav does for it:

| OpenMausBot needs | Naav |
| --- | --- |
| create, name, sleep, wake, delete a computer | an agent PC (2 CPU, 4 GiB by default); sleep = stop, disk kept |
| run commands (30 s limit, longer ones in the background) | as the desktop user `developer`, `HOME=/home/user`, `DISPLAY=:99` |
| screenshots, mouse, keyboard, clipboard, open links | `scrot`, `xdotool`, `xclip`, `xdg-open` with Chromium, installed on first boot |
| take-over link | a private noVNC link that works without logging in, for 12 hours |
| copy files in and out | one-time HTTPS links under `/api/v1/transfer/` |
| billing errors | `402` with a link to the billing page |

Notes:

- **Use HTTPS.** OpenMausBot only follows file links over https (plain http works only on localhost).
- The guest setup (`naav/guest.py`) runs after every create and wake. It installs
  missing tools with apt, so images built from `images/incus/build.sh` (which now
  include them) start faster, and guests without internet need that image.
- Bots must stay within the account's limits: number of PCs, CPU, memory and run time.

### Desktop and phone apps

The fork (branch `claude/intelligent-knuth-ufl17i` of `fastlegalapp/OpenMausBot`) is
branded Naav: app name, icons, installer files named `Naav-…` and updates from the fork's GitHub releases.

| App | How to build it |
| --- | --- |
| Windows | GitHub → Actions → **Package Windows** → Run workflow on the branch; download the `windows-installer` artifact. Unsigned, so Windows SmartScreen warns until it is signed. |
| Linux | Actions → **Package Linux** (AppImage, deb, rpm). |
| Mac | On a Mac: `pnpm install && pnpm package:mac`. To open without warnings it must be signed and notarized with an Apple Developer ID ($99/year); `release.yml` does that once the `MAC_CERT_*` and `APPLE_API_*` secrets are set. |
| iPhone and Android | No native app in the repo. The web app installs from the browser (**Add to Home Screen**, see the fork's `docs/phone-web-app.md`). A store app needs a wrapper (Capacitor or a Trusted Web Activity) and store accounts: Google Play $25 once, Apple $99/year plus a Mac with Xcode. |

Updates reach installed apps only when the fork publishes GitHub releases that
people can download (a public repository, or a separate public releases repository).

## Extra PCs from boat.dev

When Naav's own servers are full, Naav can make the PC on [boat.dev](https://boat.dev)
with Naav's own boat.dev account. People still see a Naav PC: same dashboard, API,
billing and desktop button. Only admins see where each PC runs (**Admin → All PCs → Runs on**).

1. Make a boat.dev API key (`boat api-key create naav`) and paste it in
   **Admin → boat.dev API key → Check and save**. Naav checks it with boat.dev, keeps it
   in its database and shows only its last four characters. (Or set `NAAV_BOAT_KEY` on
   the server; a key saved in the dashboard wins. Never commit a key.)
2. In **Admin → Where new PCs run** pick:

| Source | New PCs go to |
| --- | --- |
| Auto (default) | Naav's servers; boat.dev when they hold "Naav servers full at" PCs, or when Raft fails to make one |
| Naav's servers only | Naav's servers, as before |
| boat.dev only | boat.dev |

Notes:

- PCs with AI bots always run on Naav's servers (their bot app needs Naav's tunnel).
- Sizes map to boat.dev machines: up to 2 CPU / 4 GiB is `small`, 4 / 8 `default`,
  8 / 16 `large` (boat.dev $100 plan), 16 / 32 `xlarge` (boat.dev $250 plan).
- The desktop of a boat.dev PC opens through boat.dev's own private link.
- Throwaway PCs are deleted on boat.dev when they stop, as on Raft.
- Naav pays boat.dev for these hours (about $0.018 an hour for `small` in boat.dev's
  price list), and charges the person its own price.

## PCs from your other servers

If Raft runs on more servers, install Naav on each of them too (same steps as above).
Every Naav answers the Boat-style API at `/api/v1`, so this Naav can make PCs there:

1. On the other server, sign up (the first account is its admin), give that account
   credit or a plan (**Admin → Add credit / Set plan**) and a high enough PC limit,
   and copy its API key (**API keys**).
2. Here, in **Admin → Other servers**, enter a name, the server's URL
   (`https://pc2.naavbot.com`) and that key, then **Check and add**. Naav checks the
   key first, keeps it in its database and shows only its last four characters.
3. In **Where new PCs run** pick **Auto** (this server first, then the other servers
   in the order you added them, then boat.dev), or one place only. **This server full
   at** sets when Auto moves on.

People see an ordinary Naav PC; the desktop link opens on the server that runs it.
**Turn off** stops new PCs going to a server; **Remove** works once no PCs run there.
PCs with AI bots go to this server or the other servers, never to boat.dev yet. Their
bot app is reached at its usual address here (`https://<name>.<bots domain>`): this
Naav relays it through the other server's `/api/v1/sandboxes/{id}/web`, which takes
only its owner's key. The other server needs this same Naav version; it needs no bots
domain of its own. The PC and its bots stay on that server for good: stopping and
starting it keeps everything.

## Payments

Prices are in US dollars by default (`NAAV_CURRENCY=USD`): $0.03 per CPU hour and
$0.01 per GiB hour, $1 welcome credit, $5 smallest top-up.

### Stripe

```bash
NAAV_PAYMENTS=stripe \
NAAV_STRIPE_SECRET_KEY=sk_live_... \
NAAV_STRIPE_WEBHOOK_SECRET=whsec_... \
python3 -m naav
```

People pay on Stripe Checkout and return to the dashboard. In Stripe add a webhook
to `https://YOUR_HOST/v1/billing/webhook` for `checkout.session.completed`.

### Dodo Payments

```bash
NAAV_PAYMENTS=dodo \
NAAV_DODO_API_KEY=... \
NAAV_DODO_WEBHOOK_SECRET=whsec_... \
NAAV_DODO_PRODUCT_ID=pdt_... \
python3 -m naav
```

In the Dodo dashboard:

1. Create a one-time product in USD with **Pay What You Want** pricing (minimum $0)
   and put its id in `NAAV_DODO_PRODUCT_ID`. Naav sends the top-up amount with each checkout.
2. Add a webhook to `https://YOUR_HOST/v1/billing/webhook` for `payment.succeeded`
   and put its signing secret in `NAAV_DODO_WEBHOOK_SECRET`.
3. `NAAV_DODO_MODE=test` uses the test environment (`test.dodopayments.com`).

Credit is added only when Dodo reports the payment as `succeeded` for at least the
amount asked, and only for the order it was made for.

### Monthly plans

| Plan | Price | Computer-hours a month | PCs | Biggest PC |
| --- | --- | --- | --- | --- |
| Starter | $15 (about $0.50 a day) | 100 (about 3.3 a day) | 3 | 2 CPU / 4 GiB |
| Pro | $49 (about $1.63 a day) | 300 (about 10 a day) | 6 | 4 CPU / 8 GiB |
| Max | $99 (about $3.30 a day) | 800 (about 26.7 a day) | 12 | 8 CPU / 16 GiB |

A computer-hour is one hour of a 2 CPU / 4 GiB PC: 1 CPU / 2 GiB counts half, 4 CPU / 8 GiB
counts two (`weight` in `naav/plans.py`). Allowances reset on the 1st of each month (UTC).
Past the allowance each computer-hour costs `NAAV_EXTRA_HOUR` ($0.05) from the credit
balance. People without a plan pay as they go from credit, as before.

Plans are sold as Dodo subscriptions. In Dodo create three **subscription** products, monthly,
in USD, at $15, $49 and $99, and set:

```bash
NAAV_DODO_PLAN_STARTER=pdt_...
NAAV_DODO_PLAN_PRO=pdt_...
NAAV_DODO_PLAN_MAX=pdt_...
```

and add the `subscription.active`, `subscription.renewed`, `subscription.cancelled`,
`subscription.expired`, `subscription.failed` and `subscription.on_hold` events to the
webhook. The plan comes from the product bought; a renewal extends it to the next billing
date (plus 3 days' grace), and an expired or failed subscription ends it. A plan without
its product id shows as not on sale. The admin page can also give a plan for some days
("Set plan"), without payment. To change plans, the subscription is cancelled first.

Plans promise no storage: Naav does not limit each user's disk, which comes from Raft's
shared pool.

### Razorpay (India)

```bash
NAAV_PAYMENTS=razorpay \
NAAV_RAZORPAY_KEY_ID=rzp_live_... \
NAAV_RAZORPAY_KEY_SECRET=... \
NAAV_RAZORPAY_WEBHOOK_SECRET=... \
python3 -m naav
```

In the Razorpay dashboard add a webhook to `https://YOUR_HOST/v1/billing/webhook`
for `order.paid`. With either provider, credit is added once per order, whether the
return from checkout or the webhook arrives first. Without a provider (`NAAV_PAYMENTS=none`) the admin adds
credit by hand. `NAAV_BILLING=0` turns billing off entirely.

## Email

Two ways to send email; ZeptoMail is used when its token is set.

- **ZeptoMail:** `NAAV_ZEPTOMAIL_TOKEN` (the "Send Mail token" from your Mail Agent,
  without the `Zoho-enczapikey` prefix) and `NAAV_MAIL_FROM`, for example
  `Naav <no-reply@naavbot.com>`, on a domain verified in ZeptoMail.
  `NAAV_ZEPTOMAIL_URL` defaults to the India data centre
  (`https://api.zeptomail.in/v1.1/email`); use your account's host if it is elsewhere.
- **SMTP:** `NAAV_SMTP_HOST`, `NAAV_SMTP_PORT`, `NAAV_SMTP_USER`, `NAAV_SMTP_PASSWORD`.

With either set, new users must confirm their email before creating PCs
(`NAAV_REQUIRE_VERIFY`). With neither, emails are written to the server log.

## WhatsApp alerts (Whatomate)

Naav can message the admin on WhatsApp about signups, payments, PCs stopped for lack
of credit and failed setups. In Whatomate approve a template with one body
variable, for example `Naav: {{1}}`, create an API key, then set:

| Variable | Meaning |
| --- | --- |
| `NAAV_WHATOMATE_URL` | your Whatomate address, e.g. `https://wa.example.com` |
| `NAAV_WHATOMATE_KEY` | API key (`whm_...`) |
| `NAAV_WHATOMATE_TEMPLATE` | template name |
| `NAAV_ADMIN_WHATSAPP` | admin number with country code, e.g. `+919876543210` |

Alerts are off unless all four are set.

## Admin account

Create the first admin (or make an existing user admin and reset their password) on
the server:

```bash
python3 -m naav admin you@example.com
```

It asks for the password, or reads `NAAV_ADMIN_PASSWORD`. Use the same `NAAV_DB` as
the running server. The admin page in the dashboard adds credit to any account.

## Example: naavbot.com

```bash
export NAAV_PUBLIC_URL=https://naavbot.com NAAV_TRUST_PROXY=1
export NAAV_PAYMENTS=dodo NAAV_DODO_API_KEY=... NAAV_DODO_WEBHOOK_SECRET=whsec_... NAAV_DODO_PRODUCT_ID=pdt_...
export NAAV_ZEPTOMAIL_TOKEN=... NAAV_MAIL_FROM='Naav <no-reply@naavbot.com>'
export NAAV_WHATOMATE_URL=https://... NAAV_WHATOMATE_KEY=whm_... NAAV_WHATOMATE_TEMPLATE=naav_alert NAAV_ADMIN_WHATSAPP=+91...
export NAAV_BOTS_DOMAIN=bots.naavbot.com   # optional: PCs with AI bots
python3 -m naav admin admin@naavbot.com  # once
python3 -m naav
```

DNS: `naavbot.com` and, for AI bots, `*.bots.naavbot.com` point at the
server. Keep keys in an environment file readable only by the service user, not in git.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAAV_HOST` / `NAAV_PORT` | `127.0.0.1` / `8080` | listen address |
| `NAAV_PUBLIC_URL` | `http://127.0.0.1:8080` | used in email, payment, desktop and file links |
| `NAAV_DB` | `naav/naav.db` | SQLite database |
| `NAAV_BACKEND` | `raft` | `raft` or `mock` |
| `NAAV_RAFT` | `python3 raft.py` from this repo | command that runs the Raft CLI |
| `NAAV_LOCATION` | Raft default | Raft location for new PCs |
| `NAAV_VM` | `1` | VMs (`raft new --vm`); `0` = containers, trusted users only |
| `NAAV_SIGNUP` | `1` | `0` closes signup |
| `NAAV_REQUIRE_VERIFY` | `1` when SMTP or ZeptoMail is set | email confirmation before creating PCs |
| `NAAV_MAX_PCS` / `NAAV_MAX_CPU` / `NAAV_MAX_MEMORY_GIB` / `NAAV_MAX_TTL` | `3` / `2` / `4` / `86400` | per-user limits |
| `NAAV_EXEC_TIMEOUT` | `300` | seconds for a synchronous command |
| `NAAV_MAX_UPLOAD` | 50 MiB | upload limit |
| `NAAV_RATE_PER_MINUTE` / `NAAV_LOGIN_PER_MINUTE` | `120` / `10` | API and login throttles |
| `NAAV_TRUST_PROXY` | `0` | read the client IP from `X-Forwarded-For` |
| `NAAV_BILLING` | `1` | per-minute billing |
| `NAAV_CURRENCY` | `USD` | currency |
| `NAAV_PRICE_CPU_HOUR` / `NAAV_PRICE_GIB_HOUR` | `0.03` / `0.01` | price per running hour |
| `NAAV_SIGNUP_CREDIT` / `NAAV_MIN_TOPUP` | `1` / `5` | welcome credit, smallest top-up |
| `NAAV_BOAT_KEY` | boat.dev API key for extra PCs, if not saved under Admin (empty: off) |
| `NAAV_BOAT_API` | boat.dev API base, default `https://boat.dev/api/v1` |
| `NAAV_BOAT_MODE` | starting choice: `auto`, `local` or `boat` (admins change it in the dashboard) |
| `NAAV_LOCAL_LIMIT` | Naav's servers count as full at this many PCs (0: never) |
| `NAAV_EXTRA_HOUR` | `0.05` | price of a computer-hour past a plan's allowance |
| `NAAV_DODO_PLAN_STARTER` / `_PRO` / `_MAX` | – | Dodo subscription products for the monthly plans |
| `NAAV_PAYMENTS` | `none` (`fake` with mock) | `stripe`, `razorpay`, `dodo`, `fake` or `none` |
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
  reached only through Naav's proxy at `/d/<random token>/`. Links expire after 12
  hours and when the PC stops.

## Production checklist

- HTTPS in front, `NAAV_TRUST_PROXY=1`, Naav bound to 127.0.0.1.
- VMs for anyone you do not fully trust.
- Review Raft's network policy (`deploy/raft-network.sh`): expect mining and spam attempts.
- Back up `naav.db`. Passwords and keys are stored only as hashes.
- Run [`naav.service`](naav.service) under a dedicated user that owns Raft's SSH key.
- One Naav process only: metering runs inside it.
