"""Read-only health audit of an llm-wiki vault and of Hermes' always-loaded memory files.

Nothing in this module writes. It produces a report (text or JSON) that a person, or a scheduled
agent run following MAINTENANCE.md, uses to do the repairs (with a backup first).

Wiki checks: index lines that point to missing pages, content pages missing from the index,
index lines over the length limit, broken wikilinks (code spans ignored), required frontmatter
fields, tags outside the SCHEMA.md taxonomy, pages over the line limit, log.md rotation, raw/
sha256 drift and orphan pages.

Memory checks, per Hermes home (the active one plus its profiles): MEMORY.md and USER.md size
against the limits in that home's config.yaml (counted the way Hermes counts them), long entries,
near-duplicate entries, the size of SOUL.md, and the size and age of the pending memory approval
queue.

Usage: python3 maintenance.py [--wiki PATH] [--json] [--home PATH ...]
Configuration (env, same as the hooks): WIKI_PATH, plus optional WIKI_HINT_INDEX_LINE_MAX (220),
WIKI_HINT_PAGE_MAX_LINES (200), WIKI_HINT_LOG_MAX_ENTRIES (500), WIKI_HINT_LOG_MAX_KB (100),
WIKI_HINT_LOG_ROTATION ("entries" or "monthly"), WIKI_HINT_ARCHIVE_GLOB (comma-separated globs of page
paths that are archives by design, e.g. "*-statuslog-*": exempt from the index and page-size checks),
WIKI_HINT_MAINT_HOMES (comma-separated Hermes homes; default: the active home and its profiles).
"""

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import re
import sys

try:
    from . import hint_settings as settings, vault_io
except ImportError:  # run as a script or loaded by path
    import hint_settings as settings
    import vault_io

CONTENT_DIRS = ("entities", "concepts", "comparisons", "queries")
REQUIRED_FRONTMATTER = ("title", "created", "updated", "type", "tags")
SKIP_DIRS = {"_archive", "raw", "node_modules"}  # raw/ is checked separately (hashes only)
DEFAULTS = {"WIKI_HINT_INDEX_LINE_MAX": 220, "WIKI_HINT_PAGE_MAX_LINES": 200,
            "WIKI_HINT_LOG_MAX_ENTRIES": 500, "WIKI_HINT_LOG_MAX_KB": 100}
MAX_TEXT_BYTES = 4 * 1024 * 1024   # a larger page or memory file is skipped
MAX_RAW_BYTES = 64 * 1024 * 1024   # a larger raw/ source is reported as unreadable
LIST_LIMIT = 25                # items listed per check; the count is always complete
LONG_ENTRY_CHARS = 400         # a memory entry this long is a candidate to move into the wiki
MEMORY_FULL_PCT = 90           # at or above this share of the limit a memory file needs attention
DUPLICATE_JACCARD = 0.5        # word overlap at which two memory entries count as near-duplicates
ENTRY_DELIMITER = "\n§\n"      # Hermes' memory entry separator (tools/memory_tool_store.py)
MEMORY_DEFAULT_LIMITS = {"MEMORY.md": ("memory_char_limit", 2200), "USER.md": ("user_char_limit", 1375)}

WIKILINK_RE = re.compile(r"\[\[([^\]|#\n]+)")
FENCE_RE = re.compile(r"```.*?```", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
LOG_HEAD_RE = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\]", re.M)
# Top-level dated bullet: "- 2026-12-30: text", "- 2026-12-30 | text", "- 2026-12-30 text",
# "- [2026-12-30] text", also with "*" as the bullet. No leading whitespace allowed.
LOG_BULLET_RE = re.compile(r"^[-*] \[?(\d{4}-\d{2}-\d{2})\]?(?=$|[\s:|])")
INDEX_LINE_RE = re.compile(r"^\s*-\s*\[\[([^\]|#]+)")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
WORD_RE = re.compile(r"[a-z0-9][a-z0-9._/-]{2,}")
# Paths under the user's home quoted in a memory entry (~/... or $HOME/...). Absolute paths are not
# checked: /etc, /srv or /root in a memory entry usually live on a remote server. Placeholders
# (<p>, *, {x}) and URLs are skipped, and a path ends at whitespace.
PATH_RE = re.compile(r"(?<![\w/:.@])((?:~|\$HOME)/[^\s,;:)'\"`<>*{}\[\]$]+)")


