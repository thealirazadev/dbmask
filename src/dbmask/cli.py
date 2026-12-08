"""The `dbmask` command group. Callbacks stay thin: no SQL, ever, lives here.

The secret is read here and here only, from DBMASK_SECRET. There is deliberately no flag
for it: a flag would put the secret into shell history and `ps` output on shared build
machines. Its value is never echoed, logged, or included in an error message.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import click
import sqlalchemy as sa
from sqlalchemy.engine import Connection

from . import __version__
from .audit import completed_run, utcnow
from .config import DEFAULT_CONFIG_NAME, STRATEGY_NAMES, ColumnRule, MaskPlan, load_plan
from .drift import (
    check_database_name,
    find_findings,
    format_findings,
    pii_count,
    unrefreshable_view_findings,
)
from .emit import render_config, write_config
from .errors import EXIT_CONFIG, EXIT_OK, EXIT_RUNTIME, DbmaskError, ErrorCode
from .introspect import SchemaModel, connect, database_name, introspect
from .logging import log_event
from .report import ReportData, write_report
from .runner_mask import mask_plan
from .runner_pump import load_order, pump_plan, require_empty_target, target_drift
from .strategies import StrategyEngine
from .verify import VerifyOutcome, verify_database

SECRET_ENV: Final = "DBMASK_SECRET"
MIN_SECRET_LENGTH: Final = 32
MIN_SECRET_DISTINCT: Final = 8
SECRET_HINT: Final = (
    "generate one with: python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"
)

# Words that only appear in example secrets. The README and .env.example once shipped a
# 37-character placeholder that passed the length check, and a copied example secret is
# public: anyone can re-derive every masked value from it and confirm guessed real ones.
_PLACEHOLDER_MARKERS: Final = ("replace-with", "changeme", "change-me", "placeholder")

_CONTEXT_SETTINGS: Final = {"help_option_names": ["-h", "--help"]}


def load_secret() -> str:
    """The project secret, from the environment only. Never echoed, never logged."""
    raw = os.environ.get(SECRET_ENV, "")
    if not raw:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            f"{SECRET_ENV} is not set; export a project secret of at least "
            f"{MIN_SECRET_LENGTH} characters",
        )
    if len(raw) < MIN_SECRET_LENGTH:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            f"{SECRET_ENV} is shorter than the required {MIN_SECRET_LENGTH} characters",
        )
    weakness = secret_weakness(raw)
    if weakness is not None:
        raise DbmaskError(ErrorCode.E_CONFIG, f"{SECRET_ENV} {weakness}; {SECRET_HINT}")
    return raw


def secret_weakness(secret: str) -> str | None:
    """Why a secret of valid length is still unusable, or None. Never quotes the secret.

    Masking is only as irreversible as the secret is unguessable: with it, a phone number's
    whole keyspace can be hashed in minutes. Length alone let a copied placeholder or 32
    repeated characters through. These checks catch the obvious cases only; a random
    32-character token passes them with overwhelming probability.
    """
    lowered = secret.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return "looks like a documentation placeholder, not a real secret"
    if len(set(secret)) < MIN_SECRET_DISTINCT:
        return f"uses fewer than {MIN_SECRET_DISTINCT} distinct characters"
    if _repeat_period(secret) is not None:
        return "is a short sequence repeated, not a random secret"
    return None


def _repeat_period(text: str) -> int | None:
    """The shortest period p <= len/2 such that text repeats every p characters, or None."""
    for period in range(1, len(text) // 2 + 1):
        if all(text[index] == text[index - period] for index in range(period, len(text))):
            return period
    return None


def require_url(url: str | None, env_var: str, flag: str) -> str:
    if not url:
        raise DbmaskError(ErrorCode.E_CONFIG, f"no database URL: pass {flag} or set {env_var}")
    return url


def _plan(ctx: click.Context) -> MaskPlan:
    return load_plan(ctx.obj)


def read_schema(url: str) -> SchemaModel:
    """Connect, introspect, and always release the connection. Reads no row data."""
    engine = connect(url)
    try:
        schema = introspect(engine)
    finally:
        engine.dispose()
    if not schema.tables:
        raise DbmaskError(
            ErrorCode.E_CONFIG,
            f'database "{schema.database}" has no tables; check the URL points at a '
            "restored copy",
        )
    return schema


@click.group(context_settings=_CONTEXT_SETTINGS)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path(DEFAULT_CONFIG_NAME),
    show_default=True,
    help="Path to the dbmask config file.",
)
@click.version_option(__version__, "-V", "--version")
@click.pass_context
def cli(ctx: click.Context, config_path: Path) -> None:
    """Deterministically mask a restored production database copy.

    Strategies: fake_email, fake_name, fake_phone, fake_address, redact, null, hash, keep,
    template. Exit codes: 0 ok, 1 runtime, 2 config, 3 drift or verification, 4 safety.
    """
    ctx.obj = config_path


@cli.command()
@click.option("--url", envvar="DBMASK_URL", default=None, help="Database URL (env DBMASK_URL).")
@click.option(
    "-o",
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path(DEFAULT_CONFIG_NAME),
    show_default=True,
    help="Where to write the starter config.",
)
@click.option("--force", is_flag=True, help="Overwrite an existing output file.")
def init(url: str | None, output: Path, force: bool) -> None:
    """Write a starter dbmask.toml from the live schema at --url. Writes no database."""
    schema = read_schema(require_url(url, "DBMASK_URL", "--url"))
    flagged = len(schema.pii_columns())
    write_config(output, render_config(schema), force)
    log_event(
        "init.completed",
        dialect=schema.dialect,
        tables=len(schema.tables),
        columns=len(schema.columns()),
        pii=flagged,
    )
    click.echo(f"introspected {len(schema.tables)} tables, {len(schema.columns())} columns")
    click.echo(f"flagged {flagged} pii columns by name, free text and JSON type")
    click.echo(f"wrote {output} (review every entry before first mask)")


@cli.command()
@click.option("--url", envvar="DBMASK_URL", default=None, help="Database URL (env DBMASK_URL).")
@click.pass_context
def check(ctx: click.Context, url: str | None) -> None:
    """Validate the config against the live schema at --url. Reads only, writes nothing."""
    plan = _plan(ctx)
    load_secret()
    resolved = require_url(url, "DBMASK_URL", "--url")
    # The safety pattern is evaluated from the URL before a connection is opened: if the
    # operator pointed at production, dbmask must not even log in, let alone read its
    # catalog and print its column names.
    check_database_name(plan, database_name(resolved))
    schema = read_schema(resolved)

    findings = find_findings(plan, schema)
    if findings:
        for line in format_findings(findings):
            click.echo(line)
        pii = pii_count(findings)
        log_event("check.finding", findings=len(findings), pii=pii)
        noun = "finding" if len(findings) == 1 else "findings"
        raise DbmaskError(
            ErrorCode.E_DRIFT,
            f"{len(findings)} {noun} ({pii} pii). fix {plan.path.name} and re-run check.",
        )

    rules = plan.rules()
    click.echo(f"dbmask check against {schema.dialect}://{schema.database}")
    click.echo(f"  {len(rules)} columns configured across {len(plan.tables)} tables")
    click.echo(f"  strategies: {_strategy_summary(rules)}")
    click.echo("  drift: none. compatibility: ok. safety pattern: matched.")


def _strategy_summary(rules: Sequence[ColumnRule]) -> str:
    counts = Counter(rule.strategy for rule in rules)
    return ", ".join(f"{name} {counts[name]}" for name in STRATEGY_NAMES if counts[name])


@cli.command()
@click.option("--url", envvar="DBMASK_URL", default=None, help="Database URL (env DBMASK_URL).")
@click.option("--dry-run", is_flag=True, help="Preflight and plan only; no row reads or writes.")
@click.option("--resume", is_flag=True, help="Continue the newest incomplete run.")
@click.option(
    "--report",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the JSON audit report to this path.",
)
@click.option(
    "--allow-remasked",
    is_flag=True,
    help="DANGEROUS, test environments only: mask a database that was already masked. "
    "Masking masked values does not give the same output as masking the originals.",
)
@click.pass_context
def mask(
    ctx: click.Context,
    url: str | None,
    dry_run: bool,
    resume: bool,
    report: Path | None,
    allow_remasked: bool,
) -> None:
    """UPDATE rows in place in the database at --url. Destructive by design."""
    plan = _plan(ctx)
    secret = load_secret()
    resolved_url = require_url(url, "DBMASK_URL", "--url")

    # Check the database name pattern before connecting
    check_database_name(plan, database_name(resolved_url))

    # Dry run: show the plan
    if dry_run:
        schema = read_schema(resolved_url)
        findings = find_findings(plan, schema, mode="mask")
        if findings:
            for line in format_findings(findings):
                click.echo(line)
            raise DbmaskError(
                ErrorCode.E_DRIFT,
                "fix the findings and re-run",
            )
        click.echo("dry run: would mask these tables in order:")
        skipped = []
        for table_name in sorted(plan.tables.keys()):
            if plan.table_work(table_name, schema.tables[table_name].primary_key).masked:
                click.echo(f"  {table_name}")
            else:
                skipped.append(table_name)
        if skipped:
            click.echo(f"would skip (nothing to mask): {', '.join(skipped)}")
        _echo_refreshes(schema)
        click.echo("no rows were read or written")
        return

    # Real run: connect and execute
    engine = connect(resolved_url)
    try:
        with engine.connect() as connection:  # the runner commits each batch itself
            schema = introspect(engine)
            findings = find_findings(plan, schema, mode="mask")
            if findings:
                for line in format_findings(findings):
                    click.echo(line)
                raise DbmaskError(
                    ErrorCode.E_DRIFT,
                    "fix the findings and re-run",
                )

            strategy_engine = StrategyEngine(secret, plan.locale, plan.settings.cache_size)
            result = mask_plan(
                connection,
                strategy_engine,
                plan,
                schema,
                secret,
                resume=resume,
                dry_run=False,
                allow_remasked=allow_remasked,
            )

            click.echo(f"masked {result.rows_masked} rows across {result.tables_done} tables")

            # Post-run verification: the run is committed, so a failure here cannot be undone,
            # only reported. The report still records it, and the exit code says the run failed.
            outcome = verify_database(engine, plan, schema)
            if outcome.passed:
                click.echo(f"verification passed: {outcome.summary()}")

            _finish(report, connection, plan, "mask", result.run_id, result.rows_masked, outcome)
    finally:
        engine.dispose()


def _echo_refreshes(schema: SchemaModel) -> None:
    views = [view.name for view in schema.materialized_views if view.populated]
    if views:
        click.echo(f"then refresh these materialized views in order: {', '.join(views)}")


def _finish(
    report: Path | None,
    connection: Connection,
    plan: MaskPlan,
    mode: str,
    run_id: str,
    rows: int,
    outcome: VerifyOutcome,
) -> None:
    """Write the report if asked, then fail the command if post-run verification failed."""
    if report:
        # The audit row is the record of this run; the report mirrors it.
        run = completed_run(connection)
        report_data = ReportData(
            run_id=run_id,
            mode=mode,
            status=run.status if run else "completed",
            tool_version=__version__,
            config_hash=plan.config_hash,
            secret_fingerprint=run.secret_fingerprint if run else "",
            locale=plan.locale,
            rows_masked=rows,
            started_at=run.started_at.isoformat() if run else "",
            finished_at=utcnow().isoformat(),
            verification_failed=not outcome.passed,
        )
        write_report(report, report_data)

    if not outcome.passed:
        raise DbmaskError(
            ErrorCode.E_MASK,
            f"post-run verification: {outcome.summary()}; this copy must not be used "
            "until re-created",
        )


@cli.command()
@click.option(
    "--source-url", envvar="DBMASK_SOURCE_URL", default=None, help="Source URL (read-only session)."
)
@click.option(
    "--target-url", envvar="DBMASK_TARGET_URL", default=None, help="Target URL (must be empty)."
)
@click.option("--dry-run", is_flag=True, help="Preflight and plan only; no writes.")
@click.option(
    "--report",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the JSON audit report to this path.",
)
@click.pass_context
def pump(
    ctx: click.Context,
    source_url: str | None,
    target_url: str | None,
    dry_run: bool,
    report: Path | None,
) -> None:
    """INSERT masked rows read from --source-url into the empty database at --target-url."""
    plan = _plan(ctx)
    secret = load_secret()
    resolved_source = require_url(source_url, "DBMASK_SOURCE_URL", "--source-url")
    resolved_target = require_url(target_url, "DBMASK_TARGET_URL", "--target-url")
    # Only the target is written, so only the target has to pass the safety pattern, and
    # it is checked before either database is logged in to.
    check_database_name(plan, database_name(resolved_target))
    database_name(resolved_source)  # a malformed source URL is a config error, not a crash
    if _same_database(resolved_source, resolved_target):
        raise DbmaskError(ErrorCode.E_SAFETY, "--source-url and --target-url are the same database")

    schema = read_schema(resolved_source)
    findings = find_findings(plan, schema, mode="pump")
    if findings:
        for line in format_findings(findings):
            click.echo(line)
        raise DbmaskError(ErrorCode.E_DRIFT, "fix the findings and re-run")

    source_engine = connect(resolved_source)
    target_engine = connect(resolved_target)
    try:
        target_schema = introspect(target_engine)
        problems = target_drift(schema, target_schema)
        if problems:
            for line in problems:
                click.echo(f"finding[drift]  {line}")
            raise DbmaskError(
                ErrorCode.E_DRIFT, "the target schema must match the source; recreate it"
            )
        # The target's own materialized views are refreshed after the load, so one holding
        # rows that this user cannot refresh is refused before anything is written.
        unrefreshable = unrefreshable_view_findings(target_schema)
        if unrefreshable:
            for line in format_findings(unrefreshable):
                click.echo(line)
            raise DbmaskError(ErrorCode.E_DRIFT, "fix the findings and re-run")
        order = load_order(schema)
        with source_engine.connect() as source, target_engine.connect() as target:
            if dry_run:
                require_empty_target(target, schema)
                click.echo("dry run: would pump these tables in order:")
                for name in order:
                    click.echo(f"  {name}")
                _echo_refreshes(target_schema)
                click.echo("nothing was written")
                return
            strategy_engine = StrategyEngine(secret, plan.locale, plan.settings.cache_size)
            try:
                # The source snapshot stays open through verification, so the row counts
                # compare the target with the very rows that were read, even on a live source.
                result = pump_plan(
                    source, target, strategy_engine, plan, schema, secret, hold_snapshot=True
                )
                click.echo(f"pumped {result.rows_written} rows across {result.tables_done} tables")
                outcome = verify_database(
                    target_engine, plan, schema, source_engine, result.snapshot
                )
            finally:
                # The read-only setting is session scoped: never hand it back to the pool.
                source.invalidate()
            if outcome.passed:
                click.echo(f"verification passed: {outcome.summary()}")
            _finish(report, target, plan, "pump", result.run_id, result.rows_written, outcome)
    finally:
        source_engine.dispose()
        target_engine.dispose()


def _same_database(first: str, second: str) -> bool:
    a, b = sa.engine.make_url(first), sa.engine.make_url(second)
    return (a.get_backend_name(), a.host, a.port, a.database) == (
        b.get_backend_name(),
        b.host,
        b.port,
        b.database,
    )


@cli.command()
@click.option("--url", envvar="DBMASK_URL", default=None, help="Database URL (env DBMASK_URL).")
@click.option(
    "--source-url",
    envvar="DBMASK_SOURCE_URL",
    default=None,
    help="Optional source URL for the pump row-count comparison.",
)
@click.pass_context
def verify(ctx: click.Context, url: str | None, source_url: str | None) -> None:
    """Re-check consistency of the masked database at --url. Read-only and repeatable."""
    plan = _plan(ctx)
    load_secret()
    resolved = require_url(url, "DBMASK_URL", "--url")
    # Same rule as check and mask: a URL outside the pattern is not even logged in to.
    check_database_name(plan, database_name(resolved))
    schema = read_schema(resolved)

    engine = connect(resolved)
    source = connect(source_url) if source_url else None
    try:
        outcome = verify_database(engine, plan, schema, source)
    finally:
        engine.dispose()
        if source is not None:
            source.dispose()

    if not outcome.passed:
        raise DbmaskError(
            ErrorCode.E_VERIFY,
            f"{outcome.summary()}; this copy must not be used until re-created",
        )
    click.echo(f"verification passed: {outcome.summary()}")


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point: one stderr line per failure, exit code per docs/api-contracts.md."""
    try:
        result = cli.main(args=argv, prog_name="dbmask", standalone_mode=False)
    except DbmaskError as exc:
        click.echo(exc.format(), err=True)
        return exc.exit_code
    except click.ClickException as exc:
        click.echo(f"error[{ErrorCode.E_CONFIG}]: {exc.format_message()}", err=True)
        return EXIT_CONFIG
    except click.Abort:
        return EXIT_RUNTIME
    except Exception as exc:  # noqa: BLE001 - last resort; nothing may escape uncoded
        # Only the exception class is logged: driver exception messages can embed row data.
        log_event("run.failed", error=type(exc).__name__)
        click.echo(
            f"error[{ErrorCode.E_INTERNAL}]: unexpected {type(exc).__name__}; see the log line "
            "above and report it",
            err=True,
        )
        return EXIT_RUNTIME
    return result if isinstance(result, int) else EXIT_OK
