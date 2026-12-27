"""Deterministic decisions from Codex App Server usage reads and notifications."""


def _object(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"missing or invalid {name}")
    return value


def parse(result, now):
    """Read only included Codex usage. Reset times are Unix seconds."""
    if _object(result, "account usage").get("ordinaryUsageAllowed") is not True:
        raise ValueError("ordinary included usage is not confirmed")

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
    if bucket.get("rateLimitReachedType") is not None or (spend is not None and spend is not False):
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
    return snapshot


def wake_at(snapshot):
    """Return when to recheck both windows, never permission to dispatch."""
    limiting = [snapshot[key]["reset"] for key, floor in (("five", 10), ("week", 5))
                if snapshot[key]["remaining"] <= floor]
    return max(limiting) + 180 if limiting else None


def interval(snapshot):
    """Swarm with Quota polling cadence in seconds."""
    lowest = min(snapshot["five"]["remaining"], snapshot["week"]["remaining"])
    return 240 if lowest > 40 else 60 if lowest >= 20 else 40


def should_replace(usage, threshold):
    """After recovery, require large input even if all observed cache hits persist.

    The last request is a context proxy. Thread totals count repeated prefixes
    many times and would trigger unnecessary supervisor changes.
    """
    last = _object(_object(usage, "tokenUsage").get("last"), "last token usage")
    inputs, cached = last.get("inputTokens"), last.get("cachedInputTokens")
    if type(inputs) is not int or type(cached) is not int or not 0 <= cached <= inputs:
        raise ValueError("invalid input or cached token count")
    if type(threshold) is not int or threshold < 0:
        raise ValueError("invalid replacement threshold")
    return inputs - cached > threshold
