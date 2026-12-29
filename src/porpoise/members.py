"""Discover the native family of one supervisor. A message is not a spawn."""
from .server import require


def pages(server, method, **params):
    cursor = None
    while True:
        page = server.call(method, cursor=cursor, **params)
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return


def family(server, root, known=()):
    """Verify parent chains even for loaded threads missing from the index."""
    indexed = {row["id"] for row in pages(
        server, "thread/list", ancestorThreadId=root,
        sourceKinds=["subAgent", "subAgentThreadSpawn", "subAgentReview",
                     "subAgentCompact", "subAgentOther"])}
    candidates = indexed.union(known, pages(server, "thread/loaded/list")) - {root, server.policy_thread}
    members = {}
    unrelated = set()
    for tid in sorted(candidates):
        chain = {}
        node = tid
        while node and node != root and node not in members and node not in unrelated:
            require(node not in chain, "Cyclic native parent chain: " + node)
            row = server.call("thread/read", threadId=node, includeTurns=False)["thread"]
            require(row["id"] == node, "Wrong native thread: " + node)
            chain[node] = row
            node = row["parentThreadId"]
        if node == root or node in members:
            members.update(chain)
        else:
            unrelated.update(chain)
    require(not unrelated.intersection(known), "Conflicting native parentage")
    return members


def active_turns(server, root, known):
    active = {}
    for tid, row in family(server, root, known).items():
        turns = server.call("thread/turns/list", threadId=tid, sortDirection="desc",
                            limit=1, itemsView="notLoaded")["data"]
        status = row["status"]["type"]
        if turns and turns[0]["status"] == "inProgress":
            active[tid] = turns[0]["id"] if status == "active" else None
        elif status not in ("idle", "notLoaded") or not turns:
            active[tid] = None  # Not yet safe to interrupt or to accept.
    return active
