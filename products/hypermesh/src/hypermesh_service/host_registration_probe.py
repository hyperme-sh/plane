"""Verify the fixed TEST operator's registration authority without enrolling a host."""
import asyncio
import logging
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service import host_registration, identity_authority
from hypermesh_service.host_setup_operator import EMAIL
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_capacity import HOST_SUBJECT, PRIMARY, TENANT
from hypermesh_service.startup_lease import database


async def probe():
    url = database(os.environ)
    if (MARKETPLACE_TENANT_ID != TENANT
            or os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE") != f"{TENANT},{PRIMARY}"
            or not os.getenv("HOST_IDENTITY_OWNER_TOKEN")
            or identity_authority._host_selected()):
        raise ValueError("TEST registration transport required")
    engine = create_async_engine(url, hide_parameters=True)
    try:
        sessions = async_sessionmaker(engine, autoflush=False)
        async with sessions.begin() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await set_current_tenant_id_guc(session, TENANT)
            member_id = await session.scalar(text("""
                SELECT id FROM users
                WHERE tenant_id=:tenant AND keycloak_sub=:subject AND email=:email
                  AND is_active AND deleted_at IS NULL
            """), {"tenant": TENANT, "subject": HOST_SUBJECT, "email": EMAIL})
            if not member_id:
                raise ValueError("Missing TEST member")
            organization = await host_registration.owner(
                session, TENANT, {"sub": HOST_SUBJECT, "email": EMAIL},
                expected_member_id=str(member_id),
            )
            if organization != PRIMARY:
                raise ValueError("Unexpected organization")
    finally:
        await engine.dispose()


def main():
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if len(sys.argv) != 1:
            raise ValueError("No arguments accepted")
        asyncio.run(probe())
    except Exception:
        print("host-registration-authority-unavailable", file=sys.stderr)
        return 1
    finally:
        logging.disable(previous)
    print("host-registration-authority-confirmed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
