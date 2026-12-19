"""SYMBOLS from the environment: the comma-separated form shown in .env.example
used to crash startup, because pydantic-settings expects JSON for list fields."""
import pytest

from config import Settings


@pytest.mark.parametrize("raw, expected", [
    ("AAPL,MSFT,TSLA", ["AAPL", "MSFT", "TSLA"]),
    (" aapl , msft ,", ["AAPL", "MSFT"]),
    ('["NVDA", "AMD"]', ["NVDA", "AMD"]),
])
def test_symbols_from_env(monkeypatch, raw, expected):
    monkeypatch.setenv("SYMBOLS", raw)
    assert Settings(_env_file=None).symbols == expected


def test_default_fits_the_free_plan(monkeypatch):
    # 30 subscriptions, and trades + quotes take 2 per symbol: at most 15.
    monkeypatch.delenv("SYMBOLS", raising=False)
    symbols = Settings(_env_file=None).symbols
    assert len(symbols) == 15
    assert len(set(symbols)) == 15
