"""Exercise the real TLS peer protocol on loopback, with disposable test certificates."""
import argparse
import base64
import copy
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Thread

from cryptography.hazmat.primitives import serialization
from hypermesh_service.peer_handshake import CAPABILITIES, Listener, Policy, Refused, connect, tls


def qualify(plane, peer_key):
    if plane["plane"]["environment"] != "test" or len(plane["peers"]) != 1:
        raise ValueError("Expected one synthetic TEST peer")
    peer, = plane["peers"]
    if peer["url"] != "https://synthetic-peer.invalid":
        raise ValueError("Expected reserved synthetic hostname")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def openssl(*args):
            subprocess.run(["openssl", *map(str, args)], cwd=root, check=True, capture_output=True)

        openssl("req", "-x509", "-newkey", "ed25519", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
                "-subj", "/CN=TEST peer fixture CA", "-days", "1", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        (root / "extensions").write_text("subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth,clientAuth\n")
        keys = {}
        for name in ("plane", "peer", "other"):
            key = peer_key if name == "peer" else root / (name + ".key")
            if name != "peer":
                openssl("genpkey", "-algorithm", "ed25519", "-out", key)
            openssl("req", "-new", "-key", key, "-out", name+".csr", "-subj", "/CN="+name)
            openssl("x509", "-req", "-in", name+".csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                    "-CAcreateserial", "-out", name+".pem", "-days", "1", "-extfile", "extensions")
            pub = serialization.load_pem_private_key(key.read_bytes(), None).public_key()
            raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            keys[name] = (key, base64.b64encode(raw).decode())
        if keys["peer"][1] != peer["public_key"]:
            raise ValueError("Synthetic peer key does not match the configured pin")

        def context(name, server=False):
            return tls(server, root/(name+".pem"), keys[name][0], root/"ca.pem")

        local = Policy(plane)
        remote_plane = copy.deepcopy(plane)
        remote_plane["peers"][0]["public_key"] = keys["plane"][1]
        remote = Policy(remote_plane)
        checks = []

        def refuse(label, reason, call):
            try:
                call()
            except Refused as exc:
                if str(exc) != reason:
                    raise
                checks.append(label)
            else:
                raise RuntimeError("Unexpected handshake acceptance: " + label)

        with Listener(("127.0.0.1", 0), remote, context("peer", True)) as listener:
            thread = Thread(target=listener.serve_forever)
            thread.start()
            try:
                dest = dict(peer, url=f"https://127.0.0.1:{listener.server_port}")
                if connect(local, dest, context("plane")) != sorted(CAPABILITIES):
                    raise RuntimeError("Missing negotiated capability")
                checks.append("mutual TLS with pinned requester and responder")
                refuse("unlisted requester signed by trusted CA", "peer_key",
                       lambda: connect(local, dest, context("other")))
                refuse("wrong responder pin", "peer_key", lambda: connect(
                    local, dict(dest, public_key=keys["other"][1]), context("plane")))
                for field, bad in [("network", "another"), ("overlay", "another"),
                                   ("tenant_id", "00000000-0000-4000-8000-000000000000"),
                                   ("environment", "production"), ("repository", "example/other"),
                                   ("version", "0.3.0"), ("protocol_version", 2), ("capabilities", ["other"])]:
                    hello = local.hello()
                    (hello if field in hello else hello["plane"])[field] = bad

                    class DifferentAdvertisement(Policy):
                        def hello(self):
                            return hello

                    refuse(field, field, lambda: connect(DifferentAdvertisement(plane), dest, context("plane")))
                checks.append("valid reconnect" if connect(local, dest, context("plane")) == sorted(CAPABILITIES) else "")
                if not checks[-1]:
                    raise RuntimeError("Reconnect failed")
            finally:
                listener.shutdown()
                thread.join()
        for stage, authorized in (("rotated", [dict(peer, public_key=keys["other"][1])]),
                                  ("removed", [])):
            policy = Policy(dict(remote_plane, peers=authorized))
            with Listener(("127.0.0.1", 0), policy, context("peer", True)) as listener:
                thread = Thread(target=listener.serve_forever)
                thread.start()
                try:
                    dest = dict(peer, url=f"https://127.0.0.1:{listener.server_port}")
                    refuse(stage + " policy rejects original key", "peer_key",
                           lambda: connect(local, dest, context("plane")))
                    if authorized:
                        if connect(local, dest, context("other")) != sorted(CAPABILITIES):
                            raise RuntimeError("Replacement key failed to negotiate")
                        checks.append("rotated policy accepts replacement key")
                    else:
                        refuse("removed policy rejects replacement key", "peer_key",
                               lambda: connect(local, dest, context("other")))
                finally:
                    listener.shutdown()
                    thread.join()
        return dict(tenant_id=plane["tenant_id"], overlay=plane["overlay"], public_key=peer["public_key"],
                    negotiated=sorted(CAPABILITIES), checks=checks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plane", required=True, type=Path)
    parser.add_argument("--peer-key", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(qualify(json.loads(args.plane.read_text()), args.peer_key.resolve()), indent=2))
