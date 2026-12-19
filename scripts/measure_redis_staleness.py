"""
Live check against a real Redis: how long from enqueue(tick) until a separate
reader sees that tick (or a newer one for the same symbol)?

Runs the real ingestor code (enqueue, run_redis_writer, set_latest_prices)
with synthetic ticks: 100 a second across 5 symbols (or N, see below), at random
times, for 10s.
No Alpaca connection or database needed.

Usage (needs a throwaway Redis on port 6391; the script wipes its db 0):
    redis-server --port 6391 --save "" --appendonly no --daemonize yes
    ALPACA_API_KEY=x ALPACA_API_SECRET=x PYTHONPATH=. python scripts/measure_redis_staleness.py 500
    ALPACA_API_KEY=x ALPACA_API_SECRET=x PYTHONPATH=. python scripts/measure_redis_staleness.py 50
    # optional second argument: number of symbols (default 5, up to 50)
    ALPACA_API_KEY=x ALPACA_API_SECRET=x PYTHONPATH=. python scripts/measure_redis_staleness.py 50 50
    redis-cli -p 6391 shutdown
"""
import asyncio
import random
import statistics
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal

import redis.asyncio as aioredis

from config import settings

settings.redis_url = "redis://localhost:6391/0"
settings.redis_flush_ms = int(sys.argv[1])

import feed.ingestor as ingestor  # noqa: E402
from cache import redis_client  # noqa: E402
from feed.normalizer import Tick  # noqa: E402

ALL_SYMBOLS = [
    "AAPL", "GOOGL", "MSFT", "TSLA", "AMZN", "META", "NVDA", "AMD", "INTC", "NFLX",
    "JPM", "BAC", "WFC", "GS", "MS", "V", "MA", "PYPL", "DIS", "KO",
    "PEP", "MCD", "NKE", "SBUX", "WMT", "COST", "HD", "LOW", "TGT", "CVX",
    "XOM", "PFE", "JNJ", "MRK", "ABBV", "UNH", "T", "VZ", "CSCO", "ORCL",
    "CRM", "ADBE", "QCOM", "TXN", "IBM", "BA", "CAT", "GE", "F", "GM",
]
SYMBOLS = ALL_SYMBOLS[: int(sys.argv[2]) if len(sys.argv) > 2 else 5]
DURATION_S = 10
RATE = 100  # ticks per second across all symbols (random arrival times)

sent: list[tuple[str, int, float]] = []  # (symbol, seq, monotonic enqueue time)
seen_log: dict[str, list[tuple[int, float]]] = {}  # symbol -> [(seq, first seen time)]
enqueue_us: list[float] = []
writes = 0


async def producer():
    seq = 0
    end = time.monotonic() + DURATION_S
    while time.monotonic() < end:
        await asyncio.sleep(random.expovariate(RATE))
        seq += 1
        sym = random.choice(SYMBOLS)
        price = f"{100 + seq / 1000:.3f}"
        tick = Tick(datetime.now(timezone.utc), sym, Decimal(price), 1, None, None, "trade")
        sent.append((sym, seq, time.monotonic()))
        t = time.perf_counter()
        ingestor.enqueue(tick)
        enqueue_us.append((time.perf_counter() - t) * 1e6)


async def reader():
    r = aioredis.from_url("redis://localhost:6391/0", decode_responses=True)
    seen = {}
    end = time.monotonic() + DURATION_S + 1
    while time.monotonic() < end:
        async with r.pipeline(transaction=False) as p:
            for s in SYMBOLS:
                p.hget(f"price:{s}", "price")
            prices = await p.execute()
        now = time.monotonic()
        for s, raw in zip(SYMBOLS, prices):
            if raw is None or seen.get(s) == raw:
                continue
            seen[s] = raw
            seen_log.setdefault(s, []).append((round((float(raw) - 100) * 1000), now))
        await asyncio.sleep(0.001)
    await r.aclose()


async def main():
    global writes
    r = aioredis.from_url("redis://localhost:6391/0")
    await r.flushdb()
    await r.config_resetstat()
    await r.aclose()

    writer = asyncio.create_task(ingestor.run_redis_writer())
    await asyncio.gather(producer(), reader())
    await ingestor.stop_ingestor()
    writer.cancel()

    r = aioredis.from_url("redis://localhost:6391/0", decode_responses=True)
    stats = await r.info("commandstats")
    writes = stats.get("cmdstat_hset", {}).get("calls", 0)
    await r.aclose()
    await redis_client.close_redis()

    # Each tick counts as delivered when Redis first shows it or a newer tick
    # for the same symbol (a superseded tick is never shown, and shouldn't be).
    delays_ms = []
    for sym, seq, t_sent in sent:
        t_vis = next((t for sq, t in seen_log.get(sym, []) if sq >= seq), None)
        if t_vis is not None:
            delays_ms.append((t_vis - t_sent) * 1000)
    q = statistics.quantiles(delays_ms, n=100)
    eq = statistics.quantiles(enqueue_us, n=100)
    print(f"flush={settings.redis_flush_ms}ms ticks={len(sent)} delivered={len(delays_ms)} "
          f"delay_ms p50={q[49]:.1f} p95={q[94]:.1f} max={max(delays_ms):.1f} "
          f"hset_per_s={writes / DURATION_S:.0f} enqueue_us_p50={eq[49]:.1f} enqueue_us_p99={eq[98]:.1f}")


asyncio.run(main())
