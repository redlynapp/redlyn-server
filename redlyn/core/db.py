"""SQLite engine and sessions.

One SQLite file in WAL mode. Readers never block the single writer; busy_timeout makes a second
writer wait instead of failing. The server runs as one process, so this is all the locking we need.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker


def make_engine(database_url: str) -> Engine:
    engine = create_engine(
        database_url,
        # FastAPI runs sync routes in a thread pool, so a connection may move between threads.
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine


def make_migration_engine(database_url: str) -> Engine:
    """The engine Alembic uses (migrations/env.py), never the app's.

    - Real transactions around schema changes. Python's sqlite3 driver (legacy transaction
      control) only opens a transaction before INSERT/UPDATE/DELETE, so an ALTER TABLE would
      commit on its own: a migration cut off halfway left its columns behind without its
      revision stamp, and the next start failed with "duplicate column". Here the driver opens
      no transactions itself and every SQLAlchemy begin() sends BEGIN IMMEDIATE.
    - Foreign keys off while migrating. Batch mode rebuilds a table (copy, drop, rename), and
      dropping a parent table with foreign keys on deletes its children (ON DELETE CASCADE),
      e.g. every trip's GPS points. migrations/env.py runs PRAGMA foreign_key_check before
      committing instead, the procedure https://www.sqlite.org/lang_altertable.html gives.
    """
    engine = make_engine(database_url)
    event.listen(engine, "connect", _migration_connection)
    event.listen(engine, "begin", _begin_immediate)
    return engine


def _migration_connection(dbapi_connection, _record) -> None:
    # Runs after _set_sqlite_pragmas. The pragma is a no-op inside a transaction, so set it now.
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=OFF")
    cursor.close()
    dbapi_connection.isolation_level = None


def _begin_immediate(connection) -> None:
    connection.exec_driver_sql("BEGIN IMMEDIATE")


def make_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False lets routes serialize rows after committing without reloading them.
    return sessionmaker(engine, expire_on_commit=False)


def lock_for_write(db: Session) -> None:
    """Take SQLite's write lock now, before reading what decides the write.

    The driver only starts a transaction at the first write, so reads before it can be stale by
    the time the write lands. A write that changes nothing takes the lock (the same as BEGIN
    IMMEDIATE): another writer waits here, and everything read after it stays current until
    commit. driving.pushing.begin_write does the same for one user's rows.
    """
    db.execute(text("UPDATE users SET sync_seq = sync_seq WHERE 0"))


def _set_sqlite_pragmas(dbapi_connection, _record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    # Deleted content (a scrubbed drive's GPS trail, a deleted account) is overwritten on disk,
    # not just unlinked from the b-tree where it could be read back from the file.
    cursor.execute("PRAGMA secure_delete=ON")
    cursor.close()
