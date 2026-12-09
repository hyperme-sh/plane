"""Site ownership.

Every site_id in a tenant has at most one owner organization. Site tokens are
minted and revoked by that organization (or host support), devices bind only
to a site their organization owns, and a site token acts only on devices of the
owner organization.

``owner_org`` is None when no single organization could be determined (the
migration backfill found no active bound devices, or devices from more than one
organization). Host support assigns an owner with ``PUT /sites/{site_id}/owner``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException

from hypermesh_service.device_access import DeviceWriter
from hypermesh_service.domain.models import Device, Site, SiteMachinePrincipal, SiteView
from hypermesh_service.site_auth import require_site_token_still_live

logger = logging.getLogger(__name__)

SITE_NOT_OWNER = "Only the site's organization or host support can change this site"
SITE_WITHOUT_OWNER = "Site has no owner organization; host support must assign one"
DEVICE_ORG_NOT_SITE_OWNER = "Device organization does not own this site"
SITE_NOT_FOUND = "Site not found"
SITE_OWNER_CHANGED = "The site's owner organization changed during this request; retry"
UNKNOWN_ORGANIZATION = "owner_org is not a host organization in this tenant"


def bound_device_orgs(store, tenant_id: uuid.UUID, site_id: str) -> set[uuid.UUID]:
    """Organizations of the active (not archived) devices bound to site_id."""

    return {
        device.host_org_id
        for device in store.devices_for(tenant_id).values()
        if device.site_id == site_id and device.archived_at is None
    }


def _single(orgs: set[uuid.UUID]) -> uuid.UUID | None:
    return next(iter(orgs)) if len(orgs) == 1 else None


def stored_site(store, tenant_id: uuid.UUID, site_id: str) -> Site | None:
    store.reload_sites(tenant_id)
    return store.sites_for(tenant_id).get(site_id)


def resolve_site(store, tenant_id: uuid.UUID, site_id: str) -> Site:
    """The stored site, or an unsaved view derived from current bindings.

    A binding written before the sites table existed has no row. Its owner is
    derived the same way as the migration backfill: one organization among the
    active bound devices, otherwise None.
    """

    site = stored_site(store, tenant_id, site_id)
    if site is not None:
        return site
    return Site(
        tenant_id=tenant_id,
        site_id=site_id,
        owner_org=_single(bound_device_orgs(store, tenant_id, site_id)),
        created_at=datetime.now(UTC),
    )


def ensure_site(
    store, tenant_id: uuid.UUID, site_id: str, *, creator_org: uuid.UUID | None
) -> Site:
    """Return the site, creating it on first use.

    A new site with no bound devices belongs to ``creator_org``. When devices
    are already bound (written before the sites table), the owner is derived
    from them and never guessed. Concurrent creators race on insert; the first
    stored row wins.
    """

    site = stored_site(store, tenant_id, site_id)
    if site is not None:
        return site
    orgs = bound_device_orgs(store, tenant_id, site_id)
    owner = _single(orgs) if orgs else creator_org
    if orgs and owner is None:
        logger.warning(
            "site %s in tenant %s has devices from %d organizations; owner left unset",
            site_id,
            tenant_id,
            len(orgs),
        )
    return store.create_site_once(
        Site(
            tenant_id=tenant_id,
            site_id=site_id,
            owner_org=owner,
            created_at=datetime.now(UTC),
        )
    )


def require_site_writer(site: Site, writer: DeviceWriter) -> None:
    """Mint or revoke a site token: owner organization or host support."""

    if writer.fleet_wide:
        return
    if site.owner_org is None:
        raise HTTPException(status_code=403, detail=SITE_WITHOUT_OWNER)
    if site.owner_org != writer.host_org_id:
        raise HTTPException(status_code=403, detail=SITE_NOT_OWNER)


async def host_organization_in_tenant(store, tenant_id: uuid.UUID, org_id: uuid.UUID) -> bool:
    """Whether org_id is a host organization of this tenant.

    True when a device in the tenant belongs to it, or when an identity in the
    tenant holds it as its host organization (a host_organization_bindings
    row, whose foreign key ties the organization to this tenant).
    """

    if any(device.host_org_id == org_id for device in store.devices_for(tenant_id).values()):
        return True

    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from controlplane_tenancy.db_session import get_session_maker
    from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
    from hypermesh_service.models import HostOrganizationBinding

    try:
        async with get_session_maker()() as session:
            await set_current_tenant_id_guc(session, tenant_id)
            found = await session.scalar(
                select(HostOrganizationBinding.organization_id)
                .where(
                    HostOrganizationBinding.tenant_id == tenant_id,
                    HostOrganizationBinding.organization_id == org_id,
                )
                .limit(1)
            )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503, detail="Host organization could not be checked; retry"
        ) from None
    return found is not None


def require_bindable(site: Site, device: Device) -> None:
    """A device binds only to a site its own organization owns."""

    if site.owner_org is None:
        raise HTTPException(status_code=409, detail=SITE_WITHOUT_OWNER)
    if site.owner_org != device.host_org_id:
        raise HTTPException(status_code=403, detail=DEVICE_ORG_NOT_SITE_OWNER)


def site_token_may_act(store, principal: SiteMachinePrincipal, device: Device) -> bool:
    """Whether a site token may act on a device already bound to its site.

    An owned site: the device's organization must be the owner. A site with
    no owner: the device's organization must be the only organization among
    the site's active bound devices. Anything else is ambiguous and denied.
    """

    site = stored_site(store, principal.tenant_id, principal.site_id)
    orgs = bound_device_orgs(store, principal.tenant_id, principal.site_id)
    # The owner just read may come from an owner change that committed after
    # this request authenticated. That change revoked the token in the same
    # transaction, so re-reading the token now refuses it.
    require_site_token_still_live(store, principal)
    if site is not None and site.owner_org is not None:
        return device.host_org_id == site.owner_org
    if device.archived_at is None and orgs == {device.host_org_id}:
        return True
    logger.warning(
        "site token %s denied for device %s: site %s in tenant %s has no owner "
        "and %d bound organizations",
        principal.token_id,
        device.id,
        principal.site_id,
        principal.tenant_id,
        len(orgs),
    )
    return False


def site_view(store, site: Site, *, stored: bool) -> SiteView:
    return SiteView(
        site_id=site.site_id,
        owner_org=site.owner_org,
        created_at=site.created_at if stored else None,
        bound_device_orgs=sorted(
            bound_device_orgs(store, site.tenant_id, site.site_id), key=str
        ),
    )
