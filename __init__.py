"""wiki-hint - Hermes plugin.

Four hooks:
- on_session_end: the end of the upkeep cron job.
- transform_tool_result: after a `gh issue create|comment|close` or `gh pr merge|comment|close`, a
  one-line note to record a durable finding in the wiki with a link to the issue; capped per session.
- pre_llm_call: injects a short wiki reminder plus the most relevant wiki pages
  (keyword overlap with the user message), and a one-off "save this" nudge
  after a lot of research.
- post_tool_call: counts research tool calls per session and arms the nudge.

The plugin NEVER writes to the wiki itself; it only nudges the model towards
the llm-wiki skill (orient first, raw/ + sha256, update index/log). The
/wiki-audit command only reads, apart from recording a "keep" or "drop" answer in
the plugin's own state (see MAINTENANCE.md for the upkeep that acts on it).

One codebase for every install. Behaviour is configured via environment
variables (e.g. in ~/.hermes/.env), never by editing this file:
- WIKI_PATH                   wiki root (default: ~/wiki)
- WIKI_HINT_LANG              language of injected texts: "en" (default) or "nl"
- WIKI_HINT_NUDGE_THRESHOLD   research calls between save nudges (default: 3)
- WIKI_HINT_SKIP_SOURCES      comma-separated session sources that get no hints
                              (default: "subagent,tool,oneshot")
- WIKI_HINT_EXTRA_STOPWORDS   comma-separated words never used for matching
                              (default: empty; e.g. an own company name)
- WIKI_HINT_EXCLUDE           comma-separated wiki folders whose pages are never
                              suggested (default: "queries/dream")

They are read through hint_settings.py: in a gateway that serves several
profiles a profile's .env is not in os.environ.

Quiet where a hint cannot help: delegated subagents (platform "subagent"),
scripted runs started with `hermes chat --source tool` and finite one-shot runs
(`hermes chat -q`, `hermes -z`) get nothing, because they neither read nor save
wiki pages. Messages the harness writes itself (a finished background process or
delegation batch, a context-compaction summary, the cron job wrapper) get no
page suggestions; the first-turn reminder and the cron instruction still apply.

Matching v2: tokens are split on hyphens (wiki slugs such as
"pool-build-quote" count as the separate words pool/build/quote) and compared
prefix-tolerantly, so inflected forms (pump/pumps) match. Loose words also match
inside compounds (pump in sandfilterpump). Generic terms (very frequent in the
index) add to the score but never carry a match alone; at least one specific
term must appear in the page slug, and at least MIN_OVERLAP specific terms
must overlap (one shared word is a coincidence, not a topic). Multimodal user
messages (list of parts) are flattened instead of ignored; image descriptions
that Hermes prepends to the user's text are not matched.

The save nudge counts research tools by weight: a browser step counts for a
quarter, since most browser calls are page tests rather than research.
"""

import importlib
import json
import os
import posixpath
import re
import threading

try:
    from . import hint_settings as settings, vault_io
except ImportError:  # loaded by path (tests, probes) instead of as a plugin package
    import hint_settings as settings
    import vault_io

