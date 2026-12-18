from hashlib import sha256
from unittest.mock import Mock

import pytest

from hypermesh_service.schema_startup import _auth_token_issuance_schema


def test_install_and_recheck_auth_issuance():
    connection = Mock()
    connection.scalar.return_value = None
    _auth_token_issuance_schema(connection)
    ddl, = connection.exec_driver_sql.call_args.args
    assert "UNIQUE (tenant_id, token_sha256)" in ddl
    assert "FORCE ROW LEVEL SECURITY" in ddl
    assert "WITH CHECK" in ddl
    digest = sha256(ddl.encode()).hexdigest()
    assert connection.execute.call_args.args[1] == {"digest": digest}
    connection.scalar.return_value = digest
    _auth_token_issuance_schema(connection)
    connection.scalar.return_value = "unexpected"
    with pytest.raises(ValueError, match="Auth issuance migration identity"):
        _auth_token_issuance_schema(connection)
    connection.exec_driver_sql.assert_called_once()
    connection.execute.assert_called_once()
