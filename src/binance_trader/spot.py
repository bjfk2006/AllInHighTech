from __future__ import annotations

from binance_trader.client import BinanceClient, decimal_param, validate_client_order_id

_SIDES = {"BUY", "SELL"}
_TYPES = {"LIMIT", "MARKET", "LIMIT_MAKER"}
_TIME_IN_FORCE = {"GTC", "IOC", "FOK"}


def build_spot_order(
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity=None,
    quote_order_qty=None,
    price=None,
    time_in_force: str | None = None,
    new_client_order_id: str | None = None,
) -> dict:
    symbol = _require(symbol, "symbol")
    side = _enum(side, _SIDES, "side")
    order_type = _enum(order_type, _TYPES, "type")
    quantity_text = decimal_param(quantity)
    quote_text = decimal_param(quote_order_qty)
    price_text = decimal_param(price)
    if order_type != "MARKET" and quote_text is not None:
        raise ValueError("quoteOrderQty 只用于现货市价单")
    if order_type == "LIMIT":
        if time_in_force not in _TIME_IN_FORCE or quantity_text is None or price_text is None:
            raise ValueError("现货 LIMIT 需要 timeInForce、quantity、price")
    elif order_type == "MARKET":
        if (quantity_text is None) == (quote_text is None):
            raise ValueError("现货 MARKET 需要 quantity 或 quoteOrderQty 其中之一")
    elif quantity_text is None or price_text is None:
        raise ValueError("现货 LIMIT_MAKER 需要 quantity、price")
    params = {"symbol": symbol, "side": side, "type": order_type}
    if order_type == "LIMIT":
        params["timeInForce"] = time_in_force
    if quantity_text is not None:
        params["quantity"] = quantity_text
    if quote_text is not None:
        params["quoteOrderQty"] = quote_text
    if price_text is not None and order_type != "MARKET":
        params["price"] = price_text
    if new_client_order_id:
        params["newClientOrderId"] = validate_client_order_id(new_client_order_id)
    return params


class SpotAPI:
    def __init__(self, client: BinanceClient):
        self.client = client

    def sync_time(self) -> int:
        return self.client.sync_time()

    def ping(self):
        return self.client.request("GET", "/api/v3/ping")

    def time(self):
        return self.client.request("GET", "/api/v3/time")

    def exchange_info(self, symbol: str | None = None):
        params = {"symbol": symbol} if symbol else None
        return self.client.request("GET", "/api/v3/exchangeInfo", params)

    def ticker_price(self, symbol: str):
        return self.client.request("GET", "/api/v3/ticker/price", {"symbol": symbol})

    def klines(self, symbol: str, interval: str, limit: int | None = None):
        params = {"symbol": symbol, "interval": interval}
        if limit is not None:
            params["limit"] = limit
        return self.client.request("GET", "/api/v3/klines", params)

    def account(self):
        return self.client.request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)

    def new_order(self, *, live: bool = False, **order):
        params = build_spot_order(**order)
        path = "/api/v3/order" if live else "/api/v3/order/test"
        return self.client.request("POST", path, params, signed=True)

    def get_order(self, symbol: str, *, order_id: int | None = None, client_order_id: str | None = None):
        return self.client.request("GET", "/api/v3/order", _identity(symbol, order_id, client_order_id), signed=True)

    def open_orders(self, symbol: str):
        return self.client.request("GET", "/api/v3/openOrders", {"symbol": _require(symbol, "symbol")}, signed=True)

    def cancel_order(self, symbol: str, *, order_id: int | None = None, client_order_id: str | None = None):
        return self.client.request("DELETE", "/api/v3/order", _identity(symbol, order_id, client_order_id), signed=True)

    def cancel_open_orders(self, symbol: str):
        return self.client.request("DELETE", "/api/v3/openOrders", {"symbol": _require(symbol, "symbol")}, signed=True)


def _identity(symbol: str, order_id: int | None, client_order_id: str | None) -> dict:
    if (order_id is None) == (client_order_id is None):
        raise ValueError("orderId 和 origClientOrderId 必须二选一")
    params = {"symbol": _require(symbol, "symbol")}
    if order_id is not None:
        params["orderId"] = int(order_id)
    else:
        params["origClientOrderId"] = client_order_id
    return params


def _require(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 不能为空")
    return value.strip()


def _enum(value: str, allowed: set[str], name: str) -> str:
    text = _require(value, name).upper()
    if text not in allowed:
        raise ValueError(f"{name} 只能是 {', '.join(sorted(allowed))}")
    return text
