"""Unit tests for the ingestor: the DB batch path and the Redis latest-price path."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import feed.ingestor as ingestor
from cache.redis_client import _price_mapping
from feed.ingestor import enqueue, flush_latest_prices, get_ticks_per_second
from feed.normalizer import Tick

T0 = datetime(2024, 1, 15, 14, 30, 0, tzinfo=timezone.utc)


def _make_tick(symbol: str = "AAPL", price: float = 182.50, ms: int = 0) -> Tick:
    """A tick stamped T0 + ms milliseconds."""
    return Tick(
        time=T0 + timedelta(milliseconds=ms),
        symbol=symbol,
        price=Decimal(str(price)),
        volume=100,
        bid=Decimal(str(price - 0.01)),
        ask=Decimal(str(price + 0.01)),
        source="trade",
    )


@pytest.fixture(autouse=True)
def clean_state():
    """Module-level state is shared, so reset it around every test."""
    def reset():
        ingestor._latest.clear()
        ingestor._last_written.clear()
        while not ingestor._queue.empty():
            ingestor._queue.get_nowait()
    reset()
    yield
    reset()


# ── enqueue: the only thing the WebSocket reader calls ────────────────────────

def test_enqueue_is_not_async():
    """The reader must never wait on a store, so enqueue can't be a coroutine."""
    assert not asyncio.iscoroutinefunction(enqueue)


def test_enqueue_sends_every_tick_to_db_queue():
    for i in range(3):
        enqueue(_make_tick(price=100 + i, ms=i))
    assert ingestor._queue.qsize() == 3


def test_enqueue_keeps_only_newest_tick_per_symbol():
    enqueue(_make_tick("AAPL", 182.00, ms=0))
    enqueue(_make_tick("AAPL", 183.00, ms=10))
    enqueue(_make_tick("MSFT", 415.00, ms=5))
    assert len(ingestor._latest) == 2
    assert ingestor._latest["AAPL"].price == Decimal("183.0")


def test_enqueue_ignores_older_tick_in_same_window():
    """A tick that arrives late but is stamped earlier must not replace a newer one."""
    enqueue(_make_tick("AAPL", 183.00, ms=20))
    enqueue(_make_tick("AAPL", 182.00, ms=10))  # arrives second, happened first
    assert ingestor._latest["AAPL"].price == Decimal("183.0")


def test_get_ticks_per_second_returns_float():
    result = get_ticks_per_second()
    assert isinstance(result, float)
    assert result >= 0.0


# ── flush_latest_prices: the Redis path ───────────────────────────────────────

async def test_flush_writes_all_symbols_in_one_call():
    for sym in ["AAPL", "GOOGL", "MSFT"]:
        enqueue(_make_tick(sym))
    mock_set = AsyncMock()
    with patch("feed.ingestor.set_latest_prices", mock_set):
        written = await flush_latest_prices()

    assert written == 3
    mock_set.assert_awaited_once()  # one round trip for all symbols
    rows = mock_set.await_args.args[0]
    assert {r["symbol"] for r in rows} == {"AAPL", "GOOGL", "MSFT"}
    assert ingestor._latest == {}  # window emptied


async def test_flush_with_nothing_pending_does_not_touch_redis():
    mock_set = AsyncMock()
    with patch("feed.ingestor.set_latest_prices", mock_set):
        assert await flush_latest_prices() == 0
    mock_set.assert_not_awaited()


async def test_flush_passes_tick_time_as_last_updated():
    enqueue(_make_tick("AAPL", ms=123))
    mock_set = AsyncMock()
    with patch("feed.ingestor.set_latest_prices", mock_set):
        await flush_latest_prices()
    assert mock_set.await_args.args[0][0]["last_updated"] == T0 + timedelta(milliseconds=123)


async def test_late_tick_after_a_write_is_skipped():
    """Redis holds the 20ms tick; a 10ms tick arriving afterwards must not overwrite it."""
    mock_set = AsyncMock()
    with patch("feed.ingestor.set_latest_prices", mock_set):
        enqueue(_make_tick("AAPL", 183.00, ms=20))
        await flush_latest_prices()
        enqueue(_make_tick("AAPL", 182.00, ms=10))  # late
        written = await flush_latest_prices()

    assert written == 0
    assert mock_set.await_count == 1


