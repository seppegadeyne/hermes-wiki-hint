# Changelog

## 1.12.1 (2026-12-31)

- The upkeep job checks its `llm-wiki` skill: `upkeep install` and the end of every run restore it from the
  archive or install it when it is missing, `upkeep status` shows it. A skill disabled in `config.yaml` stays off.

## 1.12.0 (2026-12-31)

Fixes from a security audit of 1.11.1. **Run `hermes wiki-hint upkeep install` again with your own options in
every profile with an upkeep job, also a paused one**: a plugin update does not change an existing job (#13).

- `/wiki-audit` replies are one inert code block (#12); `--all` works in the root profile only (#27).
- The upkeep job no longer has the vault as workdir (#13).
- Matching has a fixed budget: harness notes are removed in linear time, long messages are matched on their
  first and last part (#14).
- `upkeep.py` compiles on Python 3.11 again (#15).
- Vault files are read only when they are regular files within a size limit, and outside the shared lock (#16).
- A phrase in a page can no longer make Hermes refuse the upkeep, and a run that did not finish is tried
  again (#17).
- The loss guard gets a new baseline only after a report that came out (#18).
- Memory writes held by `memory.write_approval` are left to the operator (#19).
- `WIKI_PATH` set but missing: no wiki, instead of `~/wiki` (#20).
- Index lines are injected as plain text (#21).
- One bad queue record no longer blocks the others (#22). Backups have unique names, and
  `memory-edit purge --days N` deletes old history (#23). Wider secret screen (#24). Every spelling of an
  excluded folder is recognized (#25). Lease time and guard wait are bounded (#26). MIT text in LICENSE (#28).

## 1.11.1 (2026-12-30)

- Audit: a raw/ hash that includes the newline after the closing `---` is no longer reported as drift; the
  file itself is unchanged.

## 1.11.0 (2026-12-30)

- Fix: the plugin was silent for every named profile in a multiplexed gateway (the Hermes default),
  because it read `os.environ`, where Hermes does not put a profile's `.env`. All settings now go
  through Hermes' scope-aware reader (`hint_settings.py`). (#8)
- The GitHub note comes at `pr merge` instead of `pr create`. (#9)
- Pages under `queries/dream` are never suggested (`WIKI_HINT_EXCLUDE`); the upkeep treats such pages
  as data. (#7)
- Audit: dated bullets in `log.md` count as entries, and a log over `WIKI_HINT_LOG_MAX_KB` (100) is due
  for rotation. (#10)
- The upkeep run handles the memory approval queue: apply what loses nothing, save facts from proposals
  that can no longer be applied, ask about the rest (`upkeep install --ask-to <target>`). (#4, #11)
- `hermes wiki-hint memory-edit`: versioned change-set contract with a journal and an entry-level
  revert. (#5)
- `hermes wiki-hint lock`: lease on the vault for unattended writers; the upkeep job takes it. (#6)
- Loss guard: the report names memory entries that disappeared without a recorded change. (#2)
- "Still true?" questions for old memory entries, answered with `/wiki-audit keep|drop <id>`. (#3)
- Run `hermes wiki-hint upkeep install` once more after the update: the wrappers changed.

## 1.10.0 (2026-11-25)

Measured on three agents with a cron schedule and an issue loop (14 days): ~650 loop runs and ~85
cron runs per agent, hundreds of `gh issue create/comment` calls, and 0-3 wiki writes. The hook
was live (probed), but nothing reached the moment a finding was written down.

- New `transform_tool_result` hook: after a GitHub write (`gh`/`ghw` `issue|pr`
  `create|comment|close`) one note is appended to the tool result: a durable finding belongs in
  the wiki too, with the issue as source. Max 2 per session. The research nudge rides
  `pre_llm_call`, which runs once per user turn, so a cron or loop run (one turn) never got it.
- The cron instruction now treats the wiki as the shared findings database: read index.md and the
  relevant pages first, keep work and status in GitHub issues, and record knowledge that outlives
  the issue on the right page with a link to it. The old text ("no run log or status that already
  lives in GitHub") read as "findings in an issue do not belong in the wiki".
- One-shot runs get the same instruction when `oneshot` is not skipped (issue loops start one
  `hermes -z` per issue). Default skip list unchanged; such installs set
  `WIKI_HINT_SKIP_SOURCES=subagent,tool`.

## 1.9.1 (2026-11-10)

- The 1.9.0 fix for skipped sources did not work inside the shared daemon (found in review): there
  a `--source tool` or one-shot run has platform `cli`, an empty session-source variable, and
  Hermes' derived label is `cli` as well. The creation label is on the turn's launch policy, so it
  is now read from `gateway.session_policy.active_policy().source`; the derived label and the
  environment stay as fallbacks for a standalone CLI process and older Hermes versions.

## 1.9.0 (2026-11-10)

Measured on two weeks of real sessions: 1826 page lines shown, 167 read. 834 of them went to
`--source tool` runs that should have been silent, 33 to one-shot runs and 176 to delegation
results; those three groups read 7 lines together, of which at most 2 because of the hint.

- Skipped sources are recognised again. Chats now run inside a shared Hermes daemon whose own
  environment has no `HERMES_SESSION_SOURCE`, so every `hermes chat --source tool` run got the
  reminder and three page lines (278 runs, 0 read). The source label is now asked from Hermes
  (`agent.session_source.session_source_for`), with the environment as fallback.
- `oneshot` joins the default `WIKI_HINT_SKIP_SOURCES` (`subagent,tool,oneshot`): finite
  `hermes chat -q` / `hermes -z` runs read 0 of 33 lines and never saved. Set the variable to
  `subagent,tool` to keep hints there.
- `[ASYNC DELEGATION ...]` results (written by the harness when background subagents finish) get
  no page suggestions, like other system notes: 144 lines per-session, 6 counted as read, most of
  them pages the session already used before.

## 1.8.0 (2026-10-23)

Measured on 48 h of real sessions (166 page lines shown, 40 read): the new rules keep 37 of
the 40 read lines (1.7.1 kept 35) and show 32 fewer matches.

- Wrappers around user text (`[System note: ...]`, `[OUT-OF-BAND USER MESSAGE ...]`,
  `[STILL IN PROGRESS ...]`) are removed before matching. A gateway system note alone got
  6 page lines, none read; the user text inside a steer marker still matches.
- Bare years and `next`, `user`, `system` never count as matching terms (0 reads).
- `WIKI_HINT_EXTRA_STOPWORDS`: per-install words never used for matching.
- The save-nudge cap (3 per session) also holds after a restart or `/resume`: nudges already in
  the conversation history are counted. One long session got 7 nudges before.
- Skipped sources (subagents, tool runs) no longer keep nudge state in `post_tool_call`.

## 1.7.1 (2026-10-21)

- The install note on `approvals.cron_mode: deny` now says what it means: the upkeep's own commands
  are not flagged and run; only flagged shapes (heredocs, `xargs rm`) are refused. MAINTENANCE.md
  says to delete old backups with plain `rm`.

## 1.7.0 (2026-10-21)

- `hermes wiki-hint upkeep install|status|remove`: one command per install sets up (or updates,
  never duplicates) the weekly upkeep cron job and its two wrapper scripts; `--paused`, `--dry-run`,
  `--schedule`, `--homes all|self`, `--archive-glob`, `--deliver`. Warns when `approvals.cron_mode`
  is not `approve`.
- MAINTENANCE.md: vault backups are named with date and time and never overwritten (two runs on
  one day overwrote the first tarball in the end-to-end test).
- MAINTENANCE.md: "Working unattended" (no heredocs or `python3 -c` in cron runs; scripts + plan files).
- Tested end to end on a real install (5 profiles): a trial run brought 8 memory files from 95-106% to
  80-85% of their limit with every removed fact traced to a wiki page or skill, split 3 dated pages
  into statuslogs, fixed tags, index lines and a broken link; then the job installed by this command
  ran from the scheduler.

## 1.6.0 (2026-10-21)

- Upkeep audit: `maintenance.py` and the `/wiki-audit` slash command report, read-only, on the
  vault (index vs pages, broken wikilinks, frontmatter, tags outside the taxonomy, page size,
  log rotation, raw/ hash drift, orphans) and on `MEMORY.md` / `USER.md` of every profile (size
  against each profile's limits, long and near-duplicate entries, entries naming paths that no
  longer exist) plus `SOUL.md` size.
- MAINTENANCE.md: the playbook for a scheduled agent run that repairs what the audit lists
  (backup first, memory detail moved into the wiki with a pointer left behind, 15-page cap per
  run, re-audit, one log entry), and how to schedule it as a weekly cron job with the audit as
  script and as change monitor.
- Measured on a real vault (196 pages) and install (5 profiles): the audit runs in under a second;
  9 of 10 memory files were at 95% or more of their limit, one over it.
- `memory_edit.py`: lock-aware, exact-text, backed-up edits of memory files for the upkeep run
  (also for profiles the run is not in). The hooks never import it.
- `/wiki-audit` shows this profile's memory files only; `--all` adds other profiles without entry text.
- The hooks are unchanged.

## 1.5.0 (2026-10-19)

Measured on five days of cli/telegram sessions (490 page lines shown, 57 read later):

- A page match needs at least two specific overlapping terms. The single
  rare-term path is gone: those lines were read 1 time in 108.
- Image descriptions that Hermes prepends to a message are no longer matched
  against the index (1 read in 63 lines); the user's own words still are.
- A `browser_exec` step counts for a quarter towards the save nudge: 11 of
  14 nudges in 48 hours were armed (partly) by browser steps, mostly page tests
  (forms, landing pages), and only 2 of 14 nudges led to a wiki write.
- Replay: 490 -> 294 page lines (-40%) while keeping 52 of the 57 that were
  read; save nudges over the last 48 hours 13 -> 9.

## 1.4.0 (2026-10-17)

- No hints for delegated subagents and scripted `hermes chat --source tool`
  runs (`WIKI_HINT_SKIP_SOURCES`, default `subagent,tool`). In three days of
  sessions they received 110 hints and read none of the 285 pages shown.
- No page suggestions for harness-written messages (background-process
  notices, compaction summaries, the cron wrapper); reminder and cron
  instruction unchanged.
- Replay on those sessions: 396 -> 285 hinted messages, injected text -38%.
