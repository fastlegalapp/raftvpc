"""Monthly plans: a price, computer-hours each month and bigger limits.

A computer-hour is one hour of a 2 CPU / 4 GiB PC. A smaller PC uses less of it
(1 CPU / 2 GiB counts half), a bigger one more (4 CPU / 8 GiB counts two). Allowances
reset on the 1st of each month (UTC). Past the allowance, each computer-hour costs
the plan's extra-hour price from the wallet.
"""

import calendar
import time

MICRO = 1_000_000

PLANS = {
    "starter": {"name": "Starter", "price": 15, "hours": 100, "maxPcs": 3, "maxCpu": 2, "maxMemoryGiB": 4},
    "pro": {"name": "Pro", "price": 49, "hours": 300, "maxPcs": 6, "maxCpu": 4, "maxMemoryGiB": 8},
    "max": {"name": "Max", "price": 99, "hours": 800, "maxPcs": 12, "maxCpu": 8, "maxMemoryGiB": 16},
}  # fmt: skip


def weight(cpu, memory_gib):
    """Computer-hours one running hour of this size uses: 2 CPU / 4 GiB is one."""
    return max(cpu / 2, memory_gib / 4, 0.5)


def month(at=None):
    return time.strftime("%Y-%m", time.gmtime(at if at is not None else time.time()))


def next_reset(at=None):
    """Unix time of the next 1st of the month, 00:00 UTC."""
    t = time.gmtime(at if at is not None else time.time())
    year, mon = (t.tm_year + 1, 1) if t.tm_mon == 12 else (t.tm_year, t.tm_mon + 1)
    return calendar.timegm((year, mon, 1, 0, 0, 0))


def per_day(price):
    """'About $0.50 a day': a 30-day month's share."""
    return round(price / 30, 2)
