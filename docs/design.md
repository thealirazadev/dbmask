# Design - dbmask (CLI UX)

dbmask is an operator tool that will mostly run inside CI logs and terminal scrollback. The UX
priorities, in order: never surprise (especially about what will be written where), be readable in
a plain log file, and make failure output actionable without a manual.

## Command tree

```
dbmask [--config PATH] COMMAND
  init    --url URL [-o dbmask.toml] [--force]
  check   --url URL
  mask    --url URL [--dry-run] [--resume] [--report PATH] [--allow-remasked]
  pump    --source-url URL --target-url URL [--dry-run] [--report PATH]
  verify  --url URL [--source-url URL]
```

- `--config` defaults to `./dbmask.toml`. Every `--*url` flag falls back to its env var
  (`DBMASK_URL`, `DBMASK_SOURCE_URL`, `DBMASK_TARGET_URL`); the README recommends env vars so
  credentials stay out of shell history. The secret is env-only: `DBMASK_SECRET`, no flag.
- `--allow-remasked` exists solely for test environments and is called out as dangerous in
  `--help`; there is deliberately no `--force` on `mask` or `pump`.

## Output channels

- **stdout**: human-readable results (plans, summaries, findings tables). Stable enough to read,
  not a machine interface; scripts should consume exit codes and `--report` JSON.
- **stderr**: logfmt progress lines and the single final error line on failure.
- Color: bold/red/green via Click only when stdout is a TTY; `NO_COLOR` respected; content is
  identical with color off. No spinners, no progress bars, no cursor tricks: a batch commit logs
  one line, which is what you want in CI scrollback.

## States and example output

`check` success (exit 0):

```
dbmask check against postgresql://app_staging
  34 columns configured across 6 tables
  strategies: fake_email 3, fake_name 2, fake_phone 1, fake_address 4, hash 2, redact 1, null 2, keep 19
  drift: none. compatibility: ok. safety pattern: matched.
```

`check` with drift (exit 3), PII findings first, one line per finding, machine-greppable prefix:

```
finding[pii-drift]    users.ssn            not in config; name matches pattern "ssn"; strategy required
finding[drift]        orders.gift_note     not in config; add a strategy or explicit keep
finding[compat]       users.email          unique index ix_users_email but unique = true not set
error[E_DRIFT]: 3 findings (1 pii). fix dbmask.toml and re-run check.
```

`mask --dry-run` runs the preflight findings, prints the tables it would mask in order, then
`no rows were read or written`, and stops (exit 0).

`mask` progress (stderr, logfmt, one line per event):

```
mask.started run_id=3f2a...
mask.batch_done table=users rows_in_batch=5000 rows_total=5000
mask.table_done table=users rows=182304
mask.completed run_id=3f2a... rows=214887
```

After the last batch, `mask` runs the same checks as `verify` and logs one
`verify.check_passed` or `verify.check_failed` line per check, then prints
`verification passed: N checks` or fails with `error[E_MASK]: post-run verification: ...`.

Failure ends with exactly one stderr line, after any findings:
`error[E_SAFETY]: database "app_prod" does not match safety.database_name_pattern "_(staging|masked)$"`.

## Prompts and confirmations

None. dbmask is non-interactive by design (CI-first); all confirmation is expressed in config
(safety pattern) and explicit flags (`--resume`, `--allow-remasked`, `--force` on init only).
A TTY prompt would create a mode that CI can never exercise.

## Exit codes (contract, tested)

| Code | Meaning |
|---|---|
| 0 | Success (including a clean dry-run and a clean check) |
| 1 | Runtime failure: connection, SQL error, write failure, verification failure after a run |
| 2 | Config or usage error (bad TOML, unknown strategy, missing secret, bad flags) |
| 3 | Drift or verification findings from `check`/`verify` (the "fix your config" code) |
| 4 | Safety refusal: pattern mismatch, already masked, incomplete run, lock busy, non-empty target |

The 3/4 split matters operationally: 3 means edit the config, 4 means stop and think about the
database you pointed at.

## Help text

Every command's `--help` states what it writes and where in the first line (`mask: UPDATE rows in
place in the database at --url`), because that is the single most important fact about each
command. Strategy names and the error-code list appear in `dbmask check --help` as reference.

## Accessibility and internationalization

Plain ASCII output (no box drawing, no glyphs) so screen readers and log parsers cope; column
alignment uses spaces. Messages are English-only in v1; Faker locale affects generated data, not
UI text.
