"""Durable Squad SEA-to-Hypermesh account links."""
from __future__ import annotations

import os
import secrets
import re
from urllib.parse import urlsplit
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from hypermesh_service.squad_sociacl import account_link_signing_bytes, verify_sea_signature

LINK_AUDIENCE = 'squad-plane-account-link-v1'
LINK_PURPOSE = 'squad-account-link'


def _issuer() -> str:
    value = os.environ.get('SQUAD_ACCOUNT_LINK_ISSUER', '').rstrip('/')
    try:
        parsed = urlsplit(value)
        if (not parsed.hostname or parsed.scheme != 'https' or parsed.username is not None
                or value != 'https://' + parsed.netloc or any(c.isspace() for c in value)
                or parsed.port == 0 or value.endswith(':') or chr(92) in value):
            raise ValueError
    except ValueError:
        raise HTTPException(503, 'Missing or invalid SQUAD_ACCOUNT_LINK_ISSUER') from None
    return value


def _signing_key():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    seed = os.environ.get('SQUAD_ACCOUNT_LINK_SEED', '')
    if not re.fullmatch('[0-9a-f]{64}', seed):
        raise HTTPException(503, 'Missing or invalid SQUAD_ACCOUNT_LINK_SEED')
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed))


async def issue_challenge(session: AsyncSession, *, tenant_id: str, owner_sub: str, owner_id: str) -> dict:
    now = int(time.time())
    exp = now + 300
    jti = str(uuid4())
    nonce = secrets.token_hex(32)
    iss = _issuer()
    payload = {
        'iss': iss,
        'aud': LINK_AUDIENCE,
        'jti': jti,
        'nonce': nonce,
        'exp': exp,
        'tenant_id': tenant_id,
        'owner_sub': owner_sub,
        'owner_id': owner_id,
        'purpose': LINK_PURPOSE,
    }
    token = jwt.encode(payload, _signing_key(), algorithm='EdDSA')
    await session.execute(
        text('''INSERT INTO squad_account_link_challenges
            (tenant_id, jti, expires_at) VALUES (:tenant, :jti, :expires)'''),
        {'tenant': tenant_id, 'jti': jti, 'expires': datetime.fromtimestamp(exp, UTC)},
    )
    return {'version': 1, 'challenge': token, 'expires_at': exp}


def _decode_challenge(token: str) -> dict:
    try:
        claims = jwt.decode(
            token,
            _signing_key().public_key(),
            algorithms=['EdDSA'],
            audience=LINK_AUDIENCE,
            issuer=_issuer(),
            options={'require': ['exp', 'jti', 'nonce', 'tenant_id', 'owner_sub', 'owner_id', 'purpose']},
        )
    except jwt.PyJWTError:
        raise HTTPException(400, 'Account-link challenge differs') from None
    if claims.get('purpose') != LINK_PURPOSE:
        raise HTTPException(400, 'Account-link challenge differs')
    return claims


async def submit_link(session: AsyncSession, *, tenant_id: str, owner_sub: str, owner_id: str,
                      challenge_token: str, sea_pubkey: str, signature: str, signer: str | None = None) -> dict:
    claims = _decode_challenge(challenge_token)
    if claims['tenant_id'] != tenant_id or claims['owner_sub'] != owner_sub or claims['owner_id'] != owner_id:
        raise HTTPException(403, 'Account-link challenge binding differs')
    signing_bytes = account_link_signing_bytes(
        iss=claims['iss'], aud=claims['aud'], jti=claims['jti'], nonce=claims['nonce'],
        exp=int(claims['exp']), tenant_id=claims['tenant_id'], owner_sub=claims['owner_sub'],
        owner_id=claims['owner_id'], sea_pubkey=sea_pubkey,
    )
    if not verify_sea_signature(signer or sea_pubkey, signature, signing_bytes):
        raise HTTPException(403, 'Account-link signature differs')
    consumed = await session.execute(
        text('''UPDATE squad_account_link_challenges SET consumed_at = now()
            WHERE tenant_id = :tenant AND jti = :jti AND consumed_at IS NULL
            AND expires_at > now() RETURNING jti'''),
        {'tenant': tenant_id, 'jti': claims['jti']},
    )
    if consumed.scalar_one_or_none() is None:
        raise HTTPException(409, 'Account-link challenge unavailable')
    conflict = await session.scalar(
        text('''SELECT 1 FROM squad_account_links
            WHERE tenant_id = :tenant AND revoked_at IS NULL
            AND (sea_pubkey = :sea OR owner_id = :owner) LIMIT 1'''),
        {'tenant': tenant_id, 'sea': sea_pubkey, 'owner': owner_id},
    )
    if conflict is not None:
        raise HTTPException(409, 'Account link already exists')
    link_id = str(uuid4())
    await session.execute(
        text('''INSERT INTO squad_account_links
            (tenant_id, link_id, sea_pubkey, owner_id, owner_sub, linked_at)
            VALUES (:tenant, :link, :sea, :owner, :sub, now())'''),
        {'tenant': tenant_id, 'link': link_id, 'sea': sea_pubkey, 'owner': owner_id, 'sub': owner_sub},
    )
    return {'version': 1, 'link_id': link_id}


async def active_link_for_sea(
    session: AsyncSession, tenant_id: str, sea_pubkey: str, *, lock: bool = False,
) -> dict | None:
    query = (
        'SELECT link_id, sea_pubkey, owner_id, owner_sub, linked_at, revoked_at '
        'FROM squad_account_links '
        'WHERE tenant_id = :tenant AND sea_pubkey = :sea ORDER BY linked_at DESC LIMIT 1'
    )
    if lock:
        query += ' FOR UPDATE'
    row = (await session.execute(
        text(query), {'tenant': tenant_id, 'sea': sea_pubkey},
    )).mappings().first()
    return dict(row) if row else None


async def list_links(session: AsyncSession, tenant_id: str, owner_id: str, *, include_revoked: bool) -> list:
    query = '''SELECT link_id, sea_pubkey, linked_at, revoked_at FROM squad_account_links
               WHERE tenant_id = :tenant AND owner_id = :owner'''
    if not include_revoked:
        query += ' AND revoked_at IS NULL'
    query += ' ORDER BY linked_at DESC'
    rows = (await session.execute(text(query), {'tenant': tenant_id, 'owner': owner_id})).mappings().all()
    return [dict(row) for row in rows]


async def revoke_link(session: AsyncSession, tenant_id: str, owner_id: str, link_id: str) -> None:
    updated = await session.execute(
        text('''UPDATE squad_account_links SET revoked_at = clock_timestamp()
            WHERE tenant_id = :tenant AND link_id = :link AND owner_id = :owner AND revoked_at IS NULL
            RETURNING link_id'''),
        {'tenant': tenant_id, 'link': link_id, 'owner': owner_id},
    )
    if updated.scalar_one_or_none() is None:
        raise HTTPException(404, 'Account link unavailable')