# ------------------------------------------------------------------ helpers


def _int_env(name):
    try:
        value = int(settings.env(name))
    except ValueError:
        return DEFAULTS[name]
    return value if value > 0 else DEFAULTS[name]


def _read(path, encoding="utf-8"):
    try:
        return vault_io.read_text(path, MAX_TEXT_BYTES, encoding)
    except OSError:
        return None


def _check(items):
    """One check result: the full count and the first LIST_LIMIT items."""
    return {"count": len(items), "items": items[:LIST_LIMIT]}


def frontmatter(text):
    """(fields, ok): simple ``key: value`` fields of a leading ``---`` block; ok is False without one."""
    if not text.startswith("---\n"):
        return {}, False
    m = re.search(r"\n---[ \t]*(?:\n|$)", text[3:])
    if not m:
        return {}, False
    end = m.start() + 3
    fields = {}
    for line in text[4:end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            fields[m.group(1)] = m.group(2).strip()
    return fields, True


def _tags(value):
    value = value.strip().strip("[]")
    return [t.strip().strip("\"'") for t in value.split(",") if t.strip().strip("\"'")]


def _archive_globs():
    return [g.strip() for g in settings.env("WIKI_HINT_ARCHIVE_GLOB").split(",") if g.strip()]


def _is_archive(page, globs):
    return any(fnmatch.fnmatch(page, g) for g in globs)


def _strip_code(text):
    return INLINE_CODE_RE.sub(" ", FENCE_RE.sub(" ", text))


def _pages(wiki):
    """Relative paths of the vault's markdown pages (hidden folders, _archive and raw/ left out)."""
    out = []
    for root, dirs, files in os.walk(wiki):
        rel_root = os.path.relpath(root, wiki)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (rel_root == "." and d in SKIP_DIRS))
        for name in sorted(files):
            if name.endswith(".md"):
                out.append(os.path.normpath(os.path.join(rel_root, name)))
    return out


def _taxonomy(schema_text):
    """Tags named (in backticks) under SCHEMA.md's '## Tag Taxonomy' heading; None when there is none."""
    if not schema_text:
        return None
    m = re.search(r"^## Tag Taxonomy\s*$(.*?)(?=^## |\Z)", schema_text, re.M | re.S)
    if not m:
        return None
    tags = set(re.findall(r"`([a-z0-9][a-z0-9-]*)`", m.group(1)))
    return tags or None


# ------------------------------------------------------------------ wiki


