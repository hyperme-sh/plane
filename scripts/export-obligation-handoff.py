"""Offline read-only financial export, before removing the old plane ledger.

Stop the plane writer first. Use a dedicated read-only plane credential. This
exporter never connects to payment storage and never deletes source obligations.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
from sqlalchemy import create_engine, text


def export(engine, tenant, source_revision, *, fee_column="processing_fee_cents"):
    if not re.fullmatch('[0-9a-f]{40}', source_revision):
        raise ValueError('exact source commit required')
    if not re.fullmatch('[a-z][a-z0-9_]{0,62}', fee_column):
        raise ValueError('invalid historical fee column')
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as db:
        with db.begin():
            db.exec_driver_sql('SET TRANSACTION READ ONLY')
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {'tenant':str(tenant)})
            for privilege in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'):
                if db.scalar(text("SELECT has_table_privilege(current_user, 'hypermesh_payouts', :privilege)"),
                             {'privilege':privilege}):
                    raise ValueError('export requires a read-only plane role')
            rows = db.execute(text(f'''SELECT p.tenant_id, p.lease_id, l.billing_record_id,
                p.host_org_id, p.host_pubkey AS host_wallet, p.kind, p.gross_cents,
                p."{fee_column}" AS processing_fee_cents, p.platform_take_cents,
                p.take_bps, p.net_cents, p.net_usdc_atoms,
                COALESCE(l.ended_at, l.activated_at, l.created_at) AS observed_at
                FROM hypermesh_payouts p LEFT JOIN hypermesh_leases l
                  ON l.tenant_id=p.tenant_id AND l.id=p.lease_id
                WHERE p.tenant_id=:tenant ORDER BY p.lease_id'''), {'tenant':tenant}).mappings().all()
            if any(row['billing_record_id'] is None or row['observed_at'] is None for row in rows):
                raise ValueError('orphan obligation requires reconciliation before export')
            return {'format_version':1,'source':'hypermesh-plane','source_revision':source_revision,
                    'tenant_id':str(tenant),'exported_at':datetime.now(timezone.utc).isoformat(),
                    'rows':[dict(row) for row in rows]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database-url-file', type=Path, required=True)
    parser.add_argument('--tenant', type=uuid.UUID, required=True)
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--fee-column', default='processing_fee_cents', help='Processing fee column in the historical ledger')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    engine = create_engine(args.database_url_file.read_text().strip())
    try:
        payload = export(engine, args.tenant, args.source_revision, fee_column=args.fee_column)
        content = (json.dumps(payload, default=lambda v:v.isoformat() if isinstance(v,datetime) else str(v),
                              sort_keys=True, separators=(',', ':')) + '\n').encode()
        with args.output.open('xb') as output:
            output.write(content)
        print(hashlib.sha256(content).hexdigest())
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
