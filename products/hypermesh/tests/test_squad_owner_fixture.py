from fastapi import HTTPException
from uuid import uuid4
from unittest.mock import Mock

import pytest

from hypermesh_service.squad_owner_fixture import fixture_identity, reconcile


def test_only_fresh_forum_actor(monkeypatch):
    email = "sea-first-forum-" + "a" * 32 + "@test.hyperme.sh"
    subject = str(uuid4())
    for invalid in (email.replace("forum", "forum-slash"), "other@test.hyperme.sh", email + ".invalid"):
        with pytest.raises(ValueError):
            fixture_identity(subject, invalid)
    db = Mock()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    with pytest.raises(HTTPException, match="TEST Squad membership required"):
        reconcile(db, subject, email, False)
    db.execute.assert_not_called()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    db.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(ValueError, match="membership refused"):
        reconcile(db, subject, email, False)


def test_command_checks_compose_and_emits_only_confirmation(monkeypatch, capsys):
    import io
    import json
    from unittest.mock import MagicMock
    from hypermesh_service import squad_owner_fixture as fixture

    subject = str(uuid4())
    email = f"sea-first-forum-{uuid4().hex}@test.hyperme.sh"
    data = json.dumps(dict(subject=subject, email=email, retire=True))
    for name in ("SQUAD_ACL_TENANT", "SEA_ENROLLMENT_TENANT_ID"):
        monkeypatch.setenv(name, str(fixture.TEST_TENANT))
    monkeypatch.setenv("PLANE_TEST_S3RCH_TENANT_NAME", "s3r.ch TEST")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://plane_runtime@postgres:5432/plane")
    factory = MagicMock()
    monkeypatch.setattr(fixture, "create_engine", factory)
    monkeypatch.setenv("KEYCLOAK_ISSUER", "https://other.invalid")
    with pytest.raises(SystemExit, match="fixture refused"):
        fixture.main()
    factory.assert_not_called()
    monkeypatch.setenv("KEYCLOAK_ISSUER", "https://auth.test.hyperme.sh/realms/controlplane")
    monkeypatch.setattr("sys.stdin", io.StringIO(data))
    fixture.main()
    assert capsys.readouterr().out == "TEST Squad owner fixture confirmed\n"
