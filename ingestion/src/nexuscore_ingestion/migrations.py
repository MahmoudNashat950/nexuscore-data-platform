"""Initialize nexuscore.public from the repository root and gate MQTT startup."""

import argparse
import hashlib
import re
from pathlib import Path

import psycopg

from nexuscore_ingestion.config import settings


# Pin the reviewed baseline SQL so the subscriber can verify the ledger without source files.
MIGRATIONS = (
    (
        "001_create_organization_hierarchy.sql",
        "40ad03884312f4d836f5408576e6799867296dc84d7e932bc66d108a30609b05",
    ),
    (
        "002_create_device_management.sql",
        "a18c8843f75dae6041f60d24498e4596040fce8bf72aed883fdc7a6eb4e7287b",
    ),
    (
        "003_create_telemetry_and_data_quality.sql",
        "813c538d36a75471dcd6907af5cc34634f4a4d350d5960999ce5f2c858b22ca2",
    ),
)
BASELINE_MIGRATIONS = MIGRATIONS
TABLES = {
    "tenants",
    "sites",
    "buildings",
    "floors",
    "rooms",
    "devices",
    "device_state",
    "telemetry",
    "event_deduplication",
    "telemetry_quarantine",
    "schema_migrations",
}
_NONTRANSACTIONAL_RE = re.compile(
    r"\b(?:CONCURRENTLY|VACUUM)\b|^\s*(?:BEGIN|COMMIT|ROLLBACK)\s*;",
    re.IGNORECASE | re.MULTILINE,
)


def _validate_specs(migration_specs: tuple[tuple[str, str], ...]) -> None:
    if len(migration_specs) < len(BASELINE_MIGRATIONS):
        raise RuntimeError("Migration specs cannot omit immutable baseline 001-003")
    if migration_specs[: len(BASELINE_MIGRATIONS)] != BASELINE_MIGRATIONS:
        raise RuntimeError("Immutable baseline migrations 001-003 cannot be altered")
    names = [name for name, _ in migration_specs]
    if len(set(names)) != len(names) or names != sorted(names):
        raise RuntimeError("Migration specs must be unique and strictly ordered")


def _read_sql(
    filename: str,
    checksum: str,
    migrations_dir: Path = Path("database/migrations"),
) -> str:
    source = (migrations_dir / filename).read_text(encoding="utf-8")
    if hashlib.sha256(source.encode()).hexdigest() != checksum:
        raise RuntimeError(f"Checksum mismatch for {filename}")

    # 001 and 002 wrap their own transactions. Only remove those outer lines,
    # preserving the PL/pgSQL function body. The runner owns the single commit.
    if filename.startswith(("001_", "002_")):
        lines = source.splitlines()
        start = lines.index("BEGIN;")
        if lines[-1] != "COMMIT;":
            raise RuntimeError(f"Unexpected transaction wrapper in {filename}")
        return "\n".join(lines[start + 1 : -1])

    if not filename.startswith("003_") and _NONTRANSACTIONAL_RE.search(source):
        raise RuntimeError(
            f"Incremental migration {filename} cannot contain transaction control "
            "or nontransactional DDL"
        )
    return source


def _check_target(conn: psycopg.Connection) -> None:
    target = conn.execute("SELECT current_database(), current_schema()").fetchone()
    if target != ("nexuscore", "public"):
        raise RuntimeError(f"Expected nexuscore.public, got {target}")


def require_initialized(
    conn: psycopg.Connection,
    *,
    migration_specs: tuple[tuple[str, str], ...] = MIGRATIONS,
    expected_tables: set[str] = TABLES,
) -> None:
    """Check committed migration history and the objects ingestion relies on."""
    _check_target(conn)
    tables = conn.execute("""
        SELECT relname FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND relkind = 'r' AND relpersistence = 'p'
    """).fetchall()
    actual = {row[0] for row in tables}
    if actual != expected_tables:
        raise RuntimeError(
            f"Unexpected nexuscore.public schema. Missing {sorted(expected_tables - actual)}, "
            f"extra {sorted(actual - expected_tables)}. Check database initialization."
        )
    history = conn.execute("""
        SELECT filename, sha256 FROM public.schema_migrations ORDER BY filename
    """).fetchall()
    if tuple(history) != migration_specs:
        raise RuntimeError("Incomplete or conflicting public.schema_migrations ledger")

    if not conn.execute("""
        SELECT 1 FROM timescaledb_information.hypertables
        WHERE hypertable_schema = 'public' AND hypertable_name = 'telemetry'
    """).fetchone():
        raise RuntimeError("public.telemetry is not a TimescaleDB hypertable")
    if not conn.execute("""
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = 'public.devices'::regclass AND tgenabled IN ('O', 'A')
          AND tgname = 'trg_create_initial_device_state'
          AND tgfoid = 'public.create_initial_device_state()'::regprocedure
    """).fetchone():
        raise RuntimeError("Missing or disabled initial device-state trigger")


