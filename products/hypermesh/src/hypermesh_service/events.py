"""Hypermesh event_type strings on the shared control-plane envelope.

Owner events commit in service_outbox with their domain state. The shared HTTP
relay delivers committed rows to Events.
Payloads carry ids, hashes, pass/fail, and integer money. Never raw enroll
tokens, payment credentials, host private keys, or renter prompts.
"""

# IR receipts are customer artifacts on the gateway door. Do not add
# hypermesh.ir.* or prompt bodies here.
DEVICE_ENROLLED_V1 = "hypermesh.device.enrolled.v1"
DEVICE_DEENROLLED_V1 = "hypermesh.device.deenrolled.v1"
CERT_PATH_B_PASSED_V1 = "hypermesh.cert.path_b.passed.v1"
CERT_PATH_B_FAILED_V1 = "hypermesh.cert.path_b.failed.v1"
INSTANCE_CHECK_FAILED_V1 = "hypermesh.instance.check.failed.v1"
LEASE_STARTED_V1 = "hypermesh.lease.started.v1"
LEASE_ENDED_V1 = "hypermesh.lease.ended.v1"
LEASE_FAILED_V1 = "hypermesh.lease.failed.v1"
PAYOUT_DUE_V1 = "hypermesh.payout.due.v1"