WIKI_FALLBACK = os.path.expanduser("~/wiki")
# Research tools and their weight towards the save nudge. One browser step is usually one of
# many clicks while testing a page (QA, not research), so it counts for a quarter.
RESEARCH_TOOLS = {"web_search": 1.0, "web_extract": 1.0, "session_search": 1.0, "browser_exec": 0.25}
DEFAULT_NUDGE_THRESHOLD = 3  # research calls before the save nudge
MAX_NUDGES_PER_SESSION = 3
CRON_SESSION_PREFIX = "cron_"  # Hermes cron sessions are named cron_<jobid>_<date>
MAX_INJECT_MATCHES = 3
MAX_LINE_CHARS = 220         # truncation length per injected index line
MAX_INDEX_BYTES = 1024 * 1024  # a larger index.md gives no page suggestions
MAX_INDEX_LINE_CHARS = 1_000   # matched per index line
MAX_MATCH_CHARS = 4_000      # of a longer message, only the first and last half of this are matched
MAX_WORD_PAIRS = 5_000_000   # message words x index words compared for one message, about a second at most
MIN_WORD_LEN = 3             # shorter (sub)words are noise
MIN_OVERLAP = 2              # content terms that must overlap
FUZZY_PREFIX = 5             # common prefix length for fuzzy matching
MIN_SUBSTR_LEN = 6           # min length for substring matching
COMMON_DF_FRACTION = 0.12    # word in > this share of the index = generic
COMMON_DF_MIN = 15           # ... but never below this page count (small wikis)
MAX_TRACKED_SESSIONS = 256   # per-session state is bounded (oldest dropped)
MAX_ISSUE_NOTES_PER_SESSION = 2
# A GitHub write (gh or a gh wrapper such as ghw) in a terminal command or an execute_code script.
# Crons and issue loops file their findings here. Other tools (write_file, delegate_task) may only
# mention such a command. `pr create` is left out: the work is not verified yet, it rarely led to a wiki
# write and it used up the cap before the merge. shortcut: edit/reopen/review and `gh api` are not
# matched; add them when runs file findings that way.
GH_WRITE_RE = re.compile(r"\bghw?\s+(?:issue\s+(?:create|comment|close)|pr\s+(?:merge|comment|close))\b")
GH_WRITE_TOOLS = {"terminal": "command", "execute_code": "code"}
DEFAULT_LANG = "en"
DEFAULT_SKIP_SOURCES = "subagent,tool,oneshot"
# Messages the harness writes itself start with one of these tags. Matching their wording
# against the index only produces noise; a real user message never starts this way.
# Case-sensitive on purpose: "[System note: ...]" may precede a real user message and is
# handled by WRAPPER_SPAN below instead.
SYSTEM_NOTE_RE = re.compile(r"^\s*\[(?:IMPORTANT|SYSTEM|CONTEXT COMPACTION|ASYNC DELEGATION)\b")
# Harness wrappers around (or in front of) real user text: a gateway "[System note: ...]" before a
# resumed message, the steer marker around a mid-turn message, the restated request after a
# compaction. Their own wording ("user", "system", "next", "tool") matched random pages; the
# wrapper is removed and only what follows is matched (nothing left: no page suggestions).
# Each kind is a pair (opener, closer) and _drop_spans removes the spans: one regex "opener, anything,
# closer" takes quadratic time on a message that repeats the opener, with the interpreter lock held.
WRAPPER_SPAN = (re.compile(r"\[(?:System note:|/?OUT-OF-BAND USER MESSAGE|STILL IN PROGRESS\b)", re.I),
                re.compile(r"\]"))
# A bare year ("2026") is in the slug of every dated page and in many questions: never a topic.
YEAR_RE = re.compile(r"^(?:19|20)\d\d$")
# Hermes prepends a vision model's description of an attached image to the user's text. That
# description is long and generic ("analysis", "provided", "page") and matched random pages;
# only the user's own words are matched. Full block first (the description may contain "]"),
# then failure notes, which can carry multi-line exception text but always end in "image_url: ...]".
# If Hermes changes the format, nothing is stripped (fails open, as before 1.5.0).
IMAGE_OPENER_RE = re.compile(r"\[The user (?:attached|sent) an image")
ATTACHMENT_BLOCK_SPAN = (IMAGE_OPENER_RE,
                         re.compile(r"\]\s*\[(?:If you need a closer look|Examine it)[^\]]*\]"))
ATTACHMENT_NOTE_SPAN = (IMAGE_OPENER_RE, re.compile(r"image_url:(?:(?!image_url:)[^\]\n])*\]"))

