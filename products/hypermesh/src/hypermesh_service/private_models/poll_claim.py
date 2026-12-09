"""Short SQL transactions fence model polls without reserving a pool connection."""

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from hypermesh_service.models import HypermeshModelPollClaim as Claim
from hypermesh_service.private_models.database import transaction


async def acquire(device, token):
    async with transaction(device.tenant_id, release=True) as session:
        statement = insert(Claim).values(
            tenant_id=device.tenant_id, device_id=device.id, token=token,
            expires_at=func.now() + text("interval '90 seconds'"),
        )
        statement = statement.on_conflict_do_update(
            index_elements=[Claim.tenant_id, Claim.device_id],
            set_={"token": token, "expires_at": statement.excluded.expires_at},
            where=Claim.expires_at <= func.now(),
        ).returning(Claim.token)
        return await session.scalar(statement) == token


async def live(device, token):
    async with transaction(device.tenant_id, release=True) as session:
        return await session.scalar(select(Claim.token).where(
            Claim.tenant_id == device.tenant_id, Claim.device_id == device.id,
            Claim.token == token, Claim.expires_at > func.now(),
        )) == token


async def release(device, token):
    async with transaction(device.tenant_id, release=True) as session:
        await session.execute(delete(Claim).where(
            Claim.tenant_id == device.tenant_id, Claim.device_id == device.id,
            Claim.token == token,
        ))
