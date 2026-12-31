"""Deterministic decisions from Codex App Server usage reads and notifications."""

import time


def _object(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"missing or invalid {name}")
    return value


def parse(result, now):
    """Read only included Codex usage. Reset times are Unix seconds."""
    allowed = _object(result, "account usage").get("ordinaryUsageAllowed")

    buckets = result.get("rateLimitsByLimitId")
    if buckets is None:
        bucket = _object(result.get("rateLimits"), "rateLimits")
        if bucket.get("limitId") != "codex":
            raise ValueError("unidentified quota bucket")
    else:
        bucket = _object(_object(buckets, "rateLimitsByLimitId").get("codex"), "codex")
        if bucket.get("limitId", "codex") != "codex":
            raise ValueError("conflicting quota bucket identity")

    spend = bucket.get("spendControlReached")
    if spend is not None and spend is not False:
        raise ValueError("Codex usage blocked or spend control unclear")

    snapshot = {}
    for name, key, minutes in (("five", "primary", 300), ("week", "secondary", 10080)):
        window = _object(bucket.get(key), key)
        duration = window.get("windowDurationMins")
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        if type(duration) is not int or duration != minutes:
            raise ValueError(f"unexpected {key} quota duration")
        if type(used) is not int or not 0 <= used <= 100:
            raise ValueError(f"invalid {key} quota percentage")
        if type(reset) is not int or not now < reset <= now + minutes * 60:
            raise ValueError(f"stale or invalid {key} reset time")
        snapshot[name] = {"remaining": 100 - used, "reset": reset}
    # A zero window can only schedule a wait, never authorize work or repair.
    reached = bucket.get("rateLimitReachedType")
    exhausted = any(w["remaining"] == 0 for w in snapshot.values())
    wait_only = exhausted and type(allowed) is bool and reached in (
        None, "rate_limit_reached", "rateLimitReached")
    if not wait_only and (allowed is not True or reached is not None):
        raise ValueError("ordinary included usage is not confirmed")
    return snapshot


def drain_line(reserve, threshold=None):
    if threshold is not None:
        return threshold
    return reserve + 10


def draining(snapshot, reserve, threshold=None):
    return snapshot["five"]["remaining"] <= drain_line(reserve, threshold) or snapshot["week"]["remaining"] <= 5


def recheck_at(snapshot, reserve, threshold=None):
    """Allow three minutes for the last limiting window to refresh."""
    limiting = [snapshot[key]["reset"] for key, floor in (("five", drain_line(reserve, threshold)), ("week", 5))
                if snapshot[key]["remaining"] <= floor]
    return max(limiting) + 180 if limiting else None


def _margin(snapshot, reserve):
    return min(snapshot["five"]["remaining"] - reserve,
               snapshot["week"]["remaining"] - 5)


def limited(snapshot, reserve):
    return _margin(snapshot, reserve) <= 0


def poll_seconds(snapshot, reserve):
    """Shorten the interval over the last 30 percentage points above either floor."""
    distance = min(30, max(0, _margin(snapshot, reserve)))
    return 10 + 50 * (distance / 30) ** 2


def network_failure(error):
    # The local App Server transport is handled by the lifecycle controller.
    message = str(error).lower()
    if message.startswith("app server") or any(word in message for word in (
            "unauthorized", "forbidden", "permission denied", "certificate", "invalid token")):
        return False
    return any(hint in message for hint in (
        "network is unreachable", "network is down", "network error", "timed out",
        "connection reset", "dns error",
        "failed to lookup address", "connection refused", "connection failed",
        "network timeout", "connect timeout", "request timeout"))


def read_limits(server, wait=None):
    """Only the live controller owns long waits. A probe never submits a turn."""
    delays = iter((10, 20, 40))
    offline = False
    while True:
        try:
            snapshot = server.limits()
        except (RuntimeError, TimeoutError, ConnectionError) as error:
            if isinstance(error, ConnectionError) and not isinstance(error, ConnectionResetError):
                raise
            network = isinstance(error, ConnectionResetError) or network_failure(error)
            transient = any(hint in str(error).lower() for hint in (
                "429", "too many requests", "rate limited", "rate limit exceeded",
                "temporarily unavailable", "error sending request", "network", "502", "503", "504"))
            if not network and not isinstance(error, TimeoutError) and not transient:
                raise
            delay = next(delays, None)
            if delay is None:
                if not network or wait is None:
                    raise
                if not offline:
                    server.event("network_wait")
                    offline = True
                delay = 60
            if wait is None:
                time.sleep(delay)
            elif not wait(delay):
                return None
        else:
            if offline:
                server.event("network_restored")
            return snapshot


def context_percent(usage):
    """Estimate current occupancy from the latest request, including cached tokens."""
    usage = _object(usage, "tokenUsage")
    total = _object(usage.get("last"), "last token usage").get("totalTokens")
    window = usage.get("modelContextWindow")
    if type(total) is not int or type(window) is not int or not 0 < total <= window:
        raise ValueError("invalid last token count or model context window")
    return 100 * total / window
