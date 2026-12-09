"""Optional mutual-TLS peer runtime; no lease, spend or billing activation."""
import ipaddress
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update, text
from hypermesh_service.peer_handshake import Policy, Listener, Refused, tls, remaining
from hypermesh_service.peer_inventory import peers, grants, grant_is_live

OUTCOMES = frozenset({"accepted", "peer_key", "message", "network", "overlay", "tenant_id",
                      "environment", "repository", "protocol_version", "version", "capabilities", "disabled"})


def emit(session, tenant, key, capabilities, outcome, now):
    from controlplane_events.envelope import ControlPlaneEventEnvelope
    from controlplane_events.outbox import enqueue
    envelope = ControlPlaneEventEnvelope(service="hypermesh-plane", tenant_id=UUID(tenant),
        event_type="plane.peer.handshaken.v1", payload=dict(tenant_id=tenant, peer_pin=key,
        capabilities=capabilities, outcome=outcome, observed_at=now.isoformat()))
    enqueue(session, envelope, event_id=uuid4())


class RuntimePolicy:
    def __init__(self, plane, inventory, *, enqueue_event=emit, status_source=None):
        self.plane, self.inventory, self.enqueue_event = plane, inventory, enqueue_event
        self.base = Policy(plane)
        self.status_source = status_source

    def hello(self):
        return self.base.hello()

    def observe(self, key, capabilities, outcome):
        if key is None:
            return  # TLS rejected before a public key was available.
        now = datetime.now(UTC)
        with self.inventory.transaction(self.plane["tenant_id"]) as (session, tenant):
            session.execute(update(peers).where(peers.c.tenant_id == tenant,
                peers.c.public_key == key).values(last_handshake_at=now,
                last_capabilities=capabilities, last_refusal=None if outcome == "accepted" else outcome))
            self.enqueue_event(session, tenant, key, capabilities, outcome, now)

    def refused(self, key, reason):
        self.observe(key, [], reason if reason in OUTCOMES else "message")

    def verify(self, key, hello):
        with self.inventory.transaction(self.plane["tenant_id"]) as (session, tenant):
            peer = session.execute(select(peers).where(peers.c.tenant_id == tenant,
                peers.c.public_key == key)).mappings().first()
            if peer is None:
                raise Refused("peer_key")
            if peer["state"] == "disabled":
                raise Refused("disabled")
            policy = Policy(self.plane | {"peers": [dict(public_key=key, url=peer["url"], plane=peer["compatibility"])]})
            caps = hello.get("capabilities") if isinstance(hello, dict) else None
            if (not isinstance(caps, list) or len(caps) > 32
                or any(not isinstance(c,str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}",c) for c in caps)
                or len(set(caps)) != len(caps)):
                raise Refused("capabilities")
            negotiated = policy.verify(key, hello)
            now = datetime.now(UTC)
            session.execute(update(peers).where(peers.c.tenant_id == tenant,
                peers.c.public_key == key).values(last_handshake_at=now,
                last_capabilities=sorted(caps),last_refusal=None))
            self.enqueue_event(session,tenant,key,sorted(caps),"accepted",now)
            return negotiated

    def request_lease(self, key, idempotency_key, body):
        from hypermesh_service.peer_lease_requests import record_request

        if key not in self.base.peers:
            raise Refused("lease.request")
        return record_request(self.inventory, self.plane["tenant_id"], key, idempotency_key, body)

    def status(self, key):
        if self.status_source is None:
            raise Refused("status")
        # Serialize grant/revocation and record each successful read in the same
        # owner transaction. The source has a bounded HTTP timeout.
        with self.inventory.transaction(self.plane["tenant_id"]) as (session, tenant):
            now = datetime.now(UTC)
            if not grant_is_live(session, tenant, key, "status.read", now):
                raise Refused("status")
            remaining()
            result = self.status_source(tenant, session)
            remaining()
            # Refuse a grant that expired during the upstream read.
            if session.scalar(select(grants.c.capability).where(grants.c.tenant_id == tenant,
                grants.c.public_key == key, grants.c.capability == "status.read",
                grants.c.expires_at > datetime.now(UTC))) is None:
                raise Refused("status")
            session.execute(text("UPDATE hypermesh_peers SET last_status_read_at=:now WHERE tenant_id=:tenant AND public_key=:key"),
                            {"now":datetime.now(UTC),"tenant":tenant,"key":key})
            return result


def load_settings(plane, config):
    if set(config) != {"schema_version","tenant_id","bind","port","cert_file","key_file","ca_file","peer_pins"}:
        raise ValueError("Invalid peer listener settings")
    if type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise ValueError("Unknown peer listener settings")
    if config["tenant_id"] != plane["tenant_id"] or config["peer_pins"] != sorted(p["public_key"] for p in plane["peers"]):
        raise ValueError("Peer listener binding differs")
    ipaddress.ip_address(config["bind"])
    if type(config["port"]) is not int or not 1024 <= config["port"] <= 65535:
        raise ValueError("Invalid peer port")
    for name in ("cert_file","key_file","ca_file"):
        if not Path(config[name]).is_absolute():
            raise ValueError("Expected absolute TLS file")
    return config


class Running:
    def __init__(self, listener):
        self.listener = listener
        self.thread = Thread(target=listener.serve_forever, daemon=True, name="plane-peer-listener")
        self.thread.start()

    def close(self):
        self.listener.shutdown()
        self.listener.server_close()
        self.thread.join(timeout=6)


def configured(inventory, *, listener_factory=Listener, start=Running):
    path = os.environ.get("HYPERMESH_PEER_LISTENER_FILE")
    if not path:
        return None
    if inventory is None:
        raise ValueError("Peer listener requires inventory")
    plane = json.loads(Path(os.environ["HYPERMESH_PEER_PLANE_FILE"]).read_text())
    Policy(plane)
    config = load_settings(plane, json.loads(Path(path).read_text()))
    context = tls(True, config["cert_file"], config["key_file"], config["ca_file"])
    from hypermesh_service.peer_status import configured_source
    policy = RuntimePolicy(plane, inventory, status_source=configured_source())
    return start(listener_factory((config["bind"],config["port"]), policy, context))
