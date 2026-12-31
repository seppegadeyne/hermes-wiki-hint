"""Handle Hermes' memory approval queue (<home>/pending/memory/<id>.json) for the upkeep run.

Hermes lets its background review add memories, but stages every edit or removal it proposes for the
operator. The upkeep run goes through that queue (MAINTENANCE.md): it applies what loses nothing through
memory_edit.py, saves facts from proposals that can no longer be applied, and asks the operator about the
rest. Writes that are only here because the operator turned on memory.write_approval wait for his own answer:
they are counted, never listed or closed. This module lists the queue and closes proposals; it never touches MEMORY.md or USER.md.

    python3 memory_queue.py show  --home DIR [--limit N]                  oldest first (JSON)
    python3 memory_queue.py close --home DIR ID --outcome WHAT --note TEXT
    python3 memory_queue.py ask   --home DIR ID --question TEXT           wait for the operator's answer

A closed proposal moves to <home>/plugin-data/wiki-hint/memory-queue/ with its outcome; nothing is deleted.
The operator answers a question with Hermes' own `/memory approve <id>` or `/memory reject <id>`. Without an
answer the proposal is closed after ASK_EXPIRES_DAYS and the memory stays as it is.
Exit codes: 0 done, 1 refused (reason in "error"), 2 usage.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time

try:
    from . import memory_edit, memory_watch
except ImportError:  # run as a script or loaded by path
    import memory_edit
    import memory_watch

TARGETS = {"memory": "MEMORY.md", "user": "USER.md"}
OUTCOMES = ("applied", "saved", "outdated", "duplicate", "expired")
MAX_QUESTIONS = 3          # per home and per week, "still true?" questions included
WEEK_DAYS = 6              # a weekly run may start a little early
ASK_EXPIRES_DAYS = 30
DAY = 86400
ID_RE = re.compile(r"[0-9a-f]{8}")  # as Hermes names them; also keeps a path out of an id


def _folder(home):
    return os.path.join(home, "plugin-data", "wiki-hint", "memory-queue")


def _asked_path(home):
    return os.path.join(_folder(home), "asked.json")


def _pending_path(home, pid):
    return os.path.join(home, "pending", "memory", pid + ".json")


def _load(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        # half an emoji from a model's bad escape cannot be printed or stored
        data = json.loads(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _asked(home):
    return {pid: a for pid, a in (_load(_asked_path(home)) or {}).items()
            if isinstance(a, dict) and isinstance(a.get("at"), (int, float))}


def _held(record):
    """True for a write that only memory.write_approval put here: it waits for the operator. Without that
    setting Hermes stages nothing but edits and removals of its background review."""
    ops = _operations(record["payload"])
    return record.get("origin") != "background_review" or bool(ops) and all(op.get("action") == "add" for op in ops)


def _scan(home):
    """(proposals oldest first, ids held for the operator, ids that cannot be read)."""
    try:
        names = sorted(os.listdir(os.path.join(home, "pending", "memory")))
    except OSError:
        return [], [], []
    out, held, unreadable = [], [], []
    for name in names:
        pid = name[:-5]
        if not name.endswith(".json") or not ID_RE.fullmatch(pid):
            continue
        record = _load(_pending_path(home, pid)) or {}
        payload, created = record.get("payload"), record.get("created_at", 0)
        if record.get("id") != pid or not isinstance(payload, dict) or not isinstance(payload.get("target"), str) \
                or payload["target"] not in TARGETS or type(created) not in (int, float) or not math.isfinite(created):
            unreadable.append(pid)
        elif _held(record):
            held.append(pid)
        else:
            out.append((created, pid, payload))
    return sorted(out, key=lambda r: r[:2]), held, unreadable


def records(home):
    """The proposals this run may handle, oldest first; anything malformed is left where it is."""
    return _scan(home)[0]


def _operations(payload):
    ops = payload.get("operations") if payload.get("action") == "batch" else [payload]
    return [op for op in ops if isinstance(op, dict)] if isinstance(ops, list) else []


def _describe(payload, entries):
    """(state, operations): "applies" when every edited entry is still there, "stale" when one is not."""
    state, out = "applies", []
    for op in _operations(payload):
        old, entry = op.get("old_text"), op.get("matched_entry")
        item = {"action": op.get("action"), "new": op.get("content") or op.get("new_text")}
        if op.get("action") != "add":
            if isinstance(entry, str) and entry:
                hits = [e for e in entries if e == entry.strip()]
            else:
                hits = [e for e in entries if isinstance(old, str) and old and old in e]
            if len(hits) != 1:
                state = "stale"
            # Hermes itself only approves an edit that is pinned to a full entry
            item.update(old=old, entry=hits[0] if len(hits) == 1 else entry, pinned=isinstance(entry, str) and bool(entry))
        out.append(item)
    return (state if out else "stale"), out


def show(home, limit=None, now=None):
    now = time.time() if now is None else now
    asked, rows = _asked(home), []
    entries = {t: memory_watch._read_entries(home, name) for t, name in TARGETS.items()}
    proposals, held, unreadable = _scan(home)
    for created, pid, payload in proposals:
        if pid in asked:
            continue
        state, ops = _describe(payload, entries[payload["target"]])
        rows.append({"id": pid, "file": TARGETS[payload["target"]], "days": int((now - created) / DAY),
                     "state": state, "operations": ops})
    return {"to_handle": len(rows), "waiting_for_operator": sum(1 for _, pid, _ in proposals if pid in asked),
            "held_for_operator": len(held), "unreadable": unreadable,
            "proposals": rows[:limit]}


def _rows(home):
    entries = {t: memory_watch._read_entries(home, name) for t, name in TARGETS.items()}
    return [(pid, _describe(payload, entries[payload["target"]])[0]) for _, pid, payload in records(home)]


def fingerprint(home):
    """Changes when a new proposal comes in, "" when there is nothing to handle (for change detection)."""
    asked = _asked(home)
    ids = [pid for _, pid, _ in records(home) if pid not in asked]
    return hashlib.sha256(" ".join(sorted(ids)).encode()).hexdigest()[:8] if ids else ""


def close(home, pid, outcome, note, now=None):
    if not ID_RE.fullmatch(pid) or outcome not in OUTCOMES or not note.strip():
        return {"ok": False, "error": f"need a proposal id, an outcome ({', '.join(OUTCOMES)}) and a note"}
    record = _load(_pending_path(home, pid))
    if record is None and os.path.exists(_pending_path(home, pid)):
        return {"ok": False, "error": "unreadable: leave the file for the operator"}
    if record and isinstance(record.get("payload"), dict):
        if _held(record):
            return {"ok": False, "error": "held by memory.write_approval: only the operator answers this one"}
        if pid in _asked(home) and outcome != "expired":
            row = next((r for r in _rows(home) if r[0] == pid), None)
            if row and row[1] == "applies":
                return {"ok": False, "error": "the operator was asked about this one: wait for the answer"}
    folder = _folder(home)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    target = os.path.join(folder, pid + ".json")
    try:
        # The rename decides who gets it: a concurrent /memory approve or reject has removed the file.
        os.replace(_pending_path(home, pid), target)
    except FileNotFoundError:
        return {"ok": False, "error": f"no proposal {pid} (already answered or closed)"}
    record = dict(_load(target) or {}, outcome=outcome, note=note.strip(),
                  closed_at=time.time() if now is None else now)
    memory_edit.atomic_write(target, json.dumps(record, ensure_ascii=False, indent=1))
    return {"ok": True, "id": pid, "outcome": outcome}


def ask(home, pid, question, now=None):
    now = time.time() if now is None else now
    row = next((r for r in show(home, now=now)["proposals"] if r["id"] == pid), None)
    if row is None:
        return {"ok": False, "error": f"no open proposal {pid}"}
    if row["state"] == "stale":
        return {"ok": False, "error": "its entry is gone, so it cannot be approved any more: save the fact or close it"}
    if any(op["action"] != "add" and not op["pinned"] for op in row["operations"]):
        return {"ok": False, "error": "Hermes refuses to approve it (no pinned entry): decide it yourself or leave it"}
    if not question.strip():
        return {"ok": False, "error": "question is empty"}
    os.makedirs(_folder(home), mode=0o700, exist_ok=True)
    with memory_edit.file_lock(_asked_path(home)):
        asked = {p: a for p, a in _asked(home).items() if now - a["at"] < 2 * ASK_EXPIRES_DAYS * DAY}
        recent = sum(1 for a in asked.values() if now - a["at"] < WEEK_DAYS * DAY)
        if recent + len(memory_watch.open_questions(home)) >= MAX_QUESTIONS:
            return {"ok": False, "error": f"already {MAX_QUESTIONS} questions this week: leave it for the next run"}
        asked[pid] = {"at": now, "question": question.strip()}
        memory_edit.atomic_write(_asked_path(home), json.dumps(asked, ensure_ascii=False, indent=1))
    return {"ok": True, "id": pid, "file": row["file"], "operations": row["operations"], "answer_with": [f"/memory approve {pid}", f"/memory reject {pid}"]}


def expire(home, now=None):
    """Close the proposals whose question got no answer in time; the memory stays as it is."""
    now = time.time() if now is None else now
    pending = {pid for _, pid, _ in records(home)}
    return [pid for pid, a in _asked(home).items()
            if pid in pending and now - a["at"] >= ASK_EXPIRES_DAYS * DAY
            and close(home, pid, "expired", "no answer: " + str(a.get("question")), now)["ok"]]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="memory_queue.py")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("show", "close", "ask"):
        command = commands.add_parser(name)
        command.add_argument("--home", required=True, type=os.path.expanduser)
        if name == "show":
            command.add_argument("--limit", type=int)
        else:
            command.add_argument("id")
    commands.choices["close"].add_argument("--outcome", required=True, choices=OUTCOMES)
    commands.choices["close"].add_argument("--note", required=True)
    commands.choices["ask"].add_argument("--question", required=True)
    args = parser.parse_args(argv)
    if args.command == "show":
        result = show(args.home, args.limit)
    elif args.command == "close":
        result = close(args.home, args.id, args.outcome, args.note)
    else:
        result = ask(args.home, args.id, args.question)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
