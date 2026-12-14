"""SQLite engine, session management and migration bootstrap."""

from __future__ import annotations

import contextlib
import pathlib
from collections.abc import Iterator

from sqlalchemy import Engine, event, text
from sqlalchemy.engine import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings, get_settings

SERVER_ROOT = pathlib.Path(__file__).resolve().parents[1]


def resource_root() -> pathlib.Path:
    """Root that holds alembic assets, also inside a PyInstaller bundle."""
    import sys

    if getattr(sys, "frozen", False):
        return pathlib.Path(getattr(sys, "_MEIPASS", SERVER_ROOT))
    return SERVER_ROOT


class Database:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.settings.ensure_dirs()
        self.engine: Engine = create_engine(
            self.settings.database_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_pre_ping=True,
        )
        _install_pragmas(self.engine)
        self._session_factory = sessionmaker(bind=self.engine, expire_on_commit=False, class_=Session)

    @contextlib.contextmanager
    def session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()

    def migrate(self) -> None:
        run_migrations(self.settings.database_url)


def _install_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=20000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def run_migrations(database_url: str) -> None:
    from alembic.config import Config

    from alembic import command

    root = resource_root()
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic").replace("%", "%%"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(config, "head")


def ensure_fts(engine: Engine) -> None:
    """Create the trigram FTS index if a migration has not done it yet."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5("
                "evidence_id UNINDEXED, project_id UNINDEXED, document_id UNINDEXED, "
                "page_index UNINDEXED, body, tokenize='trigram')"
            )
        )
