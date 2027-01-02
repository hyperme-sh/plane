from unittest.mock import Mock

import jwt
import pytest
from fastapi import HTTPException, Request
from hypermesh_service import service_access


def test_service_only(monkeypatch):
    keys = Mock()
    keys.validate.side_effect = jwt.InvalidTokenError()
    monkeypatch.setattr(service_access, "issuer_keys", lambda: keys)
    bearer = (b"authorization", b"Bearer retired")
    for headers in ([], [(b"x-api-key", b"retired")], [bearer, bearer], [bearer]):
        with pytest.raises(HTTPException) as error:
            service_access.require_service(Request({"type": "http", "headers": headers}),
                                           "svc-example", "plane", "plane.example")
        assert error.value.status_code == 401
    keys.validate.assert_called_once_with("retired", client_id="svc-example", audience="plane",
                                          scopes=frozenset({"plane.example"}))


def test_real_identity_validation(monkeypatch):
    import time
    from cryptography.hazmat.primitives.asymmetric import rsa

    issuer = "https://identity.invalid/realms/controlplane"
    monkeypatch.setenv("KEYCLOAK_ISSUER", issuer)
    monkeypatch.setenv("KEYCLOAK_JWKS_URL", issuer + "/protocol/openid-connect/certs")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    fetch = Mock(return_value={"keys": [dict(public, kid="unit", use="sig", alg="RS256")]})
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    client, audience, scope = "svc-gateway", "plane", "plane.gateway.index"
    claims = dict(iss=issuer, sub="account", azp=client, aud=audience, account_type="service",
                  scope=scope, typ="Bearer", exp=int(time.time()) + 300)

    def check(**changes):
        token = jwt.encode(claims | changes, key, algorithm="RS256", headers={"kid": "unit"})
        request = Request({"type": "http", "headers": [(b"authorization", ("Bearer " + token).encode())]})
        return service_access.require_service(request, client, audience, scope)

    service_access.issuer_keys.cache_clear()
    try:
        assert check()["azp"] == client
        for invalid in (dict(azp="svc-other"), dict(scope="unrelated"), dict(aud="other"),
                        dict(account_type="user"), dict(iss="https://other.invalid")):
            with pytest.raises(HTTPException) as error:
                check(**invalid)
            assert error.value.status_code == 401
    finally:
        service_access.issuer_keys.cache_clear()
