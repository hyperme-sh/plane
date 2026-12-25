"""PostgreSQL contracts for the Plane-owned TEST closure installer."""

from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from hypermesh_service.closure_fences import install, producer_relations
from hypermesh_service.persist import SqlPersistSession


def test_native_lease_fence_and_scoped_discovery(postgres_sync_url):
    admin = create_engine(postgres_sync_url)
    url = make_url(postgres_sync_url).update_query_dict({
        "options": "-c role=closure_plane_migrator -c search_path=plane_owner",
    })
    owner = create_engine(url)
    tenant, other_tenant, renter, other_renter, lease = (str(uuid4()) for _ in range(5))
    billing = str(uuid4())
    try:
        with admin.begin() as db:
            db.exec_driver_sql("""
                CREATE ROLE closure_plane_migrator NOSUPERUSER NOBYPASSRLS;
                CREATE SCHEMA plane_owner AUTHORIZATION closure_plane_migrator;
                CREATE SCHEMA test_authority;
                CREATE SCHEMA user_owner;
                GRANT USAGE ON SCHEMA test_authority, user_owner TO closure_plane_migrator;
                CREATE FUNCTION test_authority.require_test_database() RETURNS void
                    LANGUAGE plpgsql AS $$ BEGIN RETURN; END $$;
                CREATE TABLE user_owner.registrations (producer text PRIMARY KEY, rels oid[]);
                CREATE TABLE user_owner.erase_permissions (image jsonb PRIMARY KEY);
                GRANT SELECT, INSERT, DELETE ON user_owner.erase_permissions TO closure_plane_migrator;
                CREATE FUNCTION user_owner.account_lock_split_financial_registration() RETURNS void
                    LANGUAGE plpgsql AS $$ BEGIN RETURN; END $$;
                CREATE FUNCTION user_owner.account_register_split_financial_producer(text,integer,oid[]) RETURNS void
                    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
                        INSERT INTO user_owner.registrations VALUES ($1,$3)
                        ON CONFLICT (producer) DO UPDATE SET rels = excluded.rels
                    $$;
                CREATE FUNCTION user_owner.account_guard_split_financial_write(text,oid,jsonb,jsonb) RETURNS void
                    LANGUAGE plpgsql SET search_path = pg_catalog AS $$
                    BEGIN
                        IF current_user <> 'closure_plane_migrator' OR $1 <> 'hypermesh'
                           OR $3->>'protected' = 'true' OR $4->>'protected' = 'true' THEN
                            RAISE EXCEPTION 'fenced' USING ERRCODE = '42501';
                        END IF;
                        IF $2 = 'plane_owner.hypermesh_payment_callback_claims'::regclass AND $4 IS NULL THEN
                            DELETE FROM user_owner.erase_permissions WHERE image = $3;
                            IF NOT FOUND THEN RAISE EXCEPTION 'exact deletion permission required'; END IF;
                        END IF;
                    END $$;
                CREATE FUNCTION user_owner.account_lock_split_financial_scope(text,timestamptz,uuid,bigint)
                    RETURNS TABLE (renter_ids uuid[], actors text[])
                    LANGUAGE sql SET search_path = pg_catalog AS $$
                        SELECT ARRAY[$1::uuid], ARRAY[$1] WHERE $4 = 7
                    $$;
                CREATE FUNCTION user_owner.account_authorize_split_financial_delete(
                    text,timestamptz,uuid,bigint,oid,jsonb
                ) RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog AS $$
                    BEGIN
                        IF $4 <> 7 OR $5 <> 'plane_owner.hypermesh_payment_callback_claims'::regclass
                           OR ($6->>'tenant_id')::uuid IS DISTINCT FROM $3 THEN
                            RAISE EXCEPTION 'wrong deletion scope';
                        END IF;
                        INSERT INTO user_owner.erase_permissions VALUES ($6);
                    END $$;
                CREATE FUNCTION user_owner.account_split_inherited_references(oid,uuid,jsonb) RETURNS jsonb
                    LANGUAGE sql SET search_path = pg_catalog AS $$
                        SELECT coalesce($3->'envelope', '{"state":"unresolved","references":[]}'::jsonb)
                    $$;
            """)
        with owner.begin() as db:
            for relation in producer_relations():
                tenant_type = "text" if relation in {"hypermesh_peer_grants", "accounting_scope_state"} else "uuid"
                db.exec_driver_sql(f"""
                    CREATE TABLE {relation}(
                        tenant_id {tenant_type}, renter_user_id uuid, protected boolean,
                        id uuid, lease_id uuid, billing_record_id uuid, tunnel_id uuid,
                        status text, ended_at timestamptz, expires_at timestamptz,
                        keycloak_sub text, owner_sub text, subject text, member_subject uuid,
                        granted_by uuid, created_by_sub text, actor_subject text, creator text, token uuid,
                        envelope jsonb, issued_at timestamptz, linked_at timestamptz, revoked_at timestamptz,
                        sea_pubkey text, owner_id uuid, actor text, closure_lease_id uuid,
                        scope_kind text, scope_id uuid, subject_id text,
                        gateway_id uuid, assigned_gateway_id uuid
                    )
                """)
            db.exec_driver_sql("""
                ALTER TABLE crypto_agent_budgets ADD COLUMN user_id uuid;
                ALTER TABLE payment_budget_operations ADD COLUMN budget_id uuid;
                ALTER TABLE hypermesh_leases ENABLE ROW LEVEL SECURITY;
                ALTER TABLE hypermesh_leases FORCE ROW LEVEL SECURITY;
                CREATE POLICY tenant_scope ON hypermesh_leases
                    USING (tenant_id::text = current_setting('app.current_tenant_id', true));
                ALTER TABLE hypermesh_payment_callback_claims ADD PRIMARY KEY (tenant_id, billing_record_id);
            """)
            db.execute(text("INSERT INTO hypermesh_jobs (tenant_id, lease_id) VALUES (:tenant, :lease)"),
                       {"tenant": tenant, "lease": lease})
            db.execute(text("INSERT INTO hypermesh_jobs (tenant_id, lease_id) VALUES (:tenant, :lease)"),
                       {"tenant": other_tenant, "lease": lease})
            db.execute(text("INSERT INTO hypermesh_token_attempts (tenant_id, lease_id) VALUES (:tenant, :lease)"),
                       {"tenant": tenant, "lease": lease})
        install(owner)
        install(owner)
        with admin.begin() as db:
            assert db.execute(text("""
                SELECT producer, cardinality(rels) FROM user_owner.registrations
            """)).one() == ("hypermesh", len(producer_relations()))
        set_tenant = text("SELECT set_config('app.current_tenant_id', :tenant, true)")
        insert = text("""
            INSERT INTO hypermesh_leases (tenant_id, renter_user_id, protected, id, billing_record_id, status, ended_at)
            VALUES (:tenant, :renter, false, :lease, :billing, 'ended', now() - interval '2 hours')
        """)
        with owner.begin() as db:
            db.execute(set_tenant, {"tenant": tenant})
            db.execute(insert, {"tenant": tenant, "renter": renter, "lease": lease, "billing": billing})
            db.execute(insert, {"tenant": tenant, "renter": other_renter, "lease": str(uuid4()), "billing": None})
            db.execute(text("INSERT INTO hypermesh_model_revisions (tenant_id, owner_sub) VALUES (:tenant, :subject)"),
                       {"tenant": tenant, "subject": renter})
            db.execute(set_tenant, {"tenant": other_tenant})
            db.execute(insert, {"tenant": other_tenant, "renter": renter, "lease": lease, "billing": billing})
            claim = text("""
                INSERT INTO hypermesh_payment_callback_claims
                    (tenant_id, billing_record_id, expires_at, closure_lease_id)
                VALUES (:tenant, :billing, now() - interval '1 hour', :hint)
            """)
            admission = uuid5(UUID(lease), "neutral-accounting-admission")
            for claim_tenant in (tenant, other_tenant):
                db.execute(set_tenant, {"tenant": claim_tenant})
                db.execute(claim, {"tenant": claim_tenant, "billing": billing, "hint": None})
            db.execute(set_tenant, {"tenant": tenant})
            db.execute(claim, {"tenant": tenant, "billing": lease, "hint": None})
            db.execute(claim, {"tenant": tenant, "billing": admission, "hint": lease})
            with pytest.raises(DBAPIError, match="Callback claim requires an unambiguous tenant lease"), db.begin_nested():
                db.execute(claim, {"tenant": tenant, "billing": str(uuid4()), "hint": None})
            with pytest.raises(DBAPIError, match="Callback claim requires an unambiguous tenant lease"), db.begin_nested():
                db.execute(text("""
                    UPDATE hypermesh_payment_callback_claims SET billing_record_id = :unknown
                    WHERE tenant_id = :tenant AND billing_record_id = :billing
                """), {"unknown": str(uuid4()), "tenant": tenant, "billing": billing})
            db.execute(set_tenant, {"tenant": other_tenant})
            discover = text("SELECT * FROM discover_lease_closure_sources(:subject, now(), :tenant, 7, 10)")
            assert db.execute(discover, {"subject": renter, "tenant": tenant}).one() == (6, False)
            assert db.execute(text("""
                SELECT * FROM discover_subject_closure_sources(:subject, now(), :tenant, 7, 10)
            """), {"subject": renter, "tenant": tenant}).one() == (1, False)
            erase = text("SELECT erase_test_expired_callback_claims(:subject, now(), :tenant, 7, 10)")
            assert db.scalar(erase, {"subject": other_renter, "tenant": tenant}) == 0
            assert db.scalar(erase, {"subject": renter, "tenant": tenant}) == 3
            assert db.scalar(erase, {"subject": renter, "tenant": tenant}) == 0
            assert db.scalar(text("SELECT count(*) FROM hypermesh_payment_callback_claims")) == 1
            assert db.scalar(text("SELECT current_setting('app.current_tenant_id')")) == other_tenant
            db.execute(text("""
                INSERT INTO service_outbox (tenant_id, envelope)
                VALUES (:tenant, jsonb_build_object('state','links','references',
                    jsonb_build_array(jsonb_build_object('lease_id', CAST(:lease AS text),
                                                        'billing_record_id', CAST(:billing AS text)))))
            """), {"tenant": tenant, "lease": lease, "billing": billing})
            db.execute(text("""
                INSERT INTO squad_account_links (tenant_id, sea_pubkey, owner_id, owner_sub, linked_at, revoked_at)
                VALUES (:tenant, 'fixture-owner-key', :renter, :owner_subject,
                    now() - interval '3 hours', now() - interval '1 hour')
            """), {"tenant": tenant, "renter": renter, "owner_subject": renter})
            db.execute(text("""
                INSERT INTO squad_bot_bindings (tenant_id, issued_at, envelope)
                VALUES (:tenant, now() - interval '2 hours',
                    '{"state":"links","references":[{"squad_owner_key":"fixture-owner-key"}]}')
            """), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO hypermesh_accounting_grant_audit (tenant_id, actor, scope_kind, scope_id)
                VALUES (:tenant, 'fixture-admin', 'user', :renter),
                       (:tenant, 'fixture-admin', 'organization', :renter),
                       (:other, 'fixture-admin', 'user', :renter)
            """), {"tenant": tenant, "other": other_tenant, "renter": renter})
            db.execute(text("""
                INSERT INTO accounting_scope_state (tenant_id, subject_id)
                VALUES (:tenant, :renter), (:other, :renter), (:tenant, :organization)
            """), {"tenant": tenant, "other": other_tenant, "renter": renter, "organization": f"organization:{renter}"})
            assert db.execute(text("""
                SELECT * FROM discover_subject_closure_sources(:subject, now(), :tenant, 7, 10)
            """), {"subject": renter, "tenant": tenant}).one() == (4, False)
            inherited = text("SELECT * FROM discover_inherited_plane_closure_sources(:subject, now(), :tenant, 7, 10)")
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (2, False, False)
            db.execute(text("""
                INSERT INTO visor_bots (tenant_id, owner_id, envelope)
                VALUES (:tenant, CAST(:foreign_owner AS uuid), jsonb_build_object('state','links','references',
                    jsonb_build_array(jsonb_build_object('squad_account_owner_id', CAST(CAST(:foreign_owner AS uuid) AS text)))))
            """), {"tenant": tenant, "foreign_owner": str(uuid4())})
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (2, False, False)
            db.execute(set_tenant, {"tenant": tenant})
            gateway, tunnel, other_gateway = uuid4(), uuid4(), uuid4()
            metric = text("""
                INSERT INTO hypermesh_gateway_metrics (tenant_id, gateway_id, lease_id, tunnel_id)
                VALUES (:tenant, :gateway, :lease, :tunnel)
            """)
            scope = {"tenant": tenant, "gateway": gateway, "lease": lease, "tunnel": None}
            with pytest.raises(DBAPIError, match="requires an assigned lease"), db.begin_nested():
                db.execute(metric, scope)
            db.execute(text("""
                INSERT INTO hypermesh_tickets (tenant_id, lease_id, assigned_gateway_id, status)
                VALUES (:tenant, :lease, :gateway, 'active')
            """), scope)
            with pytest.raises(DBAPIError, match="requires an assigned lease"), db.begin_nested():
                db.execute(metric, scope | {"gateway": other_gateway})
            db.execute(metric, scope)
            db.execute(text("""
                INSERT INTO hypermesh_tunnels (tenant_id, id, assigned_gateway_id)
                VALUES (:tenant, :tunnel, :gateway)
            """), scope | {"tunnel": tunnel})
            with pytest.raises(DBAPIError, match="requires an assigned tunnel and matching lease"), db.begin_nested():
                db.execute(metric, scope | {"tunnel": tunnel})
            db.execute(metric, scope | {"tunnel": tunnel, "lease": None})
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (3, False, False)
            tunnel_scope = scope | {"tunnel": tunnel}
            db.execute(text("UPDATE hypermesh_tunnels SET lease_id = :lease WHERE tenant_id = :tenant AND id = :tunnel"),
                       tunnel_scope)
            db.execute(metric, tunnel_scope)
            db.execute(metric, tunnel_scope | {"lease": None})
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (5, False, False)
            db.execute(text("UPDATE hypermesh_tunnels SET lease_id = NULL WHERE tenant_id = :tenant AND id = :tunnel"),
                       tunnel_scope)
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (5, False, False)
            assert db.execute(inherited, {"subject": other_renter, "tenant": tenant}).one() == (0, False, False)
            # Closure attribution is grounded in the tenant lease, even if a stored subject differs.
            db.execute(text("""
                INSERT INTO hypermesh_safety_flags (tenant_id, lease_id, subject)
                VALUES (:tenant, :lease, :other_renter)
            """), {"tenant": tenant, "lease": lease, "other_renter": other_renter})
            subject_discovery = text("SELECT * FROM discover_subject_closure_sources(:subject, now(), :tenant, 7, 10)")
            assert db.execute(subject_discovery, {"subject": renter, "tenant": tenant}).one() == (5, False)
            assert db.execute(subject_discovery, {"subject": other_renter, "tenant": tenant}).one() == (0, False)
            budget = str(uuid4())
            db.execute(text("""
                INSERT INTO crypto_agent_budgets (id,tenant_id,user_id)
                VALUES (:budget,:tenant,:renter)
            """), {"budget": budget, "tenant": tenant, "renter": renter})
            db.execute(text("""
                INSERT INTO payment_budget_operations (tenant_id,budget_id)
                VALUES (:tenant,:budget)
            """), {"budget": budget, "tenant": tenant})
            assert db.execute(subject_discovery, {"subject": renter, "tenant": tenant}).one() == (7, False)
            assert db.execute(subject_discovery, {"subject": other_renter, "tenant": tenant}).one() == (0, False)
            db.execute(text("INSERT INTO crypto_agent_budgets (id,tenant_id) VALUES (:id,:tenant)"),
                       {"id": str(uuid4()), "tenant": tenant})
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one()[1] is True
            db.execute(text("UPDATE squad_bot_bindings SET issued_at = now()"))
            assert db.execute(inherited, {"subject": renter, "tenant": tenant}).one() == (4, True, False)
        with pytest.raises(DBAPIError, match="fenced"), owner.begin() as db:
            db.execute(set_tenant, {"tenant": tenant})
            db.exec_driver_sql("UPDATE hypermesh_leases SET protected=true")
        with pytest.raises(DBAPIError, match="scoped row changes"), owner.begin() as db:
            db.exec_driver_sql("TRUNCATE hypermesh_leases")
        persist = SqlPersistSession(sessionmaker(owner))
        assert persist.renter_for_gateway_lease(tenant, gateway, lease) == UUID(renter)
        assert persist.renter_for_gateway_lease(tenant, other_gateway, lease) is None
        assert persist.renter_for_gateway_lease(other_tenant, gateway, lease) is None
        with persist.payment_callback_lock(tenant, uuid4()) as acquired:
            assert not acquired
        callback_billing = uuid5(UUID(lease), "neutral-accounting-admission")
        with persist.payment_callback_lock(tenant, callback_billing, lease) as acquired:
            assert acquired
            with persist.payment_callback_lock(tenant, callback_billing) as competing:
                assert not competing
        with owner.begin() as db:
            assert db.scalar(text("""
                SELECT expires_at <= now() AND closure_lease_id = :lease FROM hypermesh_payment_callback_claims
                WHERE tenant_id = :tenant AND billing_record_id = :billing
            """), {"tenant": tenant, "billing": callback_billing, "lease": lease})
        with persist.payment_callback_lock(tenant, callback_billing) as reacquired:
            assert reacquired
    finally:
        owner.dispose()
        with admin.begin() as db:
            db.exec_driver_sql("DROP SCHEMA IF EXISTS plane_owner, user_owner, test_authority CASCADE")
            db.exec_driver_sql("DROP ROLE IF EXISTS closure_plane_migrator")
        admin.dispose()
