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


def test_domain_migrations_install_in_order_and_refuse_drift():
    from hypermesh_service.schema_startup import _domain_schema

    db = Mock()
    installed = {}
    db.scalar.side_effect = lambda query, params: installed.get(params["name"])
    db.execute.side_effect = lambda query, params: installed.update({params["name"]: params["digest"]})
    _domain_schema(db)
    assert list(installed) == ["identity_scope", "acl_policy", "payment_ledger", "storage_settings", "consumer_event_inbox", "storage_metadata", "acl_history", "budget_operations", "status_probes", "storage_recovery", "sea_enrollment", "network_authority", "room_webhooks", "social_post_grants", "acl_vault_pointers", "stream_controller", "marketplace_listings", "api_key_scope", "acl_contact_lanes", "retired_replacements", "benchmark_revision", "ai_persistence", "payment_usage_identifier", "lab_controller", "user_wallet_commands", "payment_card_attempts", "payment_obligation_rails", "host_privacy", "conversation_messages", "ai_review_journal", "ai_decision_journal", "ai_decision_tasks", "native_machine_binding", "payment_usd_events", "native_machine_reference", "payment_card_country_counts", "verification_status", "api_key_owner_closures", "billing_stripe_mode"]
    _domain_schema(db)
    assert db.exec_driver_sql.call_count == len(installed)
    installed["acl_policy"] = "unexpected"
    with pytest.raises(ValueError, match="acl_policy"):
        _domain_schema(db)
    assert db.exec_driver_sql.call_count == len(installed)


def test_verification_snapshot_rejects_invalid_authority():
    from hypermesh_service.verification_status import Status

    fields = dict(revision=1, identity_verified=False, retired=True, research_until=None)
    for change in (dict(revision=0), dict(identity_verified=True), dict(research_until=1),
                   dict(retired="false"), dict(provider_payload="forbidden")):
        with pytest.raises(ValueError):
            Status(**{**fields, **change})
