"""Private peer listener and status contracts, without network or shared hosts."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import json
import base64

import pytest
from sqlalchemy import Column, String, Table, insert, select, delete
from test_peer_inventory import declaration, inventory
from hypermesh_service.peer_inventory import peers, grants, metadata
from hypermesh_service.peer_handshake import Refused
from hypermesh_service.peer_runtime import RuntimePolicy, load_settings, configured
from hypermesh_service.peer_status import Source, band, FIELDS, BANDS


def test_handshake_inventory_and_outbox_atomic(inventory):
    store, engine=inventory
    outbox=Table('test_outbox',metadata,Column('pin',String),extend_existing=True)
    outbox.create(engine)
    plane=declaration()
    store.seed(plane)
    key=plane['peers'][0]['public_key']
    def publish(db,tenant,pin,caps,outcome,now):
        db.execute(insert(outbox).values(pin=pin))
    runtime=RuntimePolicy(plane,store,enqueue_event=publish)
    assert runtime.verify(key,runtime.hello()) == ['peer.handshake']
    assert store.list(plane['tenant_id'])[0]['last_capabilities']==['peer.handshake']
    with engine.connect() as db: assert len(db.execute(select(outbox)).all())==1
    before=store.list(plane['tenant_id'])[0]['last_handshake_at']
    def failed(*args):
        publish(*args)
        raise RuntimeError('outbox failure')
    runtime.enqueue_event=failed
    with pytest.raises(RuntimeError): runtime.verify(key,runtime.hello())
    assert store.list(plane['tenant_id'])[0]['last_handshake_at']==before
    with engine.connect() as db: assert len(db.execute(select(outbox)).all())==1
    for message in [runtime.hello()|{'capabilities':[]},runtime.hello()|{'plane':plane['plane']|{'version':'0.1.0'}}]:
        with pytest.raises(Refused): runtime.verify(key,message)
    with pytest.raises(Refused): runtime.verify(base64.b64encode(b'y'*32).decode(),runtime.hello())


def test_status_requires_current_grant_and_records_read(inventory):
    store,engine=inventory
    plane=declaration()
    store.seed(plane)
    key=plane['peers'][0]['public_key']
    source=Mock(return_value=dict(alive=True,load_band='idle',ban_hash='sha256-v1:'+'a'*64,computed_at=datetime.now(UTC).isoformat()))
    runtime=RuntimePolicy(plane,store,status_source=source)
    with pytest.raises(Refused):runtime.status(key)
    source.assert_not_called()
    store.grant(plane['tenant_id'],key,'status.read',datetime.now(UTC)+timedelta(seconds=60),'operator')
    assert set(runtime.status(key))=={'alive','load_band','ban_hash','computed_at'}
    assert store.list(plane['tenant_id'])[0]['last_status_read_at'] is not None
    with pytest.raises(Refused):runtime.status(base64.b64encode(b'y'*32).decode())
    with engine.begin() as db:db.execute(delete(grants))
    with pytest.raises(Refused):runtime.status(key)
    assert source.call_count==1


def test_status_redaction_fresh_hash_and_bands():
    private='tenant-name prompt-text host-id lease-id'
    reply=Mock()
    reply.content=b'unit'
    reply.json.return_value={'ban_hash':'sha256-v1:'+'b'*64,'computed_at':datetime.now(UTC).isoformat()}
    request=Mock(return_value=reply)
    source=Source('https://user.invalid/api/v1/internal/operator-bans/digest','unit',request=request)
    session=Mock()
    session.scalar.side_effect=[1,4]
    result=source('tenant-id',session)
    assert set(result)=={'alive','load_band','ban_hash','computed_at'} and result['load_band']=='low'
    assert private not in json.dumps(result)
    for active in [-1,0,1,10,100,True,None]:
        for capacity in [-1,0,2,50,False,None]: assert band(active,capacity) in BANDS
    reply.json.return_value['computed_at']=(datetime.now(UTC)-timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError,match='Stale'):source('tenant-id',session)
    reply.raise_for_status.side_effect=RuntimeError('unavailable')
    with pytest.raises(RuntimeError):source('tenant-id',session)


def test_runtime_off_and_binding_refusal(monkeypatch):
    monkeypatch.delenv('HYPERMESH_PEER_LISTENER_FILE',raising=False)
    assert configured(None) is None
    monkeypatch.setenv('HYPERMESH_PEER_LISTENER_FILE','/missing')
    with pytest.raises(ValueError,match='inventory'):configured(None)
    plane=declaration()
    config=dict(schema_version=1,tenant_id=plane['tenant_id'],bind='127.0.0.1',port=8443,
                cert_file='/run/secrets/cert',key_file='/run/secrets/key',ca_file='/run/secrets/ca',
                peer_pins=[plane['peers'][0]['public_key']])
    assert load_settings(plane,config)==config
    with pytest.raises(ValueError):load_settings(plane,config|{'peer_pins':[]})


def test_user_hash_total_deadline_closes_trickling_stream():
    import asyncio
    import httpx
    from hypermesh_service.peer_status import _bounded_request
    class Slow(httpx.AsyncByteStream):
        closed=False
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b"x"
        async def aclose(self): self.closed=True
    stream=Slow()
    async def handler(request):
        assert request.headers["Accept-Encoding"]=="identity"
        return httpx.Response(200,stream=stream)
    async def check():
        with pytest.raises(TimeoutError):
            await _bounded_request("https://unit.invalid",deadline=0.03,
                client_factory=lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        assert stream.closed
    asyncio.run(check())


def test_user_hash_rejects_compression_before_read_and_bounds_raw_bytes():
    import asyncio
    import httpx
    from hypermesh_service.peer_status import _bounded_request
    class Bytes(httpx.AsyncByteStream):
        read=False
        async def __aiter__(self):
            self.read=True
            yield b"x"*2048
    async def check():
        for encoding in ("gzip","identity"):
            stream=Bytes()
            async def handler(request):
                return httpx.Response(200,headers={"Content-Encoding":encoding},stream=stream)
            with pytest.raises(ValueError,match="Compressed" if encoding=="gzip" else "Oversized"):
                await _bounded_request("https://unit.invalid",
                    client_factory=lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            assert stream.read == (encoding=="identity")
    asyncio.run(check())


def test_inbound_deadline_interrupts_trickling_parser_and_reclaims_slot():
    import socket
    import time
    from threading import Thread, BoundedSemaphore
    from hypermesh_service.peer_handshake import Listener
    local,remote=socket.socketpair()
    class TLS:
        def __getattr__(self,name): return getattr(local,name)
        def do_handshake(self): pass
    listener=Listener.__new__(Listener)
    listener.request_deadline=0.08
    listener.slots=BoundedSemaphore(1)
    listener.slots.acquire()
    listener.context=Mock()
    listener.context.wrap_socket.return_value=TLS()
    def parse(sock,address):
        with sock.makefile('rb') as stream: stream.readline()
    listener.finish_request=parse
    listener.shutdown_request=lambda sock:sock.close()
    listener.handle_error=Mock()
    worker=Thread(target=listener.process_request_thread,args=(local,('unit',0)))
    worker.start()
    started=time.monotonic()
    try:
        while worker.is_alive() and time.monotonic()-started < 1:
            try:remote.send(b'x')
            except OSError:break
            time.sleep(0.01)
        worker.join(timeout=1)
        assert not worker.is_alive()
        assert time.monotonic()-started < 0.8
        assert listener.slots.acquire(blocking=False)
        listener.context.wrap_socket.assert_called_once_with(local,server_side=True,do_handshake_on_connect=False)
    finally:
        remote.close()
        local.close()


def test_request_budget_refuses_busy_and_expired_database_work(inventory):
    from time import monotonic
    from hypermesh_service.peer_handshake import REQUEST_END
    store, _ = inventory
    plane = declaration()
    store.seed(plane)
    source = Mock()
    runtime = RuntimePolicy(plane, store, status_source=source)
    token = REQUEST_END.set(monotonic() + 1)
    try:
        # A concurrent peer is refused before acquiring another DB connection.
        with store.transaction(plane['tenant_id']):
            with pytest.raises(TimeoutError, match='busy'):
                runtime.status(plane['peers'][0]['public_key'])
        REQUEST_END.set(monotonic() - 1)
        with pytest.raises(TimeoutError, match='expired'):
            runtime.status(plane['peers'][0]['public_key'])
        source.assert_not_called()
        assert store.peer_admission.acquire(blocking=False)
        store.peer_admission.release()
    finally:
        REQUEST_END.reset(token)


def test_request_budget_uses_nonblocking_postgres_lock():
    from time import monotonic
    from hypermesh_service.peer_handshake import REQUEST_END
    from hypermesh_service.peer_inventory import Inventory
    from unittest.mock import MagicMock
    session = MagicMock()
    session.bind.dialect.name = 'postgresql'
    session.__enter__.return_value = session
    session.scalar.return_value = False
    factory = Mock(return_value=session)
    store = Inventory(factory)
    token = REQUEST_END.set(monotonic() + 1)
    try:
        with pytest.raises(TimeoutError, match='tenant busy'):
            with store.transaction(declaration()['tenant_id']):
                pytest.fail('Contended lock must refuse before source work')
        sql = str(session.scalar.call_args.args[0])
        assert 'pg_try_advisory_xact_lock' in sql
        assert 'statement_timeout' in str(session.execute.call_args_list[0].args[0])
    finally:
        REQUEST_END.reset(token)


def test_peer_lease_request_authority_replay_and_revoke(inventory):
    from uuid import uuid4
    from sqlalchemy import update
    from hypermesh_service.peer_handshake import RequestConflict
    from hypermesh_service.peer_inventory import lease_requests

    store, engine = inventory
    plane = declaration()
    store.seed(plane)
    tenant = plane["tenant_id"]
    pin = plane["peers"][0]["public_key"]
    other_pin = base64.b64encode(b"y" * 32).decode()
    key = str(uuid4())
    request = {"kind": "p2_loaded_model", "catalog_id": "model-q4", "reserved_hours": 1}
    policy = RuntimePolicy(plane, store)

    with pytest.raises(Refused):
        policy.request_lease(pin, key, request)
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    store.grant(tenant, pin, "lease.request", expiry, "operator")

    with pytest.raises(Refused):
        policy.request_lease(other_pin, key, request)
    with pytest.raises(Refused):
        RuntimePolicy(plane | {"peers": []}, store).request_lease(pin, key, request)
    for invalid in (
        request | {"renter_user_id": str(uuid4())},
        request | {"payment_currency": "unsupported"},
        request | {"class_id": "another-selector"},
        request | {"reserved_hours": True},
        request | {"catalog_id": " "},
    ):
        with pytest.raises(ValueError):
            policy.request_lease(pin, key, invalid)

    first = policy.request_lease(pin, key, request)
    assert set(first) == {"request_id", "status"}
    assert first["status"] == "pending"
    restarted = RuntimePolicy(plane, store)
    assert restarted.request_lease(pin, key, request) == first
    with pytest.raises(RequestConflict):
        restarted.request_lease(pin, key, request | {"reserved_hours": 2})

    with engine.begin() as db:
        db.execute(update(grants).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    with pytest.raises(Refused):
        restarted.request_lease(pin, str(uuid4()), request)
    store.grant(tenant, pin, "lease.request", expiry, "operator")
    with engine.begin() as db:
        db.execute(update(peers).values(state="disabled"))
    with pytest.raises(Refused):
        restarted.request_lease(pin, str(uuid4()), request)
    with engine.begin() as db:
        db.execute(update(peers).values(state="declared"))
    with store.transaction(tenant) as (session, scope):
        session.execute(delete(grants).where(grants.c.tenant_id == scope, grants.c.capability == "lease.request"))
    with pytest.raises(Refused):
        restarted.request_lease(pin, str(uuid4()), request)
    with engine.connect() as db:
        row = db.execute(select(lease_requests)).one()
        assert str(row.request_id) == first["request_id"]
        assert row.terms == request


def test_peer_lease_http_uses_tls_pin_and_returns_conflict(inventory, monkeypatch):
    from email.message import Message
    from io import BytesIO
    from uuid import uuid4
    from hypermesh_service import peer_handshake

    store, _ = inventory
    plane = declaration()
    store.seed(plane)
    tenant = plane["tenant_id"]
    pin = plane["peers"][0]["public_key"]
    store.grant(tenant, pin, "lease.request", datetime.now(UTC) + timedelta(minutes=5), "operator")
    policy = RuntimePolicy(plane, store)
    key = str(uuid4())
    certificate = b"fixture TLS peer certificate"
    extract = Mock(return_value=pin)
    monkeypatch.setattr(peer_handshake, "pin", extract)

    def submit(terms, supplied_key=key):
        handler = object.__new__(peer_handshake.Handler)
        handler.path = peer_handshake.LEASE_REQUEST_PATH
        handler.server = SimpleNamespace(policy=policy)
        handler.connection = SimpleNamespace(getpeercert=Mock(return_value=certificate))
        payload = json.dumps(terms).encode()
        handler.headers = Message()
        handler.headers["Content-Length"] = str(len(payload))
        if supplied_key is not None:
            handler.headers["Idempotency-Key"] = supplied_key
        handler.rfile = BytesIO(payload)
        handler.reply = Mock()
        handler.do_POST()
        handler.connection.getpeercert.assert_called_once_with(binary_form=True)
        extract.assert_called_with(certificate)
        return handler.reply.call_args.args

    terms = {"kind": "p1_hardware", "class_id": "agx-large", "reserved_hours": 1}
    first = submit(terms)
    assert first[0] == 202
    assert submit(terms) == first
    assert submit(terms | {"reserved_hours": 2}) == (409, {"reason": "idempotency_key"})
    assert submit(terms, None) == (400, {"reason": "idempotency_key"})
    extract.return_value = base64.b64encode(b"y" * 32).decode()
    assert submit(terms) == (403, {"reason": "lease.request"})
