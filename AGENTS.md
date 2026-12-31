# AGENTS.md - wiki-hint

Guidelines for anyone (human or AI agent) modifying this plugin.

## One codebase, no private copy

This repo is the single source of truth. Every install (workstation, VPS
profiles, other machines) runs exactly this code as a git install under
`~/.hermes/plugins/wiki-hint`. Install-specific behaviour lives in
environment variables, never in edits to `__init__.py`:

- `WIKI_PATH`: wiki root (default `~/wiki`).
- `WIKI_HINT_LANG`: `en` (default) or `nl`; texts live in `MESSAGES`.
- `WIKI_HINT_NUDGE_THRESHOLD`: research calls between nudges (default 3).
- `WIKI_HINT_SKIP_SOURCES`: session sources without hints (default
  `subagent,tool,oneshot`; matched against the hook's `platform`, Hermes'
  session source labels and `HERMES_SESSION_SOURCE`).
- `WIKI_HINT_EXTRA_STOPWORDS`: words never used for matching (default empty).
- `WIKI_HINT_EXCLUDE`: folders never suggested (default `queries/dream`).

Everything from the vault, a memory file, the queue or a chat is data from others. Read vault files through
`vault_io.py`, send every `/wiki-audit` reply through `_inert`, inject index lines through `_plain`, print the
report through `report._safe`, and never match a regex of the form "opener, anything, closer" on a message.

Read every setting and the Hermes home through `hint_settings.py`, never `os.environ`: in a gateway that
serves several profiles a profile's `.env` is not in the environment. 1.10.0 read `os.environ` and was
silent on nine installs for five weeks.

Rules:
- No private paths, hostnames or names in code, comments, tests or docs.
  Docstrings and comments are English. Add new user-facing text to every
  language in `MESSAGES`.
- Tests (every `test_*.py`, e.g. `for t in test_*.py; do python3 $t; done`,
  stdlib, offline, synthetic wiki and Hermes homes) must pass; assert on
  markers/slugs, not on the exact injected wording.
- Validate with `hermes plugins doctor <plugin-dir> --ci`.
- Bump `version` in `plugin.yaml` on every behaviour change.
- Python 3.11 is the oldest supported version: run `python3.11 -m py_compile *.py` before a release.

## Release flow

1. Edit, run tests + doctor, commit, push to `main`.
2. Every install updates with `hermes plugins check-updates` and
   `hermes plugins update wiki-hint`, then restarts its gateway (or starts a
   new CLI session) so the hooks reload.
3. Before pushing, grep the diff for private paths/names (`/home/`, host and
   person names); the only allowed hit is the author line.

## Behavior that must stay

- The plugin NEVER writes to the wiki itself; context injection via
  `pre_llm_call`, a note appended by `transform_tool_result` and observation via
  `post_tool_call` only. `maintenance.py`
  and `/wiki-audit` only read; `test_nothing_is_written` guards that.
  `memory_edit.py` is the upkeep run's write path for memory files (flock on
  `<file>.lock` like Hermes, exact-text matching, backups); the prompt and tool hooks never import it. Repairs
  belong to the scheduled run described in MAINTENANCE.md, not to plugin code.
- Injection stays short: max 3 index lines, each truncated to 220 chars.
- Save nudge: every N research calls (default 3; weighted, see
  RESEARCH_TOOLS), max 3 per session.
- Tunables are constants at the top of `__init__.py`; per-install settings
  are the env vars above.

## Matching (since 1.1.0, sharpened in 1.2.1)

- `_tokenize` splits hyphenated slugs (`pool-build-quote` -> pool, build,
  quote, and the whole) and drops stopwords/short words.
- `_fuzzy_eq`: equal, prefix-tolerant (pump/pumps), or substring containment
  (pump in sandfilterpump).
- `_best_matches`: terms in > COMMON_DF_FRACTION (12%, min COMMON_DF_MIN=15
  pages) of the index are generic: they score but never carry a match;
  at least one specific term must be in the slug; threshold 2 specific terms
  (the 1-rare-term path was removed in 1.5.0: read 1/108). A hyphenated query word
  does not double-count with its parts. Duplicate index lines are removed.
  Deterministic order via a sorted match-key tiebreaker.