MESSAGES = {
    "en": {
        "nudge": (
            "[wiki-hint] You have done a lot of research in the past minutes "
            "({n}+ research calls). Evaluate NOW whether there are durable "
            "findings (new facts, decisions, working recipes, sources worth "
            "keeping). If so: save them proactively in the wiki at {wiki} "
            "following the llm-wiki skill (raw source with sha256, "
            "entity/concept page, update index.md + log.md). If not: carry on "
            "without mentioning this."
        ),
        "first_turn": (
            "[wiki-hint] The user keeps an llm-wiki (knowledge base) at {wiki}. "
            "Use it for research: orient via index.md, SCHEMA.md and the recent "
            "log.md before starting external research or creating new notes. "
            "Save durable findings proactively to the wiki (llm-wiki skill), "
            "not only in your answer."
        ),
        "cron": (
            "[wiki-hint] This is an unattended (scheduled or loop) run. The llm-wiki at {wiki} is the "
            "shared findings database of every run and agent. BEFORE you start: read index.md and the "
            "pages relevant to this task (earlier findings, pitfalls, decisions) so you do not redo "
            "research or open a duplicate issue. GitHub issues stay the place for work, status and "
            "reports. AFTER the task: knowledge that stays true once the issue is closed (a confirmed "
            "cause, a pitfall, a working recipe, a decision with its reason, a fact about a site or "
            "tool) also goes to the wiki, concisely, on the right concept/entity/query page (llm-wiki "
            "skill, no duplicate pages) with a link to the issue as source (#123 or its URL); add the "
            "page to index.md if new and one line to log.md (no run report). Never personal data, "
            "secrets, tokens or raw tool output. Nothing durable: write nothing and do not mention it."
        ),
        "issue": (
            "[wiki-hint] You just wrote to GitHub. If this holds a durable finding (a confirmed cause, "
            "pitfall, working recipe, decision with its reason, or a fact that stays true after the "
            "issue closes), also record it concisely in the wiki at {wiki} (right page, link to the "
            "issue as source, index.md/log.md per the llm-wiki skill). Status and progress stay in "
            "the issue. If not: carry on without mentioning this."
        ),
        "matches": (
            "[wiki-hint] Possibly relevant wiki pages at {wiki} "
            "(read these before external research):"
        ),
    },
    "nl": {
        "nudge": (
            "[wiki-hint] Je hebt de voorbije minuten veel opzoekwerk gedaan "
            "({n}+ research-calls). Evalueer NU of er duurzame "
            "bevindingen zijn (nieuwe feiten, beslissingen, werkende recepten, "
            "bronnen om te bewaren). Zo ja: bewaar ze proactief in de wiki onder "
            "{wiki} volgens de llm-wiki skill (raw-bron met sha256, "
            "entity/concept-pagina, index.md + log.md bijwerken). Zo nee: ga "
            "verder zonder hierover te melden."
        ),
        "first_turn": (
            "[wiki-hint] Er is een llm-wiki (kennisbank) onder {wiki}. "
            "Gebruik die bij opzoekwerk: oriënteer eerst via index.md, SCHEMA.md "
            "en recent log.md voordat je extern onderzoek start of nieuwe "
            "notities maakt. Duurzame bevindingen schrijf je proactief weg naar "
            "de wiki (llm-wiki skill), niet alleen in het antwoord."
        ),
        "cron": (
            "[wiki-hint] Dit is een onbewaakte run (cron of loop). De llm-wiki onder {wiki} is de gedeelde "
            "bevindingendatabase van alle runs en agents. VOORAF: lees index.md en de pagina's die bij deze "
            "taak horen (eerdere bevindingen, valkuilen, beslissingen), zodat je geen onderzoek overdoet of "
            "een dubbel issue opent. GitHub-issues blijven de plek voor werk, status en verslagen. ACHTERAF: "
            "kennis die blijft kloppen als het issue dicht is (een bevestigde oorzaak, een valkuil, een "
            "werkend recept, een beslissing met reden, een feit over een site of tool) gaat ook beknopt naar "
            "de wiki, op de juiste concept/entity/query-pagina (llm-wiki skill, geen dubbele pagina's) met "
            "een link naar het issue als bron (#123 of de URL); nieuwe pagina in index.md, één regel in "
            "log.md (geen runverslag). Nooit persoonsgegevens, secrets, tokens of ruwe tool-output. Niets "
            "duurzaams: schrijf niets en meld hier niets over."
        ),
        "issue": (
            "[wiki-hint] Je schreef net naar GitHub. Zit hier een duurzame bevinding in (bevestigde oorzaak, "
            "valkuil, werkend recept, beslissing met reden, feit dat blijft kloppen na het sluiten van het "
            "issue)? Leg die dan ook beknopt vast in de wiki onder {wiki} (juiste pagina, link naar het issue "
            "als bron, index.md/log.md volgens de llm-wiki skill). Status en voortgang blijven in het issue. "
            "Zo nee: ga verder zonder hierover te melden."
        ),
        "matches": (
            "[wiki-hint] Mogelijk relevante wiki-pagina's onder {wiki} "
            "(lees deze vóór extern opzoekwerk):"
        ),
    },
}


def _lang():
    lang = settings.env("WIKI_HINT_LANG").lower()
    return lang if lang in MESSAGES else DEFAULT_LANG


def _msg(key, **kw):
    return MESSAGES[_lang()][key].format(**kw)


