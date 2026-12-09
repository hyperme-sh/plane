"""Deployment observations must reject legacy, stale and unmeasured evidence."""
from datetime import UTC, datetime, timedelta
import uuid

import httpx
import pytest

from hypermesh_service.post_deploy_smoke import SmokeFailure
from hypermesh_service.recertification_smoke import assess, check

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
ENV = "sha256:" + "a" * 64
HOST = {"id": str(uuid.uuid4()), "host_name": "lab", "enrolled": True,
        "path_b_state": "green", "observed_environment_hash": ENV,
        "certified_environment_hash": ENV, "certification_fresh": True,
        "last_heartbeat_at": NOW.isoformat(), "last_path_b_at": NOW.isoformat(),
        "environment_changed_at": (NOW-timedelta(hours=1)).isoformat(),
        "certification_expires_at": (NOW+timedelta(hours=24)).isoformat()}
SCORE = {"device_id": HOST["id"], "catalog_id": "reviewed", "environment_hash": ENV,
         "certification_job_id": str(uuid.uuid4()), "certification_fresh": True,
         "recorded_at": NOW.isoformat(), "sample_ms": 1000, "decode_tok_s": 10.5}


def test_current_observation_retains_measurement_without_qualification_claim():
    report = assess(HOST, [SCORE], catalog="reviewed", now=NOW,
                    after=NOW-timedelta(seconds=1))
    assert report["certification_job_id"] == SCORE["certification_job_id"]
    assert report["decode_tok_s"] == 10.5
    assert report["physical_acceptance"] is False
    assert "id" not in report and "serial" not in report


@pytest.mark.parametrize("change", [
    {"observed_environment_hash": None}, {"observed_environment_hash": ""},
    {"certification_fresh": None}, {"certification_fresh": False},
    {"certified_environment_hash": "sha256:"+"b"*64}, {"path_b_state": "suspended"},
    {"last_path_b_at": (NOW-timedelta(hours=24)).isoformat()},
    {"last_path_b_at": (NOW+timedelta(seconds=1)).isoformat()},
    {"environment_changed_at": (NOW+timedelta(seconds=1)).isoformat()},
    {"last_heartbeat_at": (NOW-timedelta(minutes=2)).isoformat()},
    {"last_heartbeat_at": "2026-10-29T12:00:00"},
])
def test_host_evidence_fails_closed(change):
    with pytest.raises(SmokeFailure):
        assess(HOST | change, [SCORE], catalog="reviewed", now=NOW)


@pytest.mark.parametrize("change", [
    {"device_id": str(uuid.uuid4())}, {"catalog_id": "other"},
    {"certification_job_id": None}, {"environment_hash": None},
    {"certification_fresh": False}, {"source_repo": "historical"},
    {"decode_tok_s": 0}, {"decode_tok_s": float("nan")}, {"decode_tok_s": True},
    {"sample_ms": 0}, {"recorded_at": (NOW+timedelta(seconds=1)).isoformat()},
    {"recorded_at": (NOW-timedelta(hours=2)).isoformat()},
])
def test_measurement_evidence_fails_closed(change):
    with pytest.raises(SmokeFailure):
        assess(HOST, [SCORE | change], catalog="reviewed", now=NOW)


def test_renewal_requires_both_new_acceptance_and_new_measurement():
    with pytest.raises(SmokeFailure):
        assess(HOST, [SCORE], catalog="reviewed", now=NOW, after=NOW)
    old = SCORE | {"recorded_at": (NOW-timedelta(minutes=1)).isoformat()}
    with pytest.raises(SmokeFailure):
        assess(HOST, [old], catalog="reviewed", now=NOW, after=NOW-timedelta(seconds=1))


def test_only_internal_gets_and_allowlisted_report(monkeypatch):
    seen = []
    def handle(request):
        seen.append(request)
        assert request.method == "GET" and request.url.host == "hypermesh-service"
        assert request.headers["x-internal-token"] == "private-token"
        return httpx.Response(200, json=[HOST] if request.url.path.endswith("devices") else [SCORE])
    # Freeze only the assessor's observation time, keeping real HTTP wiring.
    import hypermesh_service.recertification_smoke as smoke
    original = smoke.assess
    monkeypatch.setattr(smoke, "assess", lambda *a, **kw: original(*a, **kw, now=NOW))
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert check(client, "private-token", host_name="lab", catalog="reviewed")["schema"] == 1
    assert [r.url.path.rsplit("/", 1)[-1] for r in seen] == ["devices", "scorecards"]
    assert seen[0].url.params["view"] == "portal"


@pytest.mark.parametrize("status", [302, 401, 500])
def test_http_errors_do_not_reflect_secrets_or_follow_redirects(status):
    def handle(request):
        assert request.url.host == "hypermesh-service"
        return httpx.Response(status, text="private-token", headers={"Location": "https://invalid.example"})
    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        with pytest.raises(SmokeFailure) as error:
            check(client, "private-token", host_name="lab", catalog="reviewed")
    assert "private-token" not in str(error.value)


def test_old_api_missing_fields_is_not_live_acceptance():
    with pytest.raises(SmokeFailure):
        assess({"id": HOST["id"]}, [], catalog="reviewed", now=NOW)


def test_missing_credential_makes_no_request():
    def handle(_):
        pytest.fail("a missing credential must make no requests")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SmokeFailure, match="missing"):
            check(client, " ", host_name="lab", catalog="reviewed")


@pytest.mark.parametrize("body", [b"private-token", b"{}", b"null"])
def test_invalid_response_is_sanitized(body):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))) as client:
        with pytest.raises(SmokeFailure) as error:
            check(client, "private-token", host_name="lab", catalog="reviewed")
    assert "private-token" not in str(error.value)


def test_network_failure_is_sanitized():
    def handle(request):
        raise httpx.ConnectError("private-token", request=request)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SmokeFailure, match="request failed") as error:
            check(client, "private-token", host_name="lab", catalog="reviewed")
    assert "private-token" not in str(error.value)
