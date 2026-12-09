"""Strict AIuditor program readiness never substitutes legacy local defaults."""
from __future__ import annotations

import asyncio
import copy
import secrets
import uuid

import httpx
import pytest

from hypermesh_service.onboarding_program import probe_program
from hypermesh_service.program_client import HttpProgramClient, pick_core_suite


@pytest.fixture
def program():
    tenant = uuid.uuid4()
    return {
        "tenant": tenant, "nonce": secrets.token_hex(32),
        "meta": {"role": "global", "writer": "market"},
        "suite": [{"id": str(uuid.uuid4()), "tenant_id": str(tenant),
                   "class_id": "agx-large", "catalog_id": "llama-3.1-8b-q4",
                   "pack_id": "pack-v1", "created_at": "2026-10-01T00:00:00Z"}],
    }


async def inspect(program, handler, **kwargs):
    return await probe_program(
        base_url="http://aiuditor.test/prefix", internal_token="private-service-token",
        tenant_id=program["tenant"], class_id="agx-large", nonce=program["nonce"],
        transport=httpx.MockTransport(handler), **kwargs,
    )


async def test_authenticated_scoped_program_does_not_return_private_material(program, monkeypatch):
    monkeypatch.delenv("AIUDITOR_REQUIRED_WRITER", raising=False)
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.headers["X-Internal-Token"] == "private-service-token"
        assert request.headers["X-Tenant-ID"] == str(program["tenant"])
        assert "authorization" not in request.headers
        assert request.headers["cache-control"] == "no-store"
        assert request.url.params["_onboarding_nonce"] == program["nonce"]
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=program["meta"])
        assert request.url.path == "/prefix/api/v1/aiuditor/suite"
        assert request.url.params["class_id"] == "agx-large"
        return httpx.Response(200, json=program["suite"])
    assert await inspect(program, handler) == "ready"
    assert len(calls) == 2


@pytest.mark.parametrize("code,want", [
    (401, "unauthorized"), (403, "unauthorized"), (404, "invalid_response"),
    (302, "invalid_response"), (204, "invalid_response"), (500, "unavailable"),
])
@pytest.mark.parametrize("failed_path", ["/meta", "/suite"])
async def test_failed_responses_never_follow_redirect_or_fallback(program, code, want, failed_path):
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith(failed_path):
            return httpx.Response(code, headers={"location":"https://untrusted.invalid"},
                                  text="PRIVATE_RESPONSE_TOKEN")
        return httpx.Response(200, json=program["meta"])
    assert await inspect(program, handler) == want
    assert all(path.startswith("/prefix/api/v1/aiuditor/") for path in calls)


@pytest.mark.parametrize("kind", ["tenant", "class", "pack", "catalog", "id", "not-list", "not-row",
                                  "duplicate", "too-many", "too-long", "control-character", "empty"])
async def test_suite_must_be_real_scoped_unambiguous_membership(program, kind):
    suite = copy.deepcopy(program["suite"])
    if kind == "tenant": suite[0]["tenant_id"] = str(uuid.uuid4())
    elif kind == "class": suite[0]["class_id"] = "other"
    elif kind in ("pack", "catalog", "id"): suite[0].pop(kind + "_id" if kind != "id" else "id")
    elif kind == "not-list": suite = {"suite":suite}
    elif kind == "not-row": suite = [True]
    elif kind == "duplicate": suite *= 2
    elif kind == "too-many": suite *= 129
    elif kind == "too-long": suite[0]["pack_id"] = "x" * 121
    elif kind == "control-character": suite[0]["catalog_id"] = "private\nvalue"
    elif kind == "empty": suite = []
    def handler(request):
        return httpx.Response(200, json=program["meta"] if request.url.path.endswith("/meta") else suite)
    assert await inspect(program, handler) == ("missing_suite" if kind == "empty" else "invalid_response")


@pytest.mark.parametrize("role,writer,expected,want", [
    ("global", "market", "market", "ready"),
    ("operator", "private", "private", "ready"),
    ("operator", "private", "market", "writer_mismatch"),
    ("witness", "none", "any", "writer_mismatch"),
    ("operator", "private", "any", "ready"),
    ("global", "private", "any", "invalid_response"),
    ("unknown", "market", "market", "invalid_response"),
])
async def test_authoritative_writer_policy(program, monkeypatch, role, writer, expected, want):
    monkeypatch.setenv("AIUDITOR_REQUIRED_WRITER", expected)
    def handler(request):
        return httpx.Response(200, json=({"role":role,"writer":writer}
                             if request.url.path.endswith("/meta") else program["suite"]))
    assert await inspect(program, handler) == want


@pytest.mark.parametrize("body", [b"not-json", b"x" * 65537, b'{"role":null}', b'[]'])
async def test_invalid_or_oversized_metadata_is_closed(program, body):
    assert await inspect(program, lambda _: httpx.Response(200, content=body)) == "invalid_response"


async def test_transport_exception_is_redacted(program):
    def handler(request):
        raise httpx.ConnectError("PRIVATE_TOKEN_IN_URL", request=request)
    assert await inspect(program, handler) == "unavailable"


@pytest.mark.parametrize("base,token,timeout", [
    ("", "secret", 1), ("file:///tmp/private", "secret", 1),
    ("http://user:private@aiuditor.test", "secret", 1),
    ("https://aiuditor.test?token=private", "secret", 1),
    ("https://aiuditor.test#private", "secret", 1),
    ("http://aiuditor.test", "", 1), ("http://aiuditor.test", "secret", 0),
    ("http://aiuditor.test", "secret", float("inf")),
])
async def test_configuration_fails_before_network(program, base, token, timeout):
    def handler(_): pytest.fail("unconfigured probe made a request")
    assert await probe_program(
        base_url=base, internal_token=token, timeout_s=timeout,
        tenant_id=program["tenant"], class_id="agx-large", nonce=program["nonce"],
        transport=httpx.MockTransport(handler),
    ) == "unconfigured"


