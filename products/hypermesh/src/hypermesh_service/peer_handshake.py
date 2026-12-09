"""Version 1 plane discovery over mutually authenticated TLS. No resource grants."""
from contextvars import ContextVar
from time import monotonic
import argparse
import base64
import http.client
import json
from pathlib import Path
import re
import ssl
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore, Lock, Timer
from socket import SHUT_RDWR
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPOSITORY = "hyperme-sh/plane"
VERSION = "0.2.4"
PROTOCOL = 1
CAPABILITIES = frozenset({"peer.handshake"})
PATH = "/v1/peer/handshake"
LEASE_REQUEST_PATH = "/v1/peer/lease-requests"
MAX_BODY = 4096


class Refused(ValueError):
    pass


class RequestConflict(ValueError):
    pass


def line(version):
    if not isinstance(version, str) or not re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version):
        raise Refused("version")
    major, minor, _ = map(int, version.split("."))
    return [major, minor] if major == 0 else [major]


def pin(certificate):
    key = x509.load_der_x509_certificate(certificate).public_key()
    if not isinstance(key, Ed25519PublicKey):
        raise Refused("peer_key")
    return base64.b64encode(key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()


class Policy:
    def __init__(self, plane):
        self.plane = plane
        self.peers = {p["public_key"]: p for p in plane["peers"]}
        if len(self.peers) != len(plane["peers"]):
            raise ValueError("Duplicate peer key")
        for peer in self.peers.values():
            if len(base64.b64decode(peer["public_key"], validate=True)) != 32:
                raise ValueError("Invalid Ed25519 public key")
        if not plane["network"] or not plane["overlay"] or not plane["plane"]["environment"]:
            raise ValueError("Incomplete plane binding")
        UUID(plane["tenant_id"])
        self.check_plane(plane["plane"])
        for peer in self.peers.values():
            self.check_plane(peer["plane"])

    def check_plane(self, remote):
        for key, expected in [("environment", self.plane["plane"]["environment"]), ("repository", REPOSITORY),
                              ("protocol_version", PROTOCOL)]:
            if type(remote.get(key)) is not type(expected) or remote[key] != expected:
                raise Refused(key)
        if line(remote.get("version")) != line(VERSION):
            raise Refused("version")

    def hello(self):
        return {k: self.plane[k] for k in ("network", "overlay", "tenant_id")} | {
            "plane": dict(environment=self.plane["plane"]["environment"], repository=REPOSITORY,
                          protocol_version=PROTOCOL, version=VERSION), "capabilities": sorted(CAPABILITIES)}

    def verify(self, peer_key, hello):
        if peer_key not in self.peers:
            raise Refused("peer_key")
        if not isinstance(hello, dict) or not isinstance(hello.get("plane"), dict):
            raise Refused("message")
        for key in ("network", "overlay", "tenant_id"):
            if hello.get(key) != self.plane[key]:
                raise Refused(key)
        self.check_plane(hello["plane"])
        caps = hello.get("capabilities")
        if not isinstance(caps, list) or any(not isinstance(c, str) for c in caps) or "peer.handshake" not in caps:
            raise Refused("capabilities")
        return sorted(CAPABILITIES.intersection(caps))


def tls(server, cert, key, ca):
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH, cafile=ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(cert, key)
    return context


REQUEST_END = ContextVar("peer_request_end", default=None)


def remaining():
    end = REQUEST_END.get()
    budget = 5 if end is None else end - monotonic()
    if budget <= 0:
        raise TimeoutError("Peer request expired")
    return budget


class Listener(ThreadingMixIn, HTTPServer):
    daemon_threads = False

    def __init__(self, address, policy, context, *, workers=16, request_deadline=5):
        if workers < 1:
            raise ValueError("Expected a positive peer worker limit")
        if not 0 < request_deadline <= 30:
            raise ValueError("Expected bounded peer request deadline")
        self.request_deadline = request_deadline
        self.slots = BoundedSemaphore(workers)
        self.policy, self.context = policy, context
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        watched, guard = [request], Lock()
        budget_token = REQUEST_END.set(monotonic() + self.request_deadline)

        def expire():
            # shutdown interrupts buffered reads even when makefile retains an FD.
            with guard:
                try:
                    watched[0].shutdown(SHUT_RDWR)
                except OSError:
                    pass
                watched[0].close()

        deadline = Timer(self.request_deadline, expire)
        deadline.daemon = True
        deadline.start()
        try:
            request.settimeout(self.request_deadline)
            # Publish the TLS socket before any network handshake can block.
            with guard:
                request = self.context.wrap_socket(request, server_side=True,
                                                   do_handshake_on_connect=False)
                watched[0] = request
            request.do_handshake()
            self.finish_request(request, client_address)
        except OSError:
            pass
        except Exception:
            self.handle_error(request, client_address)
        finally:
            deadline.cancel()
            REQUEST_END.reset(budget_token)
            with guard:
                self.shutdown_request(request)
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
            raise Refused("message")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise Refused("message")
        return json.loads(raw)

    def post_lease_request(self):
        try:
            key = pin(self.connection.getpeercert(binary_form=True))
            keys = self.headers.get_all("Idempotency-Key", [])
            if len(keys) != 1:
                return self.reply(400, {"reason": "idempotency_key"})
            try:
                body = self.read_body()
            except Refused:
                return self.reply(400, {"reason": "message"})
            result = self.server.policy.request_lease(key, keys[0], body)
        except RequestConflict:
            return self.reply(409, {"reason": "idempotency_key"})
        except Refused:
            return self.reply(403, {"reason": "lease.request"})
        except (ValueError, RecursionError):
            return self.reply(400, {"reason": "message"})
        except Exception:
            return self.reply(503, {"reason": "unavailable"})
        return self.reply(202, result)

    def do_POST(self):
        if self.path == LEASE_REQUEST_PATH and hasattr(self.server.policy, "request_lease"):
            return self.post_lease_request()
        if self.path != PATH:
            return self.reply(404, {})
        try:
            key = pin(self.connection.getpeercert(binary_form=True))
            caps = self.server.policy.verify(key, self.read_body())
            return self.reply(200, self.server.policy.hello() | {"capabilities": caps})
        except Refused as exc:
            if hasattr(self.server.policy, "refused"):
                self.server.policy.refused(locals().get("key"), str(exc))
            return self.reply(403, {"reason": str(exc)})
        except (ValueError, RecursionError):
            if hasattr(self.server.policy, "refused"):
                self.server.policy.refused(locals().get("key"), "message")
            return self.reply(400, {"reason": "message"})

    def do_GET(self):
        if self.path != "/v1/peer/status" or not hasattr(self.server.policy, "status"):
            return self.reply(404, {})
        try:
            key = pin(self.connection.getpeercert(binary_form=True))
            return self.reply(200, self.server.policy.status(key))
        except Refused:
            return self.reply(403, {"reason": "status"})
        except Exception:
            return self.reply(503, {"reason": "unavailable"})


def connect(policy, peer, context):
    url = urlsplit(peer["url"])
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
        raise ValueError("Expected peer HTTPS origin")
    client = http.client.HTTPSConnection(url.hostname, url.port or 443, context=context, timeout=5)
    try:
        client.connect()
        key = pin(client.sock.getpeercert(binary_form=True))
        if key != peer["public_key"]:
            raise Refused("peer_key")
        client.request("POST", PATH, json.dumps(policy.hello()), {"Content-Type": "application/json"})
        response = client.getresponse()
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise Refused("message")
        message = json.loads(raw)
        if response.status != 200:
            raise Refused(message.get("reason", "handshake"))
        return policy.verify(key, message)
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["listen", "connect"])
    for arg in ("plane", "cert", "key", "ca"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    policy = Policy(json.loads(Path(args.plane).read_text()))
    context = tls(args.mode == "listen", args.cert, args.key, args.ca)
    if args.mode == "listen":
        with Listener((args.bind, args.port), policy, context) as listener:
            listener.serve_forever()
    else:
        for peer in policy.peers.values():
            print(json.dumps({"peer": peer["public_key"], "capabilities": connect(policy, peer, context)}))
