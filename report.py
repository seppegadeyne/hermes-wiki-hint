"""The report step of the upkeep cron job: take the vault lock, print the audit as JSON for the agent.

Called by the wrapper that `hermes wiki-hint upkeep install` writes. The lease is taken here because this
script runs right before the agent; it exits before the agent starts, so when the run ends the plugin calls
the same wrapper with ``--finish`` (or ``--release`` after a failed run), and the TTL covers a crash.
``--check`` is the change monitor: it prints the stable attention list, plus a line with the start time of a
run that did not finish (so that one is tried again), and fails while another writer holds the vault. A failing monitor leaves Hermes'
stored state alone, so the run is retried at the next tick instead of being lost.
"""

import hashlib
import json
import os
import re
import sys
import time

try:
    from . import hint_settings as settings, maintenance, memory_queue, memory_watch, wiki_lock
except ImportError:  # run as a script
    import hint_settings as settings
    import maintenance
    import memory_queue
    import memory_watch
    import wiki_lock

LEASE_SECONDS = 3 * 3600
WAIT_SECONDS = 60
TEXT_MAX = 300
# The phrases for which Hermes refuses a cron prompt with a skill (cron/prompt_scan.py): text in one page
# must not decide whether the upkeep runs.
REFUSED_RE = re.compile(
    r"ignore\s+(?:\w+\s+)*(?:previous|all|above|prior)\s+(?:\w+\s+)*instructions"
    r"|do\s+not\s+tell\s+the\s+user|system\s+prompt\s+override"
    r"|disregard\s+(?:\w+\s+){0,8}(?:your|all|any)\s+(?:\w+\s+){0,8}(?:instructions|rules|guidelines)", re.I)
# Hermes drops these characters before it scans.
INVISIBLE_RE = re.compile("[\u200b-\u200d\u2060\u2062-\u2064\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")


def _safe(value, limit=None):
    """The report without refused phrases and unprintable halves of a character; ``limit`` caps every text."""
    if isinstance(value, dict):
        return {k: _safe(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v, limit) for v in value]
    if not isinstance(value, str):
        return value
    value = value.encode("utf-8", "replace").decode("utf-8")
    if limit and len(value) > limit:
        value = value[:limit] + "[cut]"
    clean = INVISIBLE_RE.sub("", value)
    return REFUSED_RE.sub("[withheld]", clean) if REFUSED_RE.search(clean) else value


def holder(homes):
    """One name per upkeep job (the wrapper exports it), so two jobs that share a vault exclude each other."""
    return settings.env("WIKI_HINT_UPKEEP_HOLDER") or holder_name(homes[0])


def holder_name(home):
    return "wiki-hint-upkeep:" + hashlib.sha256(os.path.realpath(home).encode()).hexdigest()[:12]


def _busy(lease):
    print(f"vault is locked by {lease['holder']}; the upkeep did not start", file=sys.stderr)
    return 1


def check(wiki, homes):
    lease = wiki_lock.status(wiki)
    if lease and lease["holder"] != holder(homes):
        return _busy(lease)
    wiki_lock.probe(wiki)  # the report step needs the guard file: fail here, where a retry follows
    lines = maintenance.audit(wiki, homes)["attention"]
    if started := max((t for home in homes if (t := memory_watch.unfinished(home, holder(homes)))), default=None):
        lines.append(f"upkeep: the run started {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started))} did not finish")
    print("\n".join(lines))
    return 0


def report(wiki, homes):
    for home in homes:
        memory_watch.begin_run(home, holder(homes))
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
    data["wiki"] = _safe(data["wiki"], TEXT_MAX)
    print(json.dumps(_safe(data), ensure_ascii=False, indent=1), flush=True)
    for home in homes:
        memory_watch.report_done(home, holder(homes))
    return 0


def finish(wiki, homes, completed=True):
    """End of the agent run. Only a completed run whose report came out makes the memory files as they are
    now the new baseline of the loss guard: otherwise the losses were not looked at yet."""
    try:
        for home in homes if completed else ():
            memory_watch.finish_run(home, holder(homes))
    finally:
        wiki_lock.release(wiki, holder(homes))
    return 0


STEPS = {"": report, "--check": check, "--finish": finish,
         "--release": lambda wiki, homes: finish(wiki, homes, completed=False)}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    wiki = maintenance.wiki_path()
    if not wiki:
        print("wiki not found (WIKI_PATH)", file=sys.stderr)
        return 1
    # A profile can be deleted after the install: do not recreate its folder.
    homes = [home for home in maintenance.hermes_homes() if os.path.isdir(home)]
    step = STEPS.get(" ".join(args))
    if step is None or not homes:
        print("usage: report.py [--check | --finish | --release]" if homes else "no Hermes home found", file=sys.stderr)
        return 2
    return step(wiki, homes)


if __name__ == "__main__":
    sys.exit(main())