def audit_wiki(wiki, today=None):
    today = today or datetime.date.today()
    line_max = _int_env("WIKI_HINT_INDEX_LINE_MAX")
    page_max = _int_env("WIKI_HINT_PAGE_MAX_LINES")
    pages = _pages(wiki)
    texts = {p: _read(os.path.join(wiki, p)) or "" for p in pages}
    slugs = {p[:-3] for p in pages}
    basenames = {}
    for p in pages:
        basenames.setdefault(os.path.basename(p)[:-3], p)

    def resolves(link):
        link = link.strip()
        if not link:
            return True
        if link in slugs or link[:-3] in slugs or link in basenames:
            return True
        return os.path.exists(os.path.join(wiki, link)) or os.path.exists(os.path.join(wiki, link + ".md"))

    content = [p for p in pages if p.split(os.sep)[0] in CONTENT_DIRS]
    globs = _archive_globs()
    archives = {p for p in content if _is_archive(p[:-3], globs)}
    index_text = texts.get("index.md", "")
    index_links, long_lines, seen, duplicates = [], [], set(), []
    for line in index_text.splitlines():
        m = INDEX_LINE_RE.match(line)
        if not m:
            continue
        target = m.group(1).strip()
        index_links.append(target)
        if len(line.rstrip()) > line_max:
            long_lines.append({"page": target, "chars": len(line.rstrip())})
        if target in seen:
            duplicates.append(target)
        seen.add(target)
    indexed = set(index_links)

    inbound = {p[:-3]: set() for p in content}
    broken = []
    for p in pages:
        for link in WIKILINK_RE.findall(_strip_code(texts[p])):
            link = link.strip()
            if not resolves(link):
                broken.append({"page": p, "target": link})
                continue
            target = link[:-3] if link.endswith(".md") else link
            target = target if target in inbound else (basenames.get(target, "")[:-3] or target)
            if target in inbound and p != "index.md" and p[:-3] != target:
                inbound[target].add(p)

    not_indexed = [{"page": p[:-3], "linked_from": len(inbound.get(p[:-3], ()))}
                   for p in content if p[:-3] not in indexed and not (p in archives and inbound.get(p[:-3]))]
    missing = [t for t in dict.fromkeys(index_links) if not resolves(t)]
    orphans = [p[:-3] for p in content if not inbound.get(p[:-3]) and p[:-3] not in indexed]

    taxonomy = _taxonomy(texts.get("SCHEMA.md"))
    missing_fields, unknown_tags = [], {}
    over_limit = []
    for p in content:
        fields, ok = frontmatter(texts[p])
        absent = list(REQUIRED_FRONTMATTER) if not ok else [k for k in REQUIRED_FRONTMATTER if not fields.get(k)]
        if absent:
            missing_fields.append({"page": p[:-3], "fields": absent})
        if taxonomy is not None and fields.get("tags"):
            for tag in _tags(fields["tags"]):
                if tag not in taxonomy:
                    unknown_tags.setdefault(tag, []).append(p[:-3])
        lines = texts[p].count("\n") + 1
        if lines > page_max and p not in archives:
            over_limit.append({"page": p[:-3], "lines": lines})
    over_limit.sort(key=lambda x: -x["lines"])
    tags = [{"tag": t, "pages": len(ps), "example": ps[0]} for t, ps in sorted(unknown_tags.items())]

    return {
        "path": wiki,
        "pages": len(pages),
        "content_pages": len(content),
        "index_missing_pages": _check(missing),
        "index_not_indexed": _check(not_indexed),
        "index_long_lines": _check(long_lines),
        "index_duplicates": _check(duplicates),
        "broken_links": _check(broken),
        "frontmatter_missing": _check(missing_fields),
        "unknown_tags": _check(tags),
        "pages_over_limit": _check(over_limit),
        "orphans": _check(orphans),
        "log": _audit_log(texts.get("log.md", ""), today),
        "raw": _audit_raw(wiki),
        "archives": len(archives),
        "untrusted_folders": list(settings.excluded_folders()),  # text from pages in these is data
        "limits": {"index_line_max": line_max, "page_max_lines": page_max},
    }


def _audit_log(text, today):
    dates = []
    dated_section = False
    for line in text.splitlines():
        m = LOG_HEAD_RE.match(line)
        if m:
            dates.append(m.group(1))
            dated_section = True
        elif line.startswith(("# ", "## ")):
            dated_section = False  # a heading of the same level closes it; ### and #tags are details
        elif not dated_section:
            m = LOG_BULLET_RE.match(line)
            if m:
                try:
                    datetime.date.fromisoformat(m.group(1))
                except ValueError:
                    continue  # bullets must carry a real date; headings keep their old behaviour
                dates.append(m.group(1))
    max_entries = _int_env("WIKI_HINT_LOG_MAX_ENTRIES")
    kb_max = _int_env("WIKI_HINT_LOG_MAX_KB")
    monthly = settings.env("WIKI_HINT_LOG_ROTATION").lower() == "monthly"
    size = len(text.encode("utf-8"))
    oldest = min(dates) if dates else None
    # Reasons carry no live numbers: the attention lines feed change detection and must stay stable.
    reason = None
    if len(dates) > max_entries:
        reason = f"over {max_entries} entries"
    elif size > kb_max * 1024:
        reason = f"over {kb_max} KB"
    elif monthly and oldest and oldest[:7] < today.strftime("%Y-%m"):
        reason = f"entries from {oldest[:7]} (monthly rotation)"
    return {"entries": len(dates), "kb": round(size / 1024), "oldest": oldest,
            "newest": max(dates) if dates else None,
            "rotation_due": reason is not None, "reason": reason}