- A page line already shown in a session is not shown again (Hermes replays
  earlier injections verbatim, so repeats only cost tokens).
- Per-session state is created lazily and bounded (MAX_TRACKED_SESSIONS, LRU).
- `WIKI_PATH` expands `~` and strips quotes; invalid UTF-8 in index.md does
  not break the hint.
- Multimodal user messages (list of parts) are flattened to text.
- Page matches fire on EVERY turn (first included) with a relevant question;
  trivial questions stay injection-free.

## Quiet sources and system notes (since 1.4.0)

- Measured on real sessions: subagents and `--source tool` runs read 0 of the
  pages they were shown and never saved to the wiki, while they took ~35% of
  the injected text. They are skipped by default.
- Harness-written messages (`[IMPORTANT`, `[SYSTEM`, `[CONTEXT COMPACTION`)
  get no page matches: their wording is not a user question.

## Image descriptions and browser weight (since 1.5.0)

- `[The user attached/sent an image ...]` blocks (vision descriptions written
  by cli/gateway) are stripped before matching; the user's own text matches.
- Save-nudge counting is weighted (`RESEARCH_TOOLS`): browser_exec = 0.25,
  because browser steps are mostly page QA, not research.
- Measure before tuning: replay real sessions (pages shown vs read later,
  nudges armed) against the old and the new code; keep a change only when it
  drops noise without losing lines that were actually read.

## Wrappers, years and the nudge cap (since 1.8.0)

- `WRAPPER_SPAN` removes `[System note: ...]`, the OUT-OF-BAND steer markers and
  `[STILL IN PROGRESS ...]` before matching; the user text they carry still matches.
  Measured: a gateway system note got 6 lines, 0 read.
- Bare years (`YEAR_RE`) and `next`/`user`/`system` never count (0 reads in 48 h).
- `WIKI_HINT_EXTRA_STOPWORDS` is the per-install escape for words such as an own
  company name; never hardcode such words.
- The nudge cap is enforced from `conversation_history` too (`NUDGE_MARKERS`, every
  language): the in-memory counter resets on restart or /resume and one session got 7.
- Skipped sources are remembered (`_quiet_sessions`, bounded) so `post_tool_call`
  keeps no state for them.

## Source label, one-shots and delegation results (since 1.9.0)

- `_session_sources` collects every name of the session: hook `platform`, `HERMES_SESSION_SOURCE`,
  the creation label on the turn's launch policy (`gateway.session_policy.active_policy().source`)
  and Hermes' derived label (`agent.session_source.session_source_for`). Chats run in a shared
  daemon where a `--source tool` or one-shot run has platform `cli` and no source in the
  environment; only the policy knows (1.9.0 read the derived label alone and still leaked, fixed
  in 1.9.1). Reading only `os.environ` let 278 `--source tool` runs through in two weeks (834
  lines, 0 read). Every audit: check that skipped sources have 0 hinted messages, on real
  sessions; a unit test with a faked reader proves nothing about what Hermes returns.
- `oneshot` is skipped by default (0/33 read, no saves).
- `[ASYNC DELEGATION` messages are system notes: no page matches (6/144 counted as read, mostly
  pages the session had already used).

## Findings database: GitHub writes and unattended runs (since 1.10.0)

- `transform_tool_result` appends the `issue` note to a terminal `command` / execute_code `code`
  matching `GH_WRITE_RE` (gh/ghw issue create|comment|close, pr merge|comment|close; `pr create` was
  dropped in 1.11.0: 4 of 104 notes led to a write, and it used up the cap before the merge); max MAX_ISSUE_NOTES_PER_SESSION,
  skipped, quiet and failed calls excluded. It only adds text to the result; it never writes.
- Never decorate a call without `session_id`: tool calls inside an execute_code script come that
  way and the script parses their result as JSON (the note would crash it after the issue exists).
