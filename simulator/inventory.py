from dataclasses import dataclass
from uuid import UUID

import psycopg
from psycopg.rows import class_row

from nexuscore_ingestion.config import settings
from nexuscore_ingestion.provision import SITE_ID, TENANT_ID


@dataclass(frozen=True)
class Device:
    device_id: UUID
    tenant_id: UUID
    site_id: UUID
    device_type: str
    room_id: UUID
    room_type: str


def load_devices(limit: int | None = None) -> list[Device]:
    """Read a stable snapshot of active devices belonging to the provisioned site."""
    with psycopg.connect(
        settings.database_url, connect_timeout=5, row_factory=class_row(Device)
    ) as conn:
        conn.read_only = True
        devices = conn.execute(
            """
            SELECT d.device_id, d.tenant_id, d.site_id, d.device_type,
                   d.room_id, r.room_type
            FROM public.devices AS d
            JOIN public.rooms AS r ON r.room_id = d.room_id
            WHERE d.tenant_id = %s AND d.site_id = %s
              AND d.lifecycle_status = 'active'
            ORDER BY d.room_id, d.device_code
            LIMIT %s
            """,
            (TENANT_ID, SITE_ID, limit),
        ).fetchall()

    if not devices:
        raise RuntimeError("No active POC devices found. Check provisioning.")
    return devices
