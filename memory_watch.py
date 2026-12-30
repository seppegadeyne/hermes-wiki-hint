"""Watch Hermes' memory files (MEMORY.md / USER.md) for losses and ask about stale entries.

The module never edits the memory files. It keeps its own state file
``<home>/plugin-data/wiki-hint/memory-watch.json`` (folder 0700, file 0600; a missing or corrupt
state file is an empty state, never fatal) and offers:

- losses(): entries that disappeared or shrank since the last snapshot, unless the change journal
  (``<home>/plugin-data/wiki-hint/memory-changes.jsonl``) says they were removed on purpose.
- ask() / answer() / pending_drops(): a "still true?" question loop for old entries; entries
  answered ``drop`` are listed with their full text for the upkeep run to remove through
  memory_edit.

    python3 memory_watch.py snapshot --home DIR [--home DIR ...]   (prints nothing)
    python3 memory_watch.py losses --home DIR
    python3 memory_watch.py ask --home DIR
    python3 memory_watch.py drops --home DIR
"""

import contextlib
import hashlib
import json
import os
import re
import sys
import time

try:
    from . import maintenance, memory_edit
except ImportError:  # run as a script or loaded by path
    import maintenance
    import memory_edit

FILES = ("MEMORY.md", "USER.md")
ASK_AGE_DAYS = 60
ASK_COOLDOWN_DAYS = 14
KEEP_REST_DAYS = 90
LOSS_SHARE = 0.25
REWORD_SHARE = 0.6
DAY = 86400
HIDDEN = "(hidden: looks like a secret)"

PREFIX_SECRET_RE = re.compile(r"\b(?:sk-|ghp_|gho_|github_pat_|xox[bp]-|AKIA|AIza)\w")  # not "task-", "disk-"
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
LABEL_SECRET_RE = re.compile(r"(?i)(password|passwd|secret|token|api key|api_key)\s*[:=]\s*\S{6,}")
LONG_RUN_RE = re.compile(r"[A-Za-z0-9+/_-]{32,}")


def looks_secret(text):
    """True when the text carries a credential, so nothing readable of it may be stored."""
    if PRIVATE_KEY_RE.search(text) or LABEL_SECRET_RE.search(text) or PREFIX_SECRET_RE.search(text):
        return True
    for match in LONG_RUN_RE.finditer(text):
        run = match.group(0)
        if "/" not in run and any(c.isalpha() for c in run) and any(c.isdigit() for c in run):
            return True
    return False


def _now(now):
    return time.time() if now is None else now


def _state_path(home):
    return os.path.join(home, "plugin-data", "wiki-hint", "memory-watch.json")


def _journal_path(home):
    return os.path.join(home, "plugin-data", "wiki-hint", "memory-changes.jsonl")


def _empty_state():
    return {"version": 1, "files": {}, "questions": {}, "asked": []}


