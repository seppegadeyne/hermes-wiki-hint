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
import math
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
MAX_RUNS = 8                 # records of started upkeep jobs kept per home
LOSS_SHARE = 0.25
REWORD_SHARE = 0.6
DAY = 86400
ID_CHARS = 8
HIDDEN = "(hidden: looks like a secret)"

PREFIX_SECRET_RE = re.compile(
    r"\b(?:sk-|gh[oprsu]_|github_pat_|xox[abeprs]-|xapp-|glpat-|AKIA|ASIA|AIza)\w"  # not "task-", "disk-"
    r"|\b(?:gsk|hf|npm)_\w{8}|\beyJ[\w-]{5,}\.eyJ")
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
LABEL_SECRET_RE = re.compile(
    r"(?i)\b(?:password|passwd|passphrase|wachtwoord|passwoord|pincode|secret|token|api[-_ ]?key|credentials?)\b"
    r"(?:\s*[:=]\s*\S{3,}|\s+(?:is|was)\s+\S{3,}|\s+(?=\S*\d)\S{8,})")
SENTENCE_SECRET_RE = re.compile(  # "the password for the router is hunter2"
    r"(?i)\b(?:password|passphrase|wachtwoord|passwoord|pincode|token|api[-_ ]?key)\s+(?:for|of|to|voor|van|op)\s+"
    r"(?:\S+\s+){1,4}?(?:is|was)\s+\S{3,}")
URL_SECRET_RE = re.compile(r"://[^\s/:@]*:[^\s/@]+@")
LONG_RUN_RE = re.compile(r"[A-Za-z0-9+/_-]{32,}")


def looks_secret(text):
    """True when the text carries a credential, so nothing readable of it may be stored."""
    if PRIVATE_KEY_RE.search(text) or LABEL_SECRET_RE.search(text) or PREFIX_SECRET_RE.search(text) \
            or SENTENCE_SECRET_RE.search(text) or URL_SECRET_RE.search(text):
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
    return {"version": 1, "files": {}, "questions": {}, "asked": [], "runs": {}}


def _is_entry(e):
    return (isinstance(e, dict) and isinstance(e.get("fp"), str) and isinstance(e.get("chars"), int)
            and isinstance(e.get("words"), list) and all(isinstance(w, str) for w in e["words"])
            and isinstance(e.get("first_seen"), (int, float)) and isinstance(e.get("preview"), (str, type(None))))


def _files(data):
    out = {}
    for name, rec in data.items() if isinstance(data, dict) else ():
        if isinstance(rec, dict) and isinstance(rec.get("entries"), list):
            at = rec.get("at")
            out[name] = {"at": at if isinstance(at, (int, float)) else 0,
                         "entries": [e for e in rec["entries"] if _is_entry(e)]}
    return out