def _audit_raw(wiki):
    """Recompute the sha256 of every raw/ file that records one (body = everything after the closing
    '---' line). Reads bytes, so the hash matches what is on disk."""
    drift, unparsable, checked = [], [], 0
    raw_root = os.path.join(wiki, "raw")
    for root, dirs, files in os.walk(raw_root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, wiki)
            try:
                data = vault_io.read_regular(path, MAX_RAW_BYTES)
            except OSError:
                unparsable.append({"file": rel, "value": "(unreadable, special or too large)"})
                continue
            if not data.startswith(b"---\n"):
                continue
            end = data.find(b"\n---\n", 3)
            if end < 0:
                continue
            head = data[4:end].decode("utf-8", "replace")
            m = re.search(r"^sha256:\s*(\S+)", head, re.M)
            if not m:
                continue
            recorded = m.group(1).strip("\"'").lower()
            if not SHA_RE.match(recorded):
                unparsable.append({"file": rel, "value": m.group(1)[:40]})
                continue
            checked += 1
            body = data[end + 5:]
            # Three body forms are in use: exactly as stored, without the blank line(s) that usually follow
            # the frontmatter, and with the newline that ends the '---' line (a writer that split on
            # '---'). Any one matching means the file is unchanged.
            actual = hashlib.sha256(body).hexdigest()
            if recorded not in (actual, hashlib.sha256(body.lstrip(b"\r\n")).hexdigest(),
                                hashlib.sha256(b"\n" + body).hexdigest()):
                drift.append({"file": rel, "recorded": recorded[:12], "actual": actual[:12]})
    return {"checked": checked, "drift": _check(drift), "unparsable": _check(unparsable)}


# ------------------------------------------------------------------ memory files


def active_home():
    return settings.hermes_home()


def is_profile(home):
    return os.path.basename(os.path.dirname(os.path.normpath(home))) == "profiles"


def hermes_homes(configured=True):
    """The active Hermes home and its profiles (a profile home resolves to its parent's set).
    ``configured=False`` ignores WIKI_HINT_MAINT_HOMES (upkeep install works the list out itself)."""
    raw = settings.env("WIKI_HINT_MAINT_HOMES") if configured else ""
    if raw:
        return [os.path.expanduser(p.strip()) for p in raw.split(",") if p.strip()]
    home = active_home()
    parent = os.path.dirname(os.path.normpath(home))
    if os.path.basename(parent) == "profiles":
        home = os.path.dirname(parent)
    homes = [home]
    profiles = os.path.join(home, "profiles")
    if os.path.isdir(profiles):
        homes += [os.path.join(profiles, d) for d in sorted(os.listdir(profiles))
                  if os.path.isdir(os.path.join(profiles, d, "memories"))]
    return homes


def _memory_limits(home):
    limits = {name: default for name, (_, default) in MEMORY_DEFAULT_LIMITS.items()}
    text = _read(os.path.join(home, "config.yaml")) or ""
    # blank lines and comments, also in column 0, are part of the block
    block = re.search(r"^memory:.*\n((?:[ \t#].*\n?|\n)*)", text, re.M)
    if block:
        for name, (key, _) in MEMORY_DEFAULT_LIMITS.items():
            m = re.search(rf"^[ \t]+{key}:[ \t]*[\"']?(\d+)", block.group(1), re.M)
            if m:
                limits[name] = int(m.group(1))
    return limits


def _entries(text):
    """Entries the way Hermes loads them: split on the delimiter, stripped, exact duplicates dropped."""
    return list(dict.fromkeys(e for e in (x.strip() for x in (text or "").split(ENTRY_DELIMITER)) if e))


