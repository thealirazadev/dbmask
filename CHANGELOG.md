# Changelog

## Unreleased

### Added
- `pump` copies a read-only source into an empty target in foreign key order, masking on the
  way, then verifies row counts against the source. PostgreSQL sequences are moved past the
  pumped keys. Tables keyed by a PostgreSQL `GENERATED ALWAYS AS IDENTITY` column load with
  `OVERRIDING SYSTEM VALUE`, and generated (computed) columns are left for the target to compute.
- `mask --allow-remasked` for test environments, which the refusal message already suggested.
- An in-place mask runner processes data in batch transactions.
- An advisory lock and batched update support were added for the database dialects.
- Audit and progress tables record each run.
- The `check` command reports problems with exit codes.
- The `init` command writes a starter config.
- The starter config emitter creates a masking config from the schema.
- Schema drift and compatibility findings are reported.
- Schema introspection flags columns whose names match PII patterns.
- A CLI skeleton handles the project secret.
- Strategy results are cached per unique value.
- A deterministic strategy engine derives masked values from an HMAC of the secret.
- Config loading and validation.
- Logging in logfmt format scrubs passwords from URLs.
- Error types map to exit codes.

### Fixed
- On MySQL, two databases whose names share their first 57 characters shared one run lock,
  because the lock name was cut at GET_LOCK's 64-character limit, so masking one refused to
  start while the other ran. A name too long to fit now uses a digest of the database name.
- The safety pattern could be passed by a URL that named another database in its query
  string: `.../shop_staging?dbname=shop` (PostgreSQL) or `?database=shop` (MySQL) matched the
  pattern on `shop_staging`, while the driver connected to `shop` and `mask` rewrote it. Such a
  URL is now refused (`E_CONFIG`) before any connection is made.
- A table or column name holding a newline broke the one-line-per-event log on stderr (and
  the `error[...]` line): a quoted logfmt value kept the newline raw, so the rest of the name
  read as a line of its own. Control characters are now written as escapes (`\n`, `\x1b`).
- `pump` failed on a table with a foreign key to itself (`employees.manager_id`,
  `categories.parent_id`) whenever a row's parent had a higher primary key, because rows load
  in key order. Nullable self-referencing key columns are now set in a second pass once every
  row of the table is in.
- `pump` from a live PostgreSQL source read each table in its own transaction, so a row written
  while it ran could appear in a child table without its parent and fail the run on a foreign
  key (or arrive as an orphan without one). The whole pump now reads one `REPEATABLE READ`
  snapshot of the source, and its post-run row counts read the source in that same snapshot.
  MySQL sources are unchanged.
- PostgreSQL materialized views kept the real values after `mask`, and post-run verification
  still passed: each stores its own copy of the rows it was built from. `mask` (and `pump`, on
  the target) now refreshes every materialized view that holds rows, dependencies first, before
  the run is recorded complete; one created `WITH NO DATA` is left empty. `check`, the run
  preflights and `verify` refuse a populated one this user cannot refresh (not its owner).
  A copy masked by an earlier version still holds real rows in its materialized views: refresh
  them as their owner, or restore a fresh copy and mask it again.
- PostgreSQL tables that inherit from another table (`INHERITS`) are no longer masked twice.
  A statement on the parent also read and rewrote the inheriting tables' rows, and because
  primary keys are not inherited a child row could share a parent row's key, so a parent row
  could even take a child row's masked value. `pump` copied the children's rows into the
  parent as well and failed on its primary key, and `verify` checked a parent's unique index
  over the children's rows too. Every statement on an inheritance parent now reads `ONLY` it.
- PostgreSQL partitions are no longer configured and processed as tables of their own beside
  their partitioned parent. `mask` rewrote every partitioned row twice (the parent's pass, then
  the partition's, masking the masked value), so those values matched no other table or pump;
  `pump` inserted each row twice and failed. The parent now stands for its partitions.
- A unique, CHECK or NOT NULL violation during `mask` is reported as `E_MASK` naming the batch,
  the table and the constraint, as documented, instead of `E_INTERNAL: unexpected
  IntegrityError ... report it`. `pump` write failures name the constraint too.
- Enum columns (PostgreSQL and MySQL `ENUM`, MySQL `SET`) are no longer treated as text. init
  proposed `redact` "MASKED" for one named like `address_type` and `check` passed, so the run
  failed at that table's first UPDATE; init now proposes `null` (or `keep` with a TODO when NOT
  NULL) and `check` reports a generating or redacting strategy on an enum.
- `mask` on PostgreSQL no longer fails at the first batch of a table that uses `null` on a
  non-text column (`date_of_birth DATE`, the strategy init proposes for it, or a timestamp,
  numeric or boolean column): an all-NULL column of the batch was typed `text` by `VALUES`,
  which PostgreSQL refuses to assign. Such a column is now set to a literal NULL.
- A unique column that another table's foreign key refers to is drafted as `keep` by `init`,
  and `check` reports one given a masking strategy, instead of `mask` failing on the foreign
  key partway through the run (and `pump` on the first child row).
- A generated (computed) column is drafted as `keep` by `init`, and `check` reports one given a
  masking strategy, instead of `mask` failing at the first UPDATE the database refuses.
- A failed `mask` run rolls back its open batch before recording the failure, so a half-written
  batch is never committed and the original error is not hidden.
- The already-masked and incomplete-run guards are checked while holding the single-runner
  lock.
- `pump` and `verify` say "not implemented yet" without roadmap wording.
- The report, log line and post-run verification docs describe what the code does.
- `init` no longer anchors the safety pattern to the introspected database.
- `mask --dry-run` stops before writing, and the report is filled in.
- Black was upgraded to patch security advisories.
- Verify join pairs are checked before a run writes anything.
- The starter config is written atomically.
- Expression unique indexes are tied to their columns.
- The decoded password is scrubbed from driver messages.
- Connection failures that do not come from SQLAlchemy map to `E_CONNECT`.
