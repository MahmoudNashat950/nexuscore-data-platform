import hashlib
import tempfile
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


@pytest.fixture
def tmp_migrations_dir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def _fixture_migrations(tmp_path: Path, extra_scripts: dict[str, str]):
    """Copy immutable baseline 001-003 and add test-only additive scripts."""
    src_dir = Path("database/migrations")
    specs = list(migrations.BASELINE_MIGRATIONS)
    for name, _ in migrations.BASELINE_MIGRATIONS:
        (tmp_path / name).write_text((src_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
    for name, content in extra_scripts.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
        digest = hashlib.sha256(content.encode()).hexdigest()
        specs.append((name, digest))
    return tuple(specs)


def test_fresh_install_with_incremental_fixture(conn, tmp_migrations_dir):
    specs = _fixture_migrations(
        tmp_migrations_dir,
        {"004_test_additive.sql": "CREATE TABLE public.test_a (id int);"},
    )
    expected_tables = migrations.TABLES | {"test_a"}
    conn.execute.side_effect = (
        preflight()
        + [result()] * 9  # create ledger + 4 * (sql + ledger insert)
        + [
            result(("nexuscore", "public")),
            result(*[(name,) for name in expected_tables]),
            result(*specs),
            result((1,)),
            result((1,)),
        ]
    )
    assert (
        migrations.initialize(
            conn,
            migration_specs=specs,
            expected_tables=expected_tables,
            migrations_dir=tmp_migrations_dir,
        )
        is True
    )
    conn.transaction.return_value.__exit__.assert_called_once_with(None, None, None)


def test_incremental_upgrade_applies_only_pending_scripts_atomically(
    conn, tmp_migrations_dir
):
    specs = _fixture_migrations(
        tmp_migrations_dir,
        {
            "004_test_additive_a.sql": "CREATE TABLE public.test_a (id int);",
            "005_test_additive_b.sql": "CREATE TABLE public.test_b (id int);",
        },
    )
    expected_tables = migrations.TABLES | {"test_a", "test_b"}
    conn.execute.side_effect = (
        preflight("schema_migrations")[:4]
        + [result(*migrations.BASELINE_MIGRATIONS)]  # existing 001-003 history
        + [result()] * 4  # 004 sql + ledger, 005 sql + ledger
        + [
            result(("nexuscore", "public")),
            result(*[(name,) for name in expected_tables]),
            result(*specs),
            result((1,)),
            result((1,)),
        ]
    )

    assert (
        migrations.initialize(
            conn,
            migration_specs=specs,
            expected_tables=expected_tables,
            migrations_dir=tmp_migrations_dir,
        )
        is True
    )
    calls = conn.execute.call_args_list
    assert "pg_advisory_xact_lock(61001, 3)" in calls[2].args[0]
    assert calls[5].args[0] == "CREATE TABLE public.test_a (id int);"
    assert calls[6].args[1] == specs[3]
    assert calls[7].args[0] == "CREATE TABLE public.test_b (id int);"
    assert calls[8].args[1] == specs[4]
    conn.transaction.return_value.__exit__.assert_called_once_with(None, None, None)


def test_incremental_upgrade_idempotent_when_already_applied(conn, tmp_migrations_dir):
    specs = _fixture_migrations(
        tmp_migrations_dir,
        {"004_test_additive.sql": "CREATE TABLE public.test_a (id int);"},
    )
    expected_tables = migrations.TABLES | {"test_a"}
    conn.execute.side_effect = (
        preflight("schema_migrations")[:4]
        + [result(*specs)]
        + [
            result(("nexuscore", "public")),
            result(*[(name,) for name in expected_tables]),
            result(*specs),
            result((1,)),
            result((1,)),
        ]
    )

    assert (
        migrations.initialize(
            conn,
            migration_specs=specs,
            expected_tables=expected_tables,
            migrations_dir=tmp_migrations_dir,
        )
        is False
    )
    assert all(
        call.args[0].strip().startswith(("SET LOCAL", "SELECT"))
        for call in conn.execute.call_args_list
    )


def test_incremental_upgrade_rolls_back_atomically_on_second_pending_failure(
    conn, tmp_migrations_dir
):
    specs = _fixture_migrations(
        tmp_migrations_dir,
        {
            "004_test_additive_a.sql": "CREATE TABLE public.test_a (id int);",
            "005_test_additive_b.sql": "CREATE TABLE public.test_b (id int);",
        },
    )
    conn.execute.side_effect = (
        preflight("schema_migrations")[:4]
        + [result(*migrations.BASELINE_MIGRATIONS)]
        + [result(), result(), psycopg.ProgrammingError("bad 005 ddl")]
    )

    with pytest.raises(RuntimeError, match="005_test_additive_b.sql"):
        migrations.initialize(
            conn,
            migration_specs=specs,
            expected_tables=migrations.TABLES | {"test_a", "test_b"},
            migrations_dir=tmp_migrations_dir,
        )
    assert conn.transaction.return_value.__exit__.call_args.args[0] is RuntimeError


@pytest.mark.parametrize(
    "bad_history",
    [
        migrations.BASELINE_MIGRATIONS[:2],
        ((migrations.BASELINE_MIGRATIONS[0][0], "drifted"), *migrations.BASELINE_MIGRATIONS[1:]),
        (*migrations.BASELINE_MIGRATIONS, ("004_unknown.sql", "abc")),
    ],
)
def test_incremental_upgrade_rejects_drifted_or_partial_prefix(
    conn, tmp_migrations_dir, bad_history
):
    specs = _fixture_migrations(
        tmp_migrations_dir,
        {"004_test_additive.sql": "CREATE TABLE public.test_a (id int);"},
    )
    conn.execute.side_effect = preflight("schema_migrations")[:4] + [result(*bad_history)]

    with pytest.raises(RuntimeError, match="Incomplete or conflicting"):
        migrations.initialize(
            conn,
            migration_specs=specs,
            expected_tables=migrations.TABLES | {"test_a"},
            migrations_dir=tmp_migrations_dir,
        )


def test_immutable_baseline_and_ordering_enforced(conn, tmp_migrations_dir):
    with pytest.raises(RuntimeError, match="immutable baseline"):
        migrations.initialize(conn, migration_specs=migrations.BASELINE_MIGRATIONS[:2])

    altered = ((migrations.BASELINE_MIGRATIONS[0][0], "wrong"), *migrations.BASELINE_MIGRATIONS[1:])
    with pytest.raises(RuntimeError, match="cannot be altered"):
        migrations.initialize(conn, migration_specs=altered)

    unordered = _fixture_migrations(
        tmp_migrations_dir,
        {
            "005_b.sql": "SELECT 1;",
            "004_a.sql": "SELECT 1;",
        },
    )
    with pytest.raises(RuntimeError, match="strictly ordered"):
        migrations.initialize(
            conn, migration_specs=unordered, migrations_dir=tmp_migrations_dir
        )


@pytest.mark.parametrize(
    "bad_sql",
    [
        "BEGIN;\nCREATE TABLE public.x (id int);\nCOMMIT;",
        "CREATE INDEX CONCURRENTLY idx_x ON public.devices (device_id);",
    ],
)
def test_incremental_migration_rejects_nontransactional_ddl(
    conn, tmp_migrations_dir, bad_sql
):
    specs = _fixture_migrations(tmp_migrations_dir, {"004_bad.sql": bad_sql})
    with pytest.raises(RuntimeError, match="nontransactional DDL"):
        migrations.initialize(
            conn, migration_specs=specs, migrations_dir=tmp_migrations_dir
        )
    conn.execute.assert_not_called()
