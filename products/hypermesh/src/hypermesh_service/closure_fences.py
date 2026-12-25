"""Install native Plane producer fences on the bound TEST database."""

import json
from importlib.resources import files

from sqlalchemy import text
from hypermesh_service import closure_associations, closure_inherited


SCHEMA = "plane_owner"
PROTOCOL = 1
PRODUCER = "hypermesh"


def producer_relations():
    """Register closure sources installed by the current Plane owner schema."""
    manifest = json.loads(files("hypermesh_service").joinpath("closure_sources.json").read_text())
    return tuple(sorted(
        name for name, attribution in manifest["relations"].items()
        if attribution not in {"fleet_or_policy", "retired_source"}
    ))


_ROW_GUARD = """
CREATE OR REPLACE FUNCTION plane_owner.guard_financial_source()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM user_owner.account_guard_split_financial_write(
            TG_ARGV[0], TG_RELID, NULL, to_jsonb(NEW));
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM user_owner.account_guard_split_financial_write(
            TG_ARGV[0], TG_RELID, to_jsonb(OLD), to_jsonb(NEW));
    ELSE
        PERFORM user_owner.account_guard_split_financial_write(
            TG_ARGV[0], TG_RELID, to_jsonb(OLD), NULL);
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$
"""

_TRUNCATE_GUARD = """
CREATE OR REPLACE FUNCTION plane_owner.refuse_financial_source_truncate()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION 'Financial sources require scoped row changes' USING ERRCODE = '42501';
END;
$$
"""

_GATEWAY_METRIC_GUARD = """
CREATE OR REPLACE FUNCTION plane_owner.guard_gateway_metric_links()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    tunnel_lease uuid;
    linked_lease uuid := NEW.lease_id;
BEGIN
    IF NEW.tunnel_id IS NOT NULL THEN
        SELECT tunnel.lease_id INTO tunnel_lease
        FROM plane_owner.hypermesh_tunnels AS tunnel
        WHERE tunnel.tenant_id = NEW.tenant_id AND tunnel.id = NEW.tunnel_id
          AND tunnel.assigned_gateway_id = NEW.gateway_id
        FOR SHARE;
        IF NOT FOUND OR (linked_lease IS NOT NULL AND linked_lease IS DISTINCT FROM tunnel_lease) THEN
            RAISE EXCEPTION 'Gateway metric requires an assigned tunnel and matching lease' USING ERRCODE = '23514';
        END IF;
        linked_lease := tunnel_lease;
    ELSIF linked_lease IS NOT NULL THEN
        PERFORM 1 FROM plane_owner.hypermesh_tickets AS ticket
        WHERE ticket.tenant_id = NEW.tenant_id AND ticket.lease_id = linked_lease
          AND ticket.assigned_gateway_id = NEW.gateway_id
        FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Gateway metric requires an assigned lease' USING ERRCODE = '23514';
        END IF;
    END IF;

    IF linked_lease IS NOT NULL THEN
        PERFORM 1 FROM plane_owner.hypermesh_leases AS lease
        WHERE lease.tenant_id = NEW.tenant_id AND lease.id = linked_lease
        FOR KEY SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Gateway metric requires an existing tenant lease' USING ERRCODE = '23514';
        END IF;
    END IF;
    NEW.lease_id := linked_lease;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER closure_gateway_metric_links
BEFORE INSERT OR UPDATE OF tenant_id, gateway_id, tunnel_id, lease_id
ON plane_owner.hypermesh_gateway_metrics FOR EACH ROW
EXECUTE FUNCTION plane_owner.guard_gateway_metric_links();

ALTER TABLE plane_owner.hypermesh_gateway_metrics ENABLE ALWAYS TRIGGER closure_gateway_metric_links;
"""

