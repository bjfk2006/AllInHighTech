from __future__ import annotations

import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from binance_trader.client import BinanceAPIError


def flatten_all(store, exchanges, aliases: list[str], *, sell_bfusd: bool, clock=time.time) -> dict:
    """先暂停交易，再按账户撤挂单、市价平掉每条腿，可选卖 BFUSD 补负余额。最后复查一遍持仓。"""
    store.set_setting("halt", "1")
    stopped = store.stop_open_tasks("一键全平，任务已停止")
    stamp = int(clock()) % 100000000
    report = {"stopped_tasks": stopped, "accounts": {}}
    for index, alias in enumerate(aliases):
        try:
            exchange = exchanges.get(alias)
        except (BinanceAPIError, ValueError) as exc:
            report["accounts"][alias] = {"ok": False, "steps": [], "error": str(exc), "left": []}
            continue
        report["accounts"][alias] = _flatten_account(exchange, f"hx{index}{stamp}", sell_bfusd)
    return report


def _flatten_account(exchange, prefix: str, sell_bfusd: bool) -> dict:
    steps: list[dict] = []
    seq = [0]

    def next_id() -> str:
        seq[0] += 1
        return f"{prefix}n{seq[0]}"[:32]

    try:
        orders = exchange.open_orders()
    except BinanceAPIError as exc:
        orders = []
        steps.append({"step": "读挂单失败", "error": str(exc)})
    for symbol in sorted({str(row.get("symbol")) for row in orders if row.get("symbol")}):
        try:
            exchange.cancel_all(symbol)
            steps.append({"step": "撤挂单", "symbol": symbol})
        except BinanceAPIError as exc:
            steps.append({"step": "撤挂单失败", "symbol": symbol, "error": str(exc)})
    for attempt in range(2):
        try:
            legs = _open_legs(exchange)
        except BinanceAPIError as exc:
            steps.append({"step": "读持仓失败", "error": str(exc)})
            return {"ok": False, "steps": steps, "left": [], "error": str(exc)}
        if not legs:
            break
        for symbol, side, qty in legs:
            order = {
                "symbol": symbol,
                "side": "SELL" if side == "LONG" else "BUY",
                "positionSide": side,
                "type": "MARKET",
                "quantity": _num(qty),
                "new_client_order_id": next_id(),
            }
            try:
                result = exchange.place_um(**order)
                steps.append({"step": "市价平仓", **order, "orderId": result.get("orderId"), "status": result.get("status")})
            except BinanceAPIError as exc:
                steps.append({"step": "平仓失败", **order, "error": str(exc), "attempt": attempt + 1})
    if sell_bfusd:
        _sell_bfusd(exchange, steps, next_id)
    try:
        left = [{"symbol": symbol, "positionSide": side, "qty": _num(qty)} for symbol, side, qty in _open_legs(exchange)]
    except BinanceAPIError as exc:
        return {"ok": False, "steps": steps, "left": [], "error": f"复查持仓失败：{exc}"}
    return {"ok": not left, "steps": steps, "left": left, "error": "" if not left else "还有仓位没平掉"}


def _open_legs(exchange) -> list[tuple[str, str, Decimal]]:
    legs = []
    for row in exchange.positions():
        amount = Decimal(str(row.get("positionAmt") or 0))
        if amount == 0:
            continue
        side = str(row.get("positionSide") or "BOTH")
        if side == "BOTH":
            side = "LONG" if amount > 0 else "SHORT"
        legs.append((str(row["symbol"]), side, abs(amount)))
    return legs


def _sell_bfusd(exchange, steps, next_id) -> None:
    try:
        balances = exchange.balances()
    except BinanceAPIError as exc:
        steps.append({"step": "读余额失败，没卖 BFUSD", "error": str(exc)})
        return
    bfusd = usdt = Decimal(0)
    for row in balances:
        if row.get("asset") == "BFUSD":
            bfusd = Decimal(str(row.get("totalWalletBalance") or 0))
        if row.get("asset") == "USDT":
            usdt = Decimal(str(row.get("totalWalletBalance") or 0))
    if usdt >= 0:
        steps.append({"step": "USDT 没有负余额，不卖 BFUSD"})
        return
    need = (-usdt).to_integral_value(rounding=ROUND_UP)
    qty = min(bfusd, need).to_integral_value(rounding=ROUND_DOWN)
    if qty < 5:
        steps.append({"step": "可卖 BFUSD 不足 5，跳过", "bfusd": _num(bfusd), "need": _num(need)})
        return
    order = {"symbol": "BFUSDUSDT", "side": "SELL", "type": "MARKET", "quantity": _num(qty), "new_client_order_id": next_id()}
    try:
        result = exchange.margin_order(**order)
        steps.append({"step": "卖 BFUSD", **order, "orderId": result.get("orderId")})
    except BinanceAPIError as exc:
        steps.append({"step": "卖 BFUSD 失败", **order, "error": str(exc)})


def _num(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