def _skip_sources():
    raw = settings.raw("WIKI_HINT_SKIP_SOURCES")  # set but empty = skip nothing
    if raw is None:
        raw = DEFAULT_SKIP_SOURCES
    return {s.strip().lower() for s in raw.strip().strip("\"'").split(",") if s.strip()}


def _session_sources(platform):
    """Every name this session goes by: the hook's platform, the process environment, and the labels
    Hermes itself keeps. Inside the shared daemon a `--source tool` or one-shot run has platform "cli"
    and nothing in the environment; its creation label (the `source` of the session row) is on the
    turn's launch policy. A standalone CLI process has no policy; there Hermes derives the label.
    Each reader is optional: an older or changed Hermes just contributes nothing."""
    labels = [platform, os.environ.get("HERMES_SESSION_SOURCE")]
    try:
        from gateway.session_policy import active_policy
        labels.append(getattr(active_policy(), "source", None))
    except Exception:
        labels.append(None)
    try:
        from agent.session_source import session_source_for
        labels.append(session_source_for(platform))
    except Exception:
        labels.append(None)
    return {str(s or "").strip().lower() for s in labels}


def _skipped(platform):
    """True for a session whose source gets no hints (platform, or a source label of the session)."""
    skip = _skip_sources()
    return bool(skip and _session_sources(platform) & skip)


def _is_system_note(text):
    return bool(SYSTEM_NOTE_RE.match(text or ""))


def _strip_attachments(text):
    """Drop harness-written image descriptions and wrappers, keep what the user typed."""
    text = text or ""
    for opener, closer in (ATTACHMENT_BLOCK_SPAN, ATTACHMENT_NOTE_SPAN, WRAPPER_SPAN):
        text = _drop_spans(text, opener, closer)
    return text


def _drop_spans(text, opener, closer):
    """Replace every opener...closer span by a space, in linear time."""
    kept, pos = [], 0
    while True:
        start = opener.search(text, pos)
        end = start and closer.search(text, start.end())
        if not end:  # no closer after this opener means none after any later one
            return " ".join(kept + [text[pos:]])
        kept.append(text[pos:start.start()])
        pos = end.end()


def _extra_stopwords():
    """Per-install stopwords (WIKI_HINT_EXTRA_STOPWORDS, comma-separated): words that are in
    nearly every question on this install (an own company name) but in only a few page slugs,
    so the document-frequency rule does not see them as generic."""
    raw = settings.env("WIKI_HINT_EXTRA_STOPWORDS")
    return {w.strip().lower() for w in raw.split(",") if w.strip()}


def _nudges_in_history(history):
    """Save nudges already delivered in this conversation. The per-session counter lives in
    memory and starts at zero after a restart or /resume; the injected text is replayed in the
    history (api_content), so the cap is also enforced from there."""
    count = 0
    for msg in history or ():
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        for key in ("api_content", "content"):
            text = _flatten_message(msg.get(key))
            if any(marker in text for marker in NUDGE_MARKERS):
                count += 1
                break
    return count


def _nudge_threshold():
    """Read per call so a changed env takes effect without code edits."""
    try:
        n = int(settings.env("WIKI_HINT_NUDGE_THRESHOLD"))
    except ValueError:
        return DEFAULT_NUDGE_THRESHOLD
    return n if n >= 1 else DEFAULT_NUDGE_THRESHOLD


STOPWORDS = {
    # dutch
    "de", "het", "een", "van", "dat", "die", "met", "voor", "aan", "over",
    "naar", "op", "in", "uit", "bij", "als", "is", "ben", "zijn", "was", "were",
    "heb", "hebt", "hebben", "had", "would", "zou", "kun", "kan", "kunnen",
    "wordt", "worden", "werd", "maar", "ook", "nog", "al", "net", "wel", "niet",
    "wat", "hoe", "waar", "wanneer", "waarom", "wie", "mijn", "jouw", "zijn",
    "ons", "jullie", "daar", "hier", "daarna", "toen", "even", "gewoon", "zelf",
    "meest", "veel", "meer", "goed", "nieuw", "nieuwe", "blijf", "graag",
    "welke", "welk", "alle", "alles", "geen", "welke", "doen", "doe", "done",
    "ga", "gaan", "maak", "maken", "zoek", "zoeken", "vind", "vinden",
    "want", "omdat", "dus", "toch", "echt", "heel", "erg", "twee", "drie",
    # english
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "was",
    "were", "would", "could", "should", "about", "into", "your", "you", "are",
    "its", "not", "but", "can", "will", "just", "like", "what", "how", "where",
    "when", "why", "who", "them", "they", "there", "then", "than", "out",
    "which", "all", "any", "get", "got", "does", "did", "some", "such",
    # harness and chat vocabulary: in many messages, never the topic (measured 0 reads)
    "next", "user", "users", "system",
}

