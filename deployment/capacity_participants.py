"""Install Infra's verified shared inventory as the Plane capacity schema owner."""
import json
from pathlib import Path
import sys
from uuid import NAMESPACE_URL, UUID, uuid5

import psycopg
from psycopg import sql

ROLES = {"test": "plane_capacity_test", "production": "plane_capacity_production"}
LEASE = ("reserve", "owns", "pending", "release")


def required(obj, key, kind):
    if not isinstance(obj, dict) or not isinstance(obj.get(key), kind) or not obj[key]:
        raise ValueError(f"Missing, empty or invalid {key}")
    return obj[key]


def pair(item):
    values = []
    for field in ("tenant_id", "device_id"):
        raw = required(item, field, str)
        try:
            value = UUID(raw)
        except ValueError:
            raise ValueError(f"Invalid {field}") from None
        if not value.int:
            raise ValueError(f"Empty {field}")
        values.append(value)
    return tuple(values)


def bindings(document):
    slots = required(document, "slots", dict)
    devices = required(document, "plane_devices", dict)
    rows = set()
    seen = set()
    aliases = set()
    for alias, entry in slots.items():
        if not alias.strip() or alias.casefold() in aliases:
            raise ValueError("Empty or duplicate slot alias")
        aliases.add(alias.casefold())
        slot = uuid5(NAMESPACE_URL, "https://hyperme.sh/fleet/fyberlabs/" + alias.casefold())
        if str(slot) != required(entry, "slot_id", str):
            raise ValueError("slot_id does not match alias")
        for env, item in required(entry, "participants", dict).items():
            if env not in ROLES:
                raise ValueError("Unknown participant environment")
            tenant, device = pair(item)
            if device in seen:
                raise ValueError("Duplicate device_id")
            seen.add(device)
            rows.add((ROLES[env], tenant, device, slot))
    if devices.keys() - ROLES.keys():
        raise ValueError("Unknown plane_devices environment")
    required(devices, "test", list)
    for env, role in ROLES.items():
        pairs = devices.get(env, [])
        expected = {(t, d) for r, t, d, _ in rows if r == role}
        if len({t for t, _ in expected}) > 1:
            raise ValueError(f"Multiple tenant_id values for {env}")
        if (not isinstance(pairs, list) or len(pairs) != len(expected)
                or {pair(item) for item in pairs} != expected):
            raise ValueError(f"plane_devices disagrees with {env} participants")
    return rows


def reconcile(conn, rows):
    # Reserve and release read the mapping before locking a slot. Wait for those
    # transactions to finish and exclude new readers through commit.
    conn.execute("LOCK TABLE host_capacity.participant IN ACCESS EXCLUSIVE MODE")
    current = set(conn.execute(
        "SELECT login_role::text, tenant_id, device_id, slot_id FROM host_capacity.participant"
    ).fetchall())
    active = set(conn.execute(
        "SELECT login_role::text, tenant_id, device_id, slot_id FROM host_capacity.reservation "
        "WHERE released_at IS NULL"
    ).fetchall())
    if active - current:
        raise ValueError("Active reservation missing its participant")
    assignments = {
        device: (role, tenant, slot)
        for device, role, tenant, slot in conn.execute(
            "SELECT device_id, login_role::text, tenant_id, slot_id "
            "FROM host_capacity.device_assignment WHERE device_id = ANY(%s)",
            ([row[2] for row in current | rows],)
        )
    }
    for role, tenant, device, slot in current | rows:
        if device in assignments and assignments[device] != (role, tenant, slot):
            raise ValueError("Existing device_id cannot move to a different physical slot or owner")
        assignments[device] = (role, tenant, slot)
    target = {(role, slot) for role, _, _, slot in rows}
    stale = set()
    for row in current - rows:
        role, _, _, slot = row
        if role == ROLES["production"]:
            if (role, slot) in target:
                raise ValueError("Production participant reassignment requires owner reconciliation")
            continue
        stale.add(row)
    changes = stale | (rows - current)
    if {row[3] for row in changes} & {row[3] for row in active}:
        raise ValueError("Cannot change a slot with an active reservation")
    for row in stale:
        conn.execute("DELETE FROM host_capacity.participant WHERE login_role=%s AND tenant_id=%s "
                     "AND device_id=%s AND slot_id=%s", row)
    for row in rows - current:
        conn.execute("INSERT INTO host_capacity.slot VALUES (%s) ON CONFLICT DO NOTHING", (row[3],))
        conn.execute("INSERT INTO host_capacity.device_assignment (login_role,tenant_id,device_id,slot_id) "
                     "VALUES (%s,%s,%s,%s) ON CONFLICT (device_id) DO NOTHING", row)
        conn.execute("INSERT INTO host_capacity.participant (login_role,tenant_id,device_id,slot_id) "
                     "VALUES (%s,%s,%s,%s)", row)


