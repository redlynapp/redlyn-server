"""Alembic environment. The database is DATA_DIR/redlyn.sqlite unless a caller passes a URL
(tests do, via config.set_main_option("sqlalchemy.url", ...))."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context

from redlyn.core.config import Settings
from redlyn.core.db import make_migration_engine
from redlyn.models import Base, UtcDateTime

config = context.config
target_metadata = Base.metadata

if config.config_file_name:
    # Keep the app's own loggers; just show migration steps (useful in container logs).
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _database_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings.database_url


def _render_item(kind: str, obj: object, _autogen_context: object) -> str | bool:
    # Migrations must not import app code that may change later; UtcDateTime is DATETIME in SQL.
    if kind == "type" and isinstance(obj, UtcDateTime):
        return "sa.DateTime()"
    return False


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
        render_item=_render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # Real transactions with foreign keys off; see make_migration_engine.
    engine = make_migration_engine(_database_url())
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # SQLite can't ALTER most things; batch mode rebuilds tables for future migrations.
            render_as_batch=True,
            compare_type=True,
            render_item=_render_item,
            # One transaction for the whole run: every schema change and the revision stamp
            # commit together, or none of them do (a cut-off upgrade restarts cleanly).
            transactional_ddl=True,
        )
        with context.begin_transaction():
            before = _broken_foreign_keys(connection)
            context.run_migrations()
            _check_foreign_keys(connection, before)
    engine.dispose()


def _broken_foreign_keys(connection) -> set[tuple]:
    return {tuple(row) for row in connection.exec_driver_sql("PRAGMA foreign_key_check")}


def _check_foreign_keys(connection, before: set[tuple]) -> None:
    """Foreign keys are off while migrating; refuse to commit rows a rebuild left dangling.

    Only new problems count, so an old stray row can't block every later upgrade.
    """
    problems = _broken_foreign_keys(connection) - before
    if problems:
        tables = sorted({row[0] for row in problems})
        raise RuntimeError(
            f"The migration left {len(problems)} broken foreign key(s) in {', '.join(tables)}; "
            "nothing was committed."
        )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
