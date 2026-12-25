from base64 import urlsafe_b64encode
from secrets import token_hex
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hypermesh_service import storage_recovery as api

ROOT = "/hypermesh/internal/storage/recovery/"
RAW = bytes(range(96))
OWNER = ".".join(urlsafe_b64encode(point).decode() for point in (RAW[:48], RAW[48:]))


def scope(group=False):
    prefix = "set" if group else "media"
    return dict(tenant=str(uuid4()), issuer=str(uuid4()), source=str(uuid4()), owner=OWNER,
                object=f"{prefix}_p_{RAW.hex()}_{uuid4().hex}")


def client_for(monkeypatch, domain, engine):
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    for key in ("tenant", "issuer", "source"):
        monkeypatch.setenv("PLANE_STORAGE_MEDIA_" + key.upper() + "_ID", domain[key])
    secret = token_hex(32)
    monkeypatch.setenv(api.ACCESS_ENV, secret)
    return TestClient(app, headers={"Authorization": "Bearer " + secret})


def test_refuses_foreign_bindings_and_ambiguous_authority(monkeypatch):
    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        route = ROOT + "observe"
        for key in ("tenant", "issuer", "source"):
            assert client.post(route, json=body | {key: str(uuid4())}).status_code == 403
        assert client.post(route, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 403
        assert client.post(route, json=body | {"owner": "A" * 64 + "." + "B" * 64}).status_code == 422
        assert client.post(route, json=body | {"sql": "ignored"}).status_code == 422
        monkeypatch.setenv("PLANE_STORAGE_READ_TOKEN", client.headers["Authorization"].removeprefix("Bearer "))
        assert client.post(route, json=body).status_code == 503


@pytest.mark.parametrize("group,kind,length", [(True, "ciphertext", 40), (False, "wrap", 65537),
                                                 (False, "ciphertext", 32), (True, "wrap", True)])
def test_invalid_references(group, kind, length):
    with pytest.raises(ValueError):
        api.Reference(**scope(group), location="a" * 64, kind=kind, digest="b" * 64, length=length)


def test_webhook_and_storage_reject_reused_media_credential(monkeypatch):
    from hypermesh_service import private_data, storage_data

    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        client.app.include_router(private_data.router)
        client.app.include_router(storage_data.router)
        for role, target in (
            (private_data.WEBHOOK, "/hypermesh/internal/payments/webhook-settings"),
            ("PLANE_STORAGE_READ_TOKEN", f"/hypermesh/internal/storage/{body['tenant']}/providers?active=true"),
        ):
            monkeypatch.setenv(role, client.headers["Authorization"].removeprefix("Bearer "))
            assert client.post(ROOT + "observe", json=body).status_code == 503
            assert client.get(target).status_code == 503
            monkeypatch.delenv(role)


def test_model_operations_cannot_share_media_token(monkeypatch):
    from fastapi import HTTPException
    from hypermesh_service.credential_guard import check_media_configuration
    from hypermesh_service.private_models.operations import require_operations

    shared = token_hex(32)
    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        monkeypatch.setenv(api.ACCESS_ENV, shared)
        monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_TOKEN", shared)
        with pytest.raises(HTTPException) as error:
            require_operations(SimpleNamespace(headers={"X-Model-Operations-Token": shared}))
        assert error.value.status_code == 503
        with pytest.raises(HTTPException):
            check_media_configuration(SimpleNamespace())
        assert client.post(ROOT + "observe", json=body, headers={"authorization": "Bearer " + shared}).status_code == 503


def test_upload_broker_isolated_at_startup_and_after_rotation(monkeypatch):
    from fastapi import HTTPException
    from hypermesh_service.credential_guard import check_media_configuration
    from hypermesh_service.private_models.upload_broker import signing_key

    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        distinct = token_hex(32)
        monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_BROKER_KEY", distinct)
        check_media_configuration(SimpleNamespace())
        assert signing_key() == distinct.encode()

        shared = client.headers["Authorization"].removeprefix("Bearer ")
        monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_BROKER_KEY", shared)
        for check in (lambda: check_media_configuration(SimpleNamespace()), signing_key):
            with pytest.raises(HTTPException) as error:
                check()
            assert error.value.status_code == 503
        assert client.post(ROOT + "observe", json=body).status_code == 503


def test_internal_and_file_backed_token_collisions(monkeypatch, tmp_path):
    from fastapi import HTTPException, Request
    from hypermesh_service import internal_auth

    shared = token_hex(32)
    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        monkeypatch.setenv(api.ACCESS_ENV, shared)
        monkeypatch.setattr(internal_auth.settings, "hypermesh_internal_token", shared)
        request = Request({"type": "http", "headers": [(b"x-internal-token", shared.encode())]})
        with pytest.raises(HTTPException) as error:
            internal_auth.require_internal_settle(request)
        assert error.value.status_code == 503
        headers = {"authorization": "Bearer " + shared}
        assert client.post(ROOT + "observe", json=body, headers=headers).status_code == 503
        monkeypatch.setattr(internal_auth.settings, "hypermesh_internal_token", uuid4().hex)
        token_file = tmp_path / "fixture"
        token_file.write_text(shared)
        monkeypatch.setenv("PLANE_PAYMENT_READ_TOKEN_FILE", str(token_file))
        assert client.post(ROOT + "observe", json=body, headers=headers).status_code == 503


def test_api_key_registry_token_excluded_in_both_directions(monkeypatch, tmp_path):
    from fastapi import HTTPException, Request
    from hypermesh_service.credential_guard import check_media_configuration
    from hypermesh_service.key_registry_auth import require_key_registry

    shared = token_hex(32)
    path = tmp_path / "fingerprint"
    path.write_text(shared)
    path.chmod(0o600)
    monkeypatch.setenv("API_KEYS_FINGERPRINT_TOKEN_FILE", str(path))
    request = Request({"type": "http", "headers": [(b"x-internal-token", shared.encode())]})
    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        require_key_registry(request)
        monkeypatch.setenv(api.ACCESS_ENV, shared)
        with pytest.raises(HTTPException) as error:
            require_key_registry(request)
        assert error.value.status_code == 503
        with pytest.raises(HTTPException):
            check_media_configuration(SimpleNamespace())
        headers = {"authorization": "Bearer " + shared}
        assert client.post(ROOT + "observe", json=body, headers=headers).status_code == 503


def test_media_token_rejected_on_other_routes_even_after_rotation(monkeypatch):
    from fastapi import Depends
    from hypermesh_service.credential_guard import isolate_media_token

    app = FastAPI(dependencies=[Depends(isolate_media_token)])
    app.include_router(api.router)

    @app.get("/other")
    def other():
        return True

    with TestClient(app) as client:
        shared = token_hex(32)
        monkeypatch.setenv(api.ACCESS_ENV, shared)
        for headers in ({"X-Internal-Token": shared}, {"Authorization": "Bearer " + shared},
                        {"X-Model-Upload-Broker-Key": shared}):
            assert client.get("/other", headers=headers).status_code == 403
        assert client.get("/other", headers={"Authorization": "Bearer different"}).status_code == 200
        body = dict(scope(), location="a" * 64)
        assert client.post(ROOT + "observe", json=body, headers={"authorization": "Bearer " + shared}).status_code == 503


@pytest.mark.parametrize("weak", ["short", "0" * 64, "0123456789abcdef" * 4, "g" * 64, token_hex(31)])
def test_refuse_weak_media_token_at_startup_and_after_rotation(monkeypatch, weak):
    from fastapi import HTTPException
    from hypermesh_service.credential_guard import check_media_configuration

    body = dict(scope(), location="a" * 64)
    with client_for(monkeypatch, body, object()) as client:
        check_media_configuration(SimpleNamespace())
        monkeypatch.setenv(api.ACCESS_ENV, weak)
        with pytest.raises(HTTPException) as error:
            check_media_configuration(SimpleNamespace())
        assert error.value.status_code == 503
        assert client.post(ROOT + "observe", json=body, headers={"Authorization": "Bearer " + weak}).status_code == 503


def test_auth_throttling_covers_all_operations_and_expires(monkeypatch):
    from hypermesh_service import credential_guard as guard

    body = dict(scope(), location="a" * 64)
    now = 100
    monkeypatch.setattr(guard, "monotonic", lambda: now)
    with client_for(monkeypatch, body, object()) as client:
        invalid = {"Authorization": "Bearer wrong"}
        for _ in range(guard.AUTH_LIMIT):
            assert client.post(ROOT + "observe", json=body, headers=invalid).status_code == 403
        reservation = dict(tenant=body["tenant"], owner=body["owner"], slot="a"*64, length=1)
        blocked = client.post(ROOT + "reserve", json=reservation, headers=invalid)
        assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
        now += guard.AUTH_WINDOW
        assert client.post(ROOT + "reserve", json=reservation, headers=invalid).status_code == 403
