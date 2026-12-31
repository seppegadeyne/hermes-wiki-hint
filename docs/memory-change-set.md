# Memory change-set contract (version 1)

The stable way for another program to change `MEMORY.md` / `USER.md` in a Hermes home, with a
journal and a targeted revert. Implemented in `memory_edit.py`: `apply_change_set(home, change_set)`,
`revert_change(home, change_id, caller)` and `contract_main(argv, home)`.

## Version discovery

`contract_main(["--contract"], home)` prints `{"contract_version": 1}`. In Python:
`memory_edit.CONTRACT_VERSION`.

## Commands

| Command | Does |
|---|---|
| `apply <change-set.json\|->` | apply a change set (`-` reads stdin) |
| `revert <change-id> [--caller TAG]` | undo one change (default caller `operator`) |
| `show [--file MEMORY.md\|USER.md]` | entries and sizes, per file, under `files` |
| `purge --days N` | delete journal records, backups and archived proposals older than N days |
| `--contract` | the version |

Each prints exactly one JSON object. `--json` is accepted and ignored.

## Change set

```json
{"contract_version": 1,
 "caller": "my-tool:run-17",
 "file": "MEMORY.md",
 "add": ["a new entry"],
 "replace": [{"old": "exact current entry", "new": "its new text"}],
 "remove": ["exact current entry"],
 "limit": 2200}
```

- `contract_version`, `caller`, `file`, `limit` are required; at least one operation is too.
- `caller` matches `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$`.
- `file` is `MEMORY.md` or `USER.md`; `limit` is a positive integer (characters, counted like Hermes);
  the limit in the profile's `config.yaml` applies when it is lower.
- Unknown keys, wrong types and blank texts are `invalid`; nothing is touched.
- Order: replaces, then removes, then adds. `old` and `remove` texts must match exactly one entry.

## Result

Every result has `status` and `contract_version`.

| status | exit | meaning |
|---|---|---|
| `applied` | 0 | written |
| `unchanged` | 0 | nothing to do (also `show`) |
| `error` | 1 | I/O or decoding problem (`error`) |
| `invalid` | 2 | bad change set, usage or unknown change id (`error`) |
| `conflict` | 3 | the file does not allow it (`conflicts`: short reasons) |
| `over_limit` | 4 | result longer than `limit` (`error`) |

`applied` adds `change_id`, `chars_before`, `chars_after`, `entries` (count) and `backup` (path of
the previous version, `null` if there was no file; the name is never used again). `unchanged` after a change set has the sizes,
without `change_id` and `backup`. Only `applied` writes. Emptying a file is a `conflict`.

If the memory file was written but the journal was not, the status is still `applied`, with
`change_id: null` and `journal_error`. That change cannot be reverted by id; use `backup`.

## Journal

`<home>/plugin-data/wiki-hint/memory-changes.jsonl` (folder 0700, file 0600), one object per line:

```json
{"id": "a1b2c3d4e5f6", "at": 1790000000.0, "caller": "my-tool:run-17", "file": "MEMORY.md",
 "added": [], "replaced": [{"old": "...", "new": "..."}], "removed": [], "reverts": null}
```

- It records the net difference, not the request: adding an existing entry records nothing;
  replacing an entry with the text of another existing entry records the old one as `removed`.
- The newest 200 records are kept; older changes can no longer be reverted. Corrupt lines are skipped.
- The path-based `memory_edit.py apply` also journals files directly under a `memories/` folder
  (caller from the plan, default `memory_edit`). `restore` journals nothing.

## Revert

A revert is not a file restore: entries added since stay.

- It removes what the change added, puts old texts back for replaced entries (in place) and
  re-adds removed entries (at the end).
- All or nothing. It is a `conflict` when an added or replacement entry was edited or removed, a
  removed or old text is present again, the change was reverted before, or the file would end up
  empty (so the first add into an empty file cannot be reverted).
- No limit is checked; read `chars_after`.
- A revert is journalled too, with `reverts` set to the reverted id, and has its own `change_id`.
