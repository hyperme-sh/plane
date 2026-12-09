"""PostgreSQL parameter contract for paid leases without quota accounting."""
import subprocess
import sys


def test_quota_binding_uses_sql_null_and_preserves_real_json():
    # Inspect the installed owner independently of shared unit metadata.
    # Explicit serialization exercises null handling even with native-JSON drivers.
    subprocess.run([sys.executable, '-I', '-c', '''
import json
from sqlalchemy.dialects.postgresql import dialect
from hypermesh_service.models import HypermeshLease
bind = HypermeshLease.__table__.c.accounting_quantity.type.bind_processor(dialect(json_serializer=json.dumps))
assert bind(None) is None
quantity = {"unit": "loaded_hour", "amount": 1}
assert json.loads(bind(quantity)) == quantity
'''], check=True)
