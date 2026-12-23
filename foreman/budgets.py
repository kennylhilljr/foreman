"""Provider breakers, token limits and the money cap for API calls."""

import datetime

DAY = 86400
# Paid per call and used for reviews only. It is never in the preferred order, so no other role can reach it.
API = "openai"
API_ROLES = ("reviewer", "canary")


def seed(store, cfg):
    for name, p in cfg["providers"].items():
        if not p.get("enabled", True):
            store.db.execute("DELETE FROM provider WHERE name=?", (name,))
            continue
        store.db.execute(
            "INSERT INTO provider(name,auth_mode,max_workers,daily_token_cap,open_until,breaker) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET auth_mode=excluded.auth_mode, max_workers=excluded.max_workers",
            (
                name,
                p["auth_mode"],
                p["max_workers"],
                p["daily_token_cap"],
                p.get("open_until"),
                "open" if p.get("open_until") else "closed",
            ),
        )
        # A cap set by command stays until the one in the config changes.
        key, cap = f"config_cap:{name}", str(p["daily_token_cap"])
        if store.meta(key) not in (None, cap):
            store.db.execute(
                "UPDATE provider SET daily_token_cap=? WHERE name=?", (int(cap), name)
            )
        store.meta(key, cap)


def used_today(store, provider):
    midnight = store.now() - store.now() % DAY
    return store.val(
        "SELECT coalesce(sum(input_tokens+output_tokens),0) FROM attempt WHERE provider=? AND started_at>=?",
        provider,
        midnight,
    )


def live(store, provider):
    return store.val(
        "SELECT count(*) FROM attempt WHERE provider=? AND state IN ('starting','running')",
        provider,
    )


def open_breaker(store, provider, until, why):
    store.db.execute(
        "UPDATE provider SET breaker='open', open_until=? WHERE name=?",
        (int(until), provider),
    )
    store.event("breaker_open", provider=provider, until=int(until), why=why)


def close_breaker(store, provider):
    store.db.execute(
        "UPDATE provider SET breaker='closed', open_until=NULL WHERE name=?",
        (provider,),
    )
    store.event("breaker_closed", provider=provider)


def refresh(store):
    """Breakers whose time is up become half open; a canary then decides."""
    for p in store.all(
        "SELECT * FROM provider WHERE breaker='open' AND open_until<=?", store.now()
    ):
        store.db.execute(
            "UPDATE provider SET breaker='half_open' WHERE name=?", (p["name"],)
        )
        store.event("breaker_half_open", provider=p["name"])


FINISHING = {"reviewer", "decider", "doctor"}


def available(store, provider, role, fixing=False):
    """None when this provider can take the role now, else why not."""
    p = store.one("SELECT * FROM provider WHERE name=?", provider)
    if not p:
        return "not configured"
    if provider == API and role not in API_ROLES:
        return "reviews only"
    if p["breaker"] == "half_open" and role != "canary":
        return "waiting for a canary run"
    if p["breaker"] == "open":
        return "usage limit or outage"
    if live(store, provider) >= p["max_workers"]:
        return "all workers busy"
    share = used_today(store, provider) / max(1, p["daily_token_cap"])
    if share >= 1:
        return "daily token cap reached"
    if share >= 0.8 and role not in FINISHING and not fixing:
        return "over 80% of the daily cap, finishing work only"
    return None


def pick(store, cfg, role, avoid=None, prefer=None, fixing=False, api=True):
    """(provider, None) or (None, reasons). avoid is used only when nothing else is available. api=False leaves the
    API out, for a change it cannot review."""
    # The API goes first for a review. When it can't take one, it gives no reason: nothing should wait for it.
    if (
        api
        and role == "reviewer"
        and not available(store, API, role)
        and room(store, cfg)
    ):
        return API, None
    order = [p for p in ([prefer] if prefer else []) + cfg["prefer"] if p != API]
    order = list(dict.fromkeys(order))
    order.sort(key=lambda p: p == avoid)
    why = {}
    for p in order:
        why[p] = available(store, p, role, fixing)
        if why[p] is None:
            return p, None
    return None, why


def next_reset(store):
    """When the first unavailable provider comes back; tomorrow when only daily caps stand in the way."""
    now = store.now()
    others = store.all("SELECT * FROM provider WHERE name!=?", API)
    if any(
        p["breaker"] != "open" and used_today(store, p["name"]) < p["daily_token_cap"]
        for p in others
    ):
        return now + 300
    opens = [
        p["open_until"] for p in others if p["breaker"] == "open" and p["open_until"]
    ]
    return min(opens + [now - now % DAY + DAY + 60])


# ---------- money ----------


def period(day, now):
    """(start, end) of the billing period around now: from the day of one month to the same day of the next, local time."""
    d = datetime.datetime.fromtimestamp(now)
    month = d.year * 12 + d.month - 1 - (d.day < day)
    return tuple(
        datetime.datetime(m // 12, m % 12 + 1, day).timestamp()
        for m in (month, month + 1)
    )


def cost(price, usage):
    """Dollars for one call. Cached and cache-write tokens are taken to be part of input_tokens; OpenAI's usage
    fields do not say. Reasoning tokens are already part of output_tokens."""
    details = usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens") or 0
    written = details.get("cache_write_tokens") or 0
    plain = max(0, (usage.get("input_tokens") or 0) - cached - written)
    return (
        plain * price["input"]
        + cached * price["cached_input"]
        + written * price["cache_write"]
        + (usage.get("output_tokens") or 0) * price["output"]
    ) / 1e6


def max_output(cfg):
    return max(25_000, cfg["providers"][API]["max_output_tokens"])


def worst(cfg, text):
    """The most a call with this input can cost. Three bytes a token is on the high side for code."""
    price = cfg["providers"][API]["usd_per_million"]
    tokens = len(text.encode()) // 3 + 1000
    return (
        tokens * max(price["input"], price["cache_write"])
        + max_output(cfg) * price["output"]
    ) / 1e6


def spent(store, cfg):
    """This period's total, counting calls in progress and calls of unknown cost at their worst."""
    start, _ = period(cfg["providers"][API]["period_day"], store.now())
    return store.val("SELECT coalesce(sum(usd),0) FROM api_spend WHERE at>=?", start)


def room(store, cfg, text=""):
    return spent(store, cfg) + worst(cfg, text) <= cfg["providers"][API]["cap_usd"]


def reserve(store, cfg, attempt_id, text):
    """Before the call, so that no crash or kill can leave it uncounted."""
    store.db.execute(
        "INSERT INTO api_spend(attempt_id,at,usd) VALUES(?,?,?)",
        (attempt_id, store.now(), worst(cfg, text)),
    )


def settle(store, cfg, attempt_id, usage):
    """Replace the worst case with what was billed. An empty usage means nothing was."""
    store.db.execute(
        "UPDATE api_spend SET usd=? WHERE attempt_id=?",
        (cost(cfg["providers"][API]["usd_per_million"], usage), attempt_id),
    )
