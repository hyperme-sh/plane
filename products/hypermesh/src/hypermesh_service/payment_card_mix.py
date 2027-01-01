"""Anonymous fee inputs on the caller's billing transaction."""
from sqlalchemy import Connection, text


def card_mix(db: Connection, *, livemode: bool, platform: str | None) -> dict[str, int]:
    row = db.execute(text("""
        SELECT coalesce(sum(cards), 0), coalesce(sum(international), 0)
        FROM payment_card_country_counts
        WHERE livemode=:live AND platform=:platform
          AND settled_at >= now() - INTERVAL '90 days'
    """), {"live": livemode, "platform": platform or ""}).one()
    return {"cards": int(row[0]), "international": int(row[1])}


def count_settlement(db: Connection, *, livemode: bool, platform: str | None,
                     international: bool | None) -> None:
    """Only call for a newly settled card. Unknown issuer countries do not count."""
    if international is None:
        return
    db.execute(text("""
        INSERT INTO payment_card_country_counts (livemode, platform, settled_at, cards, international)
        VALUES (:live, :platform, date_trunc('second', statement_timestamp()), 1, :international)
        ON CONFLICT (livemode, platform, settled_at) DO UPDATE
        SET cards = payment_card_country_counts.cards + 1,
            international = payment_card_country_counts.international + EXCLUDED.international
    """), {"live": livemode, "platform": platform or "", "international": int(international)})
