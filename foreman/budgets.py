"""Provider breakers and token limits."""

DAY = 86400


def seed(store, cfg):
    for name, p in cfg["providers"].items():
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


def pick(store, cfg, role, avoid=None, prefer=None, fixing=False):
    """(provider, None) or (None, reasons). avoid is used only when nothing else is available."""
    order = [p for p in ([prefer] if prefer else []) + cfg["prefer"]]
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
    if any(
        p["breaker"] != "open" and used_today(store, p["name"]) < p["daily_token_cap"]
        for p in store.all("SELECT * FROM provider")
    ):
        return now + 300
    opens = [
        p["open_until"]
        for p in store.all("SELECT * FROM provider WHERE breaker='open'")
        if p["open_until"]
    ]
    return min(opens + [now - now % DAY + DAY + 60])


def anomaly(store, provider):
    """True when today's use is over three times the average of the last seven active days."""
    start = store.now() - store.now() % DAY
    rows = store.all(
        "SELECT sum(input_tokens+output_tokens) t FROM attempt WHERE provider=? AND started_at>=? "
        "AND started_at<? GROUP BY started_at/86400",
        provider,
        start - 7 * DAY,
        start,
    )
    past = [r["t"] for r in rows if r["t"]]
    return len(past) >= 3 and used_today(store, provider) > 3 * sum(past) / len(past)
