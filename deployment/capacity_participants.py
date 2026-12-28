"""Install Infra's verified shared inventory as the Plane capacity schema owner."""
import json
import sys
from uuid import NAMESPACE_URL, UUID, uuid5

import psycopg
from psycopg import sql

ROLES = {"test": "plane_capacity_test", "production": "plane_capacity_production"}
LEASE = ("reserve", "owns", "pending", "release")
ALIASES = {"agx64-1", "j4012-1", "macmini-1", "halo395-1", "halo495-1"}


def bindings(document):
    slots = document["slots"]
    if len(slots) != len(ALIASES) or {key.casefold() for key in slots} != ALIASES:
        raise ValueError("Expected the shared lab inventory")
    rows = set()
    devices = set()
    tenants = {env: set() for env in ROLES}
    for alias, entry in slots.items():
        slot = uuid5(NAMESPACE_URL, "https://hyperme.sh/fleet/fyberlabs/" + alias.casefold())
        if str(slot) != entry["slot_id"] or entry["participants"].keys() != ROLES.keys():
            raise ValueError("Unexpected slot or participants")
        for env, role in ROLES.items():
            item = entry["participants"][env]
            tenant, device = UUID(item["tenant_id"]), UUID(item["device_id"])
            if not tenant.int or not device.int or device in devices:
                raise ValueError("Invalid shared device")
            devices.add(device)
            tenants[env].add(tenant)
            rows.add((role, tenant, device, slot))
    for env, role in ROLES.items():
        pairs = document["plane_devices"][env]
        if len(tenants[env]) != 1 or len(pairs) != len(slots) or {
            (UUID(item["tenant_id"]), UUID(item["device_id"])) for item in pairs
        } != {(t, d) for r, t, d, _ in rows if r == role}:
            raise ValueError("Plane device list disagrees with participants")
    return rows


def install(conn, rows):
    with conn.transaction():
        conn.execute("LOCK TABLE host_capacity.participant IN SHARE ROW EXCLUSIVE MODE")
        current = set(conn.execute(
            "SELECT login_role::text, tenant_id, device_id, slot_id FROM host_capacity.participant"
        ).fetchall())
        if current and current != rows:
            raise ValueError("Reconcile existing participants before changing the shared inventory")
        if not current:
            if conn.execute("SELECT EXISTS (SELECT FROM host_capacity.reservation)").fetchone()[0]:
                raise ValueError("Reservations without participants require reconciliation")
            for slot in {row[3] for row in rows}:
                conn.execute("INSERT INTO host_capacity.slot VALUES (%s) ON CONFLICT DO NOTHING", (slot,))
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO host_capacity.participant (login_role,tenant_id,device_id,slot_id) "
                    "VALUES (%s,%s,%s,%s)", sorted(rows))
        for env, name in ROLES.items():
            role = sql.Identifier(name)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA host_capacity TO {}").format(role))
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


if __name__ == "__main__":
    try:
        main()
    except (psycopg.Error, KeyError, ValueError, TypeError, AttributeError):
        sys.exit("Shared inventory installation failed")