# Language-independent recognition of an injected save nudge: the text before its first field.
NUDGE_MARKERS = tuple(m["nudge"].split("{")[0].strip() for m in MESSAGES.values())

_lock = threading.Lock()
_index_cache = {"key": None, "entries": []}
_session_state = {}  # session_id -> {"count", "nudges", "pending", "shown", "issue_notes"}
_quiet_sessions = {}  # session ids of skipped sources (subagents, tool runs), bounded


def _wiki_path():
    if not settings.bound():
        return None
    p = os.path.expanduser(settings.env("WIKI_PATH")) or WIKI_FALLBACK
    return p if os.path.isdir(p) else None  # set but missing: no wiki, never another one


def _flatten_message(message):
    """pre_llm_call may receive a multimodal list (text/image parts);
    extract the text parts so turns with photos also match."""
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        parts = []
        for part in message:
            if isinstance(part, dict):
                text = part.get("text") or ""
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(part, str):
                parts.append(part)
        return " ".join(parts)
    return ""


def _tokenize(text):
    """Drop short (sub)words and stopwords; hyphenated slugs are split into
    their parts AND kept whole, so "fan-curves" matches "fan-curves", "fan"
    and "curves"."""
    text = _flatten_message(text)
    words = re.findall(r"[a-z0-9][a-z0-9\-]*", text.lower())
    tokens = set()
    for w in words:
        if len(w) >= MIN_WORD_LEN and w not in STOPWORDS and not YEAR_RE.match(w):
            tokens.add(w)
        for part in w.split("-"):
            if len(part) >= MIN_WORD_LEN and part not in STOPWORDS and not YEAR_RE.match(part):
                tokens.add(part)
    return tokens


def _fuzzy_eq(w, v):
    """Equal, common prefix >= FUZZY_PREFIX, the shortest is a prefix of the
    longest (pump/pumps), or the shortest is a substring of the longest
    (pump in sandfilterpump)."""
    if w == v:
        return True
    if len(w) < MIN_WORD_LEN or len(v) < MIN_WORD_LEN:
        return False
    if w in v or v in w:
        # do not let fragments introduced purely by the hyphen split match
        # loose fragments of another hyphenated slug
        return len(w) >= MIN_SUBSTR_LEN and len(v) >= MIN_SUBSTR_LEN
    k = max(FUZZY_PREFIX, min(len(w), len(v)) - 2)
    return w[:k] == v[:k]


def _overlap(a, b):
    """Number of terms in a with at least one (fuzzy) match in b."""
    count = 0
    for w in a:
        for v in b:
            if _fuzzy_eq(w, v):
                count += 1
                break
    return count


def _plain(line):
    """An index line as inert text. Hermes finds its own control frames as substrings of the stored user turn;
    all of them need a square bracket or a "---" followed by a space, so neither may come from the wiki."""
    line = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", re.sub(r"[\[\]]", "", line))
    return re.sub(r"-{3,}(?!\S)", "-", line).strip()


def _excluded(slug, folders, names):
    """True for any spelling of a page in an excluded folder: ./x, //, other case, or Obsidian's short links."""
    path = posixpath.normpath("/" + slug).lstrip("/").lower()
    return path.startswith(tuple(f.lower() for f in folders)) or path.removesuffix(".md") in names


def _excluded_names(wiki, folders):
    """The short links that reach a page in these folders: "name", "folder/name", ..."""
    names, root = set(), os.path.realpath(wiki)
    for folder in folders:
        top = os.path.join(wiki, folder)
        if not os.path.realpath(top).startswith(root + os.sep):
            continue  # a symlink out of the vault: do not walk somebody else's tree
        for base, _dirs, files in os.walk(top):
            for page in files:
                if page.endswith(".md"):
                    parts = os.path.relpath(os.path.join(base, page[:-3]), wiki).lower().split(os.sep)
                    names.update("/".join(parts[i:]) for i in range(len(parts)))
    return names


