"""Edit a Hermes memory file (MEMORY.md / USER.md) the way Hermes itself does: under its lock.

For the scheduled upkeep run (MAINTENANCE.md), which may edit the memory files of profiles it does
not run in, where the memory tool cannot reach. The prompt and tool hooks never import this module.

Hermes writes memory under an exclusive flock on ``<file>.lock`` and replaces the file atomically
(tools/memory_tool_store.py). This helper does the same: it takes the lock, re-reads the file,
applies the edits by exact entry text (so entries another session added meanwhile survive), keeps
a backup of the previous version, and writes through a temp file + rename.

    python3 memory_edit.py show <file>                 numbered entries with sizes (JSON)
    python3 memory_edit.py apply <file> <plan.json>    apply a plan; prints the result (JSON)
    python3 memory_edit.py restore <file> <backup>     put a backup back, under the lock (JSON)

A plan: {"remove": ["<exact entry>", ...],
         "replace": [{"old": "<exact entry>", "new": "<text>"}, ...],
         "add": ["<text>", ...],
         "limit": 2200}            (required: refuse a result over this many characters)
Every "old"/"remove" text must match exactly one current entry, otherwise nothing is written.

The stable contract for other programs (change sets, journal, revert) is ``contract_main``; see
docs/memory-change-set.md.
"""

import contextlib
import datetime
import glob
import json
import os
import re
import secrets
import sys
import tempfile
import time

ENTRY_DELIMITER = "\n§\n"
KEEP_BACKUPS = 4
CONTRACT_VERSION = 1
MEMORY_FILES = ("MEMORY.md", "USER.md")
KEEP_CHANGES = 200
CALLER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
EXIT_CODES = {"applied": 0, "unchanged": 0, "error": 1, "invalid": 2, "conflict": 3, "over_limit": 4}

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None


class Conflict(ValueError):
    def __init__(self, *reasons):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


class OverLimit(ValueError):
    pass


def parse(raw):
    return [e for e in (x.strip() for x in raw.split(ENTRY_DELIMITER)) if e]


def read_entries(path):
    """Entries as Hermes reads them (utf-8-sig, strict: an undecodable file is an error, not a blank)."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return list(dict.fromkeys(parse(f.read())))


@contextlib.contextmanager
def file_lock(path):
    lock_path = path + ".lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def atomic_write(path, text):
    path = os.path.realpath(path)  # a symlinked memory file stays a symlink
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".mem_", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _backup(path, today):
    """Copy to <path>.bak-upkeep-<date>, later ones that day with time and a random part: a name is never
    used twice, so a path that was returned keeps its text. Pruning spares the first backup of the day."""
    if not os.path.exists(path):
        return None
    first = f"{path}.bak-upkeep-{today}"
    target = first
    if os.path.exists(first):
        target = f"{first}-{time.strftime('%H%M%S')}-{secrets.token_hex(3)}"
    mode = os.stat(path).st_mode & 0o777
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode or 0o600)
    with open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
        dst.write(src.read())
    olds = [b for b in _backups(path) if b != first]
    for old in olds[:-KEEP_BACKUPS]:
        with contextlib.suppress(OSError):
            os.unlink(old)
    return target


def _backups(path):
    """Oldest first; the name breaks a tie between two copies within one clock tick."""
    return sorted(glob.glob(glob.escape(path) + ".bak-upkeep-*"), key=lambda b: (os.stat(b).st_mtime_ns, b))


def _limit(path, limit):
    """The caller's limit, but never above the one the profile is configured with."""
    folder, name = os.path.split(os.path.abspath(path))
    if name not in MEMORY_FILES or os.path.basename(folder) != "memories":
        return limit
    try:
        from . import maintenance
    except ImportError:
        import maintenance
    return min(limit, maintenance._memory_limits(os.path.dirname(folder))[name])


def _match(entries, text, what):
    text = text.strip()
    hits = [i for i, e in enumerate(entries) if e == text]
    if len(hits) != 1:
        raise Conflict(f"{what}: {len(hits)} entries match exactly (need 1): {text[:80]!r}")
    return hits[0]


def journal_path(home):
    return os.path.join(home, "plugin-data", "wiki-hint", "memory-changes.jsonl")


