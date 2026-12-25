"""Provider breakers, token limits and the money cap for API calls."""

import calendar
import datetime

DAY = 86400
# Paid per call and used for reviews only. It is never in the preferred order, so no other role can reach it.
API = "openai"
API_ROLES = ("reviewer", "canary")
# Input tokens a request has besides its text: the answer's schema and the protocol around both. Generous.
OVERHEAD = 4000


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


def estimate_killed(store, cfg, a):
    """Codex counts tokens only when a turn ends, so a killed run would count as nothing. It is charged the share of
    its token cap that matches the share of its time limit it ran for. The lease leaves out time the Mac slept."""
    if a["provider"] != "codex" or a["state"] != "running":
        return
    if a["input_tokens"] + a["output_tokens"]:
        return
    share = 1 - (a["lease_until"] - store.now()) / cfg["role_timeout"][a["role"]]
    cap = int(store.meta(f"cap:{a['id']}") or 0)
    store.update("attempt", a["id"], input_tokens=int(cap * min(1, max(0, share))))


def used_today(store, provider):
    midnight = store.now() - store.now() % DAY
    return store.val(
        "SELECT coalesce(sum(input_tokens+output_tokens),0) FROM attempt WHERE provider=? AND started_at>=?",
        provider,
        midnight,
    )


def spike(store, cfg):
    """(tokens today, daily average) once today reaches three times the last 7 days' average, else None."""
    today = store.now() - store.now() % DAY
    count = (
        "SELECT coalesce(sum(input_tokens+output_tokens),0) FROM attempt "
        "WHERE provider!='local' AND started_at>=? AND started_at<?"
    )
    first = store.val("SELECT min(started_at) FROM attempt WHERE provider!='local'")
    if first is None or first >= today - 6 * DAY:
        return None  # not a week of history yet
    used = store.val(count, today, today + DAY)
    average = store.val(count, today - 7 * DAY, today) // 7
    if used < cfg["spike_min_tokens"] or used < 3 * average:
        return None
    return used, average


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
    """(start, end) of the billing period around now: from the day of one month to the same day of the next, local
    time. In a month without that day, its last day."""

    def start(month):
        y, m = month // 12, month % 12 + 1
        return datetime.datetime(y, m, max(1, min(day, calendar.monthrange(y, m)[1])))

    d = datetime.datetime.fromtimestamp(now)
    month = d.year * 12 + d.month - 1
    month -= d < start(month)
    return start(month).timestamp(), start(month + 1).timestamp()


def prices(api, input_tokens):
    """A request with a long input is charged the higher rates on all of it."""
    long = input_tokens > api["long_context_over"]
    return api["usd_per_million_long" if long else "usd_per_million"]


def cost(api, usage):
    """Dollars for one call. Cached and cache-write tokens are part of input_tokens, and in live responses nearly all
    input is charged as a cache write. Reasoning tokens are part of output_tokens."""
    details = usage["input_tokens_details"]
    cached, written = details["cached_tokens"], details["cache_write_tokens"]
    price = prices(api, usage["input_tokens"])
    return (
        (usage["input_tokens"] - cached - written) * price["input"]
        + cached * price["cached_input"]
        + written * price["cache_write"]
        + usage["output_tokens"] * price["output"]
    ) / 1e6


def max_output(cfg):
    return max(25_000, cfg["providers"][API]["max_output_tokens"])


def worst(cfg, text):
    """The most a call with this input can cost. A token is never less than a byte, so a token for every byte is a
    bound for any text. Ordinary code is about four bytes a token, so the real cost is far lower."""
    tokens = len(text.encode()) + OVERHEAD
    price = prices(cfg["providers"][API], tokens)
    return (
        tokens * max(price["input"], price["cache_write"])
        + max_output(cfg) * price["output"]
    ) / 1e6


def spent(store, cfg):
    """This period's total, counting calls in progress and calls of unknown cost at their worst."""
    start, _ = period(cfg["providers"][API]["period_day"], store.now())
    # A call still in progress may be billed now, whenever it began.
    return store.val(
        "SELECT coalesce(sum(usd),0) FROM api_spend WHERE at>=? OR attempt_id IN "
        "(SELECT id FROM attempt WHERE state IN ('starting','running'))",
        start,
    )


def room(store, cfg, text=""):
    return spent(store, cfg) + worst(cfg, text) <= cfg["providers"][API]["cap_usd"]


def reserve(store, cfg, attempt_id, text):
    """Before the call, so that no crash or kill can leave it uncounted."""
    store.db.execute(
        "INSERT INTO api_spend(attempt_id,at,usd) VALUES(?,?,?)",
        (attempt_id, store.now(), worst(cfg, text)),
    )


def settle(store, cfg, attempt_id, usage):
    """Replace the worst case with what was billed, in the period where the cost came back."""
    store.db.execute(
        "UPDATE api_spend SET usd=?, at=? WHERE attempt_id=?",
        (cost(cfg["providers"][API], usage), store.now(), attempt_id),
    )


def release(store, attempt_id):
    """The call is known not to have been billed."""
    store.db.execute("UPDATE api_spend SET usd=0 WHERE attempt_id=?", (attempt_id,))