def _index_entries(wiki):
    """Parse index.md into (title, tokens, line) tuples; cached on mtime."""
    idx = os.path.join(wiki, "index.md")
    excluded = settings.excluded_folders()
    try:
        key = (idx, os.path.getmtime(idx), excluded)
    except OSError:
        return []
    with _lock:
        if _index_cache["key"] == key:
            return _index_cache["entries"]
    # Read and parse without the lock: every hook of this profile shares it.
    try:
        lines = vault_io.read_text(idx, MAX_INDEX_BYTES).split("\n")
    except (OSError, ValueError):
        return []
    names = _excluded_names(wiki, excluded)
    entries = []
    for line in lines:
        line = line[:MAX_INDEX_LINE_CHARS]
        m = re.match(r"\s*-\s*\[\[([^\]|#]+)", line)
        if not m:
            continue
        slug = m.group(1).strip()
        if _excluded(slug, excluded, names):
            continue
        title = slug.rsplit("/", 1)[-1].replace("-", " ")
        # index summaries can be very long; the injection stays short
        entries.append((title, _tokenize(slug), _tokenize(line), _plain(line)[:MAX_LINE_CHARS]))
    with _lock:
        _index_cache["key"] = key
        _index_cache["entries"] = entries
    return entries


def _match_window(text, size):
    """Attached file text comes before the user's own words, a pasted text usually after them: keep both ends."""
    if len(text) <= size:
        return text
    half = size // 2
    return text[:half] + " " + text[-half:]


