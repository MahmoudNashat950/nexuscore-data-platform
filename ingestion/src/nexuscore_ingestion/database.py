import psycopg
from psycopg_pool import ConnectionPool

from nexuscore_ingestion.config import settings


def _configure_connection(conn: psycopg.Connection) -> None:
    """Apply bounded session timeouts without overriding PGOPTIONS/search_path."""
    conn.execute(
        "SELECT set_config('lock_timeout', %s, false), "
        "set_config('statement_timeout', %s, false)",
        (f"{settings.db_lock_timeout_ms}ms", f"{settings.db_statement_timeout_ms}ms"),
    )
    if not conn.autocommit:
        conn.commit()


pool = ConnectionPool(
    conninfo=settings.database_url,
    min_size=2,
    max_size=10,
    timeout=settings.db_pool_timeout,
    open=False,
    kwargs={"connect_timeout": settings.db_connect_timeout},
    configure=_configure_connection,
)


def open_pool() -> None:
    pool.open(wait=True, timeout=settings.db_pool_timeout)


def close_pool() -> None:
    pool.close()


def check_database() -> bool:
    try:
        with pool.connection(timeout=settings.db_pool_timeout) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False
