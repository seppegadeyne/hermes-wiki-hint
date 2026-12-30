"""The report step of the upkeep cron job: take the vault lock, print the audit as JSON for the agent.

Called by the wrapper that `hermes wiki-hint upkeep install` writes. The lease is taken here because this
script runs right before the agent; it exits before the agent starts, so the plugin releases the lease when
the run ends (`finish`), and the TTL covers a run that crashed. ``--check`` is the change monitor: it prints
the stable attention list, and fails while another writer holds the vault. A failing monitor leaves Hermes'
stored state alone, so the run is retried at the next tick instead of being lost.
"""

import json
import os
import re
import sys

try:
    from . import maintenance, memory_queue, memory_watch, wiki_lock
except ImportError:  # run as a script
    import maintenance
    import memory_queue
    import memory_watch
    import wiki_lock

LEASE_SECONDS = 3 * 3600
WAIT_SECONDS = 60


def holder(homes):
    """One name per install or profile: two profiles that share a vault must exclude each other."""
    return "wiki-hint-upkeep:" + (re.sub(r"[^A-Za-z0-9._-]", "-", os.path.basename(os.path.normpath(homes[0])))[:60])


def _busy(lease):
    print(f"vault is locked by {lease['holder']}; the upkeep did not start", file=sys.stderr)
    return 1


def check(wiki, homes):
    lease = wiki_lock.status(wiki)
    if lease and lease["holder"] != holder(homes):
        return _busy(lease)
    print("\n".join(maintenance.audit(wiki, homes)["attention"]))
    return 0


def report(wiki, homes):
    lease = wiki_lock.acquire(wiki, holder(homes), LEASE_SECONDS, wait=WAIT_SECONDS)
    if not lease["acquired"]:
        return _busy(lease)
    questions = {}
    for home in homes:
        memory_queue.expire(home)
        # leave room for questions about the queue: they share one weekly maximum
        if q := memory_watch.ask(home, limit=1 if memory_queue.fingerprint(home) else memory_queue.MAX_QUESTIONS):
            questions[home] = q
    data = maintenance.audit(wiki, homes)
    data["memory_questions"] = questions
    data["memory_drops"] = {home: d for home in homes if (d := memory_watch.pending_drops(home))}
    data["homes"] = homes
    print(json.dumps(data, ensure_ascii=False, indent=1))
    return 0


def finish(wiki, homes):
    """End of the agent run: the memory files as they are now are the new baseline of the loss guard."""
    for home in homes:
        memory_watch.snapshot(home)
    if wiki:
        wiki_lock.release(wiki, holder(homes))


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    wiki = maintenance.wiki_path()
    if not wiki:
        print("wiki not found (WIKI_PATH)", file=sys.stderr)
        return 1
    return (check if args == ["--check"] else report)(wiki, maintenance.hermes_homes())


if __name__ == "__main__":
    sys.exit(main())