def _query_words(text, entries):
    """The words of the match window; on a large index the window shrinks until the comparison fits the budget."""
    limit = max(MIN_OVERLAP, MAX_WORD_PAIRS // max(1, sum(len(tokens) for _, _, tokens, _ in entries)))
    size = MAX_MATCH_CHARS
    words = _tokenize(_match_window(text, size))
    while len(words) > limit:
        size = size * 3 // 4
        words = _tokenize(_match_window(text, size))
    return words


def _best_matches(user_message, entries):
    """Top index lines (unique, max MAX_INJECT_MATCHES).

    - Generic terms (in > COMMON_DF_FRACTION of the index) count towards the
      score but cannot carry a match.
    - At least one specific term must be in the page slug itself: a hit only
      in the summary is too weak.
    - Specific overlap >= MIN_OVERLAP. A single shared word, however rare, is
      not enough: measured on real sessions such lines were almost never read.
      (A hyphenated compound such as "stop-loss" counts as its parts.)
    - A compound query word ("self-host") does not double-count next to its
      own parts ("self", "host")."""
    q = _query_words(_flatten_message(user_message), entries)
    extra = _extra_stopwords()
    if extra:
        q = {w for w in q if w not in extra and not all(p in extra for p in w.split("-") if p)}
    if not q:
        return []
    hit_lists = []  # (matched query words, slug_tokens, line)
    for title, slug_tokens, tokens, line in entries:
        matched = {w for w in q if any(_fuzzy_eq(w, v) for v in tokens)}
        matched = tuple(sorted(
            w for w in matched
            if "-" not in w or not any(p in matched for p in w.split("-"))
        ))
        if matched:
            hit_lists.append((matched, slug_tokens, line))
    if not hit_lists:
        return []
    df = {}
    for matched, _, _ in hit_lists:
        for w in matched:
            df[w] = df.get(w, 0) + 1
    common_df = max(COMMON_DF_MIN, int(len(entries) * COMMON_DF_FRACTION))
    scored = []
    for matched, slug_tokens, line in hit_lists:
        specific = [w for w in matched if df[w] <= common_df]
        if len(specific) < MIN_OVERLAP:
            continue
        if not any(_fuzzy_eq(w, v) for w in specific for v in slug_tokens):
            continue
        scored.append((len(matched), " ".join(matched), line))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for _, _, line in scored:
        if line not in out:  # index.md may contain the same line twice
            out.append(line)
            if len(out) >= MAX_INJECT_MATCHES:
                break
    return out


def _state(session_id, create=True):
    """Per-session state; only created when there is something to remember
    (research calls or shown pages) and bounded at MAX_TRACKED_SESSIONS (least
    recently used is dropped). Call with _lock held."""
    key = session_id or "default"
    st = _session_state.pop(key, None)
    if st is None:
        if not create:
            return None
        st = {"count": 0, "nudges": 0, "pending": False, "shown": set(), "issue_notes": 0}
        while len(_session_state) >= MAX_TRACKED_SESSIONS:
            _session_state.pop(next(iter(_session_state)))
    _session_state[key] = st  # last = most recently used
    return st


def _mark_quiet(session_id):
    """Remember a skipped session (bounded) so post_tool_call does not count for it:
    that hook gets no platform, only the session id."""
    with _lock:
        _quiet_sessions.pop(session_id, None)
        while len(_quiet_sessions) >= MAX_TRACKED_SESSIONS:
            _quiet_sessions.pop(next(iter(_quiet_sessions)))
        _quiet_sessions[session_id] = True


def _post_tool_call(tool_name, args=None, session_id=None, **kwargs):
    weight = RESEARCH_TOOLS.get(tool_name)
    if not weight or _skipped(kwargs.get("platform")):
        return
    threshold = _nudge_threshold()
    with _lock:
        if session_id in _quiet_sessions:
            return
        st = _state(session_id)
        before = int(st["count"] // threshold)
        st["count"] += weight
        if int(st["count"] // threshold) > before and st["nudges"] < MAX_NUDGES_PER_SESSION:
            st["pending"] = True


def _transform_tool_result(tool_name=None, args=None, result=None, session_id=None, **kwargs):
    """After a GitHub issue/PR write, append a one-line wiki note to the tool result.

    pre_llm_call runs once per user turn, so a cron job or an issue-loop run (one long turn) never
    sees a nudge armed mid-run; the tool result is the only channel that reaches it while the
    finding is fresh. Capped per session; returns None (result unchanged) otherwise.

    Calls made from inside an execute_code script arrive without a session id and their result is
    parsed as JSON by the script: never touch those (the outer execute_code result gets the note)."""
    key = GH_WRITE_TOOLS.get(str(tool_name or ""))
    if not key or not session_id or not isinstance(result, str) or not isinstance(args, dict):
        return None
    if kwargs.get("status") not in (None, "", "ok") or not GH_WRITE_RE.search(str(args.get(key) or "")):
        return None
    if _skipped(None):  # this hook gets no platform; the session's source labels still apply
        return None
    wiki = _wiki_path()
    if not wiki:
        return None
    with _lock:
        if session_id in _quiet_sessions:
            return None
        st = _state(session_id)
        if st["issue_notes"] >= MAX_ISSUE_NOTES_PER_SESSION:
            return None
        st["issue_notes"] += 1
    return result + "\n\n" + _msg("issue", wiki=wiki)


def _is_cron(session_id, platform=None):
    return str(session_id or "").startswith(CRON_SESSION_PREFIX) or str(platform or "") == "cron"


def _is_unattended(session_id, platform=None):
    """Cron runs and one-shot runs (issue loops start `hermes -z/-q` per issue) work without a
    human; they get the cron instruction. One-shots only reach this when not skipped."""
    return _is_cron(session_id, platform) or "oneshot" in _session_sources(platform)


def _cron_instruction(wiki):
    return _msg("cron", wiki=wiki)


def _pre_llm_call(user_message, is_first_turn=False, session_id=None, **kwargs):
    if _skipped(kwargs.get("platform")):
        if session_id:
            _mark_quiet(session_id)
        return None
    wiki = _wiki_path()
    if not wiki:
        return None

    parts = []
    with _lock:
        st = _state(session_id, create=False)
        pending = bool(st and st["pending"])
    if pending and st is not None:
        # After a restart or /resume the in-memory count is gone; the history still has them.
        # Once the count reaches the cap, _post_tool_call arms nothing more for this session.
        earlier = _nudges_in_history(kwargs.get("conversation_history"))
        with _lock:
            # re-check: a concurrent turn of the same session may have taken it meanwhile
            if st["pending"]:
                st["pending"] = False
                st["nudges"] = max(st["nudges"], earlier) + 1
                pending = st["nudges"] <= MAX_NUDGES_PER_SESSION
            else:
                pending = False

    if pending:
        parts.append(_msg("nudge", wiki=wiki, n=_nudge_threshold()))

    if is_first_turn:
        parts.append(_msg("first_turn", wiki=wiki))

    if is_first_turn and _is_unattended(session_id, kwargs.get("platform")):
        parts.append(_cron_instruction(wiki))

    # Page suggestions on every turn (first included) with a relevant question.
    # Hermes replays earlier injections verbatim in the history (api_content),
    # so lines already shown this session are left out. A failure here must not
    # take the reminder / cron instruction down with it.
    try:
        text = _flatten_message(user_message)
        if _is_system_note(text):
            matches = []
        else:
            matches = _best_matches(_strip_attachments(text), _index_entries(wiki))
    except Exception:
        matches = []
    if matches:
        with _lock:
            st = _state(session_id)
            matches = [m for m in matches if m not in st["shown"]]
            st["shown"].update(matches)
    if matches:
        listing = "\n".join(f"  {m}" for m in matches)
        parts.append(_msg("matches", wiki=wiki) + "\n" + listing)

    if not parts:
        return None
    return {"context": "\n\n".join(parts)}


def _sibling(name):
    """A module next to this file, loaded on first use: the hooks themselves never need these."""
    try:
        return importlib.import_module(f".{name}", __package__)
    except ImportError:  # this file was loaded by path, not as a plugin package
        return importlib.import_module(name)


def _inert(text):
    """The reply as one code block. A gateway uploads every local path, MEDIA: tag and image tag it finds in a
    reply outside code, and the report quotes wiki text, memory text and the caller's own argument. Backticks
    would end the block; image tags are picked up even inside one."""
    text = re.sub(r"<(?!id>)", "\u2039", text.replace("`", "'").replace("![", "! ["))
    return f"```\n{text}\n```"


def _audit_command(raw_args="", **_kwargs):
    return _inert(_audit_reply(raw_args))


def _audit_reply(raw_args):
    """/wiki-audit: read-only health report of the wiki and this profile's memory files.

    ``--all`` adds the other profiles of the install (sizes only, no entry text: the command may run
    in a chat other people see), in the root profile only; ``--json`` returns the raw data for this profile.
    ``keep <id>`` / ``drop <id>`` answers a "still true?" question of the last upkeep report. It only records
    the answer: the next upkeep run removes a dropped entry.
    """
    try:
        m = _sibling("maintenance")
        args = str(raw_args or "").split()
        if args and args[0] in ("keep", "drop"):
            if len(args) != 2:
                return "usage: /wiki-audit keep <id> | drop <id>"
            home = m.active_home()
            # The root profile's upkeep asks for every profile; a named profile answers for itself only.
            homes = [home] if m.is_profile(home) else m.hermes_homes()
            for home in homes:
                result = _sibling("memory_watch").answer(home, args[1], args[0])
                if result["ok"]:
                    return f"Recorded: {args[0]} {result['file']} entry \"{result['preview']}\""
                if not result.get("unknown"):
                    break
            return f"Not recorded: {result['error']}"
        # Names of other profiles are for the root profile only, like the answers above.
        everything = "--all" in args and not m.is_profile(m.active_home())
        homes = m.hermes_homes() if everything else [m.active_home()]
        report = m.audit(_wiki_path(), homes)
        if "--json" in args and "--all" not in args:
            return json.dumps(report, ensure_ascii=False, indent=1)[:60_000]
        return m.render_text(report, entry_text="--all" not in args)
    except Exception as exc:  # a slash command must always answer
        return f"wiki-hint audit failed: {str(exc)[:300]}"


def register(ctx):
    ctx.register_hook("pre_llm_call", _pre_llm_call)
    ctx.register_hook("post_tool_call", _post_tool_call)
    ctx.register_hook("transform_tool_result", _transform_tool_result)
    if hasattr(ctx, "current_cron_execution"):
        def on_session_end(completed=None, failed=None, interrupted=None, **_kwargs):
            execution = ctx.current_cron_execution()
            if execution is not None:
                _sibling("upkeep").finish_run(execution.job_id, bool(completed) and not failed and not interrupted)
        ctx.register_hook("on_session_end", on_session_end)
    if hasattr(ctx, "register_command"):
        ctx.register_command("wiki-audit", handler=_audit_command,
                             description="Health report of the wiki and the memory files; keep/drop <id> "
                                         "records an answer that the next upkeep run acts on")
    if hasattr(ctx, "register_cli_command"):
        ctx.register_cli_command(name="wiki-hint", help="wiki-hint tools (upkeep, memory-edit, lock)",
                                 setup_fn=_cli_setup, handler_fn=_cli_handle,
                                 description="Set up the weekly wiki and memory upkeep: hermes wiki-hint upkeep install")


def _cli_setup(parser):
    _sibling("upkeep").setup_parser(parser)


def _cli_handle(args):
    return _sibling("upkeep").handle(args)
