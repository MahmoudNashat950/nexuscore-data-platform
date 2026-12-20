from collections import Counter
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import psycopg
import pytest

from nexuscore_ingestion import provision


@pytest.fixture
def topology():
    return provision.build_topology()


def test_topology_and_parent_keys(topology):
    assert {table: len(rows) for table, rows in topology.items()} == {
        "tenants": 1,
        "sites": 1,
        "buildings": 2,
        "floors": 6,
        "rooms": 30,
        "devices": 100,
    }
    for table, key in provision.PRIMARY_KEYS.items():
        rows = topology[table]
        assert len({row[key] for row in rows}) == len(rows)
        for row in rows:
            assert row["tenant_id"] == topology["tenants"][0]["tenant_id"]
            if table != "tenants":
                assert row["site_id"] == topology["sites"][0]["site_id"]

    for building in topology["buildings"]:
        bid = building["building_id"]
        floors = [f for f in topology["floors"] if f["building_id"] == bid]
        assert sorted(f["floor_number"] for f in floors) == [1, 2, 3]
        rooms = [r for r in topology["rooms"] if r["building_id"] == bid]
        assert Counter(r["floor_id"] for r in rooms) == {
            f["floor_id"]: 5 for f in floors
        }
        assert Counter(r["room_type"] for r in rooms) == {
            "office": 6,
            "meeting_room": 3,
            "corridor": 3,
            "equipment_room": 2,
            "server_room": 1,
        }
        room_ids = {r["room_id"] for r in rooms}
        devices = [d for d in topology["devices"] if d["room_id"] in room_ids]
        assert len(devices) == 50
        assert {d["room_id"] for d in devices} == room_ids


def test_stable_inventory_and_distribution(topology):
    assert topology == provision.build_topology()
    devices = topology["devices"]
    assert Counter(d["device_type"] for d in devices) == {
        "environmental_sensor": 25,
        "energy_meter": 15,
        "occupancy_sensor": 20,
        "smart_lighting": 20,
        "hvac": 20,
    }
    counts = {"TEMP": 25, "ENERGY": 15, "OCC": 20, "LIGHT": 20, "HVAC": 20}
    assert {d["device_code"] for d in devices} == {
        f"{prefix}-{i:03d}" for prefix, n in counts.items() for i in range(1, n + 1)
    }
    assert devices[0]["device_id"] == UUID("20230f06-02cd-507c-8cf5-f45398cc26e3")
    assert devices[0]["tenant_id"] == UUID("d97a341a-7a87-5b4b-98d2-1de051b31019")


@pytest.fixture
def db(topology):
    conn = MagicMock()
    conn.info.hostaddr = "127.0.0.1"
    conn.info.port = 5432
    cur = conn.cursor.return_value.__enter__.return_value
    cur.execute.return_value = []
    conn.execute.return_value.fetchall.return_value = [
        (d["device_id"], "offline") for d in topology["devices"]
    ]
    with patch.object(provision, "require_initialized"):
        yield conn, cur


def test_insert_order_and_second_execution(db, topology):
    conn, cur = db
    assert provision.provision(conn) == 100
    batches = cur.executemany.call_args_list
    assert [c.args[1] for c in batches] == list(topology.values())
    assert all("INSERT INTO public." in c.args[0].as_string() for c in batches)
    provision.require_initialized.assert_called_once_with(conn)
    conn.transaction.return_value.__exit__.assert_called_once_with(None, None, None)

    cur.executemany.reset_mock()
    cur.execute.side_effect = list(topology.values())
    states = conn.execute.return_value.fetchall.return_value
    states[0] = (states[0][0], "online")
    assert provision.provision(conn) == 0
    cur.executemany.assert_not_called()


def test_only_missing_devices_are_inserted(db, topology):
    conn, cur = db
    missing = topology["devices"].pop()
    cur.execute.side_effect = list(topology.values())
    assert provision.provision(conn) == 1
    cur.executemany.assert_called_once()
    assert cur.executemany.call_args.args[1] == [missing]


@pytest.mark.parametrize("change", ["code_collision", "wrong_room", "wrong_type"])
def test_conflict_detected_before_any_insert(db, topology, change):
    conn, cur = db
    device = topology["devices"][0].copy()
    if change == "code_collision":
        device.update(device_id=uuid4(), tenant_id=uuid4())
    elif change == "wrong_room":
        device["room_id"] = uuid4()
    else:
        device["device_type"] = "hvac"
    cur.execute.side_effect = [[], [], [], [], [], [device]]
    with pytest.raises(RuntimeError, match="devices"):
        provision.provision(conn)
    cur.executemany.assert_not_called()
    query, params = cur.execute.call_args.args
    assert "device_code = ANY" in query.as_string()
    assert device["device_code"] in params[-1]


def test_wrong_parent_stops_before_inserting_missing_rows(db, topology):
    conn, cur = db
    room = dict(topology["rooms"][0], floor_id=uuid4())
    cur.execute.side_effect = [[], [], [], [], [room]]
    with pytest.raises(RuntimeError, match="rooms.floor_id"):
        provision.provision(conn)
    cur.executemany.assert_not_called()


def test_unrelated_tenants_are_outside_the_selection(db):
    conn, cur = db
    provision.provision(conn)
    for query, params in (c.args for c in cur.execute.call_args_list):
        assert "WHERE tenant_id = %s OR" in query.as_string()
        assert params[0] == provision.TENANT_ID
    for query, _ in (c.args for c in cur.executemany.call_args_list):
        assert query.as_string().startswith("INSERT INTO")
        assert "UPDATE" not in query.as_string()


@pytest.mark.parametrize("status", [None, "online"])
def test_missing_or_wrong_initial_state_aborts_transaction(db, status):
    conn, cur = db
    states = conn.execute.return_value.fetchall.return_value
    device_id, _ = states.pop()
    if status:
        states.append((device_id, status))
    with pytest.raises(RuntimeError, match="state"):
        provision.provision(conn)
    assert cur.executemany.call_count == 6
    assert conn.transaction.return_value.__exit__.call_args.args[0] is RuntimeError


def test_write_error_aborts_transaction(db):
    conn, cur = db
    cur.executemany.side_effect = [None, psycopg.IntegrityError("site conflict")]
    with pytest.raises(psycopg.IntegrityError, match="site conflict"):
        provision.provision(conn)
    assert cur.executemany.call_count == 2
    error = conn.transaction.return_value.__exit__.call_args.args[0]
    assert error is psycopg.IntegrityError


def test_uninitialized_database_blocks_provisioning(db):
    conn, cur = db
    provision.require_initialized.side_effect = RuntimeError("missing migrations")
    with pytest.raises(RuntimeError, match="missing migrations"):
        provision.provision(conn)
    cur.execute.assert_not_called()
    cur.executemany.assert_not_called()