async def test_failed_write_keeps_ticks_for_next_attempt():
    enqueue(_make_tick("AAPL", 183.00, ms=20))
    with patch("feed.ingestor.set_latest_prices", AsyncMock(side_effect=ConnectionError("down"))):
        assert await flush_latest_prices() == 0  # does not raise
    assert ingestor._latest["AAPL"].price == Decimal("183.0")
    assert "AAPL" not in ingestor._last_written

    mock_set = AsyncMock()
    with patch("feed.ingestor.set_latest_prices", mock_set):
        assert await flush_latest_prices() == 1  # retried on the next window


async def test_tick_arriving_during_write_goes_to_next_window():
    """While the write is awaiting, the reader keeps calling enqueue."""
    async def slow_write(rows):
        enqueue(_make_tick("AAPL", 184.00, ms=30))  # arrives mid-write

    enqueue(_make_tick("AAPL", 183.00, ms=20))
    with patch("feed.ingestor.set_latest_prices", AsyncMock(side_effect=slow_write)):
        assert await flush_latest_prices() == 1

    assert ingestor._latest["AAPL"].price == Decimal("184.0")


async def test_newer_tick_wins_over_failed_retry():
    """If a write fails and a newer tick arrived meanwhile, keep the newer one."""
    async def fail_after_new_tick(rows):
        enqueue(_make_tick("AAPL", 184.00, ms=30))
        raise ConnectionError("down")

    enqueue(_make_tick("AAPL", 183.00, ms=20))
    with patch("feed.ingestor.set_latest_prices", AsyncMock(side_effect=fail_after_new_tick)):
        await flush_latest_prices()

    assert ingestor._latest["AAPL"].price == Decimal("184.0")


# ── run_ingestor: the DB path ─────────────────────────────────────────────────

async def test_flush_batch_empty_is_noop():
    """Flushing an empty batch should not hit the DB."""
    with patch("feed.ingestor.engine") as mock_engine:
        await ingestor._flush_batch([])
        mock_engine.begin.assert_not_called()


async def test_db_loop_writes_db_but_not_redis():
    """Redis moved to its own loop; the 500ms DB loop must not write it any more."""
    mock_flush = AsyncMock()
    mock_set = AsyncMock()
    enqueue(_make_tick())
    with (
        patch.object(ingestor.settings, "batch_flush_ms", 10),
        patch("feed.ingestor._flush_batch", mock_flush),
        patch("feed.ingestor.set_latest_prices", mock_set),
    ):
        task = asyncio.create_task(ingestor.run_ingestor())
        await asyncio.sleep(0.05)
        await ingestor.stop_ingestor()
        await asyncio.wait_for(task, timeout=1)

    mock_flush.assert_awaited()
    assert len(mock_flush.await_args_list[0].args[0]) == 1
    mock_set.assert_not_awaited()


# ── Redis client: what lands in the hash ──────────────────────────────────────

def test_price_mapping_uses_event_time_not_write_time():
    yesterday = datetime(2024, 1, 14, 21, 0, 0, tzinfo=timezone.utc)
    mapping = _price_mapping(182.5, None, None, 100, "trade", yesterday)
    assert mapping["last_updated"] == "2024-01-14T21:00:00+00:00"
    assert mapping["bid"] == ""


async def test_set_latest_prices_sends_one_pipeline():
    from cache import redis_client

    pipe = MagicMock()
    pipe.execute = AsyncMock()
    pipe_cm = MagicMock()
    pipe_cm.__aenter__ = AsyncMock(return_value=pipe)
    pipe_cm.__aexit__ = AsyncMock(return_value=False)
    fake_redis = MagicMock()
    fake_redis.pipeline.return_value = pipe_cm

    rows = [
        {"symbol": s, "price": 1.0, "bid": None, "ask": None, "volume": None,
         "source": "trade", "last_updated": T0}
        for s in ["AAPL", "MSFT"]
    ]
    with patch.object(redis_client, "get_redis", AsyncMock(return_value=fake_redis)):
        await redis_client.set_latest_prices(rows)

    fake_redis.pipeline.assert_called_once_with(transaction=False)
    assert pipe.hset.call_count == 2
    pipe.execute.assert_awaited_once()
