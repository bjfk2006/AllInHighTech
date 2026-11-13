from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from binance_trader.client import BinanceClient


@dataclass
class Settings:
    api_key: str
    api_secret: str
    spot_base_url: str
    papi_base_url: str
    fapi_base_url: str
    recv_window: int


def load_env_file(path: str | Path = ".env") -> None:
    file = Path(path)
    if not file.exists():
        return
    for line in file.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_settings(env_file: str | Path = ".env") -> Settings:
    load_env_file(env_file)
    recv_window = int(os.environ.get("BINANCE_RECV_WINDOW", "5000"))
    if not 0 < recv_window <= 60000:
        raise ValueError("BINANCE_RECV_WINDOW 必须在 1 到 60000 之间")
    return Settings(
        api_key=os.environ.get("BINANCE_API_KEY", ""),
        api_secret=os.environ.get("BINANCE_API_SECRET", ""),
        spot_base_url=os.environ.get("BINANCE_SPOT_BASE_URL", "https://api.binance.com"),
        papi_base_url=os.environ.get("BINANCE_PAPI_BASE_URL", "https://papi.binance.com"),
        fapi_base_url=os.environ.get("BINANCE_FAPI_BASE_URL", "https://fapi.binance.com"),
        recv_window=recv_window,
    )


def make_client(settings: Settings, market: str) -> BinanceClient:
    if market == "spot":
        return BinanceClient(
            settings.api_key,
            settings.api_secret,
            settings.spot_base_url,
            recv_window=settings.recv_window,
            time_path="/api/v3/time",
        )
    raise ValueError("market 只能是 spot")


def make_um_api(settings: Settings):
    from binance_trader.um import UmAPI

    trade = BinanceClient(
        settings.api_key,
        settings.api_secret,
        settings.papi_base_url,
        recv_window=settings.recv_window,
        time_path="/papi/v1/ping",
    )
    market = BinanceClient(
        settings.api_key,
        settings.api_secret,
        settings.fapi_base_url,
        recv_window=settings.recv_window,
        time_path="/fapi/v1/time",
    )
    return UmAPI(trade, market)
