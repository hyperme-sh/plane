from pathlib import Path
import base64
import runpy
import tomllib

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hypermesh_service.peer_handshake import VERSION


def test_peer_tls_handshake_and_refusals(tmp_path):
    project = Path(__file__).resolve().parents[1]
    assert VERSION == tomllib.loads((project / "pyproject.toml").read_text())["project"]["version"]
    runner = runpy.run_path(str(project / "tests/qualify_peer_handshake.py"))
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "key"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    pin = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    plane = dict(repository="hyperme-sh/plane", version=VERSION, protocol_version=1, environment="test")
    config = dict(plane=plane, network="hyperme.sh", overlay="hypermesh",
                  tenant_id="8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d",
                  peers=[dict(plane=plane, url="https://synthetic-peer.invalid", public_key=pin)])
    evidence = runner["qualify"](config, path)
    assert evidence["negotiated"] == ["peer.handshake"]
    assert "valid reconnect" in evidence["checks"]


def test_listener_bounds_workers_and_reclaims_slots():
    from concurrent.futures import Future
    from socket import socketpair
    from threading import Event, current_thread
    from unittest.mock import Mock
    from hypermesh_service.peer_handshake import Listener

    entered, release = Future(), Event()

    def wrap(sock, *, server_side, do_handshake_on_connect):
        assert do_handshake_on_connect is False
        entered.set_result(current_thread())
        release.wait(5)
        raise OSError("fixture transport closed")

    context = Mock()
    context.wrap_socket.side_effect = wrap
    with Listener(("127.0.0.1", 0), None, context, workers=1) as listener:
        first, remote = socketpair()
        second, extra = socketpair()
        with first, remote, second, extra:
            try:
                listener.process_request(first, ("local", 1))
                worker = entered.result(timeout=2)
                assert worker is not current_thread()
                listener.process_request(second, ("local", 2))
                assert second.fileno() == -1
                context.wrap_socket.assert_called_once()
            finally:
                release.set()
            worker.join(timeout=2)
            assert not worker.is_alive()
            assert listener.slots.acquire(blocking=False)
            listener.slots.release()
