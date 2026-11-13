from __future__ import annotations

from binance_trader.client import BinanceAPIError, BinanceClient, decimal_param, validate_client_order_id

_SIDES = {"BUY", "SELL"}
_TYPES = {"LIMIT", "MARKET"}
_TIME_IN_FORCE = {"GTC", "IOC", "FOK", "GTX"}
_POSITION_SIDES = {"BOTH", "LONG", "SHORT"}


def build_um_order(
    *,
    symbol: str,
    side: str,
    order_type: str,
    quantity=None,
    quote_order_qty=None,
    price=None,
    time_in_force: str | None = None,
    position_side: str | None = None,
    reduce_only: bool | None = None,
    new_client_order_id: str | None = None,
) -> dict:
    if quote_order_qty is not None:
        raise ValueError("U 本位不使用 quoteOrderQty，请改用 quantity")
    symbol = _require(symbol, "symbol")
    side = _enum(side, _SIDES, "side")
    order_type = _enum(order_type, _TYPES, "type")
    quantity_text = decimal_param(quantity)
    price_text = decimal_param(price)
    if position_side is not None:
        position_side = _enum(position_side, _POSITION_SIDES, "positionSide")
    if position_side in {"LONG", "SHORT"} and reduce_only is not None:
        raise ValueError("双向持仓不能带 reduceOnly")
    if order_type == "LIMIT":
        if time_in_force not in _TIME_IN_FORCE or quantity_text is None or price_text is None:
            raise ValueError("U 本位 LIMIT 需要 timeInForce、quantity、price")
    else:
        if quantity_text is None:
            raise ValueError("U 本位 MARKET 需要 quantity")
        if price_text is not None or time_in_force is not None:
            raise ValueError("U 本位 MARKET 不接受 price 或 timeInForce")
    params = {"symbol": symbol, "side": side, "type": order_type}
    if order_type == "LIMIT":
        params["timeInForce"] = time_in_force
        params["price"] = price_text
    params["quantity"] = quantity_text
    if position_side is not None:
        params["positionSide"] = position_side
    if reduce_only is not None:
        params["reduceOnly"] = "true" if reduce_only else "false"
    if new_client_order_id:
        client_id = validate_client_order_id(new_client_order_id)
        if len(client_id) > 32:
            raise ValueError("统一账户 newClientOrderId 最长 32 位")
        params["newClientOrderId"] = client_id
    return params


def validate_leverage(leverage: int) -> int:
    if isinstance(leverage, bool) or not isinstance(leverage, int) or not 1 <= leverage <= 125:
        raise ValueError("杠杆必须是 1 到 125 的整数")
    return leverage


def validate_margin_type(margin_type: str) -> str:
    text = _require(margin_type, "marginType").upper()
    if text not in {"ISOLATED", "CROSSED"}:
        raise ValueError("保证金模式只能是 ISOLATED 或 CROSSED")
    return text


class UmAPI:
    def __init__(self, client: BinanceClient, market: BinanceClient | None = None):
        self.client = client
        self.market = market or client

    def sync_time(self) -> int:
        offset = self.market.sync_time()
        self.client.offset_ms = self.market.offset_ms
        return offset

    def ping(self):
        return self.market.request("GET", "/fapi/v1/ping")

    def time(self):
        return self.market.request("GET", "/fapi/v1/time")

    def exchange_info(self, symbol: str | None = None):
        params = {"symbol": symbol} if symbol else None
        return self.market.request("GET", "/fapi/v1/exchangeInfo", params)

    def ticker_price(self, symbol: str):
        return self.market.request("GET", "/fapi/v1/ticker/price", {"symbol": symbol})

    def klines(self, symbol: str, interval: str, limit: int | None = None):
        params = {"symbol": symbol, "interval": interval}
        if limit is not None:
            params["limit"] = limit
        return self.market.request("GET", "/fapi/v1/klines", params)

    def account(self):
        return self.client.request("GET", "/papi/v1/account", signed=True)

    def positions(self, symbol: str | None = None):
        params = {"symbol": symbol} if symbol else None
        return self.client.request("GET", "/papi/v1/um/positionRisk", params, signed=True)

    def position_mode(self):
        return self.client.request("GET", "/papi/v1/um/positionSide/dual", signed=True)

    def change_leverage(self, symbol: str, leverage: int):
        params = {"symbol": _require(symbol, "symbol"), "leverage": validate_leverage(leverage)}
        return self.client.request("POST", "/papi/v1/um/leverage", params, signed=True)

    def change_margin_type(self, symbol: str, margin_type: str):
        validate_margin_type(margin_type)
        raise BinanceAPIError("统一账户没有逐仓/全仓切换接口")

    def new_order(self, *, live: bool = False, **order):
        params = build_um_order(**order)
        if not live:
            raise BinanceAPIError("统一账户没有测试下单接口。确认参数后加 --live 才会发送 POST /papi/v1/um/order")
        return self.client.request("POST", "/papi/v1/um/order", params, signed=True)

    def get_order(self, symbol: str, *, order_id: int | None = None, client_order_id: str | None = None):
        return self.client.request("GET", "/papi/v1/um/order", _identity(symbol, order_id, client_order_id), signed=True)

    def open_orders(self, symbol: str):
        return self.client.request("GET", "/papi/v1/um/openOrders", {"symbol": _require(symbol, "symbol")}, signed=True)

    def cancel_order(self, symbol: str, *, order_id: int | None = None, client_order_id: str | None = None):
        return self.client.request("DELETE", "/papi/v1/um/order", _identity(symbol, order_id, client_order_id), signed=True)

    def cancel_open_orders(self, symbol: str):
        return self.client.request("DELETE", "/papi/v1/um/allOpenOrders", {"symbol": _require(symbol, "symbol")}, signed=True)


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
