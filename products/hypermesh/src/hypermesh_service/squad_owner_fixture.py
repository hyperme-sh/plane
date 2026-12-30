"""Compose preparation for the disposable TEST Squad owner only."""
import json
import os
import re
import sys
from uuid import UUID, uuid5

from sqlalchemy import create_engine, text

from hypermesh_service.squad_browser import TEST_TENANT, _test_member_query
from hypermesh_service.startup_lease import database


def fixture_identity(subject, email):
    if (str(UUID(subject)) != subject or UUID(subject).version != 4
            or not re.fullmatch(r"sea-first-forum-[a-f0-9]{32}@test\.hyperme\.sh", email)):
        raise ValueError("Unexpected disposable owner")
    return dict(tenant=TEST_TENANT, subject=subject, email=email,
                person=uuid5(TEST_TENANT, f"squad-owner:{subject}:{email}"))


def reconcile(db, subject, email, retire):
    params = fixture_identity(subject, email)
    query = _test_member_query(TEST_TENANT, subject)
    db.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(TEST_TENANT)})
    if retire:
        db.execute(text("""
            UPDATE users SET is_active=false, deleted_at=now(), updated_at=now()
            WHERE tenant_id=:tenant AND id=:person AND keycloak_sub=:subject
              AND email=:email AND deleted_at IS NULL
        """), params)
        return
    # Never upsert, reactivate or grant roles to an existing identity.
    db.execute(text("""
        INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
        VALUES (:person,:tenant,:subject,'TEST','Enrollment',:email,'unknown',true)
    """), params)
    if db.execute(*query).scalar_one_or_none() != params["person"]:
        raise ValueError("TEST owner membership refused")


def main():
    try:
        url = database(os.environ)
        if (os.getenv("SQUAD_ACL_TENANT") != str(TEST_TENANT)
                or os.getenv("SEA_ENROLLMENT_TENANT_ID") != str(TEST_TENANT)
                or os.getenv("PLANE_TEST_S3RCH_TENANT_NAME") != "s3r.ch TEST"):
            raise ValueError("Wrong fixture tenant")
        data = json.load(sys.stdin)
        if type(data["retire"]) is not bool:
            raise ValueError("Invalid operation")
        engine = create_engine(url, hide_parameters=True)
        with engine.begin() as db:
            reconcile(db, **data)
    except Exception:
        raise SystemExit("TEST Squad owner fixture refused") from None
    print("TEST Squad owner fixture confirmed")


if __name__ == "__main__":
    main()
