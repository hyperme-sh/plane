"""Persist the admitted host facts required by paid lease outcome fixtures."""
import uuid
from datetime import UTC, datetime
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from hypermesh_service.models import HypermeshDevice


def seed_identity(url, lease):
    engine = create_engine(url)
    try:
        with Session(engine) as session, session.begin():
            session.merge(HypermeshDevice(id=lease.device_id, tenant_id=lease.tenant_id,
                class_id=lease.class_id, host_org_id=lease.host_org_id or uuid.uuid4(),
                usdc_pubkey='native-fixture-host-wallet', serial=str(lease.device_id),
                path_a={'sku':'AGX Orin 64GB','vendor':'NVIDIA','module':'AGX Orin 64GB','identity':str(lease.device_id)}, path_b_state='green', loaded_instance_state='green',
                created_at=datetime.now(UTC)))
    finally:
        engine.dispose()
