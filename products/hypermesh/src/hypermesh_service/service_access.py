"""Service-only routes. Human identity and API key exchange are separate."""
import os
from functools import lru_cache

import jwt
from fastapi import HTTPException, Request


@lru_cache(maxsize=1)
def issuer_keys():
    try:
        from controlplane_identity.security.service_tokens import ServiceKeys
        return ServiceKeys(os.getenv("KEYCLOAK_ISSUER", ""), os.getenv("KEYCLOAK_JWKS_URL", ""))
    except ImportError:
        raise HTTPException(503, "Service token validator unavailable") from None
    except ValueError as error:
        raise HTTPException(503, str(error)) from None


def require_service(request: Request, client: str, audience: str, scope: str):
    values = request.headers.getlist("authorization")
    if len(values) != 1 or not values[0].startswith("Bearer "):
        raise HTTPException(401, "Service bearer required")
    try:
        return issuer_keys().validate(values[0][7:], client_id=client, audience=audience,
                                      scopes=frozenset({scope}))
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid service grant") from None
