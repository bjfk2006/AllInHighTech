from __future__ import annotations

import threading
import time
from decimal import Decimal, ROUND_DOWN

from binance_trader.client import BinanceAPIError
from binance_trader.hedge.math import buy_quote, shock_uni_mmr, validate_open_qty

_NO_RETRY = {-2010, -2019, -4061, -2022}
_DEFAULTS = {
    "shock_pct": "0.02",
    "kill_unimmr": "1.5",
    "max_bfusd_multiple": "5",
    "bfusd_shock_pct": "0.03",
    "max_naked_ms": "3000",
    "min_move_pct": "0.2",
    "min_unimmr_hedged": "3",
    "fee_rate": "0.0004",
}
_GUARD = threading.local()


class Result:
    def __init__(self, status: str, error: str, events: list[dict]):
        self.status = status
        self.error = error
        self.events = events


class Leg:
    def __init__(self, qty: Decimal, entry: Decimal, mark: Decimal, upnl: Decimal):
        self.qty = qty
        self.entry = entry
        self.mark = mark
        self.upnl = upnl

    @property
    def notional(self) -> Decimal:
        return self.qty * self.mark


class _Events(list):
    def __init__(self, sink):
        super().__init__()
        self.sink = sink

    def append(self, event):
        super().append(event)
        if self.sink is not None:
            self.sink(event)


def run_task(task: dict, exchange, *, live: bool, clock=None, max_actions: int | None = None, guard=None, sink=None) -> Result:
    """guard() 返回非空字符串表示已暂停交易，发单前会检查。sink 收到每一条事件，便于页面实时看到。"""
    events: list[dict] = _Events(sink)
    clock = clock or time.time
    _GUARD.fn = guard if live else None
    try:
        return _run(task, exchange, live, clock, max_actions, events)
    except _Halt as exc:
        events.append({"state": "STOPPED", "decision": "已暂停交易，不再发单", "detail": {"reason": str(exc)}})
        return Result("stopped", str(exc), events)
    finally:
        _GUARD.fn = None


def _run(task, exchange, live, clock, max_actions, events) -> Result:
    if task["kind"] == "transfer":
        from binance_trader.hedge.transfer import run_transfer

        return run_transfer(task, exchange, live, events)
    try:
        account, dual = _read_account(exchange, live)
    except BinanceAPIError as exc:
        return Result("failed", str(exc), events)
    if live and not dual:
        return Result("failed", "不是双向持仓", events)
    if live and account.get("accountStatus") != "NORMAL":
        return Result("failed", f"账户状态为 {account.get('accountStatus')}", events)
    kind = task["kind"]
    if kind == "open":
        return _open(task, exchange, live, events, max_actions, account)
    if kind == "realize":
        return _realize(task, exchange, live, events, account, clock, max_actions)
    if kind == "flatten":
        return _flatten(task, exchange, live, events, max_actions)
    return Result("failed", "未知任务", events)