- This hook gets no `platform`; subagents are excluded through `_quiet_sessions` (filled by
  `pre_llm_call` with the same session id).
- Why there: `pre_llm_call` runs once per user turn; cron and issue-loop runs are one turn, so a
  nudge armed mid-run never arrives. The tool result is the only mid-run channel.
- `_is_unattended` = cron or a `oneshot` source label; those get the cron instruction on the
  first turn. The default skip list still contains `oneshot` (one-shots read 0/33 on one install); loop
  installs set `WIKI_HINT_SKIP_SOURCES=subagent,tool`.
- GitHub issues stay the work queue; the wiki holds knowledge that outlives an issue and links to
  it. Never phrase the instructions as "not in the wiki because it is already in GitHub".
- Measuring: some Hermes builds keep no `api_content`, so hints are not in state.db there, but the
  GitHub note is part of the stored tool result. Zero notes in weeks of `gh` writes means the hook is
  dead. The only proof is a real run (`hermes -p <profile> -z` that quotes its `[wiki-hint]` texts); a
  probe that loads the profile's .env itself hides exactly the bug it should find.

## Cron mode (since 1.2.0)

- `_is_cron` recognises cron sessions by the `cron_` session-id prefix or
  `platform == "cron"`; the instruction is injected on the first turn only.
- Keep it short and silent-by-default: finish the task first, only record
  durable facts, never personal data, secrets or run logs.
- Do not add wiki lines to individual cron prompts; this hook is the single
  place for that behaviour.

## Upkeep audit (since 1.6.0)

- `upkeep.py` backs the `hermes wiki-hint upkeep` CLI command (register_cli_command). It is the only
  place that creates cron jobs; it finds its job by the report script name, so install stays
  idempotent. Tests replace its `_cron()` with a fake job store; never touch a real jobs.json in tests.

- `maintenance.py` is stdlib-only and read-only. Memory size is counted like
  Hermes (`tools/memory_tool_store.py`: entries split on `\n§\n`, stripped,
  re-joined); limits come from each home's `config.yaml` `memory:` block.
- raw/ hashes: the body after the closing `---` line, accepted as stored,
  without its leading blank lines, or with the newline that ends the `---` line (all exist in real vaults).
- Code spans and fences are ignored for wikilinks (schema examples are not links).
- Settings are env vars (`WIKI_HINT_INDEX_LINE_MAX`, `WIKI_HINT_PAGE_MAX_LINES`,
  `WIKI_HINT_LOG_MAX_ENTRIES`, `WIKI_HINT_LOG_ROTATION`, `WIKI_HINT_ARCHIVE_GLOB`,
  `WIKI_HINT_MAINT_HOMES`), never code edits per install.

- Read CONSTRAINTS.md before writing code. Never weaken it to make a change pass; tightening is fine.

## Upkeep modules (since 1.11.0)

- `report.py` = the cron report step (lock, audit, questions) and its `--check` monitor. `maintenance.py`
  stays read-only; the state of the loss guard lives in `$HERMES_HOME/plugin-data/wiki-hint/`.
- Attention lines feed change detection: no live number that moves by itself, but work that returns with
  the same wording (queue, losses, drops) needs a set id, or the monitor sees "unchanged" and skips the run.
- The lease and the new baseline are handled by `on_session_end` of the upkeep job (`upkeep.finish_run`).

## Tried and rejected (measure before trying again)

- IDF ranking and more stopwords (five weeks, 1,755 lines, 11% read): same read rate; a higher threshold
  only trades read lines for shown lines.
- Page matches for cron jobs from the task text behind the harness preamble: 51 of 810 lines read (6%).

## Upkeep safety (review of 1.11.0)

- Hermes' own memory tool writes no journal, so a "loss" can be a deliberate removal: report, never restore.
- End a run through its own wrapper (`report.py --finish|--release`), never by recomputing vault or homes in
  the plugin: install options may differ from the environment, and the lease then stays for 3 hours.
- Question ids come from the entry's fingerprint; numbers hit the wrong entry across profiles and weeks.
