from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_AGX_SERIAL, LIVE_FYBER_AGX64_DEVICE_ID, LIVE_FYBER_AGX64_SERIAL
"""Deploy checks must reject the retired seed and never disclose credentials."""
import httpx
import pytest

from hypermesh_service.post_deploy_smoke import SmokeFailure, check
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)

TOKEN = "synthetic-smoke-token"
LIVE = {"id": str(LIVE_FYBER_AGX64_DEVICE_ID), "host_name": "test-host", "enrolled": True}

@pytest.fixture(autouse=True)
def configured_name(monkeypatch):
    monkeypatch.setenv("HYPERMESH_SMOKE_HOST_NAME", "test-host")


def test_smoke_uses_public_reads_and_scoped_internal_device_read():
    seen = []

    def handle(request):
        seen.append(request.url.path)
        assert request.method == "GET"
        if request.url.path.endswith("/devices"):
            assert request.url.host == "hypermesh-service"
            assert request.headers["x-internal-token"] == TOKEN
            assert request.headers["x-tenant-id"] == str(MARKETPLACE_TENANT_ID)
            return httpx.Response(200, json=[LIVE])
        assert request.url.host == "controlplane-edge"
        assert "x-internal-token" not in request.headers
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        check(client, TOKEN)
    assert [p.rsplit("/", 1)[1] for p in seen] == ["ready", "catalog", "classes", "devices"]


@pytest.mark.parametrize("rows", [[], {}, [None], [{"id": str(FYBER_AGX_DEVICE_ID), "serial": FYBER_AGX_SERIAL}], [dict(LIVE, host_name="wrong")]])
def test_smoke_rejects_missing_or_wrong_device(rows):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=rows))) as client:
        with pytest.raises(SmokeFailure, match="devices:|no host named"):
            check(client, TOKEN)


@pytest.mark.parametrize("path", ["ready", "catalog", "classes", "devices"])
@pytest.mark.parametrize("status", [302, 401, 500])
def test_http_failures_and_redirects_are_not_followed(path, status):
    def handle(request):
        assert request.url.host in {"controlplane-edge", "hypermesh-service"}
        if request.url.path.endswith(f"/{path}"):
            return httpx.Response(status, headers={"Location": "https://example.invalid/"}, text=TOKEN)
        return httpx.Response(200, json=[LIVE])
    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        with pytest.raises(SmokeFailure, match=f"{path}: HTTP {status}") as error:
            check(client, TOKEN)
        assert TOKEN not in str(error.value)


def test_missing_token_makes_no_requests():
    def handle(_):
        pytest.fail("missing credentials must fail before any requests")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SmokeFailure, match="missing"):
            check(client, " ")


def test_network_failure_is_sanitized():
    def handle(request):
        raise httpx.ConnectError(TOKEN, request=request)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SmokeFailure, match="request failed") as error:
            check(client, TOKEN)
        assert TOKEN not in str(error.value)


def test_invalid_json_is_sanitized():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=TOKEN))) as client:
        with pytest.raises(SmokeFailure, match="invalid JSON") as error:
            check(client, TOKEN)
        assert TOKEN not in str(error.value)