_CALLBACK_LEASE = """
CREATE OR REPLACE FUNCTION plane_owner.callback_claim_lease(
    p_tenant uuid, p_claim_key uuid, p_lease_hint uuid
) RETURNS uuid LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE WHEN count(*) = 1 THEN min(l.id::text)::uuid END
    FROM plane_owner.hypermesh_leases l
    WHERE l.tenant_id = p_tenant
      AND (l.id IN (p_claim_key, p_lease_hint) OR l.billing_record_id = p_claim_key)
$$;

CREATE OR REPLACE FUNCTION plane_owner.guard_callback_claim_lease()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF plane_owner.callback_claim_lease(NEW.tenant_id, NEW.billing_record_id, NEW.closure_lease_id) IS NULL THEN
        RAISE EXCEPTION 'Callback claim requires an unambiguous tenant lease'
            USING ERRCODE = '23514', CONSTRAINT = 'closure_callback_claim_lease';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER closure_callback_claim_lease
AFTER INSERT OR UPDATE OF tenant_id, billing_record_id, closure_lease_id
ON plane_owner.hypermesh_payment_callback_claims FOR EACH ROW
EXECUTE FUNCTION plane_owner.guard_callback_claim_lease();

ALTER TABLE plane_owner.hypermesh_payment_callback_claims ENABLE ALWAYS TRIGGER closure_callback_claim_lease;
"""

_LEASE_DISCOVERY = """
CREATE OR REPLACE FUNCTION plane_owner.discover_lease_closure_sources(
    subject text, closed_at timestamptz, tenant uuid, expected_epoch bigint, batch_size integer
) RETURNS TABLE(matched integer, more boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    renter_ids uuid[];
    prior_tenant text := current_setting('app.current_tenant_id', true);
BEGIN
    PERFORM test_authority.require_test_database();
    IF tenant IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Bounded tenant lease inventory required' USING ERRCODE = '42501';
    END IF;
    SELECT scope.renter_ids INTO STRICT renter_ids
    FROM user_owner.account_lock_split_financial_scope(
        subject, closed_at, tenant, expected_epoch
    ) AS scope;
    IF renter_ids IS NULL OR array_position(renter_ids, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Canonical lease inventory scope required' USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.current_tenant_id', tenant::text, true);
    RETURN QUERY
    WITH renter_leases AS MATERIALIZED (
        SELECT lease.id FROM plane_owner.hypermesh_leases AS lease
        WHERE lease.tenant_id = tenant AND lease.renter_user_id = ANY(renter_ids)
    ), source_rows AS (
        SELECT 1 FROM renter_leases
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_jobs AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_lease_audit AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_revoked_tickets AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_tickets AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_token_attempts AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_tunnels AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_violation_operations AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_fills AS child
            JOIN renter_leases AS lease ON lease.id = child.lease_id WHERE child.tenant_id = tenant
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_payment_callback_claims AS claim
            JOIN renter_leases AS lease ON lease.id = plane_owner.callback_claim_lease(
                claim.tenant_id, claim.billing_record_id, claim.closure_lease_id
            )
            WHERE claim.tenant_id = tenant
    ), candidates AS (
        SELECT 1 FROM source_rows
        LIMIT batch_size + 1
    )
    SELECT least(count(*)::integer, batch_size), count(*) > batch_size FROM candidates;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_tenant, ''), true);
END;
$$
"""