def _load_state(home):
    try:
        with open(_state_path(home), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return _empty_state()
    state = _empty_state()
    if not isinstance(data, dict):
        return state
    files = data.get("files")
    for name, rec in files.items() if isinstance(files, dict) else ():
        if isinstance(rec, dict) and isinstance(rec.get("entries"), list):
            at = rec.get("at")
            state["files"][name] = {"at": at if isinstance(at, (int, float)) else 0,
                                    "entries": [e for e in rec["entries"] if isinstance(e, dict)]}
    questions = data.get("questions")
    if isinstance(questions, dict):
        state["questions"] = {k: v for k, v in questions.items() if isinstance(v, dict)}
    asked = data.get("asked")
    if isinstance(asked, list):
        state["asked"] = [a for a in asked if isinstance(a, dict)]
    return state


def _ensure_folder(home):
    folder = os.path.dirname(_state_path(home))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(folder, 0o700)


def _save_state(home, state):
    _ensure_folder(home)
    memory_edit.atomic_write(_state_path(home), json.dumps(state, ensure_ascii=False, indent=1))


def _read_entries(home, name):
    try:
        with open(os.path.join(home, "memories", name), encoding="utf-8-sig", errors="replace") as f:
            return maintenance._entries(f.read())
    except OSError:
        return []


def _fp(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _word_hashes(text):
    return sorted({hashlib.sha256(w.encode("utf-8")).hexdigest()[:8] for w in maintenance._words(text)})


def _preview(text):
    return None if looks_secret(text) else " ".join(text.split())[:60]


def _expected_gone(home, since):
    """Fps of entries the change journal says were removed or replaced on purpose at/after ``since``."""
    fps = set()
    try:
        with open(_journal_path(home), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return fps
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        at = rec.get("at")
        if not isinstance(at, (int, float)) or at < since:
            continue
        texts = [t for t in (rec.get("removed") or []) if isinstance(t, str)]
        texts += [item["old"] for item in (rec.get("replaced") or [])
                  if isinstance(item, dict) and isinstance(item.get("old"), str)]
        for text in texts:
            fps.add(_fp(text.strip()))
    return fps


def snapshot(home, now=None):
    """Store the current entries; first_seen survives rewordings, questions of gone entries go."""
    now = _now(now)
    _ensure_folder(home)
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        for name in FILES:
            prev = {r.get("fp"): r for r in state["files"].get(name, {}).get("entries", [])}
            recs = []
            for text in _read_entries(home, name):
                fp, words = _fp(text), _word_hashes(text)
                if fp in prev:
                    first_seen = prev[fp].get("first_seen", now)
                else:
                    # a rewording keeps the age of the entry it rewords
                    older = [p.get("first_seen", now) for p in prev.values()
                             if isinstance(p.get("words"), list) and p["words"]
                             and len(set(p["words"]) & set(words)) / len(p["words"]) >= REWORD_SHARE]
                    first_seen = min(older, default=now)
                recs.append({"fp": _fp(text), "chars": len(text), "words": words,
                             "preview": _preview(text), "first_seen": first_seen})
            state["files"][name] = {"at": now, "entries": recs}
        alive = {r["fp"] for rec in state["files"].values() for r in rec["entries"]}
        state["questions"] = {fp: q for fp, q in state["questions"].items() if fp in alive}
        _save_state(home, state)


def losses(home, now=None):
    """Entries lost or shrunk since the snapshot, read-only; [] without a snapshot."""
    state = _load_state(home)
    out = []
    for name in FILES:
        old = state["files"].get(name, {}).get("entries", [])
        if not old:
            continue
        cur = [(t, _fp(t), set(_word_hashes(t))) for t in _read_entries(home, name)]
        cur_fps = {fp for _, fp, _ in cur}
        old_fps = {r.get("fp") for r in old}
        gone = _expected_gone(home, state["files"][name].get("at", 0))
        # entries new since the snapshot can be the successors of reworded/merged/split entries
        new_words = set()
        for fp, words in ((fp, w) for _, fp, w in cur if fp not in old_fps):
            new_words |= words
        unaccounted, shrunk = [], []
        for r in old:
            fp = r.get("fp")
            if fp in cur_fps or fp in gone or not r.get("words"):
                continue  # same fp, journal says it was removed, or no words to match on
            words = set(r["words"])
            if any(len(words & (new_words | w)) / len(words) >= REWORD_SHARE for _, _, w in cur):
                continue  # reworded, merged or split into current entries
            succ = [(len(words & w) / len(words), t) for t, f2, w in cur
                    if f2 not in old_fps and w and len(words & w) / len(words) >= 0.3]
            if r.get("chars", 0) >= 200 and succ and len(max(succ)[1]) < r.get("chars", 0) / 2:
                shrunk.append(r)  # a new entry covers its words but holds less than half its length
                continue
            unaccounted.append(r)
        if unaccounted:
            old_chars = sum(r.get("chars", 0) for r in old)
            lost_chars = sum(r.get("chars", 0) for r in unaccounted)
            if len(unaccounted) >= LOSS_SHARE * len(old) or lost_chars >= LOSS_SHARE * old_chars:
                out.append({"file": name, "kind": "entries", "count": len(unaccounted),
                            "lost": [r.get("preview") or HIDDEN for r in unaccounted]})
        if shrunk:
            out.append({"file": name, "kind": "shrunk", "count": len(shrunk),
                        "lost": [r.get("preview") or HIDDEN for r in shrunk]})
    return out


def open_questions(home, state=None):
    """The last asked list without the answered ones and the entries that are gone (read only)."""
    state = state or _load_state(home)
    recs = {r.get("fp"): r for rec in state["files"].values() for r in rec["entries"]}
    current = {_fp(t) for name in FILES for t in _read_entries(home, name)}
    return [{"n": a.get("n"), "file": a.get("file"), "chars": recs[a["fp"]].get("chars"),
             "preview": recs[a["fp"]].get("preview")}
            for a in state["asked"] if a.get("fp") in recs and a["fp"] in current
            and (state["questions"].get(a["fp"]) or {}).get("answer") is None]


def ask(home, now=None, limit=3):
    """Number the oldest stale entries and mark them asked; [] when nothing qualifies. Asked again
    within a day (a restarted report step) it returns the questions that are still open."""
    now = _now(now)
    _ensure_folder(home)
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        questions = state["questions"]
        last = max((q["asked"] for q in questions.values() if isinstance(q.get("asked"), (int, float))), default=0)
        if now - last < DAY:
            return open_questions(home, state)
        cands = []
        for order, name in enumerate(FILES):
            for r in state["files"].get(name, {}).get("entries", []):
                fp = r.get("fp")
                first_seen = r.get("first_seen")
                if not fp or r.get("preview") is None or not isinstance(first_seen, (int, float)):
                    continue  # secrets are never asked; nothing readable to show
                if now - first_seen < ASK_AGE_DAYS * DAY:
                    continue
                q = questions.get(fp) or {}
                if q.get("answer") == "drop":
                    continue
                if q.get("answer") == "keep" and isinstance(q.get("answered"), (int, float)) \
                        and now - q["answered"] < KEEP_REST_DAYS * DAY:
                    continue
                if q.get("asked") and q.get("answer") is None and now - q["asked"] < ASK_COOLDOWN_DAYS * DAY:
                    continue
                cands.append((first_seen, order, fp))
        cands.sort()
        state["asked"] = []
        for n, (_, order, fp) in enumerate(cands[:limit], 1):
            questions[fp] = {"asked": now, "answer": None, "answered": None}
            state["asked"].append({"n": n, "file": FILES[order], "fp": fp})
        _save_state(home, state)
        return open_questions(home, state)


def answer(home, n, verdict, now=None):
    """Record keep/drop for number n of the last asked list; answers may be changed."""
    now = _now(now)
    if verdict not in ("keep", "drop"):
        return {"ok": False, "error": "verdict must be 'keep' or 'drop'"}
    _ensure_folder(home)
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        item = next((a for a in state["asked"] if a.get("n") == n), None)
        if not item or not item.get("fp"):
            return {"ok": False, "error": f"unknown question number {n}"}
        fp, name = item["fp"], item.get("file")
        if fp not in {_fp(t) for t in _read_entries(home, name or "")}:
            return {"ok": False, "error": "the entry changed since it was asked"}
        preview = next((r.get("preview") for r in state["files"].get(name, {}).get("entries", [])
                        if r.get("fp") == fp), None)
        q = state["questions"].get(fp) or {}
        state["questions"][fp] = {"asked": q.get("asked", now), "answer": verdict, "answered": now}
        _save_state(home, state)
    return {"ok": True, "file": name, "preview": preview}


def pending_drops(home):
    """Full current text of entries answered drop that still exist unchanged (read only)."""
    state = _load_state(home)
    out = []
    for name in FILES:
        by_fp = {}
        for t in _read_entries(home, name):
            by_fp.setdefault(_fp(t), t)
        for fp, q in state["questions"].items():
            if q.get("answer") == "drop" and fp in by_fp:
                out.append({"file": name, "text": by_fp[fp]})
    return out


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    homes, i = [], 1
    while i < len(args):
        if args[i] == "--home" and i + 1 < len(args):
            homes.append(os.path.expanduser(args[i + 1]))
            i += 2
        else:
            print(__doc__)
            return 2
    if cmd not in ("snapshot", "losses", "ask", "drops") or not homes:
        print(__doc__)
        return 2
    if cmd == "snapshot":
        for home in homes:
            snapshot(home)
        return 0  # silent: its output would end up in a cron prompt
    if len(homes) != 1:
        print(__doc__)
        return 2
    home = homes[0]
    result = losses(home) if cmd == "losses" else ask(home) if cmd == "ask" else pending_drops(home)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())