def _open(task, exchange, live, events, max_actions, account) -> Result:
    try:
        filters = exchange.filters(task["symbol"])
        target, slice_qty = validate_open_qty(task["target_qty"], task["slice_qty"], step=filters["step"])
    except (ValueError, BinanceAPIError) as exc:
        return Result("failed", str(exc), events)
    long_leg, short_leg = _legs(exchange, task["symbol"])
    long_qty, short_qty = long_leg.qty, short_leg.qty
    params = _params(task)
    shortfall = _margin_shortfall(exchange, task["symbol"], account, target, long_leg, short_leg, params)
    if shortfall is not None:
        events.append({"state": "FLAT", "decision": "保证金不够，不建仓", "detail": shortfall})
        return Result("failed", f"保证金不够，大约还要划入 {shortfall['need']} USDT", events)
    leverage = params.get("leverage")
    if leverage and (long_qty < target or short_qty < target):
        if live:
            _check_guard()
            try:
                exchange.set_leverage(task["symbol"], int(leverage))
            except (BinanceAPIError, ValueError) as exc:
                return Result("failed", f"设置杠杆失败：{exc}", events)
            events.append({"state": "FLAT", "decision": "已设置杠杆", "detail": {"leverage": leverage}})
        else:
            events.append({"state": "FLAT", "decision": "未发送", "detail": {"symbol": task["symbol"], "leverage": leverage}})
    opened: tuple[str, Decimal] | None = None
    actions = 0
    while long_qty < target or short_qty < target:
        if max_actions is not None and actions >= max_actions:
            events.append({"state": "HEDGED", "decision": "预检只计算一步", "detail": {}})
            return Result("succeeded", "", events)
        need_long = target - long_qty
        need_short = target - short_qty
        qty_long = min(slice_qty, need_long) if need_long > 0 else Decimal(0)
        qty_short = min(slice_qty, need_short) if need_short > 0 else Decimal(0)
        opened = None
        if qty_long > 0:
            try:
                _submit(exchange, live, _open_order(task, "LONG", qty_long, actions + 1), events, "FLAT")
            except _Stop as exc:
                return Result("failed", str(exc), events)
            actions += 1
            opened = ("LONG", qty_long)
            if not live:
                long_qty += qty_long
            else:
                long_qty, short_qty = _quantities(exchange, task["symbol"])
        if max_actions is not None and actions >= max_actions:
            events.append({"state": "NAKED", "decision": "预检只计算一步", "detail": {}})
            return Result("succeeded", "", events)
        if qty_short > 0:
            try:
                _submit(exchange, live, _open_order(task, "SHORT", qty_short, actions + 1), events, "FLAT")
            except _Stop as exc:
                closed = _close_opened_slice(task, exchange, live, events, opened, actions + 2)
                if closed:
                    actions += 1
                return Result("failed", str(exc), events)
            actions += 1
            if not live:
                short_qty += qty_short
            else:
                long_qty, short_qty = _quantities(exchange, task["symbol"])
    events.append({"state": "HEDGED", "decision": "建仓完成", "detail": {"target": _num(target), "live": live}})
    return Result("succeeded", "", events)


def _margin_shortfall(exchange, symbol, account, target, long_leg, short_leg, params):
    """开满之后两腿各占维持保证金。按 uniMMR 至少 min_unimmr_hedged 估算，不够就返回还差多少。"""
    if account.get("_fallback"):
        return None
    mark = long_leg.mark or short_leg.mark
    if not mark:
        try:
            mark = exchange.mark_price(symbol)
        except (AttributeError, BinanceAPIError, ValueError):
            return None
    if not mark:
        return None
    notional = target * mark
    try:
        rate = exchange.mm_rate(symbol, notional)
    except (AttributeError, BinanceAPIError, ValueError):
        rate = Decimal("0.004")
    maintenance = notional * 2 * rate
    floor = _d(params["min_unimmr_hedged"])
    equity = _d(account.get("accountEquity") or 0)
    if equity >= floor * maintenance:
        return None
    need = (floor * maintenance - equity).quantize(Decimal("0.01"))
    return {"need": _num(need), "equity": _num(equity), "notional_each": _num(notional.quantize(Decimal("0.01"))), "mm_rate": _num(rate), "min_unimmr": _num(floor)}