_SUBJECT_DISCOVERY = """
CREATE OR REPLACE FUNCTION plane_owner.discover_subject_closure_sources(
    subject text, closed_at timestamptz, tenant uuid, expected_epoch bigint, batch_size integer
) RETURNS TABLE(matched integer, more boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    native_actors text[];
    renter_ids uuid[];
    prior_tenant text := current_setting('app.current_tenant_id', true);
BEGIN
    PERFORM test_authority.require_test_database();
    IF tenant IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Bounded tenant subject inventory required' USING ERRCODE = '42501';
    END IF;
    SELECT scope.actors, scope.renter_ids INTO STRICT native_actors, renter_ids
    FROM user_owner.account_lock_split_financial_scope(subject, closed_at, tenant, expected_epoch) AS scope;
    IF native_actors IS NULL OR renter_ids IS NULL OR subject IS NULL OR NOT (subject = ANY(native_actors)) THEN
        RAISE EXCEPTION 'Canonical Plane subject scope required' USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.current_tenant_id', tenant::text, true);
    RETURN QUERY
    WITH sources AS (
        SELECT 1 FROM plane_owner.host_organization_bindings AS b
            WHERE b.tenant_id = tenant AND b.keycloak_sub = discover_subject_closure_sources.subject
        UNION ALL SELECT 1 FROM plane_owner.crypto_agent_budgets AS budget
            WHERE budget.tenant_id = tenant AND budget.user_id = ANY(renter_ids)
        UNION ALL SELECT 1 FROM plane_owner.payment_budget_operations AS op
            JOIN plane_owner.crypto_agent_budgets AS budget
              ON budget.tenant_id = op.tenant_id AND budget.id = op.budget_id
            WHERE op.tenant_id = tenant AND budget.user_id = ANY(renter_ids)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_host_registrations AS r
            WHERE r.tenant_id = tenant AND r.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_model_revisions AS r
            WHERE r.tenant_id = tenant AND r.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_model_validations AS v
            WHERE v.tenant_id = tenant AND v.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_model_owner_closures AS m
            WHERE m.tenant_id = tenant AND m.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_model_owner_erasures AS m
            WHERE m.tenant_id = tenant AND m.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_safety_flags AS f
            JOIN plane_owner.hypermesh_leases AS lease
              ON lease.tenant_id = f.tenant_id AND lease.id = f.lease_id
            WHERE f.tenant_id = tenant AND lease.renter_user_id = ANY(renter_ids)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_self_use_members AS m
            WHERE m.tenant_id = tenant
              AND (m.member_subject::text = ANY(native_actors) OR m.granted_by::text = ANY(native_actors))
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_site_tokens AS s
            WHERE s.tenant_id = tenant AND s.created_by_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_lab_host_designations AS d
            WHERE d.tenant_id = tenant AND d.actor_subject = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_peer_grants AS g
            WHERE g.tenant_id = tenant::text AND g.creator = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.squad_account_links AS link
            WHERE link.tenant_id = tenant AND link.owner_sub = ANY(native_actors)
        UNION ALL SELECT 1 FROM plane_owner.accounting_scope_state AS accounting
            WHERE accounting.tenant_id = tenant::text
              AND accounting.subject_id IN (SELECT renter_id::text FROM unnest(renter_ids) AS renter_id)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_accounting_grant_audit AS audit
            WHERE audit.tenant_id = tenant AND (
                audit.actor = ANY(native_actors) OR (audit.scope_kind = 'user' AND audit.scope_id = ANY(renter_ids))
            )
    ), candidates AS (SELECT 1 FROM sources LIMIT batch_size + 1)
    SELECT least(count(*)::integer, batch_size), count(*) > batch_size FROM candidates;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_tenant, ''), true);
END;
$$
"""

_EXPIRED_CALLBACK_ERASURE = """
CREATE OR REPLACE FUNCTION plane_owner.erase_test_expired_callback_claims(
    subject text, closed_at timestamptz, tenant uuid, expected_epoch bigint, batch_size integer
) RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    prior_tenant text := current_setting('app.current_tenant_id', true);
    renter_ids uuid[];
    source record;
    deleted integer;
    removed integer := 0;
BEGIN
    PERFORM test_authority.require_test_database();
    IF tenant IS NULL OR batch_size IS NULL OR batch_size NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Bounded tenant callback erasure required' USING ERRCODE = '42501';
    END IF;
    SELECT scope.renter_ids INTO STRICT renter_ids
    FROM user_owner.account_lock_split_financial_scope(subject, closed_at, tenant, expected_epoch) AS scope;
    IF renter_ids IS NULL OR array_position(renter_ids, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Canonical callback erasure scope required' USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.current_tenant_id', tenant::text, true);
    FOR source IN
        SELECT claim.billing_record_id, to_jsonb(claim) AS image
        FROM plane_owner.hypermesh_payment_callback_claims AS claim
        JOIN plane_owner.hypermesh_leases AS lease
          ON lease.tenant_id = claim.tenant_id AND lease.id = plane_owner.callback_claim_lease(
              claim.tenant_id, claim.billing_record_id, claim.closure_lease_id
          )
        WHERE claim.tenant_id = tenant AND isfinite(claim.expires_at)
          AND claim.expires_at <= transaction_timestamp()
          AND lease.renter_user_id = ANY(renter_ids) AND lease.status IN ('ended', 'failed', 'refunded')
          AND lease.ended_at IS NOT NULL AND isfinite(lease.ended_at) AND lease.ended_at <= closed_at
        ORDER BY claim.billing_record_id LIMIT batch_size FOR UPDATE OF claim NOWAIT
    LOOP
        PERFORM user_owner.account_authorize_split_financial_delete(
            subject, closed_at, tenant, expected_epoch,
            'plane_owner.hypermesh_payment_callback_claims'::regclass::oid, source.image);
        DELETE FROM plane_owner.hypermesh_payment_callback_claims AS claim
        WHERE claim.tenant_id = tenant AND claim.billing_record_id = source.billing_record_id;
        GET DIAGNOSTICS deleted = ROW_COUNT;
        removed := removed + deleted;
    END LOOP;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_tenant, ''), true);
    RETURN removed;
END;
$$
"""


