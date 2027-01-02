import hashlib
from uuid import uuid4
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hypermesh_service import ai_data


def test_ai_operations_require_matching_tenant_and_distinct_producer(monkeypatch):
    app = FastAPI()
    app.include_router(ai_data.router)
    app.state.hm_persist = MagicMock()
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    monkeypatch.setenv(ai_data.AI_PURCHASE, hashlib.sha256(b"purchase").hexdigest())
    with TestClient(app) as client:
        assert client.get(url + "/usage/history").status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert client.get(url + "/usage/history").status_code == 403
        client.headers["X-Tenant-ID"] = str(uuid4())
        assert client.get(url + "/usage/summary").status_code == 403
        client.headers["X-Tenant-ID"] = tenant
        endpoint = url + f"/entitlements/{uuid4()}/{uuid4()}"
        body = {"listing_id": str(uuid4()), "license_hash": "a" * 64}
        assert client.put(endpoint, json=body).status_code == 403
        app.state.hm_persist.engine.begin.assert_not_called()
        app.state.hm_persist.engine.begin.return_value.__enter__.return_value.scalar.return_value = True
        result = client.post(endpoint, json={"license_hash": "b" * 64})
        assert result.status_code == 200
        app.state.hm_persist.engine.begin.assert_called_once()
        spec = app.openapi()["paths"]
        assert spec["/hypermesh/internal/ai/{tenant}/usage/history"]["get"]["security"] == [{ai_data.AI: []}]


def test_model_rates_endpoint_returns_configured_rates(monkeypatch):
    import json

    app = FastAPI()
    app.include_router(ai_data.router)
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}/model-rates"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps(
            {
                "m1": {"input_per_million": "3", "output_per_million": "4", "complete_flat_usd": "0"},
                "default": {"input_per_million": "0.1", "output_per_million": "0.2", "complete_flat_usd": "0"},
            }
        ),
    )
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + token
        client.headers["X-Tenant-ID"] = tenant
        response = client.post(url, json={"models": ["m1", "m2"]})
        assert response.status_code == 200
        body = response.json()
        assert body["models"]["m1"]["input_per_million"] == "3"
        assert body["models"]["m1"]["via_default"] is False
        assert body["models"]["m2"]["via_default"] is True
        assert body["models"]["m2"]["input_per_million"] == "0.1"


def test_model_rates_endpoint_requires_service_credential(monkeypatch):
    app = FastAPI()
    app.include_router(ai_data.router)
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}/model-rates"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    with TestClient(app) as client:
        assert client.post(url, json={"models": ["m1"]}).status_code == 403
        client.headers["Authorization"] = "Bearer wrong-token"
        client.headers["X-Tenant-ID"] = tenant
        assert client.post(url, json={"models": ["m1"]}).status_code == 403


def test_model_rates_endpoint_unavailable_without_cost_config(monkeypatch):
    app = FastAPI()
    app.include_router(ai_data.router)
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}/model-rates"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    monkeypatch.delenv("AI_REVIEW_MODEL_COSTS_JSON", raising=False)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + token
        client.headers["X-Tenant-ID"] = tenant
        response = client.post(url, json={"models": ["any-model"]})
        assert response.status_code == 503
        assert "AI_REVIEW_MODEL_COSTS_JSON" in response.json()["detail"]


def test_model_rates_endpoint_rejects_unknown_model(monkeypatch):
    import json

    app = FastAPI()
    app.include_router(ai_data.router)
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}/model-rates"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"only": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + token
        client.headers["X-Tenant-ID"] = tenant
        response = client.post(url, json={"models": ["unknown"]})
        assert response.status_code == 503
        assert "unknown" in response.json()["detail"]
        assert "AI_REVIEW_MODEL_COSTS_JSON" in response.json()["detail"]


def test_ai_inbox_token_stays_on_plane(monkeypatch):
    from hypermesh_service.owner_event_relay import start_ai_relay

    monkeypatch.delenv("AI_EVENTS_PRODUCER_TOKEN", raising=False)
    monkeypatch.setenv("PLANE_AI_EVENTS_TOKEN", "inbox-only")
    monkeypatch.delenv("AI_EVENTS_INGEST_URL", raising=False)
    monkeypatch.setenv("HYPERMESH_EVENTS_INGEST_URL", "https://events.invalid/events")
    assert start_ai_relay("db", None, blocked=None, engine=None) is None
    monkeypatch.setenv("AI_EVENTS_INGEST_URL", "https://other.invalid/events")
    assert start_ai_relay("db", None, blocked=None, engine=None) is None