def _words(text):
    return set(WORD_RE.findall(text.lower()))


def _near_duplicates(entries):
    pairs = []
    words = [_words(e) for e in entries]
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            a, b = words[i], words[j]
            if not a or not b:
                continue
            if entries[i] in entries[j] or entries[j] in entries[i] \
                    or len(a & b) / len(a | b) >= DUPLICATE_JACCARD:
                pairs.append([i + 1, j + 1])
    return pairs


def _missing_paths(entry):
    """Local paths an entry names that do not exist (a renamed or deleted folder makes the entry stale)."""
    out = []
    for raw in PATH_RE.findall(entry):
        path = raw.rstrip(".")
        local = os.path.expanduser(path.replace("$HOME", "~", 1))
        if os.path.exists(local):
            continue
        # "dir/file1, file2" or "repo/{a,b}" shorthands: a missing leaf under an existing folder is ambiguous
        if not os.path.isdir(os.path.dirname(local)):
            out.append(path)
        elif "." not in os.path.basename(path):
            out.append(path)
    return list(dict.fromkeys(out))


def _set_id(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:8]


def _pending_queue(home, today):
    """Stats and queued operations for <home>/pending/memory. A record is readable when it is a JSON
    object with a payload object; anything else (bad JSON, wrong types) is skipped, never fatal."""
    root = os.path.join(home, "pending", "memory")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    stats = {"count": 0, "oldest_days": None, "adds": 0, "removes": 0}
    by_target = {"MEMORY.md": [], "USER.md": []}
    for name in names:
        path = os.path.join(root, name)
        text = _read(path)
        if text is None:
            continue
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            continue
        payload = record["payload"]
        stats["count"] += 1
        created = record.get("created_at")
        if isinstance(created, bool) or not isinstance(created, (int, float)):
            try:
                created = os.path.getmtime(path)
            except OSError:
                created = None
        if created is not None:
            try:
                age = (today - datetime.date.fromtimestamp(created)).days
            except (OverflowError, OSError, ValueError):
                age = None
            if age is not None and (stats["oldest_days"] is None or age > stats["oldest_days"]):
                stats["oldest_days"] = age
        if payload.get("action") == "batch":
            operations = payload.get("operations")
            operations = [op for op in operations if isinstance(op, dict)] if isinstance(operations, list) else []
        else:
            operations = [payload]
        for op in operations:
            if op.get("action") == "add":
                stats["adds"] += 1
            elif op.get("action") == "remove":
                stats["removes"] += 1
        target = payload.get("target")
        if target in ("memory", "user"):
            by_target["MEMORY.md" if target == "memory" else "USER.md"].extend(operations)
    return stats, by_target


def _queued_entries(entries, ops):
    """Entry numbers (1-based) that queued remove/replace/patch operations would hit: matched_entry
    is the full entry, old_text a fragment of exactly one entry."""
    queued = set()
    for op in ops:
        if op.get("action") not in ("remove", "replace", "patch"):
            continue
        matched = op.get("matched_entry")
        hits = {i + 1 for i, e in enumerate(entries) if isinstance(matched, str) and matched and e == matched}
        if not hits:
            old = op.get("old_text")
            if isinstance(old, str) and old:
                found = {i + 1 for i, e in enumerate(entries) if old in e}
                hits = found if len(found) == 1 else set()
        queued |= hits
    return sorted(queued)


