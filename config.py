from pydantic_settings import BaseSettings
from pydantic import Field, field_validator
from typing import List, Union


class Settings(BaseSettings):
    # Alpaca
    alpaca_api_key: str = Field(..., env="ALPACA_API_KEY")
    alpaca_api_secret: str = Field(..., env="ALPACA_API_SECRET")
    alpaca_ws_url: str = "wss://stream.data.alpaca.markets/v2/iex"

    # Symbols to track. Alpaca's free (Basic) plan allows 30 subscriptions in
    # total, and trades and quotes each count once per symbol, so trades + quotes
    # fit 15 symbols (checked 2026-12-18: 15 accepted, 16 refused with error 405).
    # Override with SYMBOLS=AAPL,MSFT,... in .env (comma-separated or a JSON list).
    symbols: Union[List[str], str] = [
        "AAPL", "GOOGL", "MSFT", "TSLA", "AMZN",
        "NVDA", "META", "AMD", "NFLX", "AVGO",
        "JPM", "BAC", "V", "MA", "WMT",
    ]

    # PostgreSQL / TimescaleDB
    database_url: str = Field(
        "postgresql+asyncpg://market:market@localhost:5432/marketfeed",
        env="DATABASE_URL",
    )

    # Redis
    redis_url: str = Field("redis://localhost:6379/0", env="REDIS_URL")

    # Ingestor
    batch_flush_ms: int = 500  # milliseconds between TimescaleDB batch writes
    redis_flush_ms: int = 50   # milliseconds between Redis latest-price writes

    # App
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    @field_validator("symbols", mode="before")
    @classmethod
    def _split_symbols(cls, v):
        # The env source hands over the raw string when it isn't JSON, so
        # "AAPL, msft" becomes ["AAPL", "MSFT"].
        if isinstance(v, str):
            v = v.split(",")
        return [s.strip().upper() for s in v if s.strip()]

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()
