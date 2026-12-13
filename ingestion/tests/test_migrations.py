from pathlib import Path
from unittest.mock import MagicMock, Mock

import psycopg
import pytest

from nexuscore_ingestion import migrations


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    db = MagicMock()
    db.info.hostaddr = "127.0.0.1"
    db.info.port = 5432
    return db


def result(*rows):
    cursor = Mock()
    cursor.fetchone.return_value = rows[0] if rows else None
    cursor.fetchall.return_value = list(rows)
    return cursor


def preflight(ledger=None, conflict=None):
    return [
        result(("nexuscore", "public")),
        result(),  # search path
        result(),  # advisory lock
        result((ledger,)),
        result((123,)),  # extension
        result((conflict,)) if conflict else result(),
    ]


def ready(history=migrations.MIGRATIONS):
    return [
        result(("nexuscore", "public")),
        result(*[(name,) for name in migrations.TABLES]),
        result(*history),
        result((1,)),  # hypertable
        result((1,)),  # trigger
    ]


def test_install_in_order_inside_one_transaction(conn):
    conn.execute.side_effect = preflight() + [result()] * 7 + ready()
    assert migrations.initialize(conn) is True

    calls = conn.execute.call_args_list
    assert "CREATE TABLE public.schema_migrations" in calls[6].args[0]
    scripts = [call.args[0] for call in calls[7:13:2]]
    assert "CREATE TABLE tenants" in scripts[0]
    assert "CREATE FUNCTION create_initial_device_state" in scripts[1]
    assert "CREATE TRIGGER trg_create_initial_device_state" in scripts[1]
    assert "create_hypertable" in scripts[2]
    for script in scripts:
        assert "BEGIN;" not in script and "COMMIT;" not in script
    assert tuple(call.args[1] for call in calls[8:13:2]) == migrations.MIGRATIONS
    conn.transaction.return_value.__exit__.assert_called_once_with(None, None, None)


def test_repeat_validates_without_writes(conn):
    conn.execute.side_effect = preflight("schema_migrations")[:4] + ready()
    assert migrations.initialize(conn) is False
    assert all(
        call.args[0].strip().startswith(("SET LOCAL", "SELECT"))
        for call in conn.execute.call_args_list
    )


@pytest.mark.parametrize("target", [("postgres", "public"), ("nexuscore", "other")])
def test_wrong_database_or_schema(conn, target):
    conn.execute.return_value = result(target)
    with pytest.raises(RuntimeError, match="Expected nexuscore.public"):
        migrations.initialize(conn)
    conn.execute.assert_called_once()


def test_remote_server_rejected(conn):
    conn.info.hostaddr = "192.0.2.1"
    with pytest.raises(RuntimeError, match="local PostgreSQL"):
        migrations.initialize(conn)
    conn.execute.assert_not_called()


def test_untracked_object_stops_before_ddl(conn):
    conn.execute.side_effect = preflight(conflict="table public.tenants")
    with pytest.raises(RuntimeError, match="Untracked object.*tenants"):
        migrations.initialize(conn)
    assert conn.execute.call_count == 6


def test_missing_extension_stops_before_ddl(conn):
    conn.execute.side_effect = preflight()[:4] + [result()]
    with pytest.raises(RuntimeError, match="TimescaleDB extension"):
        migrations.initialize(conn)
    assert conn.execute.call_count == 5


@pytest.mark.parametrize(
    "history",
    [
        migrations.MIGRATIONS[:2],
        ((migrations.MIGRATIONS[0][0], "wrong"), *migrations.MIGRATIONS[1:]),
    ],
)
def test_ambiguous_ledger_is_never_repaired(conn, history):
    conn.execute.side_effect = preflight("schema_migrations")[:4] + ready(history)
    with pytest.raises(RuntimeError, match="conflicting"):
        migrations.initialize(conn)
    assert conn.execute.call_count == 7


def test_failure_stops_at_second_migration_and_aborts_transaction(conn):
    conn.execute.side_effect = preflight() + [result()] * 3 + [
        psycopg.ProgrammingError("invalid SQL")
    ]
    with pytest.raises(RuntimeError, match="002_create_device_management.sql"):
        migrations.initialize(conn)
    assert "CREATE TABLE devices" in conn.execute.call_args.args[0]
    assert conn.transaction.return_value.__exit__.call_args.args[0] is RuntimeError


def test_changed_migration_stops_before_database_access(conn, monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: "changed")
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        migrations.initialize(conn)
    conn.execute.assert_not_called()


@pytest.mark.parametrize(
    "index, error", [(1, "Missing"), (3, "hypertable"), (4, "trigger")]
)
def test_missing_required_objects_prevent_startup(conn, index, error):
    checks = ready()
    checks[index] = result()
    conn.execute.side_effect = checks
    with pytest.raises(RuntimeError, match=error):
        migrations.require_initialized(conn)