def _apply_migrations(
    conn: psycopg.Connection,
    pending_specs: tuple[tuple[str, str], ...],
    pending_scripts: list[str],
) -> None:
    for (filename, digest), script in zip(pending_specs, pending_scripts, strict=True):
        try:
            conn.execute(script)
            conn.execute(
                "INSERT INTO public.schema_migrations (filename, sha256) "
                "VALUES (%s, %s)",
                (filename, digest),
            )
        except psycopg.Error as exc:
            raise RuntimeError(f"Migration {filename} failed: {exc}") from exc


def initialize(
    conn: psycopg.Connection,
    *,
    migration_specs: tuple[tuple[str, str], ...] = MIGRATIONS,
    expected_tables: set[str] = TABLES,
    migrations_dir: Path = Path("database/migrations"),
) -> bool:
    """Apply baseline or pending incremental migrations atomically, or validate."""
    if conn.info.hostaddr not in ("127.0.0.1", "::1") or conn.info.port != 5432:
        raise RuntimeError("Initialization requires the local PostgreSQL port 5432")

    _validate_specs(migration_specs)
    scripts = [
        _read_sql(name, digest, migrations_dir) for name, digest in migration_specs
    ]
    with conn.transaction():
        _check_target(conn)
        conn.execute("SET LOCAL search_path = public, pg_temp")
        # One fixed lock key for all local initializers, including future versions.
        conn.execute("SELECT pg_advisory_xact_lock(61001, 3)")
        ledger = conn.execute(
            "SELECT to_regclass('public.schema_migrations')"
        ).fetchone()
        if ledger and ledger[0] is not None:
            if len(migration_specs) == len(BASELINE_MIGRATIONS):
                require_initialized(
                    conn,
                    migration_specs=migration_specs,
                    expected_tables=expected_tables,
                )
                return False

            history = tuple(
                conn.execute(
                    "SELECT filename, sha256 FROM public.schema_migrations ORDER BY filename"
                ).fetchall()
            )
            if (
                len(history) < len(BASELINE_MIGRATIONS)
                or len(history) > len(migration_specs)
                or history != migration_specs[: len(history)]
            ):
                raise RuntimeError(
                    "Incomplete or conflicting public.schema_migrations ledger"
                )
            if len(history) == len(migration_specs):
                require_initialized(
                    conn,
                    migration_specs=migration_specs,
                    expected_tables=expected_tables,
                )
                return False

            _apply_migrations(
                conn,
                migration_specs[len(history) :],
                scripts[len(history) :],
            )
            require_initialized(
                conn,
                migration_specs=migration_specs,
                expected_tables=expected_tables,
            )
            return True

        extension = conn.execute("""
            SELECT oid FROM pg_extension
            WHERE extname = 'timescaledb' AND extnamespace = 'public'::regnamespace
        """).fetchone()
        if not extension:
            raise RuntimeError("Expected the TimescaleDB extension in public")

        # Check all objects depending on the schema, including routines and types.
        # A fresh TimescaleDB database already contains extension-owned functions.
        conflict = conn.execute("""
            SELECT pg_describe_object(d.classid, d.objid, d.objsubid)
            FROM pg_depend d
            WHERE d.refclassid = 'pg_namespace'::regclass
              AND d.refobjid = 'public'::regnamespace
              AND NOT (d.classid = 'pg_extension'::regclass AND d.objid = %s)
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend x
                  WHERE (x.classid, x.objid) = (d.classid, d.objid)
                    AND x.deptype = 'e' AND x.refclassid = 'pg_extension'::regclass
                    AND x.refobjid = %s
              )
            LIMIT 1
        """, (extension[0], extension[0])).fetchone()
        if conflict:
            raise RuntimeError(f"Untracked object in public ({conflict[0]}). Stopping.")

        conn.execute("""
            CREATE TABLE public.schema_migrations (
                filename text PRIMARY KEY,
                sha256 text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        _apply_migrations(conn, migration_specs, scripts)
        require_initialized(
            conn,
            migration_specs=migration_specs,
            expected_tables=expected_tables,
        )
    return True


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        with psycopg.connect(settings.database_url, connect_timeout=5) as connection:
            applied = initialize(connection)
    except (OSError, RuntimeError, psycopg.Error) as error:
        raise SystemExit(f"Database initialization failed: {error}") from error
    if applied:
        print("Applied migrations 001–003 to nexuscore.public")
    else:
        print("nexuscore.public is up to date (001–003)")