def prepare_schema(conn):
    """Run missing owner migrations inside the inventory transaction."""
    conn.execute("SELECT pg_advisory_xact_lock(945, 2)")
    owner = conn.execute("""
        SELECT pg_get_userbyid(nspowner) = current_user
        FROM pg_namespace WHERE nspname = 'host_capacity'
    """).fetchone()
    if owner == (False,):
        raise ValueError("Unexpected host_capacity schema owner")
    migrations = (
        ("", "to_regnamespace('host_capacity')"),
        ("-certification", "to_regprocedure('host_capacity.reserve_certification(uuid,uuid,uuid)')"),
        ("-assignments", "to_regclass('host_capacity.device_assignment')"),
        ("-devices", "to_regprocedure('host_capacity.my_devices()')"),
        ("-maintenance", "to_regprocedure('host_capacity.maintenance(uuid,uuid,uuid,text)')"),
        ("-maintenance-clear", "to_regprocedure('host_capacity.maintenance_clear(uuid,uuid)')"),
    )
    for suffix, marker in migrations:
        if conn.execute(sql.SQL("SELECT {} IS NOT NULL").format(sql.SQL(marker))).fetchone()[0]:
            continue
        path = Path(__file__).with_name(f"shared-host-capacity{suffix}.sql")
        # Standalone scripts wrap themselves. Keep a single commit for this installation.
        _, begin, body = path.read_text().partition("BEGIN;")
        body, commit, rest = body.rpartition("COMMIT;")
        if not begin or not commit or rest.strip():
            raise ValueError(f"Invalid transaction wrapper in {path.name}")
        conn.execute(body)


def install(conn, rows):
    with conn.transaction():
        prepare_schema(conn)
        # The migration marker only checks the signature. Repair privilege drift
        # on replay, but never grant access to a replacement owned by another role.
        if not conn.execute("""
            SELECT proowner = current_user::regrole AND prokind = 'f' AND prosecdef
                   AND prorettype = 'text'::regtype AND NOT proretset
            FROM pg_catalog.pg_proc
            WHERE oid = to_regprocedure('host_capacity.maintenance(uuid,uuid,uuid,text)')
        """).fetchone() == (True,):
            raise ValueError("Incompatible maintenance function or owner")
        conn.execute("""
            REVOKE EXECUTE ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text)
            FROM PUBLIC, plane_capacity_production
        """)
        conn.execute("""
            GRANT EXECUTE ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text)
            TO plane_capacity_test
        """)
        if conn.execute("""
            SELECT proowner = current_user::regrole AND prokind = 'f' AND prosecdef
                   AND prorettype = 'bool'::regtype AND NOT proretset
            FROM pg_catalog.pg_proc
            WHERE oid = to_regprocedure('host_capacity.maintenance_clear(uuid,uuid)')
        """).fetchone() != (True,):
            raise ValueError("Incompatible maintenance observer or owner")
        conn.execute("""
            REVOKE EXECUTE ON FUNCTION host_capacity.maintenance_clear(uuid,uuid)
            FROM PUBLIC, plane_capacity_production
        """)
        conn.execute("""
            GRANT EXECUTE ON FUNCTION host_capacity.maintenance_clear(uuid,uuid)
            TO plane_capacity_test
        """)
        reconcile(conn, rows)
        for env, name in ROLES.items():
            role = sql.Identifier(name)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA host_capacity TO {}").format(role))
            conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION host_capacity.my_devices() TO {}").format(role))
            for suffix in ("", "_certification"):
                for operation in LEASE:
                    args = "uuid" if operation == "pending" else "uuid,uuid,uuid"
                    grant = env == "test" or not suffix
                    statement = ("GRANT EXECUTE ON FUNCTION host_capacity.{}({}) TO {}" if grant else
                                 "REVOKE EXECUTE ON FUNCTION host_capacity.{}({}) FROM {}")
                    conn.execute(sql.SQL(statement).format(
                        sql.Identifier(operation + suffix), sql.SQL(args), role))


def main():
    rows = bindings(json.load(sys.stdin))
    with psycopg.connect(host="psql-prod-spano-eus2-cg47.postgres.database.azure.com",
                         dbname="host_capacity", user="plane_capacity_migration",
                         sslmode="verify-full", sslrootcert="/etc/ssl/certs/ca-certificates.crt",
                         connect_timeout=10, autocommit=True) as conn:
        install(conn, rows)


def run():
    try:
        main()
    except psycopg.Error as exc:
        detail = f"{type(exc).__name__}, SQLSTATE {exc.sqlstate or 'unavailable'}"
        if isinstance(exc, psycopg.OperationalError) and not exc.sqlstate:
            detail += ", check connectivity, TLS and migration login password file"
        sys.exit(f"Shared inventory installation failed ({detail})")
    except json.JSONDecodeError as exc:
        sys.exit(f"Invalid inventory JSON at line {exc.lineno}, column {exc.colno}")
    except ValueError as exc:
        sys.exit(f"Shared inventory installation failed ({exc})")


if __name__ == "__main__":
    run()