def test_decision_task_is_read_only_and_scoped(monkeypatch):
    app = FastAPI()
    app.include_router(ai_data.router)
    app.state.hm_persist = MagicMock()
    token = hashlib.sha256(b"decision-task-fixture").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    tenant, task, user = uuid4(), uuid4(), uuid4()
    url = f"/hypermesh/internal/ai/{tenant}/decision-tasks/{task}"
    db = app.state.hm_persist.engine.begin.return_value.__enter__.return_value
    fetch = db.execute.return_value.mappings.return_value.one_or_none
    with TestClient(app) as client:
        body = {"caller": "conductor"}
        assert client.post(url, json=body).status_code == 403
        client.headers.update({"Authorization": "Bearer " + token, "X-Tenant-ID": str(uuid4())})
        assert client.post(url, json=body).status_code == 403
        client.headers["X-Tenant-ID"] = str(tenant)
        assert client.post(url, json=dict(body, billing="platform")).status_code == 422
        db.execute.assert_not_called()
        fetch.return_value = None
        assert client.post(url, json=body).status_code == 404
        fetch.return_value = dict(billing="token", user_id=user, organization_id=None,
                                  allowed_models=[], capable_models=["a"], performance_pin=None)
        response = client.post(url, json=body)
        assert response.status_code == 200
        assert response.json()["user_id"] == str(user)
        assert response.json()["allowed_models"] == []
        assert db.execute.call_args.args[1] == {"tenant": tenant, "caller": "conductor", "task": task}


def test_test_ai_grant_replaces_only_general_bearer(monkeypatch):
    import time

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from hypermesh_service.service_access import issuer_keys

    issuer = "https://identity.invalid/realms/controlplane"
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("KEYCLOAK_ISSUER", issuer)
    monkeypatch.setenv("KEYCLOAK_JWKS_URL", issuer + "/protocol/openid-connect/certs")
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON",
                       '{"m1":{"input_per_million":"1","output_per_million":"2","complete_flat_usd":"0"}}')
    monkeypatch.delenv(ai_data.AI, raising=False)
    monkeypatch.setenv(ai_data.AI_PURCHASE, hashlib.sha256(b"purchase").hexdigest())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data",
                        lambda self: {"keys": [dict(public, kid="unit", use="sig", alg="RS256")]})
    claims = dict(iss=issuer, sub="account", azp="svc-ai-service", aud="plane", account_type="service",
                  scope="plane.ai", typ="Bearer", exp=int(time.time()) + 300)

    def bearer(**changes):
        return "Bearer " + jwt.encode(claims | changes, key, algorithm="RS256", headers={"kid": "unit"})

    app = FastAPI()
    app.include_router(ai_data.router)
    tenant = str(uuid4())
    root = f"/hypermesh/internal/ai/{tenant}"
    issuer_keys.cache_clear()
    try:
        with TestClient(app) as client:
            def rates(auth, header=tenant):
                return client.post(root + "/model-rates", json={"models": ["m1"]},
                                   headers={"Authorization": auth, "X-Tenant-ID": header}).status_code

            assert rates(bearer()) == 200
            assert rates(bearer(), str(uuid4())) == 403
            for invalid in (dict(azp="svc-other"), dict(scope="plane.purchase"),
                            dict(aud="verification"), dict(iss="https://other.invalid")):
                assert rates(bearer(**invalid)) == 401
            legacy = hashlib.sha256(b"retired").hexdigest()
            monkeypatch.setenv(ai_data.AI, legacy)
            assert rates("Bearer " + legacy) == 401
            assert client.put(root + f"/entitlements/{uuid4()}/{uuid4()}",
                              headers={"Authorization": bearer(), "X-Tenant-ID": tenant},
                              json={"listing_id": str(uuid4()), "license_hash": "a" * 64}).status_code == 403
    finally:
        issuer_keys.cache_clear()