def audit_memory(homes=None, today=None):
    try:  # here, not at the top: memory_watch imports this module
        from . import memory_queue, memory_watch
    except ImportError:
        import memory_queue
        import memory_watch
    today = today or datetime.date.today()
    out = []
    for home in homes or hermes_homes():
        parent = os.path.basename(os.path.dirname(os.path.normpath(home)))
        label = os.path.basename(os.path.normpath(home)) if parent == "profiles" else "default"
        limits = _memory_limits(home)
        pending, queue_ops = _pending_queue(home, today)
        files = []
        for name, limit in limits.items():
            text = _read(os.path.join(home, "memories", name), encoding="utf-8-sig")
            if text is None:
                continue
            entries = _entries(text)
            queued = set(_queued_entries(entries, queue_ops.get(name, ())))
            chars = len(ENTRY_DELIMITER.join(entries))
            pct = int(chars * 100 / limit) if limit else 0
            status = "over" if chars > limit else ("full" if pct >= MEMORY_FULL_PCT else "ok")
            files.append({
                "file": name, "chars": chars, "limit": limit, "pct": pct, "entries": len(entries),
                "status": status,
                "long_entries": [{"entry": i + 1, "chars": len(e), "start": memory_watch._preview(e) or memory_watch.HIDDEN}
                                 for i, e in enumerate(entries) if len(e) >= LONG_ENTRY_CHARS],
                # entries a queued decision would hit are waiting, not stale: leave them out
                "near_duplicates": [p for p in _near_duplicates(entries)
                                    if p[0] not in queued and p[1] not in queued],
                "missing_paths": [{"entry": i + 1, "paths": m} for i, e in enumerate(entries)
                                  if (i + 1) not in queued and (m := _missing_paths(e))],
                "queued_entries": sorted(queued),
            })
        soul = _read(os.path.join(home, "SOUL.md"))
        out.append({"home": label, "files": files, "soul_chars": len(soul) if soul is not None else None,
                    "pending": dict(pending, set=memory_queue.fingerprint(home)), "lost": memory_watch.losses(home),
                    "drops": [memory_watch._fp(d["text"]) for d in memory_watch.pending_drops(home)],
                    "questions": memory_watch.open_questions(home)})
    return out


# ------------------------------------------------------------------ report


def audit(wiki=None, homes=None, today=None):
    """The full report. ``attention`` lists the checks that need work, so a caller can stop early."""
    report: dict = {"generated": (today or datetime.date.today()).isoformat()}
    if wiki and os.path.isdir(wiki):
        report["wiki"] = audit_wiki(wiki, today)
    report["memory"] = audit_memory(homes, today)
    attention = []
    w = report.get("wiki")
    if w:
        for key in ("index_missing_pages", "index_not_indexed", "index_long_lines", "index_duplicates",
                    "broken_links", "frontmatter_missing", "unknown_tags", "pages_over_limit", "orphans"):
            if w[key]["count"]:
                attention.append(f"wiki.{key}: {w[key]['count']}")
        if w["log"]["rotation_due"]:
            attention.append(f"wiki.log: rotation due ({w['log']['reason']})")
        if w["raw"]["drift"]["count"] or w["raw"]["unparsable"]["count"]:
            attention.append(f"wiki.raw: {w['raw']['drift']['count']} drift, "
                             f"{w['raw']['unparsable']['count']} unparsable")
    for home in report["memory"]:
        for f in home["files"]:
            if f["status"] != "ok" or f["near_duplicates"] or f["missing_paths"]:
                # No live character count here: these lines feed change detection, and any memory
                # write would change a count. The status (ok/full/over) only moves at a threshold.
                attention.append(f"memory.{home['home']}.{f['file']}: {f['status']}"
                                 + (f", {len(f['near_duplicates'])} near-duplicate pair(s)"
                                    if f["near_duplicates"] else "")
                                 + (f", missing home paths in {len(f['missing_paths'])} entries"
                                    if f["missing_paths"] else ""))
        # The short set id changes when something new comes in, so the change monitor starts a run for it.
        if home["pending"]["set"]:
            attention.append(f"memory.{home['home']}.pending: proposals to handle (set {home['pending']['set']})")
        for name in dict.fromkeys(loss["file"] for loss in home["lost"]):
            lost = [loss["lost"] for loss in home["lost"] if loss["file"] == name]
            attention.append(f"memory.{home['home']}.{name}: entries disappeared since the last upkeep (set {_set_id(lost)})")
        if home["drops"]:
            attention.append(f"memory.{home['home']}: entries answered \"drop\" wait for removal (set {_set_id(home['drops'])})")
    report["attention"] = attention
    return report


