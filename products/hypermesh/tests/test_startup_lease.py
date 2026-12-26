from unittest.mock import MagicMock

import pytest

from hypermesh_service import startup_lease as lease


def test_only_test_compose():
    env = dict(HYPERMESH_DEPLOYMENT_TIER="test", KEYCLOAK_ISSUER=lease.ISSUER,
               DATABASE_URL="postgresql+psycopg://plane_runtime@postgres:5432/plane")
    assert lease.database(env).database == "plane"
    for change in [dict(HYPERMESH_DEPLOYMENT_TIER="production"),
                   dict(KEYCLOAK_ISSUER="https://auth.hyperme.sh"),
                   dict(DATABASE_URL=env["DATABASE_URL"] + "?host=other")]:
        with pytest.raises(ValueError):
            lease.database(env | change)


def test_repeat():
    db = MagicMock()
    db.execute.return_value.all.return_value = [("a", "gpu"), ("b", "other")]
    result = lease.reconcile(db, "a", "b")
    assert result == lease.reconcile(db, "a", "b")
    assert result["lease_id"] == str(lease.LEASE)
    inserts = [str(c.args[0]) for c in db.execute.call_args_list if "INSERT" in str(c.args[0])]
    assert len(inserts) == 2
    assert all("'cancelled',true,1,0,0,now(),now()" in sql for sql in inserts)
    assert all("ON CONFLICT (id) DO NOTHING" in sql for sql in inserts)


@pytest.mark.parametrize("reads", [[None], [1, None]])
def test_wrong_owner_or_conflicting_lease(reads):
    db = MagicMock()
    db.execute.return_value.all.return_value = [("a", "gpu"), ("b", "other")]
    db.execute.return_value.scalar_one_or_none.side_effect = reads
    with pytest.raises(ValueError):
        lease.reconcile(db, "a", "b")
    if len(reads) == 1:
        assert not any("INSERT" in str(c.args[0]) for c in db.execute.call_args_list)


def test_catalog_pair():
    for foreign in ("a", "missing"):
        with pytest.raises(ValueError):
            lease.reconcile(MagicMock(), "a", foreign)