def _is_record(r):
    def texts(v):
        return isinstance(v, list) and all(isinstance(t, str) for t in v)

    return (isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("file") in MEMORY_FILES
            and texts(r.get("added")) and texts(r.get("removed")) and isinstance(r.get("replaced"), list)
            and all(isinstance(p, dict) and texts([p.get("old"), p.get("new")]) for p in r["replaced"]))


def read_journal(home):
    try:
        with open(journal_path(home), encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if _is_record(record):
            records.append(record)
    return records


def _journal(home, record):
    path = journal_path(home)
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    # MEMORY.md and USER.md have separate locks but share this file.
    with file_lock(path):
        records = (read_journal(home) + [record])[-KEEP_CHANGES:]
        atomic_write(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
        os.chmod(path, 0o600)


def _check(entries, new):
    if parse(ENTRY_DELIMITER.join(new)) != new:
        raise ValueError("an entry would not survive a reload (it contains or ends with the delimiter)")
    if entries and not new:
        raise Conflict("refusing to empty the file")


def _clean(text):
    # as it will read back; a delimiter written with other line ends is refused then
    return str(text).replace("\r\n", "\n").replace("\r", "\n").strip()


def _edit(entries, plan):
    """The entries after the plan, plus what really changed between the two lists."""
    slots = [(e, e) for e in entries]  # (text before, text now)
    for item in plan.get("replace") or []:
        i = _match([t for _, t in slots], item["old"], "replace")
        slots[i] = (slots[i][0], _clean(item["new"]))
    texts = [t for _, t in slots]
    for i in sorted({_match(texts, text, "remove") for text in plan.get("remove") or []}, reverse=True):
        del slots[i]
    for text in plan.get("add") or []:
        text = _clean(text)
        if text and text not in [t for _, t in slots]:
            slots.append((None, text))
    new = list(dict.fromkeys(t for _, t in slots if t))
    _check(entries, new)
    gone = {e for e in entries if e not in new}
    fresh = {t for t in new if t not in entries}
    replaced = []
    for old, text in slots:
        if old in gone and text in fresh:
            replaced.append({"old": old, "new": text})
            gone.remove(old)
            fresh.remove(text)
    return new, {"added": [t for t in new if t in fresh], "replaced": replaced,
                 "removed": [e for e in entries if e in gone]}


def _sizes(entries, new):
    return {"chars_before": len(ENTRY_DELIMITER.join(entries)), "chars_after": len(ENTRY_DELIMITER.join(new)),
            "entries": len(new)}


def _commit(path, entries, new, changes, caller, today=None, reverts=None):
    """Back up, write and journal. The caller holds the lock on ``path``."""
    backup = _backup(path, today or datetime.date.today().isoformat())
    atomic_write(path, ENTRY_DELIMITER.join(new))
    result = {"changed": True, **_sizes(entries, new), "backup": backup}
    folder, name = os.path.split(os.path.abspath(path))
    if name not in MEMORY_FILES or os.path.basename(folder) != "memories":
        return result
    record = {"id": secrets.token_hex(6), "at": time.time(), "caller": str(caller), "file": name,
              **changes, "reverts": reverts}
    try:
        _journal(os.path.dirname(folder), record)
        result["change_id"] = record["id"]
    except (OSError, ValueError) as exc:  # the memory change already happened: report, never raise
        result.update(change_id=None, journal_error=str(exc))
    return result


def apply(path, plan, today=None):
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    with file_lock(path):
        entries = read_entries(path)
        new, changes = _edit(entries, plan)
        sizes = _sizes(entries, new)
        limit = plan.get("limit")
        if not isinstance(limit, int) or limit <= 0:
            raise ValueError("plan needs a positive integer 'limit' (the profile's limit from the audit)")
        limit = _limit(path, limit)
        if sizes["chars_after"] > limit:
            raise OverLimit(f"result is {sizes['chars_after']} characters, over the limit {limit}; nothing written")
        if new == entries:
            return {"changed": False, **sizes}
        return _commit(path, entries, new, changes, plan.get("caller", "memory_edit"), today)


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"texts must be non-blank strings, got {value!r:.80}")
    value.encode("utf-8")  # a lone surrogate from JSON cannot be written


def _caller(value):
    if not isinstance(value, str) or not CALLER_RE.fullmatch(value):
        raise ValueError(f"caller must match {CALLER_RE.pattern}")


def _validate(change_set):
    if not isinstance(change_set, dict):
        raise ValueError("change set must be an object")
    required = {"contract_version", "caller", "file", "limit"}
    missing = required - change_set.keys()
    unknown = change_set.keys() - required - {"add", "replace", "remove"}
    if missing or unknown:
        raise ValueError(f"missing keys {sorted(missing)}, unknown keys {sorted(unknown, key=str)}")
    version, limit = change_set["contract_version"], change_set["limit"]
    if type(version) is not int or version != CONTRACT_VERSION:
        raise ValueError(f"contract_version must be {CONTRACT_VERSION}")
    if type(limit) is not int or limit <= 0:
        raise ValueError("limit must be a positive integer")
    _caller(change_set["caller"])
    if change_set["file"] not in MEMORY_FILES:
        raise ValueError(f"file must be one of {MEMORY_FILES}")
    operations = [change_set.get(key, []) for key in ("add", "replace", "remove")]
    if not all(isinstance(value, list) for value in operations) or not any(operations):
        raise ValueError("add, replace and remove must be lists, with at least one operation")
    add, replace, remove = operations
    for item in replace:
        if not isinstance(item, dict) or item.keys() != {"old", "new"}:
            raise ValueError("every replace must be an object with exactly 'old' and 'new'")
    for value in add + remove + [item[key] for item in replace for key in ("old", "new")]:
        _text(value)


def _result(status, **fields):
    return {"status": status, "contract_version": CONTRACT_VERSION, **fields}


def _outcome(action):
    """Run a contract action; every failure becomes a result, never a traceback."""
    try:
        result = action()
    except Conflict as exc:
        return _result("conflict", conflicts=exc.reasons)
    except OverLimit as exc:
        return _result("over_limit", error=str(exc))
    except (OSError, UnicodeDecodeError) as exc:
        return _result("error", error=str(exc))
    except (ValueError, RecursionError) as exc:
        return _result("invalid", error=str(exc))
    status = "applied" if result.pop("changed", False) else "unchanged"
    return _result(status, **result)


def apply_change_set(home, change_set):
    def action():
        _validate(change_set)
        return apply(os.path.join(home, "memories", change_set["file"]), change_set)

    return _outcome(action)


def revert_change(home, change_id, caller):
    def find():
        records = read_journal(home)
        for record in records:
            if record["id"] == change_id:
                return record, any(r.get("reverts") == change_id for r in records)
        raise ValueError(f"unknown change id: {change_id!r:.80}")

    def action():
        _caller(caller)
        path = os.path.join(home, "memories", find()[0]["file"])
        with file_lock(path):
            record, reverted = find()
            if reverted:
                raise Conflict("this change was already reverted")
            entries = read_entries(path)
            old_for = {p["new"]: p["old"] for p in record["replaced"]}
            conflicts = [f"changed or gone since: {t[:80]!r}"
                         for t in [*record["added"], *old_for] if entries.count(t) != 1]
            conflicts += [f"already present again: {t[:80]!r}"
                          for t in [*record["removed"], *old_for.values()] if t in entries]
            if conflicts:
                raise Conflict(*conflicts)
            new = [old_for.get(e, e) for e in entries if e not in record["added"]] + record["removed"]
            _check(entries, new)
            changes = {"added": record["removed"], "removed": record["added"],
                       "replaced": [{"old": p["new"], "new": p["old"]} for p in record["replaced"]]}
            return _commit(path, entries, new, changes, caller, reverts=change_id)

    return _outcome(action)


def restore(path, backup, today=None):
    """Put a backup back, under the lock (an undo). Entries in the current file that the backup lacks
    are returned as ``not_in_backup``: they are either the upkeep run's own new text or memories a
    live session added meanwhile. Re-add the second kind with an ``apply`` plan."""
    with open(backup, encoding="utf-8-sig") as f:
        old = list(dict.fromkeys(parse(f.read())))
    with file_lock(path):
        current = read_entries(path)
        saved = _backup(path, today or datetime.date.today().isoformat())
        atomic_write(path, ENTRY_DELIMITER.join(old))
    return {"restored": backup, "backup_of_current": saved,
            "chars_before": len(ENTRY_DELIMITER.join(current)), "chars_after": len(ENTRY_DELIMITER.join(old)),
            "not_in_backup": [e for e in current if e not in old]}


def _show(home, names):
    files = {}
    for name in names:
        entries = read_entries(os.path.join(home, "memories", name))
        files[name] = {"chars": len(ENTRY_DELIMITER.join(entries)),
                       "entries": [{"n": i + 1, "chars": len(e), "text": e} for i, e in enumerate(entries)]}
    return {"files": files}


def _load_change_set(home, source):
    def action():
        if source == "-":
            raw = sys.stdin.buffer.read().decode("utf-8-sig")
        else:
            with open(source, encoding="utf-8-sig") as f:
                raw = f.read()
        return {"change_set": json.loads(raw)}

    loaded = _outcome(action)
    return apply_change_set(home, loaded["change_set"]) if "change_set" in loaded else loaded


def purge(home, days):
    """Delete journal records, backups and archived proposals older than ``days``: they keep text that was
    removed from memory, also text the operator wanted gone."""
    before = time.time() - days * 86400
    deleted = {"journal": 0, "backups": 0, "proposals": 0}
    old = {"backups": [b for name in MEMORY_FILES for b in _backups(os.path.join(home, "memories", name))],
           "proposals": glob.glob(os.path.join(glob.escape(home), "plugin-data", "wiki-hint", "memory-queue",
                                               "[0-9a-f]" * 8 + ".json"))}
    for kind, paths in old.items():
        for path in paths:
            if os.stat(path).st_mtime < before:
                os.unlink(path)
                deleted[kind] += 1
    path = journal_path(home)
    if os.path.exists(path):
        with file_lock(path):
            records = read_journal(home)
            keep = [r for r in records if isinstance(r.get("at"), (int, float)) and r["at"] >= before]
            deleted["journal"] = len(records) - len(keep)
            if deleted["journal"]:
                atomic_write(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep))
    return {"changed": any(deleted.values()), "deleted": deleted}


