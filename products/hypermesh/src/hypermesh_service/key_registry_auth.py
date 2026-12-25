"""A dedicated key-registry credential cannot authorize settlement or intake."""
import os
import re
import stat

from controlplane_identity.internal_token import request_has_internal_token
from fastapi import HTTPException


def read_key_registry_token(path):
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077 or info.st_uid not in (0,os.geteuid()):raise ValueError()
            with os.fdopen(fd,'r',closefd=False) as stream:secret=stream.read(65)
        finally:os.close(fd)
        if not re.fullmatch('[a-f0-9]{64}',secret):raise ValueError()
    except (OSError,ValueError,UnicodeError):
        raise HTTPException(503,'Key registry credential unavailable') from None
    return secret


def require_key_registry(request):
    path=os.environ.get('API_KEYS_FINGERPRINT_TOKEN_FILE')
    if not path:
        # Preserve the existing protocol until its owner enables purpose auth.
        from hypermesh_service.internal_auth import require_internal_settle
        return require_internal_settle(request)
    from hypermesh_service.credential_guard import guard_credential
    secret = read_key_registry_token(path)
    guard_credential(secret, "API_KEYS_FINGERPRINT_TOKEN_FILE")
    if not request_has_internal_token(request,secret):
        raise HTTPException(401,'Key registry service credential required')


def require_key_registry_tenant(request):
    """The purpose credential admits headers only on this private door."""
    require_key_registry(request)
    from hypermesh_service.tenant import _header_tenant, HEADER_REQUIRED
    tenant = _header_tenant(request)
    if tenant is None:
        raise HTTPException(400, HEADER_REQUIRED)
    request.state.tenant_id = tenant
    return tenant