async def test_one_deadline_bounds_both_requests(program):
    async def handler(request):
        await asyncio.sleep(0.03)
        return httpx.Response(200, json=program["meta"] if request.url.path.endswith("/meta") else program["suite"])
    result = await asyncio.wait_for(inspect(program, handler, timeout_s=0.05), timeout=1)
    assert result == "unavailable"


async def test_deadline_bounds_trickling_body_and_closes_stream(program):
    class Trickle(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.005)
                yield b" "
        async def aclose(self):
            self.closed = True
    stream = Trickle()
    result = await asyncio.wait_for(
        inspect(program, lambda _:httpx.Response(200,stream=stream), timeout_s=0.03), timeout=1)
    assert result == "unavailable"
    assert stream.closed


async def test_cancellation_propagates(program):
    entered = asyncio.Event()
    async def handler(_):
        entered.set()
        await asyncio.Event().wait()
    task = asyncio.create_task(inspect(program,handler))
    await asyncio.wait_for(entered.wait(),timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_legacy_fallback_cannot_satisfy_new_probe(program):
    client = HttpProgramClient("http://aiuditor.test", internal_token="secret",
                               transport=httpx.MockTransport(lambda _:httpx.Response(503)))
    assert await pick_core_suite(client,tenant_id=program["tenant"],class_id="agx-large") == ("pack-v1","llama-3.1-8b-q4")
    assert await client.onboarding_state(tenant_id=program["tenant"],class_id="agx-large",
                                         nonce=program["nonce"]) == "unavailable"

@pytest.mark.parametrize("kind",["absent","unavailable","invalid","foreign","unauthorized"])
async def test_only_authoritative_absence_allows_initial_qualification(program,monkeypatch,kind):
    from fastapi import HTTPException
    from hypermesh_service.onboarding_program import certification_program
    monkeypatch.delenv("AIUDITOR_REQUIRED_WRITER",raising=False)
    def handler(request):
        if request.url.path.endswith("/meta"):return httpx.Response(200,json=program["meta"])
        if request.url.path.endswith("/suite"):return httpx.Response(200,json=program["suite"])
        if kind=="unavailable":return httpx.Response(503)
        if kind=="unauthorized":return httpx.Response(403)
        if kind=="invalid":return httpx.Response(200,json={})
        if kind=="foreign":return httpx.Response(200,json=[{"tenant_id":str(uuid.uuid4()),"class_id":"agx-large"}])
        return httpx.Response(200,json=[])
    client=HttpProgramClient("https://aiuditor.test",internal_token="secret",transport=httpx.MockTransport(handler))
    if kind=="absent":
        result=await certification_program(client,tenant_id=program["tenant"],class_id="agx-large",nonce=program["nonce"],allow_missing=True)
        assert result=={"missing_baseline":True,"catalog_id":"llama-3.1-8b-q4","suite_id":"pack-v1"}
    else:
        with pytest.raises(HTTPException):await certification_program(client,tenant_id=program["tenant"],class_id="agx-large",nonce=program["nonce"],allow_missing=True)

@pytest.mark.parametrize("field,value",[("catalog_id",None),("catalog_id",""),("catalog_id",32),("id","bad"),("runtime",None),("file_hash",None),("fit","true"),("created_at","bad"),("context",True),("decode_tok_s",float("nan"))])
def test_missing_reference_requires_valid_other_envelope_rows(field,value):
    from hypermesh_service.onboarding_program import _valid_envelope_row
    tenant=uuid.uuid4()
    row={"id":str(uuid.uuid4()),"tenant_id":str(tenant),"class_id":"agx-large","catalog_id":"other-model","runtime":"nvidia","file_hash":"sha256:"+"a"*64,"fit":True,"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-01T00:00:00Z"}
    assert _valid_envelope_row(row,tenant,"agx-large")
    row[field]=value
    assert not _valid_envelope_row(row,tenant,"agx-large")

@pytest.mark.parametrize("allow_collection", [False, True])
async def test_unverified_reference_allows_measurement_but_not_certificate(program, monkeypatch, allow_collection):
    from fastapi import HTTPException
    from hypermesh_service.onboarding_program import certification_program
    monkeypatch.delenv("AIUDITOR_REQUIRED_WRITER", raising=False)
    row = {"id": str(uuid.uuid4()), "tenant_id": str(program["tenant"]),
           "class_id": "agx-large", "catalog_id": "llama-3.1-8b-q4",
           "runtime": "nvidia", "file_hash": "sha256:" + "a" * 64,
           "fit": True, "measurement_verified": False,
           "created_at": "2026-10-01T00:00:00Z", "updated_at": "2026-10-01T00:00:00Z"}
    def handler(request):
        assert request.method == "GET"
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=program["meta"])
        if request.url.path.endswith("/suite"):
            return httpx.Response(200, json=program["suite"])
        return httpx.Response(200, json=[row])
    client = HttpProgramClient("https://aiuditor.test", internal_token="secret", transport=httpx.MockTransport(handler))
    kwargs = dict(tenant_id=program["tenant"], class_id="agx-large", nonce=program["nonce"], allow_missing=allow_collection)
    if allow_collection:
        result = await certification_program(client, **kwargs)
        assert result == {"missing_baseline": True, "unverified_baseline": True,
                          "catalog_id": "llama-3.1-8b-q4", "suite_id": "pack-v1"}
        assert row["measurement_verified"] is False
    else:
        with pytest.raises(HTTPException):
            await certification_program(client, **kwargs)