def contract_main(argv, home):
    """The versioned command line: one JSON object on stdout, exit code from its status."""
    args = [a for a in argv if a != "--json"]
    if args == ["--contract"]:
        print(json.dumps({"contract_version": CONTRACT_VERSION}))
        return 0
    command, rest = (args[0], args[1:]) if args else (None, [])
    if command == "apply" and len(rest) == 1:
        result = _load_change_set(home, rest[0])
    elif command == "revert" and (len(rest) == 1 or len(rest) == 3 and rest[1] == "--caller"):
        result = revert_change(home, rest[0], rest[2] if len(rest) == 3 else "operator")
    elif command == "show" and (not rest or len(rest) == 2 and rest[0] == "--file" and rest[1] in MEMORY_FILES):
        result = _outcome(lambda: _show(home, rest[1:] or MEMORY_FILES))
    elif command == "purge" and len(rest) == 2 and rest[0] == "--days" and re.fullmatch(r"\d{1,5}", rest[1]):
        result = _outcome(lambda: purge(home, int(rest[1])))
    else:
        result = _result("invalid", error="usage: apply <change-set.json|-> | revert <change-id> [--caller TAG]"
                                          " | show [--file MEMORY.md|USER.md] | purge --days N | --contract")
    print(json.dumps(result))
    return EXIT_CODES[result["status"]]


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "show":
        entries = read_entries(args[1])
        print(json.dumps({"file": args[1], "chars": len(ENTRY_DELIMITER.join(entries)),
                          "entries": [{"n": i + 1, "chars": len(e), "text": e} for i, e in enumerate(entries)]},
                         ensure_ascii=False, indent=1))
        return 0
    if len(args) == 3 and args[0] == "apply":
        try:
            with open(args[2], encoding="utf-8") as f:
                plan = json.load(f)
            print(json.dumps(apply(args[1], plan), ensure_ascii=False))
            return 0
        except (ValueError, KeyError, OSError, UnicodeDecodeError) as exc:
            print(json.dumps({"changed": False, "error": str(exc)}, ensure_ascii=False))
            return 1
    if len(args) == 3 and args[0] == "restore":
        try:
            print(json.dumps(restore(args[1], args[2]), ensure_ascii=False))
            return 0
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            print(json.dumps({"restored": False, "error": str(exc)}, ensure_ascii=False))
            return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
