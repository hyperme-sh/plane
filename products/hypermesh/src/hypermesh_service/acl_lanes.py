"""Bounded ciphertext transport. A message is not a contact grant."""
import base64
from contextlib import contextmanager
from hashlib import sha256
from typing import Literal, NamedTuple

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import ACL_LANES
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/acl/lanes", include_in_schema=False)


class Limits(NamedTuple):
    minimum: int
    maximum: int
    global_bytes: int
    per_minute: int
    lock: int


LIMITS = {
    "first-contact": Limits(94, 8192, 32 * 1024 * 1024, 10, 73622570),
    "contact-lanes": Limits(32, 65536, 64 * 1024 * 1024, 30, 73622571),
}


class Lane(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Literal["first-contact", "contact-lanes"]
    lane_id: str = Field(pattern=r"^[0-9a-f]{64}$")


class Append(Lane):
    ciphertext: str = Field(max_length=87384)


@contextmanager
def transaction(request):
    engine = database(request, ACL_LANES)
    try:
        with engine.begin() as db:
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Lane storage unavailable") from None


def check_capacity(totals, size, limits):
    if (totals["total"] >= 4096 or totals["bytes"] + size > limits.global_bytes
            or totals["lane_total"] >= 128 or totals["lane_bytes"] + size > 1024 * 1024
            or totals["recent"] >= limits.per_minute):
        raise HTTPException(429, "Lane storage limit reached", headers={"Retry-After": "60"})


@router.post("/append")
def append(body: Append, request: Request):
    limits = LIMITS[body.channel]
    with transaction(request) as db:
        try:
            data = base64.b64decode(body.ciphertext, validate=True)
        except ValueError:
            raise HTTPException(400, "Invalid ciphertext") from None
        if (not limits.minimum <= len(data) <= limits.maximum
                or base64.b64encode(data).decode("ascii") != body.ciphertext):
            raise HTTPException(400, "Invalid ciphertext")
        digest = sha256(data).hexdigest()
        # The quota spans every lane within one channel. Obtain a new
        # statement snapshot after waiting for the preceding writer.
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": limits.lock})
        params = dict(channel=body.channel, lane=body.lane_id, digest=digest,
                      now=db.scalar(text("SELECT clock_timestamp()")))
        db.execute(text("DELETE FROM sociacl_lane_messages WHERE channel=:channel AND expires_at<=:now"), params)
        exists = db.scalar(text("""
            SELECT true FROM sociacl_lane_messages
            WHERE channel=:channel AND lane_id=:lane AND message_id=:digest
        """), params)
        if not exists:
            totals = db.execute(text("""
                SELECT count(*) AS total, coalesce(sum(byte_size),0) AS bytes,
                    count(*) FILTER (WHERE lane_id=:lane) AS lane_total,
                    coalesce(sum(byte_size) FILTER (WHERE lane_id=:lane),0) AS lane_bytes,
                    count(*) FILTER (WHERE lane_id=:lane AND created_at>:now - interval '1 minute') AS recent
                FROM sociacl_lane_messages WHERE channel=:channel
            """), params).mappings().one()
            check_capacity(totals, len(data), limits)
            db.execute(text("""
                INSERT INTO sociacl_lane_messages(channel,lane_id,message_id,ciphertext,created_at,expires_at)
                VALUES (:channel,:lane,:digest,:data,:now,:now + interval '7 days')
            """), dict(params, data=data))
    return result(channel=body.channel, lane_id=body.lane_id, id=digest)


@router.post("/read")
def read(body: Lane, request: Request):
    with transaction(request) as db:
        rows = db.execute(text("""
            SELECT message_id,ciphertext FROM sociacl_lane_messages
            WHERE channel=:channel AND lane_id=:lane_id AND expires_at>statement_timestamp()
            ORDER BY created_at,message_id LIMIT 128
        """), body.model_dump()).mappings().all()
    messages = [{"id": row["message_id"], "ciphertext": base64.b64encode(row["ciphertext"]).decode("ascii")}
                for row in rows]
    return result(channel=body.channel, lane_id=body.lane_id, messages=messages)
