# hermes-wiki-hint

A [Hermes Agent](https://hermes-agent.nousresearch.com) plugin that nudges the
agent to actually *use* an llm-wiki (Karpathy-style knowledge base of
interlinked markdown pages) instead of re-doing external research from scratch
— and to proactively file durable findings back into the wiki.

## Why

If you keep a wiki (see the `llm-wiki` skill pattern), the agent often
forgets it exists mid-task: it searches the web for things already written
down, and it finishes a research-heavy session without saving anything.
This plugin makes the wiki visible at the moments that matter, without
writing anything itself.

## What it does

Four lifecycle hooks (the fourth, `on_session_end`, only ends the upkeep cron job) and one slash
command (`/wiki-audit`, see Upkeep below), no tools:

- **`pre_llm_call`** (context injection):
  - *First turn of a session*: injects a short reminder that a wiki exists at
    `$WIKI_PATH`, and to orient via `index.md` / `SCHEMA.md` / recent `log.md`
    before external research.
  - *Every turn (first included) with a relevant question*: parses `index.md`
    and scores each entry against the user message:
    - Hyphenated wiki slugs are split (`pool-build-quote` also matches
      "pool", "build", "quote"), so hyphens no longer hide matches.
    - Prefix-tolerant comparison catches inflected forms (pump/pumps,
      cheap/cheaper) and loose words match inside compounds
      (pump in "sandfilterpump").
    - At least two specific terms must overlap. A single shared word, even a
      rare one, is a coincidence: measured on real sessions such lines were
      read 1 time in 108.
    - Image descriptions that Hermes prepends to a message
      (`[The user attached an image. ...]`) are not matched; only the words
      the user typed count.
    - Injects up to 3 matching page lines (truncated to 220 chars each);
      trivial questions ("capital of France") inject nothing.
  - *First turn of an unattended run* (cron: session id starts with `cron_`
    or platform is `cron`; one-shot runs such as an issue loop's `hermes -z`
    per issue, when `oneshot` is not in `WIKI_HINT_SKIP_SOURCES`): treats the
    wiki as the shared findings database. Read index.md and the relevant
    pages before starting (no redone research, no duplicate issues); GitHub
    issues stay the place for work and status, but knowledge that stays true
    after the issue closes also goes to the wiki with a link to the issue
    (no personal data, secrets or run reports; silent when there is nothing
    worth saving). This keeps the behaviour central, so individual cron
    prompts need no wiki lines.
- **`transform_tool_result`**: after a tool call that writes to GitHub
  (`gh`/`ghw` `issue create|comment|close` or `pr merge|comment|close`, in a
  terminal command or an execute_code script) one short note is appended to the result: a durable
  finding in that issue also belongs in the wiki, with the issue as source.
  Max 2 per session. `pre_llm_call` only runs once per user turn, so in a
  cron job or a loop run (one long turn) this is the only moment a reminder
  arrives while the finding is fresh.
- **`post_tool_call`** (observer): counts research tool calls
  (`web_search`, `web_extract`, `session_search`; a `browser_exec` step counts
  for a quarter, since most browser calls test a page rather than research)
  per session. Every N calls (default 3, configurable) arms a one-shot nudge in the next turn: "evaluate NOW
  whether durable findings should be saved to the wiki, following the
  llm-wiki skill". Max 3 nudges per session, so it never becomes noise.

The plugin **never writes to the wiki**. It only injects context; the agent
does the actual filing through its normal wiki workflow (raw source + sha256,
entity/concept page, index.md + log.md updates).

## Upkeep: wiki and memory files

The hooks keep the wiki in use; they do not keep it tidy. Over time index lines go stale, links
break, pages grow past what anyone reads, and Hermes' always-loaded `MEMORY.md` / `USER.md` fill
up until new memories are refused. Two read-only pieces help:

- `maintenance.py`: an audit of the vault (index vs pages, broken wikilinks, frontmatter, tags
  outside the `SCHEMA.md` taxonomy, page size, `log.md` rotation, `raw/` sha256 drift, orphans)
  and of the memory files of every profile (size against the limits in each profile's
  `config.yaml`, counted the way Hermes counts them, long entries, near-duplicates, entries naming
  paths that no longer exist, `SOUL.md` size). `--json` for the data, `--attention` for a short
  stable list (good for change detection).
- `/wiki-audit` (slash command): the same report inside a session, for this profile's memory
  files; in the root profile `/wiki-audit --all` adds the other profiles (sizes only, no entry text).
  The reply, also `--json`, is one code block, so that a chat platform shows it as text only. On a chat other
  people can use, set an admin list: `keep` and `drop` decide about memory entries.
- `memory_edit.py`: the only way the upkeep run edits `MEMORY.md` / `USER.md`. It takes Hermes'
  own file lock, matches entries by exact text (entries a live session adds meanwhile survive),
  keeps the 4 newest backups (and the first of the day) and writes atomically. Other plugins use it through
  `hermes wiki-hint memory-edit` ([contract](docs/memory-change-set.md)).
- `memory_watch.py`: remembers (hashed) what the memory files looked like after the last upkeep. The
  report names entries that disappeared without a recorded change, and asks about a few old ones:
  "still true?". Answer with `/wiki-audit keep <id>` or `/wiki-audit drop <id>`; nothing is removed
  without an answer, and the next upkeep run does the removing.
- `memory_queue.py`: Hermes stages every edit or removal its background review proposes for your
  approval. The upkeep run goes through that queue: it applies what loses nothing, saves facts from
  proposals that can no longer be applied, and asks you about the rest (at most 3 questions a week;
  no answer in 30 days = memory stays as it is). Closed proposals are archived, not deleted.
  Writes held by `memory.write_approval` stay with you.
- Text you remove from memory stays readable for a while: in up to 200 journal records, the backups next to
  the memory files and the archived proposals. `hermes wiki-hint memory-edit purge --days 30` deletes what is
  older (`--days 0`: all of it). Run it right after an upkeep: the loss guard uses the journal to tell a
  removal from a loss, and its own 60-character previews are only renewed by a completed upkeep.
- `wiki_lock.py`: a lease file so two unattended writers never work in the vault at the same time
  (`hermes wiki-hint lock acquire|release|status`; the protocol is in the module's docstring).

The audit never writes, and the command only records a `keep` or `drop` answer in the plugin's own state. Repairs are done by a scheduled agent run that follows
[MAINTENANCE.md](MAINTENANCE.md): backup first, move memory detail into wiki pages and leave a
pointer, fix the index and links, rotate the log, a limit of 15 pages per run, then re-audit and
log what changed.

### Turn the upkeep on (once per install)

Hermes plugins cannot schedule jobs themselves, so the upkeep is an ordinary cron job. One command
sets it up in the profile you run it in:

```bash
hermes wiki-hint upkeep install --paused        # create it paused, look at it first
hermes cron run <job_id>                        # optional trial run
hermes cron resume <job_id>                     # start the weekly schedule
```

`install` writes two small wrappers into the profile's `scripts/` folder (the audit report for
the agent, and the short attention list as change monitor, so a week without changes costs no
agent run) and creates the job: Sunday 05:30, skill `llm-wiki` (restored or installed when it is missing), no workdir, delivery
`local`. Running it again updates the same job (it never makes a second one), keeps a pause, and
picks up new settings. The wrappers call `report.py` of the installed plugin, so
`hermes plugins update wiki-hint` needs no reinstall (except once when coming from a version before
1.12.0: those jobs have the vault as workdir, see the changelog; repeat your own options).

| Option | Default |
| --- | --- |
| `--schedule '<cron>'` | `30 5 * * 0` (profile timezone) |
| `--wiki <path>` | `WIKI_PATH` |
| `--homes all\|self` | `all` from the root profile (memory files of every profile), `self` from a named profile |
| `--archive-glob '<glob>'` | `WIKI_HINT_ARCHIVE_GLOB`, e.g. `'*-statuslog-*'` |
| `--deliver <target>` | `local` (e.g. `telegram` for the report) |
| `--ask-to <target>` | `WIKI_HINT_ASK_TO`; where the run's questions go, e.g. `telegram` (nothing is sent without questions) |
| `--paused`, `--dry-run` | create paused; print what would be written |

`hermes wiki-hint upkeep status` shows the job and its last run; `hermes wiki-hint upkeep remove`
deletes it and its wrappers. The prompt follows `WIKI_HINT_LANG` (`en`/`nl`). The run edits files
and runs `memory_edit.py`/`tar` unattended: `install` warns when the profile's
`approvals.cron_mode` is not `approve`. One upkeep job per install is enough when it runs in the
root profile with `--homes all`; a profile with its own vault gets its own job with `--homes self`.

## Install and update

```bash
hermes plugins install seppegadeyne/hermes-wiki-hint --enable
hermes plugins check-updates      # is there newer code on GitHub?
hermes plugins update wiki-hint   # pull it
```

Already have a self-cloned copy in `~/.hermes/plugins/wiki-hint`? Run
`hermes plugins adopt wiki-hint` to make it a tracked git install.

Hermes updates git installs by itself by default, so what is on the main branch reaches every install within
about a day, including the playbook of the unattended upkeep. Turn that off in Hermes, or install from your
own fork, when you want to review updates first. An update reloads the plugin in the running gateway.
Validate with `hermes plugins doctor ~/.hermes/plugins/wiki-hint --ci`.

## Configuration

Everything is configured through environment variables (for example in
`~/.hermes/.env`, or a profile's `.env`); the same code runs on every install.
In a gateway that serves several profiles, each profile gets its own values.

- `WIKI_PATH`: wiki root (an existing directory; `~` and quotes are handled).
  Default: `~/wiki`. When it is set but the folder is missing, no wiki is used. Set it in every profile that
  serves other people: without it such a profile gets the wiki in the home folder too.
- `WIKI_HINT_LANG`: language of the injected texts, `en` (default) or `nl`.
- `WIKI_HINT_NUDGE_THRESHOLD`: research calls between save nudges
  (default `3`).
- `WIKI_HINT_SKIP_SOURCES`: comma-separated session sources that get no hints
  (default `subagent,tool,oneshot`). Delegated subagents, scripted
  `hermes chat --source tool` runs and finite one-shot runs (`hermes chat -q`,
  `hermes -z`) never read or save wiki pages, so a hint there only costs
  tokens. Set it to an empty value to hint everywhere. An agent whose issue
  loop runs as one-shots should use `subagent,tool`, so the loop gets the
  unattended-run instruction and the GitHub-write note.
- `WIKI_HINT_EXTRA_STOPWORDS`: comma-separated words never used for page
  matching on this install (default empty). Meant for words that are in almost
  every question but in only a few page names, such as your own company name.
- `WIKI_HINT_EXCLUDE`: comma-separated wiki folders whose pages are never
  suggested (default `queries/dream`: pages another plugin writes unattended).

Messages the harness writes itself (a finished background process, a context
compaction summary, the cron job wrapper; they start with `[IMPORTANT`,
`[SYSTEM` or `[CONTEXT COMPACTION`) get no page suggestions. The first-turn
reminder and the cron instruction still apply. Wrappers around real user text
(`[System note: ...]`, `[OUT-OF-BAND USER MESSAGE ...]`, `[STILL IN PROGRESS ...]`)
are removed and only the user's own words are matched. Bare years never count.
Of a message over 4,000 characters only the first and last part is matched, and an
`index.md` over 1 MB gives no suggestions. Lines are injected as plain text, without brackets.

The cap of save nudges per session also holds after a restart or `/resume`: the
nudges already in the conversation history are counted.

Further tunables are constants at the top of `__init__.py`:
`MAX_NUDGES_PER_SESSION`, `MAX_INJECT_MATCHES`, `MAX_LINE_CHARS`,
`RESEARCH_TOOLS` (tool weights), `MIN_OVERLAP`, `COMMON_DF_FRACTION` / `COMMON_DF_MIN` (terms
that are very frequent in the index count towards the score but never carry a
match alone), `MIN_WORD_LEN`, `FUZZY_PREFIX`, `MIN_SUBSTR_LEN`,
`MAX_TRACKED_SESSIONS`. A match additionally requires at least one specific
term in the page slug itself, not only in the index summary. A page line shown
once in a session is not injected again (Hermes replays earlier injections).

Injected context is appended to the user message (not the system prompt), so
prompt caching stays intact, and Hermes spills anything over 10k chars to a
file — this plugin stays far below that.

## Requirements

- Hermes Agent with the plugin system (`~/.hermes/plugins/` discovery).
- Python 3.11 or newer, stdlib only.

## License

MIT