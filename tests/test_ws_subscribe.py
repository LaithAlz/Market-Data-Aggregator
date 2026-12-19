"""A refused subscription must be logged as an error, not just at INFO."""
import json
import logging

import pytest

from feed import ws_client


class FakeWS:
    def __init__(self, reply):
        self.sent = []
        self.reply = reply

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return json.dumps(self.reply)


@pytest.mark.asyncio
async def test_symbol_limit_refusal_is_an_error(caplog):
    ws = FakeWS([{"T": "error", "code": 405, "msg": "symbol limit exceeded"}])
    with caplog.at_level(logging.INFO):
        await ws_client._subscribe(ws)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "405" in errors[0].getMessage()


@pytest.mark.asyncio
async def test_accepted_subscription_logs_no_error(caplog):
    ws = FakeWS([{"T": "subscription", "trades": ["AAPL"], "quotes": ["AAPL"]}])
    with caplog.at_level(logging.INFO):
        await ws_client._subscribe(ws)
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    assert ws.sent[0]["trades"] == ws_client.settings.symbols
