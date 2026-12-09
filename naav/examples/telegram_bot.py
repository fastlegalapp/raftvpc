"""Telegram bot that gives a chat its own Naav Linux PC. Standard library only.

    export TELEGRAM_TOKEN=123:abc            # from @BotFather
    export NAAV_URL=https://naav.example.com
    export NAAV_API_KEY=nv_live_...
    export ALLOWED_CHATS=11111,22222         # chat IDs allowed to use the bot
    python3 naav/examples/telegram_bot.py

Commands: /new, /run <shell command>, /stop, /start_pc, /delete, /status
Every PC counts against the API key owner's quota, so keep ALLOWED_CHATS short.
"""

import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from naav.client import Naav, NaavError  # noqa: E402

TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED = {c.strip() for c in os.environ.get("ALLOWED_CHATS", "").split(",") if c.strip()}
STATE = os.environ.get("BOT_STATE", "telegram_pcs.json")
naav = Naav()


def telegram(method, **params):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=70) as res:
        return json.loads(res.read())["result"]


def load():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(pcs):
    with open(STATE, "w") as f:
        json.dump(pcs, f)


def handle(chat, text, pcs):
    command, _, arg = text.partition(" ")
    pc = pcs.get(chat)
    if command == "/new":
        if pc:
            return f"You already have {pc}. /delete it first."
        made = naav.create_pc(cpu=1, memory_gib=2, ttl=3600, name=f"tg-{chat}")
        pcs[chat] = made["id"]
        save(pcs)
        return f"PC {made['id']} is ready. Try: /run uname -a"
    if not pc:
        return "No PC yet. Send /new"
    if command == "/run":
        if not arg:
            return "Usage: /run <command>"
        result = naav.run(pc, arg)
        output = (result["stdout"] + result["stderr"]).strip() or "(no output)"
        return f"{output[-3500:]}\n[exit {result['exitCode']}]"
    if command == "/status":
        info = naav.get_pc(pc)
        return f"{info['id']}: {info['status']}, {info['cpu']} CPU, {info['memoryGiB']} GiB"
    if command == "/stop":
        return f"Stopped: {naav.stop(pc)['status']}"
    if command == "/start_pc":
        return f"Started: {naav.resume(pc)['status']}"
    if command == "/delete":
        naav.delete_pc(pc)
        del pcs[chat]
        save(pcs)
        return "Deleted."
    return "Commands: /new /run /status /stop /start_pc /delete"


def main():
    pcs = load()
    offset = 0
    while True:
        try:
            updates = telegram("getUpdates", offset=offset, timeout=60)
        except Exception as error:
            print("telegram:", error, file=sys.stderr)
            time.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            chat = str(message.get("chat", {}).get("id", ""))
            text = (message.get("text") or "").strip()
            if not chat or not text:
                continue
            if ALLOWED and chat not in ALLOWED:
                reply = "This bot is private."
            else:
                try:
                    reply = handle(chat, text, pcs)
                except NaavError as error:
                    if error.status in (404, 410):
                        pcs.pop(chat, None)
                        save(pcs)
                    reply = f"Error: {error}"
            telegram("sendMessage", chat_id=chat, text=reply)


if __name__ == "__main__":
    main()
