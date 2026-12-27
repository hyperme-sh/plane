from unittest.mock import MagicMock

import pytest

from hypermesh_service import host_setup_operator as operator
from hypermesh_service.startup_lease import ISSUER


@pytest.fixture
def command(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://plane_runtime@postgres:5432/plane")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", f"{operator.TENANT},{operator.PRIMARY}")
    monkeypatch.setattr(operator.sys, "argv", ["host_setup_operator"])
    monkeypatch.setattr(operator.sys, "stdin", MagicMock())
    operator.sys.stdin.isatty.return_value = True
    monkeypatch.setattr("builtins.input", lambda _: operator.CONFIRM)
    factory = MagicMock()
    monkeypatch.setattr(operator, "create_engine", factory)
    return factory


@pytest.mark.parametrize("gate", [
    "HYPERMESH_DEPLOYMENT_TIER", "KEYCLOAK_ISSUER", "DATABASE_URL",
    "PLANE_TEST_MARKETPLACE_FIXTURE", "tty", "argv", "confirm", "tenant",
])
def test_refuse_before_connect(command, monkeypatch, gate):
    if gate == "tty":
        operator.sys.stdin.isatty.return_value = False
    elif gate == "argv":
        operator.sys.argv.append("--yes")
    elif gate == "confirm":
        monkeypatch.setattr("builtins.input", lambda _: "yes")
    elif gate == "tenant":
        monkeypatch.setattr(operator, "MARKETPLACE_TENANT_ID", operator.PRIMARY)
    else:
        monkeypatch.setenv(gate, "unexpected")
    result = operator.main()
    assert result == 1
    command.assert_not_called()


def test_transaction(command, monkeypatch, capsys):
    assign = MagicMock()
    monkeypatch.setattr(operator, "_assign", assign)
    result = operator.main()
    assert result == 0
    assert command.call_args.kwargs == {"isolation_level": "SERIALIZABLE", "hide_parameters": True}
    assign.assert_called_once_with(command.return_value.begin.return_value.__enter__.return_value)
    assign.side_effect = operator.SQLAlchemyError("private database information")
    result = operator.main()
    assert result == 1
    assert capsys.readouterr().err == "TEST Host assignment refused\n"
