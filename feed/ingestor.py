"""
Ingestor: takes ticks from the WebSocket reader and writes them to two stores,
on two different schedules.

    ws_client._consume ──► enqueue(tick)
                              ├─► _queue  (every tick)      ──► run_ingestor:     TimescaleDB every 500ms
                              └─► _latest (newest per symbol) ──► run_redis_writer: Redis every 50ms

Why two paths:
  - TimescaleDB keeps history, so it needs every tick. Batching 500ms of ticks
    into one INSERT turns hundreds of round trips and commits into one.
  - Redis only answers "what is the price now?", so it needs only the newest
    tick per symbol. Older ticks would be overwritten anyway, so a dict keyed
    by symbol replaces them in memory and never holds more than one entry per
    symbol, however busy the market is.

enqueue() never awaits anything. The WebSocket reader calls it for every
message, so it must not wait on Redis or Postgres: if either is slow, ticks
pile up here instead of in Alpaca's buffer.
"""
import asyncio
import logging
import time
from datetime import datetime
from typing import Optional

from sqlalchemy.dialects.postgresql import insert

from cache.redis_client import set_latest_prices
from config import settings
from db.models import Tick as TickModel
from db.session import engine
from feed.normalizer import Tick

logger = logging.getLogger(__name__)

# ── Metrics ───────────────────────────────────────────────────────────────────

_ticks_ingested_total: int = 0
_ticks_this_window: int = 0
_ticks_per_second: float = 0.0
_window_start: float = time.monotonic()
_last_ingestion_time: dict[str, datetime] = {}

# ── Path 1: every tick, for TimescaleDB ───────────────────────────────────────

_queue: asyncio.Queue[Tick] = asyncio.Queue(maxsize=50_000)
_running: bool = False

# ── Path 2: newest tick per symbol, for Redis ─────────────────────────────────

# Ticks waiting for the next Redis write, one per symbol. A newer tick for the
# same symbol replaces the older one.
_latest: dict[str, Tick] = {}

# Event time of the tick last written to Redis, per symbol. Ticks can arrive
# late (a quote stamped 10:00:00.010 can land after a trade stamped .020), and
# one that arrives just after a write would otherwise overwrite a newer price.
_last_written: dict[str, datetime] = {}

_redis_running: bool = False


def _record_latest(tick: Tick) -> None:
    """Keep the tick if it is the newest seen for its symbol in this window."""
    current = _latest.get(tick.symbol)
    if current is None or tick.time >= current.time:
        _latest[tick.symbol] = tick


def enqueue(tick: Tick) -> None:
    """Hand one tick to both paths. Never awaits, so the reader never waits."""
    # Redis path first: even if the DB queue is full, the latest price is
    # still worth showing.
    _record_latest(tick)
    try:
        _queue.put_nowait(tick)
    except asyncio.QueueFull:
        # Backpressure: the DB has fallen far behind. Dropping protects memory.
        logger.warning("Ingestor queue full, dropping tick for %s", tick.symbol)


# ── Metrics accessors ─────────────────────────────────────────────────────────

def get_ticks_per_second() -> float:
    return round(_ticks_per_second, 1)


def get_last_ingestion_time(symbol: str) -> Optional[datetime]:
    return _last_ingestion_time.get(symbol)


def get_total_ticks() -> int:
    return _ticks_ingested_total


# ── Path 1: TimescaleDB batch loop ────────────────────────────────────────────

async def _flush_batch(ticks: list[Tick]) -> None:
    """Bulk-insert a list of ticks into TimescaleDB."""
    if not ticks:
        return

    rows = [
        {
            "time": tick.time,
            "symbol": tick.symbol,
            "price": tick.price,
            "volume": tick.volume,
            "bid": tick.bid,
            "ask": tick.ask,
            "source": tick.source,
        }
        for tick in ticks
    ]

    async with engine.begin() as conn:
        # ON CONFLICT DO NOTHING: duplicate (time, symbol) pairs are discarded
        stmt = insert(TickModel).values(rows).on_conflict_do_nothing()
        await conn.execute(stmt)


async def run_ingestor() -> None:
    """
    Every BATCH_FLUSH_MS, drain the queue and write it to TimescaleDB in one
    INSERT. Redis is no longer written here: run_redis_writer does that on
    its own, faster schedule. Runs until _running is set to False.
    """
    global _running, _ticks_ingested_total, _ticks_this_window
    global _ticks_per_second, _window_start

    _running = True
    flush_interval = settings.batch_flush_ms / 1000.0
    logger.info("Ingestor started (flush interval: %dms)", settings.batch_flush_ms)

    while _running:
        await asyncio.sleep(flush_interval)

        batch: list[Tick] = []
        while not _queue.empty():
            try:
                batch.append(_queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        if not batch:
            continue

        try:
            await _flush_batch(batch)

            # Update metrics
            now = time.monotonic()
            elapsed = now - _window_start
            _ticks_ingested_total += len(batch)
            _ticks_this_window += len(batch)

            if elapsed >= 1.0:
                _ticks_per_second = _ticks_this_window / elapsed
                _ticks_this_window = 0
                _window_start = now

            for tick in batch:
                _last_ingestion_time[tick.symbol] = tick.time

            logger.debug("Flushed %d ticks to DB", len(batch))

        except Exception as exc:
            logger.error("Ingestor flush error: %s", exc, exc_info=True)


# ── Path 2: Redis writer loop ─────────────────────────────────────────────────

async def flush_latest_prices() -> int:
    """
    Write the newest tick per symbol to Redis in one pipelined round trip.
    Returns how many symbols were written. Never raises: a Redis failure is
    logged and the ticks are kept for the next attempt.
    """
    global _latest
    if not _latest:
        return 0

    # Take this window's ticks and start a fresh dict. Ticks that arrive while
    # the write below is awaiting go into the fresh dict, not this one.
    pending, _latest = _latest, {}

    # Skip anything older than what Redis already holds (a late tick).
    fresh = [
        tick
        for tick in pending.values()
        if tick.symbol not in _last_written or tick.time >= _last_written[tick.symbol]
    ]
    if not fresh:
        return 0

    try:
        await set_latest_prices([
            {
                "symbol": tick.symbol,
                "price": float(tick.price),
                "bid": float(tick.bid) if tick.bid is not None else None,
                "ask": float(tick.ask) if tick.ask is not None else None,
                "volume": tick.volume,
                "source": tick.source,
                "last_updated": tick.time,
            }
            for tick in fresh
        ])
    except Exception as exc:
        # Put the ticks back for the next attempt, unless a newer tick for the
        # same symbol arrived in the meantime (then that one wins).
        for tick in fresh:
            _record_latest(tick)
        logger.warning("Redis write failed, will retry: %s", exc)
        return 0

    for tick in fresh:
        _last_written[tick.symbol] = tick.time
    return len(fresh)


async def run_redis_writer() -> None:
    """Every REDIS_FLUSH_MS, write the newest price per symbol to Redis."""
    global _redis_running
    _redis_running = True
    interval = settings.redis_flush_ms / 1000.0
    logger.info("Redis writer started (flush interval: %dms)", settings.redis_flush_ms)

    while _redis_running:
        await asyncio.sleep(interval)
        await flush_latest_prices()


async def stop_ingestor() -> None:
    global _running, _redis_running
    _running = False
    _redis_running = False
    logger.info("Ingestor stopped")