def _realize(task, exchange, live, events, account, clock, max_actions) -> Result:
    long_leg, short_leg = _legs(exchange, task["symbol"])
    if long_leg.qty <= 0 or short_leg.qty <= 0:
        return Result("failed", "没有双向持仓", events)
    if long_leg.upnl >= short_leg.upnl:
        winner, loser, winner_side = long_leg, short_leg, "LONG"
    else:
        winner, loser, winner_side = short_leg, long_leg, "SHORT"
    if winner.upnl <= 0 or loser.upnl >= 0:
        events.append({"state": "HEDGED", "decision": "没有单边盈利，保持对冲", "detail": {}})
        return Result("succeeded", "", events)
    if winner.entry <= 0 or winner.mark <= 0:
        return Result("failed", "缺少开仓价或标记价", events)
    params = _params(task)
    move = abs(winner.mark - winner.entry) / winner.entry
    if move < _d(params["min_move_pct"]):
        events.append({"state": "HEDGED", "decision": "未达波动阈值，保持对冲", "detail": {"move": _num(move)}})
        return Result("succeeded", "", events)
    uni = _d(account.get("uniMMR") or 0)
    if uni < _d(params["min_unimmr_hedged"]):
        events.append({"state": "HEDGED", "decision": "对冲保证金率过低，保持对冲", "detail": {"uniMMR": _num(uni)}})
        return Result("succeeded", "", events)
    try:
        rate = exchange.mm_rate(task["symbol"], loser.notional)
        cvr = exchange.collateral_rate("BFUSD")
    except (BinanceAPIError, ValueError):
        rate = Decimal("0.004")
        cvr = Decimal("1")
    existing = _asset_total(exchange, "BFUSD")
    planned = _planned_buy(task, params, account, winner, long_leg, short_leg, rate, cvr, existing)
    haircut = planned * (Decimal(1) - cvr) if task["realize_mode"] == "bfusd_first" else Decimal(0)
    ratio = shock_uni_mmr(account.get("accountEquity") or 0, loser.notional, params["shock_pct"], rate, haircut)
    if ratio < _d(params["kill_unimmr"]):
        events.append({"state": "HEDGED", "decision": "闸门未过，保持对冲", "detail": {"uniMMR": _num(ratio)}})
        return Result("succeeded", "", events)
    loser_side = "SHORT" if winner_side == "LONG" else "LONG"
    close_order = _close_order(task, winner_side, winner.qty, 1)
    reopen_order = _open_order(task, winner_side, winner.qty, 4)
    events.append(
        {
            "state": "HEDGED",
            "decision": "已算好，开始平仓重开",
            "detail": {
                "winner": winner_side,
                "qty": _num(winner.qty),
                "move": _num(move),
                "buy_quote": _num(planned),
                "test_params": _d(params["min_move_pct"]) < _d(_DEFAULTS["min_move_pct"]),
            },
        }
    )
    try:
        _submit(exchange, live, close_order, events, "NAKED")
    except _Stop as exc:
        return Result("failed", str(exc), events)
    closed_at = clock()
    if max_actions == 1:
        events.append({"state": "NAKED", "decision": "预检只计算一步", "detail": {}})
        return Result("succeeded", "", events)
    if task["realize_mode"] == "bfusd_first":
        _buy(task, exchange, live, events, planned)
    if not _reopen_or_flatten(task, exchange, live, events, reopen_order, loser_side, loser.qty, closed_at, clock, params):
        return Result("failed", "重开失败，已平掉剩余腿", events)
    if task["realize_mode"] != "bfusd_first":
        _buy(task, exchange, live, events, planned)
    events.append({"state": "HEDGED", "decision": "平仓重开完成", "detail": {"live": live}})
    return Result("succeeded", "", events)


def _flatten(task, exchange, live, events, max_actions) -> Result:
    long_leg, short_leg = _legs(exchange, task["symbol"])
    loss = Decimal(0)
    if long_leg.upnl < 0:
        loss -= long_leg.upnl
    if short_leg.upnl < 0:
        loss -= short_leg.upnl
    bfusd = _asset_total(exchange, "BFUSD")
    sell = min(bfusd, loss).to_integral_value(rounding=ROUND_DOWN)
    actions = 0
    if sell >= 5:
        order = {
            "symbol": "BFUSDUSDT",
            "side": "SELL",
            "type": "MARKET",
            "quantity": _num(sell),
            "sideEffectType": "NO_SIDE_EFFECT",
            "new_client_order_id": _client_id("fB", task["id"], 1),
        }
        try:
            _submit_margin(exchange, live, order, events)
        except _Stop as exc:
            return Result("failed", str(exc), events)
        actions += 1
    if max_actions is not None and actions >= max_actions and (long_leg.qty > 0 or short_leg.qty > 0):
        events.append({"state": "NAKED", "decision": "预检只计算一步", "detail": {}})
        return Result("succeeded", "", events)
    for side, leg, seq in (("LONG", long_leg, 2), ("SHORT", short_leg, 3)):
        if leg.qty <= 0:
            continue
        try:
            _submit(exchange, live, _close_order(task, side, leg.qty, seq), events, "FLAT")
        except _Stop as exc:
            return Result("failed", str(exc), events)
    events.append({"state": "FLAT", "decision": "清仓完成", "detail": {"live": live}})
    return Result("succeeded", "", events)


