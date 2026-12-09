"""SociACL wire helpers for Squad delegations and SEA P-384 signatures."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.ec import ECDSA, EllipticCurvePublicNumbers, SECP384R1
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.exceptions import InvalidSignature

AGENT_DELEGATION_DOMAIN = 'sociacl-agent-delegation-v1'
SEA_PUB_RE = re.compile(r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
DELEGATION_ID_RE = re.compile(r'^[0-9a-f]{64}$')


def lp_encode(fields: list[str]) -> bytes:
    parts = [field.encode('utf-8') for field in fields]
    size = sum(4 + len(part) for part in parts)
    out = bytearray(size)
    view = memoryview(out)
    offset = 0
    for part in parts:
        out[offset:offset + 4] = len(part).to_bytes(4, 'little')
        offset += 4
        out[offset:offset + len(part)] = part
        offset += len(part)
    return bytes(out)


def _b64url_decode(value: str) -> bytes:
    pad = '=' * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def _pubkey_coordinates(pubkey: str) -> tuple[bytes, bytes]:
    if not SEA_PUB_RE.fullmatch(pubkey):
        raise ValueError('bad pubkey')
    x, y = pubkey.split('.', 1)
    return _b64url_decode(x), _b64url_decode(y)


def verify_sea_signature(pubkey: str, signature: str, message: bytes) -> bool:
    try:
        x, y = _pubkey_coordinates(pubkey)
        numbers = EllipticCurvePublicNumbers(int.from_bytes(x, 'big'), int.from_bytes(y, 'big'), SECP384R1())
        key = numbers.public_key()
        if not isinstance(signature, str) or not re.fullmatch(r"[A-Za-z0-9_-]{128}", signature):
            return False
        sig = _b64url_decode(signature)
        if len(sig) != 96:
            return False
        der = encode_dss_signature(int.from_bytes(sig[:48], 'big'), int.from_bytes(sig[48:], 'big'))
        key.verify(der, message, ECDSA(hashes.SHA384()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def agent_delegation_bytes(record: dict) -> bytes:
    scopes = record['scopes']
    return lp_encode([
        AGENT_DELEGATION_DOMAIN,
        str(record['v']),
        record['principal'],
        record['agent'],
        record['audience'],
        str(len(scopes)),
        *scopes,
        record['nonce'],
        str(record['issuedAt']),
        str(record['expiresAt']),
    ])


def delegation_id(record: dict) -> str:
    return hashlib.sha256(agent_delegation_bytes(record)).hexdigest()


def enrollment_nonce_prefix(forum_id: str) -> str:
    payload = json.dumps(['s3rch-squad-enrollment-v1', forum_id], separators=(',', ':'))
    return hashlib.sha256(payload.encode('ascii')).hexdigest()[:48]


def account_link_signing_bytes(*, iss: str, aud: str, jti: str, nonce: str, exp: int,
                               tenant_id: str, owner_sub: str, owner_id: str, sea_pubkey: str) -> bytes:
    return lp_encode([
        'squad-plane-account-link-v1',
        iss, aud, jti, nonce, str(exp), tenant_id, owner_sub, owner_id, sea_pubkey,
    ])


def bot_binding_signing_bytes(*, tenant_id: str, forum_id: str, bot_id: str,
                              owner_sea_pubkey: str, agent_pubkey: str, issued_at: int) -> bytes:
    return lp_encode([
        'squad-plane-bot-binding-v1',
        tenant_id, forum_id, bot_id, owner_sea_pubkey, agent_pubkey, str(issued_at),
    ])


def publication_signing_bytes(*, tenant_id: str, bot_id: str, forum_id: str,
                              task_id: str, assignment_id: str, session_id: str,
                              delivery_id: str, delegation_id: str, principal: str,
                              artifact_kind: str, digest: str) -> bytes:
    return lp_encode([
        'squad-plane-artifact-publication-v1', tenant_id, bot_id, forum_id, task_id,
        assignment_id, session_id, delivery_id, delegation_id, principal, artifact_kind, digest,
    ])


@dataclass(frozen=True)
class ParsedDelegation:
    record: dict
    delegation_id: str
