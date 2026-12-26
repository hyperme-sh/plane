"""Plane-owned TEST probes. The guest executes its own copy, never runner input."""
import json
import os
import sys
import uuid

SUITES = ("payment-accounting-http", "pricing-http", "hypermesh-web", "conductor-accounting")
API = "http://127.0.0.1:8000/api/v1/hypermesh"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def payment(client):
    # Run inside Payment with its existing tenant budget credential.
    origin = os.environ["PLANE_SERVICE_URL"]
    require(origin == "https://payment.test.hyperme.sh:8443", "unexpected Payment origin")
    url = origin + "/api/v1/hypermesh/internal/payments/budgets/ready"
    require(client.get(url).status_code == 403, "budget reader accepted anonymous client")
    token = os.environ["PLANE_PAYMENT_BUDGET_TOKEN"]
    require(bool(token), "missing Payment credential")
    response = client.get(url, headers={"Authorization": "Bearer " + token})
    require(response.status_code == 204 and "no-store" in response.headers.get("cache-control", ""),
            "budget writer or database permissions unavailable")


def prices(client):
    response = client.get(API + "/pricing/transparency")
    response.raise_for_status()
    doc = response.json()
    rules = doc["ruleset"]
    require(rules["active"] is True and bool(rules["version"].strip()), "no active pricing rules")
    pools = doc["pools"]
    require(isinstance(pools, list) and len({p["pool_id"] for p in pools}) == len(pools),
            "invalid pricing pools")
    require(all(p["pool_id"] and p["degraded"] is not True for p in pools), "degraded pool")


def web(client):
    page = client.get("http://hyperme-web:8080/", headers={"Host": "test.hyperme.sh"})
    require(page.status_code == 200 and "text/html" in page.headers.get("content-type", "")
            and "<html" in page.text.lower(), "web application not rendered")
    catalog = client.get(API + "/catalog")
    catalog.raise_for_status()
    require(isinstance(catalog.json(), list), "invalid marketplace catalog")


def sync_url(url):
    scheme, separator, location = url.partition("://")
    require(separator and scheme in {"postgresql", "postgresql+asyncpg", "postgresql+psycopg"},
            "unsupported Plane database URL")
    return "postgresql+psycopg://" + location


def conductor(client):
    from sqlalchemy import create_engine, text
    from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
    from hypermesh_service.token_attempts import FinalUsage, TokenReservation, accounting

    # Validate the deployed Conductor reservation/receipt contract without
    # allocating a lease, billing a tenant or changing the TEST ledger.
    path = f"{API}/leases/{uuid.uuid4()}/token-attempts/{uuid.uuid4()}"
    for suffix in ("", "/receipt"):
        response = client.put(path + suffix, json={"input_tokens": -1})
        require(response.status_code == 422, "invalid token accounting payload not rejected")
    with create_engine(sync_url(os.environ["DATABASE_URL"]), connect_args={"connect_timeout": 5}).connect() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout='3s'"))
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                   {"tenant": str(MARKETPLACE_TENANT_ID)})
        rows = db.execute(text(
            "SELECT reservation, receipt FROM hypermesh_token_attempts "
            "WHERE tenant_id=:tenant ORDER BY lease_id, attempt_id LIMIT 100"
        ), {"tenant": MARKETPLACE_TENANT_ID})
        count = 0
        for reservation, receipt in rows:
            TokenReservation.model_validate(reservation)
            if receipt is not None:
                FinalUsage.model_validate(receipt)
                require(receipt["model"] == reservation["model"] and
                        receipt["recipe"] == reservation["recipe"], "receipt identity mismatch")
            require(accounting((reservation, receipt))["state"] ==
                    ("reserved" if receipt is None else "final"), "incorrect attempt state")
            count += 1
        return count


def probe(suite):
    import httpx
    checks = dict(zip(SUITES, (payment, prices, web, conductor), strict=True))
    with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
        count = checks[suite](client)
    result = {"project": "plane-test", "suite": suite, "passed": True}
    if count is not None:
        result["attempts_checked"] = count
    return result


def verify(suite, result):
    require(suite in SUITES and result.get("project") == "plane-test"
            and result.get("suite") == suite and result.get("passed") is True,
            "unexpected TEST VM result")
    if suite == "conductor-accounting":
        count = result["attempts_checked"]
        require(type(count) is int and 0 <= count <= 100, "invalid accounting sample")
        print(f"Existing attempts checked: {count}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--guest" and sys.argv[2] in SUITES:
        try:
            print(json.dumps(probe(sys.argv[2])))
        except Exception as error:
            raise SystemExit(f"TEST {sys.argv[2]} failed ({type(error).__name__})") from None
    else:
        verify(os.environ["TEST_VM_SUITE"], json.load(sys.stdin))
