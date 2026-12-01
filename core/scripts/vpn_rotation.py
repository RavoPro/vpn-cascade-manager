"""Pure scheduling helpers for timed AUTO cascade rotation."""

DEFAULT_HOURS = 2
MAX_HOURS = 168


def validate_settings(enabled, hours):
    if type(enabled) is not bool:
        raise ValueError("Invalid rotation enabled flag")
    if type(hours) is not int or not 1 <= hours <= MAX_HOURS:
        raise ValueError("Invalid rotation interval")
    return {"enabled": enabled, "hours": hours}


def base_order(servers):
    return sorted(
        (name for name, config in servers.items() if config["auto"]),
        key=lambda name: (servers[name]["priority"], name),
    )


def advance(order, offset, steps=1):
    """Return a cyclic priority order without mutating the registry."""
    if not order:
        return [], 0
    offset = (offset + steps) % len(order)
    return order[offset:] + order[:offset], offset


def tick(order, offset, deadline, now, hours, enabled, mode):
    """Advance once when due; never replay missed routing switches.

    Caller persists the returned offset and deadline atomically.
    A missing deadline starts a fresh interval.
    """
    validate_settings(enabled, hours)
    if not enabled or mode != "AUTO" or len(order) < 2:
        return order[:], 0, None
    if deadline is None:
        deadline = now + hours * 3600
    steps = int(now >= deadline)
    rotated, offset = advance(order, offset, steps)
    if steps:
        deadline = now + hours * 3600
    return rotated, offset, deadline
