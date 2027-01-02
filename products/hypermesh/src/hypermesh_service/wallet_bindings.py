"""Global wallet bindings for subjects verified by User and Auth."""
import hashlib
import json
from uuid import UUID, uuid4

from eth_utils import is_hex_address, to_checksum_address
from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from hypermesh_service.data_credentials import USER_WALLET_READ, USER_WALLET_WRITE
from hypermesh_service.private_data import Subject, database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Bind(Subject):
    command_id: UUID | None = None
    email: str | None = Field(default=None, max_length=512)
    wallet_address: str


@router.post("/wallet-binding")
def lookup(body: Subject, request: Request):
    engine = database(request, USER_WALLET_READ)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            row = db.execute(text("""
                SELECT keycloak_sub, email, wallet_address, bound_at
                FROM user_wallet_bindings WHERE keycloak_sub=:subject
            """), {"subject": body.subject}).mappings().one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Wallet lookup unavailable") from None
    binding = None if row is None else dict(row, bound_at=row["bound_at"].isoformat())
    return result(subject=body.subject, binding=binding)


def store(db, payload):
    rejected = {"status": "rejected", "detail": "Wallet binding was rejected"}
    if not is_hex_address(payload["wallet_address"]):
        return rejected
    params = dict(payload, id=uuid4(), address=to_checksum_address(payload["wallet_address"]))
    try:
        with db.begin_nested():
            timestamp = db.execute(text("""
                INSERT INTO user_wallet_bindings(id,keycloak_sub,email,wallet_address,bound_at)
                VALUES (:id,:subject,:email,:address,clock_timestamp())
                ON CONFLICT (keycloak_sub) DO UPDATE SET
                    email=excluded.email, wallet_address=excluded.wallet_address,
                    bound_at=excluded.bound_at, updated_at=excluded.bound_at
                RETURNING bound_at
            """), params).scalar_one()
    except IntegrityError as error:
        if getattr(getattr(error.orig, "diag", None), "constraint_name", None) != "uq_user_wallet_bindings_address":
            raise
        return rejected
    return {"status": "applied", "bound_at": str(timestamp)}


def apply(db, body):
    payload = body.model_dump(exclude={"command_id"})
    # Match the digest and stored outcome format of User's existing commands.
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    command = body.command_id
    if command is None:
        return store(db, payload)
    # The reservation and its outcome commit together. A competing insert
    # waits for that transaction before reading the first committed decision.
    inserted = db.scalar(text("""
        INSERT INTO user_wallet_commands(id,payload_hash,result)
        VALUES (:id,:digest,'{}'::jsonb) ON CONFLICT (id) DO NOTHING RETURNING id
    """), dict(id=command, digest=digest))
    if inserted is None:
        old = db.execute(text("""
            SELECT payload_hash,result FROM user_wallet_commands WHERE id=:id
        """), {"id": command}).mappings().one()
        if old["payload_hash"] != digest:
            raise HTTPException(409, "Wallet command ID already has another payload")
        return old["result"]
    outcome = store(db, payload)
    db.execute(text("""
        UPDATE user_wallet_commands SET result=CAST(:outcome AS jsonb) WHERE id=:id
    """), dict(id=command, outcome=json.dumps(outcome)))
    return outcome


@router.post("/wallet-binding/bind")
def bind(body: Bind, request: Request):
    engine = database(request, USER_WALLET_WRITE)
    try:
        with engine.begin() as db:
            outcome = apply(db, body)
    except SQLAlchemyError:
        raise HTTPException(503, "Wallet binding unavailable") from None
    reply = dict(outcome, subject=body.subject, command_id=str(body.command_id) if body.command_id else None)
    if reply["status"] == "applied":
        reply["binding"] = dict(keycloak_sub=body.subject, email=body.email,
                                wallet_address=to_checksum_address(body.wallet_address),
                                bound_at=reply.pop("bound_at"))
    return result(**reply)