def install(engine):
    """Install and register together, after the User-owned coordinator is available."""
    with engine.begin() as db:
        if db.scalar(text("""
            SELECT n.nspowner = r.oid AND NOT (r.rolsuper OR r.rolbypassrls)
            FROM pg_namespace n JOIN pg_roles r ON r.rolname = current_user
            WHERE n.nspname = :schema AND current_schema() = n.nspname
        """), {"schema": SCHEMA}) is not True:
            raise ValueError("Native Plane fences require the canonical Plane schema owner")
        db.exec_driver_sql("SELECT test_authority.require_test_database()")
        db.exec_driver_sql("SELECT user_owner.account_lock_split_financial_registration()")
        db.exec_driver_sql(_ROW_GUARD)
        db.exec_driver_sql(_TRUNCATE_GUARD)
        db.exec_driver_sql(_GATEWAY_METRIC_GUARD)
        db.exec_driver_sql(_CALLBACK_LEASE)
        db.exec_driver_sql(_LEASE_DISCOVERY)
        db.exec_driver_sql(_SUBJECT_DISCOVERY)
        db.exec_driver_sql(closure_inherited.DISCOVERY)
        db.exec_driver_sql(_EXPIRED_CALLBACK_ERASURE)
        closure_associations.install(db)
        for signature in (
            "guard_financial_source()",
            "refuse_financial_source_truncate()",
            "guard_gateway_metric_links()",
            "callback_claim_lease(uuid,uuid,uuid)",
            "guard_callback_claim_lease()",
            "discover_lease_closure_sources(text,timestamptz,uuid,bigint,integer)",
            "discover_subject_closure_sources(text,timestamptz,uuid,bigint,integer)",
            closure_inherited.SIGNATURE,
            "erase_test_expired_callback_claims(text,timestamptz,uuid,bigint,integer)",
        ):
            db.exec_driver_sql(f"REVOKE ALL ON FUNCTION plane_owner.{signature} FROM PUBLIC")

        relation_oids = []
        for relation in producer_relations():
            qualified = f"{SCHEMA}.{relation}"
            relation_oids.append(db.scalar(text("SELECT CAST(CAST(:relation AS regclass) AS oid)"),
                                           {"relation": qualified}))
            db.exec_driver_sql(f"""
                CREATE OR REPLACE TRIGGER closure_source_write
                AFTER INSERT OR UPDATE OR DELETE ON {qualified} FOR EACH ROW
                EXECUTE FUNCTION plane_owner.guard_financial_source('{PRODUCER}')
            """)
            db.exec_driver_sql(f"""
                CREATE OR REPLACE TRIGGER closure_source_truncate
                BEFORE TRUNCATE ON {qualified} FOR EACH STATEMENT
                EXECUTE FUNCTION plane_owner.refuse_financial_source_truncate()
            """)
            for trigger in ("closure_source_write", "closure_source_truncate"):
                db.exec_driver_sql(f"ALTER TABLE {qualified} ENABLE ALWAYS TRIGGER {trigger}")
        db.execute(text("""
            SELECT user_owner.account_register_split_financial_producer(
                :producer, :protocol, CAST(:relations AS oid[]))
        """), {"producer": PRODUCER, "protocol": PROTOCOL, "relations": relation_oids})