def _reopen_or_flatten(task, exchange, live, events, reopen_order, loser_side, loser_qty, closed_at, clock, params) -> bool:
    """平仓成交后直接发重开单，中间不读持仓。超时或重开失败就平掉剩余腿。"""
    if _naked_too_long(closed_at, clock, params):
        events.append({"state": "NAKED", "decision": "裸露超时，平掉剩余腿", "detail": {"naked_ms": _elapsed_ms(closed_at, clock)}})
        _force_close(task, exchange, live, events, loser_side, loser_qty, 8)
        return False
    try:
        _submit(exchange, live, reopen_order, events, "HEDGED")
    except _Stop:
        _force_close(task, exchange, live, events, loser_side, loser_qty, 9)
        return False
    events.append({"state": "HEDGED", "decision": "已重开", "detail": {"naked_ms": _elapsed_ms(closed_at, clock), "max_naked_ms": params["max_naked_ms"]}})
    return True


def _elapsed_ms(started, clock) -> int:
    return int((clock() - started) * 1000)


def _buy(task, exchange, live, events, planned: Decimal) -> None:
    if planned < 5:
        events.append({"state": "HEDGED", "decision": "买入金额不足 5 USDT，跳过", "detail": {}})
        return
    if not live:
        events.append({"state": "HEDGED", "decision": "未发送", "detail": {"asset": "USDT", "action": "collect"}})
        events.append(
            {
                "state": "HEDGED",
                "decision": "未发送",
                "detail": {"symbol": "BFUSDUSDT", "side": "BUY", "quoteOrderQty": _num(planned), "sideEffectType": "NO_SIDE_EFFECT"},
            }
        )
        return
    _check_guard()
    try:
        exchange.collect_usdt()
        events.append({"state": "HEDGED", "decision": "已归集", "detail": {"asset": "USDT"}})
    except BinanceAPIError as exc:
        events.append({"state": "HEDGED", "decision": "归集被拒，按现有余额", "detail": {"error": str(exc)}})
    free = _asset_free(exchange, "USDT")
    amount = min(planned, free).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    if amount < 5:
        events.append({"state": "HEDGED", "decision": "可花 USDT 不足 5，跳过买入", "detail": {"free": _num(free)}})
        return
    order = {
        "symbol": "BFUSDUSDT",
        "side": "BUY",
        "type": "MARKET",
        "quoteOrderQty": _num(amount),
        "sideEffectType": "NO_SIDE_EFFECT",
        "new_client_order_id": _client_id("bB", task["id"], 5),
    }
    _submit_margin(exchange, True, order, events)


def _planned_buy(task, params, account, winner, long_leg, short_leg, rate, cvr, existing) -> Decimal:
    equity = _d(account.get("accountEquity") or 0)
    fee = winner.notional * _d(params["fee_rate"])
    mm = (long_leg.notional + short_leg.notional) * rate
    return buy_quote(
        realized=winner.upnl,
        fee=fee,
        equity=equity,
        existing=existing,
        multiple=params["max_bfusd_multiple"],
        mm=mm,
        kill=params["kill_unimmr"],
        shock_pct=params["bfusd_shock_pct"],
        cvr=cvr,
    )


def _check_guard() -> None:
    guard = getattr(_GUARD, "fn", None)
    if guard is None:
        return
    reason = guard()
    if reason:
        raise _Halt(reason)


def _submit(exchange, live, order, events, state) -> None:
    if not live:
        events.append({"state": state, "decision": "未发送", "detail": order})
        return
    _check_guard()
    try:
        result = exchange.place_um(**order)
    except BinanceAPIError as exc:
        if _is_timeout(exc):
            result = _query_once(exchange, order)
        elif exc.code in _NO_RETRY:
            raise _Stop(str(exc)) from exc
        else:
            raise _Stop(str(exc)) from exc
    if str(result.get("status") or "") != "FILLED":
        result = _query_once(exchange, order)
    events.append({"state": state, "decision": "已发送", "detail": {**order, "orderId": result.get("orderId")}})


def _submit_margin(exchange, live, order, events) -> None:
    if not live:
        events.append({"state": "HEDGED", "decision": "未发送", "detail": order})
        return
    _check_guard()
    try:
        result = exchange.margin_order(**order)
    except BinanceAPIError as exc:
        raise _Stop(str(exc)) from exc
    events.append({"state": "HEDGED", "decision": "已发送", "detail": {**order, "orderId": result.get("orderId")}})


def _query_once(exchange, order):
    result = exchange.query_um(order["symbol"], order["new_client_order_id"])
    if str(result.get("status")) != "FILLED":
        raise _Stop("查单未成交，未发第二张")
    return result


