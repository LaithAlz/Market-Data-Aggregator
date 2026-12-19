"""
Redis client — stores latest price per ticker as a hash.

Key schema:
    price:{SYMBOL}  →  hash with fields: price, bid, ask, volume, last_updated, source
"""
import json
import logging
from datetime import datetime, timezone
from typing import Optional

import redis.asyncio as aioredis

from config import settings

logger = logging.getLogger(__name__)

_redis: Optional[aioredis.Redis] = None


async def get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=5,
            socket_keepalive=True,
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


def _price_key(symbol: str) -> str:
    return f"price:{symbol.upper()}"


def _price_mapping(
    price: float,
    bid: Optional[float],
    ask: Optional[float],
    volume: Optional[int],
    source: str,
    last_updated: Optional[datetime],
) -> dict[str, str]:
    """Build the Redis hash for one symbol.

    last_updated is the time of the market event (the tick's own timestamp),
    not the time of this write. A price fetched at startup from yesterday's
    close must not look like it changed a moment ago.
    """
    when = last_updated or datetime.now(tz=timezone.utc)
    return {
        "price": str(price),
        "bid": str(bid) if bid is not None else "",
        "ask": str(ask) if ask is not None else "",
        "volume": str(volume) if volume is not None else "",
        "last_updated": when.isoformat(),
        "source": source,
    }


async def set_latest_price(
    symbol: str,
    price: float,
    bid: Optional[float],
    ask: Optional[float],
    volume: Optional[int],
    source: str,
    last_updated: Optional[datetime] = None,
) -> None:
    """Write one symbol's latest price (used by the startup REST seed)."""
    r = await get_redis()
    mapping = _price_mapping(price, bid, ask, volume, source, last_updated)
    await r.hset(_price_key(symbol), mapping=mapping)


async def set_latest_prices(rows: list[dict]) -> None:
    """Write several symbols' latest prices in one round trip.

    Each row has the keys symbol, price, bid, ask, volume, source and
    last_updated. A pipeline sends every HSET together and reads every reply
    together, so 5 symbols cost one network round trip instead of 5.
    transaction=False because the writes are independent: there is nothing
    to roll back if one symbol's write fails.
    """
    if not rows:
        return
    r = await get_redis()
    async with r.pipeline(transaction=False) as pipe:
        for row in rows:
            pipe.hset(
                _price_key(row["symbol"]),
                mapping=_price_mapping(
                    row["price"],
                    row["bid"],
                    row["ask"],
                    row["volume"],
                    row["source"],
                    row["last_updated"],
                ),
            )
        await pipe.execute()


async def get_latest_price(symbol: str) -> Optional[dict]:
    r = await get_redis()
    data = await r.hgetall(_price_key(symbol))
    if not data:
        return None
    return {
        "symbol": symbol.upper(),
        "price": float(data["price"]) if data.get("price") else None,
        "bid": float(data["bid"]) if data.get("bid") else None,
        "ask": float(data["ask"]) if data.get("ask") else None,
        "volume": int(data["volume"]) if data.get("volume") else None,
        "last_updated": data.get("last_updated"),
        "source": data.get("source"),
    }


async def get_all_latest_prices(symbols: list[str]) -> dict[str, Optional[dict]]:
    r = await get_redis()
    results = {}
    # Use pipeline for batched reads
    async with r.pipeline(transaction=False) as pipe:
        for symbol in symbols:
            pipe.hgetall(_price_key(symbol))
        raw_list = await pipe.execute()

    for symbol, data in zip(symbols, raw_list):
        if data:
            results[symbol] = {
                "symbol": symbol.upper(),
                "price": float(data["price"]) if data.get("price") else None,
                "bid": float(data["bid"]) if data.get("bid") else None,
                "ask": float(data["ask"]) if data.get("ask") else None,
                "volume": int(data["volume"]) if data.get("volume") else None,
                "last_updated": data.get("last_updated"),
                "source": data.get("source"),
            }
        else:
            results[symbol] = None
    return results


async def ping_redis() -> bool:
    try:
        r = await get_redis()
        return await r.ping()
    except Exception as exc:
        logger.warning("Redis ping failed: %s", exc)
        return False
