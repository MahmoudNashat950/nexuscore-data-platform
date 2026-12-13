"""Provision the NexusCore smart-building POC in local nexuscore.public."""

import argparse
from collections import Counter
from uuid import NAMESPACE_URL, uuid5

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from nexuscore_ingestion.config import settings
from nexuscore_ingestion.migrations import require_initialized


TENANT_ID = uuid5(NAMESPACE_URL, "urn:nexuscore:poc")
SITE_ID = uuid5(TENANT_ID, "campus")
PRIMARY_KEYS = {
    "tenants": "tenant_id",
    "sites": "site_id",
    "buildings": "building_id",
    "floors": "floor_id",
    "rooms": "room_id",
    "devices": "device_id",
}
PREFIXES = {
    "environmental_sensor": "TEMP",
    "energy_meter": "ENERGY",
    "occupancy_sensor": "OCC",
    "smart_lighting": "LIGHT",
    "hvac": "HVAC",
}


def _floor_plan(building: str, floor: int) -> list[tuple[str, list[str]]]:
    """Return each room and its devices in stable room-number order."""
    occupied = ["environmental_sensor", "occupancy_sensor", "smart_lighting", "hvac"]
    corridor = ["energy_meter"]  # Floor distribution panel
    if floor == 1:
        corridor.extend(["occupancy_sensor", "smart_lighting"])

    technical = ["environmental_sensor", "energy_meter"]
    if floor == 3:
        room_type = "server_room"
        technical.append("hvac")
        if building == "A":
            technical.append("environmental_sensor")  # Second rack sensor
    else:
        room_type = "equipment_room"
        if floor == 1 or building == "B":
            technical.append("energy_meter")  # Building mains or the B2 campus feed

    return [
        ("office", occupied),
        ("office", occupied),
        ("meeting_room", occupied),
        ("corridor", corridor),
        (room_type, technical),
    ]


def build_topology() -> dict[str, list[dict]]:
    rows = {table: [] for table in PRIMARY_KEYS}
    rows["tenants"].append(dict(tenant_id=TENANT_ID, name="NexusCore POC"))
    site = dict(tenant_id=TENANT_ID, site_id=SITE_ID)
    rows["sites"].append(dict(**site, name="Main Campus"))
    counts = Counter()

    for letter in ("A", "B"):
        building_id = uuid5(SITE_ID, letter)
        building = dict(**site, building_id=building_id)
        rows["buildings"].append(dict(**building, name=f"Building {letter}"))
        for level in (1, 2, 3):
            floor_id = uuid5(building_id, str(level))
            floor = dict(**building, floor_id=floor_id)
            rows["floors"].append(
                dict(**floor, floor_number=level, name=f"Floor {level}")
            )
            for number, (kind, devices) in enumerate(_floor_plan(letter, level), 1):
                room_id = uuid5(floor_id, str(number))
                name = f"{letter}{level}{number:02d} {kind.replace('_', ' ').title()}"
                rows["rooms"].append(
                    dict(**floor, room_id=room_id, name=name, room_type=kind)
                )
                for device_type in devices:
                    counts[device_type] += 1
                    code = f"{PREFIXES[device_type]}-{counts[device_type]:03d}"
                    rows["devices"].append(
                        dict(
                            **site,
                            room_id=room_id,
                            device_id=uuid5(TENANT_ID, code),
                            device_code=code,
                            device_type=device_type,
                        )
                    )
    return rows


def _missing(cur: psycopg.Cursor, table: str, rows: list[dict]) -> list[dict]:
    """Check the POC tenant and any global identifier collisions before writing."""
    key = PRIMARY_KEYS[table]
    expected = {row[key]: row for row in rows}
    query = sql.SQL(
        "SELECT * FROM public.{} WHERE tenant_id = %s OR {} = ANY(%s)"
    ).format(sql.Identifier(table), sql.Identifier(key))
    params = [TENANT_ID, list(expected)]
    if table == "tenants":
        query += sql.SQL(" OR name = %s")
        params.append(rows[0]["name"])
    elif table == "devices":
        query += sql.SQL(" OR device_code = ANY(%s)")
        params.append([row["device_code"] for row in rows])

    for current in cur.execute(query, params):
        row = expected.pop(current[key], None)
        if row is None:
            raise RuntimeError(f"Unexpected or conflicting {table} row {current[key]}")
        for column, value in row.items():
            if current[column] != value:
                raise RuntimeError(f"Conflict in {table}.{column} for {current[key]}")
    return list(expected.values())


def _insert(cur: psycopg.Cursor, table: str, rows: list[dict]) -> None:
    columns = rows[0].keys()
    statement = sql.SQL("INSERT INTO public.{} ({}) VALUES ({})").format(
        sql.Identifier(table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(map(sql.Placeholder, columns)),
    )
    cur.executemany(statement, rows)


def provision(conn: psycopg.Connection) -> int:
    """Return the number of newly provisioned devices after verifying their state."""
    if conn.info.hostaddr not in ("127.0.0.1", "::1") or conn.info.port != 5432:
        raise RuntimeError("Provisioning requires the local PostgreSQL port 5432")

    topology = build_topology()
    with conn.transaction():
        require_initialized(conn)
        conn.execute("SET LOCAL search_path = public, pg_temp")
        conn.execute("SELECT pg_advisory_xact_lock(61001, 7)")
        with conn.cursor(row_factory=dict_row) as cur:
            missing = {
                table: _missing(cur, table, rows) for table, rows in topology.items()
            }
            for table, rows in missing.items():
                if rows:
                    _insert(cur, table, rows)

        device_ids = [row["device_id"] for row in topology["devices"]]
        result = conn.execute(
            "SELECT device_id, connectivity_status FROM public.device_state "
            "WHERE device_id = ANY(%s)",
            (device_ids,),
        )
        states = dict(result.fetchall())
        if states.keys() != set(device_ids):
            raise RuntimeError("Missing device_state rows for POC devices")
        for device in missing["devices"]:
            if states[device["device_id"]] != "offline":
                code = device["device_code"]
                raise RuntimeError(f"Unexpected initial state for {code}")
    return len(missing["devices"])


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        with psycopg.connect(settings.database_url, connect_timeout=5) as connection:
            created = provision(connection)
    except (RuntimeError, psycopg.Error) as error:
        raise SystemExit(f"Provisioning failed: {error}") from error
    print(f"Verified 100 POC devices and state rows ({created} new devices)")