def _load_state(home):
    state = _empty_state()
    try:
        with open(_state_path(home), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return state
    if not isinstance(data, dict):
        return state
    state["files"] = _files(data.get("files"))
    questions = data.get("questions")
    if isinstance(questions, dict):
        state["questions"] = {k: v for k, v in questions.items() if isinstance(v, dict)}
    asked = data.get("asked")
    if isinstance(asked, list):
        state["asked"] = [fp for fp in asked if isinstance(fp, str)]
    runs = data.get("runs")
    for holder, run in runs.items() if isinstance(runs, dict) else ():
        if isinstance(run, dict) and type(run.get("started")) in (int, float) and math.isfinite(run["started"]):
            state["runs"][holder] = {"started": run["started"], "reported": run.get("reported") is True,
                                     "files": _files(run.get("files"))}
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


def _records(home, name, previous, now):
    """State records of the current entries; a rewording keeps the first_seen of the entry it rewords."""
    prev = {r["fp"]: r for r in previous}
    recs = []
    for text in _read_entries(home, name):
        fp, words = _fp(text), _word_hashes(text)
        if fp in prev:
            first_seen = prev[fp]["first_seen"]
        else:
            first_seen = min((p["first_seen"] for p in prev.values() if p["words"]
                              and len(set(p["words"]) & set(words)) / len(p["words"]) >= REWORD_SHARE), default=now)
        recs.append({"fp": fp, "chars": len(text), "words": words, "preview": _preview(text), "first_seen": first_seen})
    return recs


def _current(home, state, now):
    return {name: {"at": now, "entries": _records(home, name, state["files"].get(name, {}).get("entries", []), now)}
            for name in FILES}


def _set_baseline(state, files):
    """New baseline; questions about entries that are gone go too."""
    state["files"] = files
    alive = {r["fp"] for rec in files.values() for r in rec["entries"]}
    state["questions"] = {fp: q for fp, q in state["questions"].items() if fp in alive}


def snapshot(home, now=None):
    """Make the current entries the baseline (outside an upkeep run)."""
    now = _now(now)
    _ensure_folder(home)
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        _set_baseline(state, _current(home, state, now))
        _save_state(home, state)


def begin_run(home, holder, now=None):
    """Start of the report step of the upkeep job ``holder`` (two jobs can cover the same home): note the time
    and the entries this run is going to report on. It replaces what an earlier run of that job left, so a
    report step that fails afterwards leaves nothing to promote."""
    now = _now(now)
    _ensure_folder(home)
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        state["runs"][holder] = {"started": now, "reported": False, "files": _current(home, state, now)}
        for old in sorted(state["runs"], key=lambda h: state["runs"][h]["started"])[:-MAX_RUNS]:
            del state["runs"][old]
        _save_state(home, state)


def report_done(home, holder):
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        if holder in state["runs"]:
            state["runs"][holder]["reported"] = True
            _save_state(home, state)


def finish_run(home, holder, now=None):
    """End of a completed run. Only when its report came out: the current entries become the baseline, plus
    those that vanished without a record since the report, so that the next report names them."""
    now = _now(now)
    if not unfinished(home, holder):
        return
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        run = state["runs"].get(holder)
        if not run or not run["reported"]:
            return
        files = {}
        for name in FILES:
            seen = run["files"].get(name, {"at": now, "entries": []})
            files[name] = {"at": now, "entries": _records(home, name, seen["entries"], now)
                           + [r for part in _missing(home, name, seen) for r in part]}
        _set_baseline(state, files)
        del state["runs"][holder]
        _save_state(home, state)


def unfinished(home, holder):
    """Start time of a run of this job that did not complete, or None."""
    return _load_state(home)["runs"].get(holder, {}).get("started")


def _missing(home, name, baseline):
    """(gone, shrunk): records of ``baseline`` that the current file no longer accounts for."""
    old = baseline["entries"]
    cur = [(t, _fp(t), set(_word_hashes(t))) for t in _read_entries(home, name)]
    cur_fps = {fp for _, fp, _ in cur}
    old_fps = {r["fp"] for r in old}
    expected = _expected_gone(home, baseline["at"])
    # entries new since the baseline can be the successors of reworded/merged/split entries
    new_words = set().union(*(w for _, fp, w in cur if fp not in old_fps))
    gone, shrunk = [], []
    for r in old:
        if r["fp"] in cur_fps or r["fp"] in expected:
            continue  # still there, or the journal says it was removed on purpose
        if not r["words"]:  # nothing to recognise a rewording by (an entry in another script)
            gone.append(r)
            continue
        words = set(r["words"])
        if any(len(words & (new_words | w)) / len(words) >= REWORD_SHARE for _, _, w in cur):
            continue  # reworded, merged or split into current entries
        succ = [(len(words & w) / len(words), t) for t, fp, w in cur
                if fp not in old_fps and w and len(words & w) / len(words) >= 0.3]
        # a new entry covers its words but holds less than half its length
        half = r["chars"] >= 200 and succ and len(max(succ)[1]) < r["chars"] / 2
        (shrunk if half else gone).append(r)
    return gone, shrunk


def losses(home):
    """Entries lost or shrunk since the baseline, read-only; [] without a baseline."""
    state = _load_state(home)
    out = []
    for name in FILES:
        baseline = state["files"].get(name)
        if not baseline or not baseline["entries"]:
            continue
        gone, shrunk = _missing(home, name, baseline)
        old = baseline["entries"]
        if gone and (len(gone) >= LOSS_SHARE * len(old)
                     or sum(r["chars"] for r in gone) >= LOSS_SHARE * sum(r["chars"] for r in old)):
            out.append({"file": name, "kind": "entries", "count": len(gone),
                        "lost": [r["preview"] or HIDDEN for r in gone]})
        if shrunk:
            out.append({"file": name, "kind": "shrunk", "count": len(shrunk),
                        "lost": [r["preview"] or HIDDEN for r in shrunk]})
    return out


def open_questions(home, state=None):
    """The last asked list without the answered ones and the entries that are gone (read only)."""
    state = state or _load_state(home)
    recs = {r.get("fp"): r for rec in state["files"].values() for r in rec["entries"]}
    current = {_fp(t): name for name in FILES for t in _read_entries(home, name)}
    return [{"id": fp[:ID_CHARS], "file": name, "chars": recs[fp]["chars"], "preview": recs[fp]["preview"]}
            for fp in state["asked"] if fp in recs and (name := current.get(fp))
            and (state["questions"].get(fp) or {}).get("answer") is None]


def ask(home, now=None, limit=3):
    """Pick the oldest stale entries and mark them asked; [] when nothing qualifies. Asked again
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
        for _, _, fp in cands[:limit]:
            questions[fp] = {"asked": now, "answer": None, "answered": None}
            state["asked"].append(fp)
        _save_state(home, state)
        return open_questions(home, state)


def answer(home, qid, verdict, now=None):
    """Record keep/drop for a question. The id comes from the entry's text, so an answer to an older
    report, or one meant for another profile, can never hit a different entry. Answers may be changed."""
    now = _now(now)
    if verdict not in ("keep", "drop"):
        return {"ok": False, "error": "verdict must be 'keep' or 'drop'"}
    # The id is not repeated: it is the caller's own text and the reply can go to a chat platform.
    unknown = {"ok": False, "unknown": True, "error": "unknown question id"}
    if not re.fullmatch(rf"[0-9a-f]{{{ID_CHARS}}}", str(qid)) or not os.path.exists(_state_path(home)):
        return unknown
    with memory_edit.file_lock(_state_path(home)):
        state = _load_state(home)
        fps = [fp for fp in state["questions"] if fp.startswith(qid)]
        if len(fps) != 1:
            return unknown
        name = next((n for n in FILES if fps[0] in {_fp(t) for t in _read_entries(home, n)}), None)
        if name is None:
            return {"ok": False, "error": "the entry changed since it was asked"}
        preview = next((r["preview"] for r in state["files"].get(name, {}).get("entries", [])
                        if r["fp"] == fps[0]), None)
        state["questions"][fps[0]].update(answer=verdict, answered=now)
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