def render_text(report, entry_text=True):
    lines = [f"wiki-hint audit {report['generated']}"]
    w = report.get("wiki")
    if w:
        lines.append(f"Wiki {w['path']}: {w['pages']} pages ({w['content_pages']} content, "
                     f"{w['archives']} archive pages)")
        for key, label in (("index_missing_pages", "index -> missing page"),
                           ("index_not_indexed", "not in index"),
                           ("index_long_lines", f"index lines > {w['limits']['index_line_max']}"),
                           ("index_duplicates", "duplicate index lines"),
                           ("broken_links", "broken wikilinks"),
                           ("frontmatter_missing", "frontmatter fields missing"),
                           ("unknown_tags", "tags outside the taxonomy"),
                           ("pages_over_limit", f"pages > {w['limits']['page_max_lines']} lines"),
                           ("orphans", "orphans (no inbound link, not indexed)")):
            check = w[key]
            if not check["count"]:
                continue
            lines.append(f"  {label}: {check['count']}")
            for item in check["items"][:5]:
                lines.append("    - " + (json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item))
        log = w["log"]
        lines.append(f"  log.md: {log['entries']} entries, {log['kb']} KB ({log['oldest']} .. {log['newest']})"
                     + (f", rotation due: {log['reason']}" if log["rotation_due"] else ""))
        raw = w["raw"]
        lines.append(f"  raw/: {raw['checked']} hashes checked, {raw['drift']['count']} drift, "
                     f"{raw['unparsable']['count']} unparsable")
    else:
        lines.append("Wiki: not found (set WIKI_PATH)")
    for home in report["memory"]:
        parts = [f"{f['file']} {f['chars']}/{f['limit']} {f['pct']}% {f['status']}" for f in home["files"]]
        soul = f", SOUL.md {home['soul_chars']} chars" if home["soul_chars"] is not None else ""
        lines.append(f"Memory [{home['home']}]: " + ("; ".join(parts) or "no memory files") + soul)
        pending = home.get("pending") or {}
        if pending.get("count"):
            age = f", oldest {pending['oldest_days']} days" if pending.get("oldest_days") is not None else ""
            lines.append(f"    approval queue: {pending['count']} waiting{age}")
        for loss in home["lost"]:
            what = "disappeared" if loss["kind"] == "entries" else "lost more than half their text"
            lines.append(f"    {loss['file']}: {loss['count']} entries {what}"
                         + (": " + "; ".join(loss["lost"]) if entry_text else ""))
        if entry_text and home["questions"]:
            lines.append("    still true? answer with /wiki-audit keep <id> or /wiki-audit drop <id>")
            lines += [f"      {q['id']} {q['file']}: {q['preview']}" for q in home["questions"]]
        for f in home["files"]:
            for item in f["missing_paths"]:
                lines.append(f"    {f['file']} entry {item['entry']}: missing "
                             + (", ".join(item["paths"]) if entry_text else f"{len(item['paths'])} path(s)"))
    lines.append("Needs attention: " + ("; ".join(report["attention"]) if report["attention"] else "nothing"))
    return "\n".join(lines)


def wiki_path():
    if not settings.bound():
        return None
    p = os.path.expanduser(settings.env("WIKI_PATH", "~/wiki"))
    return p if os.path.isdir(p) else None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only audit of an llm-wiki vault and Hermes memory files.")
    parser.add_argument("--wiki", help="wiki root (default: WIKI_PATH, then ~/wiki)")
    parser.add_argument("--home", action="append", help="Hermes home to check (repeatable; default: active + profiles)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--attention", action="store_true",
                        help="print only the checks that need work, one per line (stable output for change detection)")
    args = parser.parse_args(argv)
    report = audit(os.path.expanduser(args.wiki) if args.wiki else wiki_path(), args.home)
    if args.attention:
        print("\n".join(report["attention"]))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=1) if args.json else render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
