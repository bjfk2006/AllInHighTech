from __future__ import annotations

import threading
import time
from decimal import Decimal

from binance_trader.client import BinanceAPIError
from binance_trader.hedge.math import round_trip_cost, shock_uni_mmr


class MarketCache:
    """公开行情缓存 1 秒，账户数据按刷新间隔缓存。多个窗口同时刷新只打一份请求到币安。"""

    def __init__(self, public_client, clock=time.monotonic):
        self.public = public_client
        self.clock = clock
        self._lock = threading.Lock()
        self._cache: dict = {}

    def _cached(self, key, ttl, load):
        now = self.clock()
        with self._lock:
            found = self._cache.get(key)
            if found is not None and now - found[0] < ttl:
                return found[1]
        value = load()
        with self._lock:
            self._cache[key] = (self.clock(), value)
        return value

    def ticker(self, symbol: str) -> dict:
        def load():
            premium = self.public.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})
            book = self.public.request("GET", "/fapi/v1/ticker/bookTicker", {"symbol": symbol})
            day = self.public.request("GET", "/fapi/v1/ticker/24hr", {"symbol": symbol})
            bid = Decimal(str(book.get("bidPrice") or 0))
            ask = Decimal(str(book.get("askPrice") or 0))
            return {
                "symbol": symbol,
                "last": day.get("lastPrice"),
                "mark": premium.get("markPrice"),
                "index": premium.get("indexPrice"),
                "funding_rate": premium.get("lastFundingRate"),
                "next_funding": premium.get("nextFundingTime"),
                "change_pct": day.get("priceChangePercent"),
                "high": day.get("highPrice"),
                "low": day.get("lowPrice"),
                "bid": book.get("bidPrice"),
                "bid_qty": book.get("bidQty"),
                "ask": book.get("askPrice"),
                "ask_qty": book.get("askQty"),
                "spread": str(ask - bid) if bid and ask else None,
                "server_time": premium.get("time"),
            }

        return self._cached(("ticker", symbol), 1.0, load)

    def account(self, exchange, alias: str, symbol: str, ttl: float) -> dict:
        def load():
            account = exchange.account()
            rows = exchange.positions(symbol)
            return {"account": account, "positions": rows if isinstance(rows, list) else []}

        return self._cached(("account", alias, symbol), max(ttl - 0.2, 0.5), load)

    def mm_rate(self, exchange, alias: str, symbol: str, notional) -> Decimal:
        def load():
            try:
                return exchange.mm_rate(symbol, notional)
            except (BinanceAPIError, ValueError):
                return Decimal("0.004")

        return self._cached(("mm", alias, symbol), 600, load)


def position_view(account: dict, rows: list, *, min_move_pct, shock_pct, kill_unimmr, mm_rate) -> dict:
    legs = {}
    for row in rows:
        amount = Decimal(str(row.get("positionAmt") or 0))
        if amount == 0:
            continue
        side = str(row.get("positionSide") or "BOTH")
        if side == "BOTH":
            side = "LONG" if amount > 0 else "SHORT"
        legs[side] = {
            "qty": _num(abs(amount)),
            "entry": row.get("entryPrice"),
            "mark": row.get("markPrice"),
            "upnl": row.get("unRealizedProfit"),
            "liquidation": row.get("liquidationPrice"),
            "leverage": row.get("leverage"),
            "_qty": abs(amount),
            "_entry": Decimal(str(row.get("entryPrice") or 0)),
            "_mark": Decimal(str(row.get("markPrice") or 0)),
            "_upnl": Decimal(str(row.get("unRealizedProfit") or 0)),
        }
    long_leg, short_leg = legs.get("LONG"), legs.get("SHORT")
    view = {
        "long": _public(long_leg),
        "short": _public(short_leg),
        "net_qty": _num((long_leg["_qty"] if long_leg else 0) - (short_leg["_qty"] if short_leg else 0)),
        "uniMMR": account.get("uniMMR"),
        "equity": account.get("accountEquity"),
        "status": account.get("accountStatus"),
        "hint": None,
    }
    if long_leg and short_leg:
        winner, loser, side = (long_leg, short_leg, "LONG") if long_leg["_upnl"] >= short_leg["_upnl"] else (short_leg, long_leg, "SHORT")
        move = abs(winner["_mark"] - winner["_entry"]) / winner["_entry"] if winner["_entry"] else Decimal(0)
        loser_notional = loser["_qty"] * loser["_mark"]
        gate = None
        if loser_notional > 0:
            gate = shock_uni_mmr(account.get("accountEquity") or 0, loser_notional, shock_pct, mm_rate)
        view["hint"] = {
            "winner": side,
            "winner_upnl": _num(winner["_upnl"]),
            "move_pct": _num((move * 100).quantize(Decimal("0.01"))),
            "min_move_pct": _num((Decimal(str(min_move_pct)) * 100).quantize(Decimal("0.01"))),
            "move_ready": winner["_upnl"] > round_trip_cost(winner["_qty"] * winner["_mark"], "0.0004") and loser["_upnl"] < 0,
            "gate_unimmr": _num(gate.quantize(Decimal("0.01"))) if gate is not None else None,
            "kill_unimmr": str(kill_unimmr),
            "gate_ready": gate is not None and gate >= Decimal(str(kill_unimmr)),
        }
    return view


def _public(leg):
    if not leg:
        return None
    return {key: value for key, value in leg.items() if not key.startswith("_")}


def _num(value) -> str:
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