def _close_opened_slice(task, exchange, live, events, opened, seq) -> bool:
    if not opened:
        return False
    side, qty = opened
    try:
        _submit(exchange, live, _close_order(task, side, qty, seq), events, "FLAT")
    except _Stop as exc:
        events.append({"state": "NAKED", "decision": "平掉本轮第一笔失败", "detail": {"error": str(exc)}})
        return False
    events.append({"state": "FLAT", "decision": "平掉本轮第一笔", "detail": {"positionSide": side, "quantity": _num(qty)}})
    return True


def _force_close(task, exchange, live, events, side, qty, seq) -> None:
    if qty <= 0:
        return
    try:
        _submit(exchange, live, _close_order(task, side, qty, seq), events, "FLAT")
    except _Stop as exc:
        events.append({"state": "NAKED", "decision": "剩余腿未平掉", "detail": {"error": str(exc), "positionSide": side}})
        return
    events.append({"state": "FLAT", "decision": "已平掉剩余腿", "detail": {"positionSide": side, "quantity": _num(qty)}})


def _naked_too_long(started, clock, params) -> bool:
    return (clock() - started) * 1000 > _d(params["max_naked_ms"])


def _open_order(task, side, qty, seq):
    closing = False
    return _um_order(task, side, qty, seq, closing)


def _close_order(task, side, qty, seq):
    return _um_order(task, side, qty, seq, True)


def _um_order(task, side, qty, seq, closing):
    if side == "LONG":
        trade_side = "SELL" if closing else "BUY"
        prefix = "cL" if closing else "oL"
    else:
        trade_side = "BUY" if closing else "SELL"
        prefix = "cS" if closing else "oS"
    return {
        "symbol": task["symbol"],
        "side": trade_side,
        "positionSide": side,
        "type": "MARKET",
        "quantity": _num(qty),
        "new_client_order_id": _client_id(prefix, task["id"], seq),
    }


def _legs(exchange, symbol):
    long_leg = Leg(Decimal(0), Decimal(0), Decimal(0), Decimal(0))
    short_leg = Leg(Decimal(0), Decimal(0), Decimal(0), Decimal(0))
    for row in exchange.positions(symbol):
        if row.get("symbol") not in {None, symbol}:
            continue
        side = str(row.get("positionSide") or "BOTH")
        amount = _d(row.get("positionAmt") or 0)
        if side == "BOTH":
            side = "LONG" if amount >= 0 else "SHORT"
        qty = abs(amount)
        leg = Leg(qty, _d(row.get("entryPrice") or 0), _d(row.get("markPrice") or 0), _d(row.get("unRealizedProfit") or 0))
        if side == "LONG":
            long_leg = leg
        elif side == "SHORT":
            short_leg = leg
    return long_leg, short_leg


def _quantities(exchange, symbol):
    long_leg, short_leg = _legs(exchange, symbol)
    return long_leg.qty, short_leg.qty


def _asset_total(exchange, asset: str) -> Decimal:
    for row in exchange.balances():
        if row.get("asset") == asset:
            return _d(row.get("totalWalletBalance") or 0)
    return Decimal(0)


def _asset_free(exchange, asset: str) -> Decimal:
    for row in exchange.balances():
        if row.get("asset") == asset:
            return _d(row.get("crossMarginFree") or 0)
    return Decimal(0)


def _read_account(exchange, live):
    try:
        account = exchange.account()
        mode = exchange.position_mode()
        return account, bool(mode.get("dualSidePosition"))
    except BinanceAPIError:
        if live:
            raise
        return {"accountEquity": "0", "uniMMR": "0", "accountStatus": "NORMAL", "_fallback": True}, True


def _params(task) -> dict:
    raw = task.get("params") or {}
    if isinstance(raw, str):
        import json

        raw = json.loads(raw or "{}")
    merged = dict(_DEFAULTS)
    merged.update({key: str(value) for key, value in raw.items()})
    return merged


def _client_id(prefix: str, task_id, seq: int) -> str:
    text = f"h{prefix}{task_id}n{seq}"
    return text[:32]


def _is_timeout(exc: BinanceAPIError) -> bool:
    return "超时" in str(exc)


def _d(value) -> Decimal:
    return Decimal(str(value))


def _num(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class _Stop(Exception):
    pass


class _Halt(Exception):
    pass
