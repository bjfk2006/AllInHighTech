from __future__ import annotations

from decimal import Decimal, ROUND_DOWN

MIN_BFUSD_QUOTE = Decimal("5")
_STABLE = {"USDT", "USDC", "RWUSD", "BFUSD", "BUSD", "FDUSD"}


def round_trip_cost(notional, fee_rate) -> Decimal:
    """平掉盈利腿再按同样数量重开，两边市价手续费。"""
    return _d(notional) * _d(fee_rate) * 2


def shock_uni_mmr(equity, loser_notional, shock_pct, mm_rate, haircut=0) -> Decimal:
    """只留亏损腿，再逆向波动 shock_pct 后的 uniMMR。haircut 是 BFUSD 抵押折价。"""
    equity_after = _d(equity) - _d(loser_notional) * _d(shock_pct) - _d(haircut)
    maintenance = _d(loser_notional) * (1 + _d(shock_pct)) * _d(mm_rate)
    if maintenance <= 0:
        raise ValueError("维持保证金必须大于 0")
    return equity_after / maintenance


def buy_quote(realized, fee, equity, mm, kill, shock_pct, cvr) -> Decimal:
    """已实现盈利，以及 BFUSD 下跌后 uniMMR 仍过闸门所能买的金额，取较小值。不足 5 USDT 返回 0。"""
    raw = _d(realized) - _d(fee)
    room = _d(equity) - _d(kill) * _d(mm)
    penalty = (Decimal(1) - _d(cvr)) + _d(shock_pct)
    caps = [raw]
    if penalty > 0:
        caps.append(room / penalty if room > 0 else Decimal(0))
    amount = min(caps)
    if amount < MIN_BFUSD_QUOTE:
        return Decimal(0)
    return amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def validate_open_qty(target, slice_qty, step=None):
    target_qty = _d(target)
    slice_size = _d(slice_qty)
    if target_qty <= 0 or slice_size <= 0:
        raise ValueError("数量必须大于 0")
    if target_qty % slice_size != 0:
        raise ValueError("目标仓位必须是单笔数量的整数倍")
    if step is not None:
        step_size = _d(step)
        if slice_size < step_size or slice_size % step_size != 0:
            raise ValueError("单笔数量小于交易所步长或不是步长的整数倍")
    return target_qty, slice_size


def eligibility(dual, status, read_error):
    if read_error:
        return None, str(read_error)
    if not dual:
        return False, "不是双向持仓"
    if status != "NORMAL":
        return False, f"账户状态为 {status}"
    return True, ""


def summarize_positions(rows) -> dict:
    grouped: dict[str, dict] = {}
    for row in rows:
        symbol = str(row["symbol"])
        side = str(row.get("positionSide") or "BOTH")
        qty = abs(_d(row.get("positionAmt") or 0))
        upnl = _d(row.get("unRealizedProfit") or 0)
        if side == "BOTH":
            side = "LONG" if _d(row.get("positionAmt") or 0) >= 0 else "SHORT"
        if qty == 0 and upnl == 0:
            continue
        entry = _d(row.get("entryPrice") or 0)
        mark = _d(row.get("markPrice") or 0)
        change = (mark - entry) / entry if entry else Decimal(0)
        grouped.setdefault(symbol, {})[side] = {
            "qty": _num(qty),
            "entry": _num(entry),
            "mark": _num(mark),
            "upnl": _money(upnl),
            "leverage": str(row.get("leverage") or ""),
            "change_pct": _money(change * 100),
            "notional": _money(qty * mark),
            "cost": _money(qty * entry),
            "_qty": qty,
            "_upnl": upnl,
            "_notional": qty * mark,
        }
    contracts = []
    quotes: dict[str, dict] = {}
    for symbol, legs in grouped.items():
        long_leg = legs.get("LONG")
        short_leg = legs.get("SHORT")
        long_qty = long_leg["_qty"] if long_leg else Decimal(0)
        short_qty = short_leg["_qty"] if short_leg else Decimal(0)
        if long_qty == 0 and short_qty == 0:
            continue
        balanced = long_qty == short_qty and long_qty > 0
        quote = "USDC" if symbol.endswith("USDC") else "USDT"
        contracts.append(
            {
                "symbol": symbol,
                "quote": quote,
                "long": _public_leg(long_leg),
                "short": _public_leg(short_leg),
                "net_qty": _num(long_qty - short_qty),
                "balanced": balanced,
                "label": "两腿已平" if balanced else "",
            }
        )
        bucket = quotes.setdefault(
            quote,
            {"quote": quote, "long_notional": Decimal(0), "short_notional": Decimal(0), "gain": Decimal(0), "loss": Decimal(0)},
        )
        for leg in (long_leg, short_leg):
            if not leg:
                continue
            if leg is long_leg:
                bucket["long_notional"] += leg["_notional"]
            else:
                bucket["short_notional"] += leg["_notional"]
            if leg["_upnl"] >= 0:
                bucket["gain"] += leg["_upnl"]
            else:
                bucket["loss"] += leg["_upnl"]
    quote_rows = []
    for bucket in quotes.values():
        gross = bucket["long_notional"] + bucket["short_notional"]
        quote_rows.append(
            {
                "quote": bucket["quote"],
                "long_notional": _money(bucket["long_notional"]),
                "short_notional": _money(bucket["short_notional"]),
                "gross": _money(gross),
                "gain": _money(bucket["gain"]),
                "loss": _money(bucket["loss"]),
                "net": _money(bucket["gain"] + bucket["loss"]),
            }
        )
    return {
        "contracts": contracts,
        "quotes": quote_rows,
        "balanced_count": sum(1 for item in contracts if item["balanced"]),
        "contract_count": len(contracts),
    }


def summarize_assets(rows) -> tuple[list[dict], str]:
    items = []
    for row in rows:
        total = _d(row.get("totalWalletBalance") or 0)
        if total == 0:
            continue
        asset = str(row.get("asset") or "")
        items.append(
            {
                "asset": asset,
                "total": _num(total),
                "cross_margin_free": _num(_d(row.get("crossMarginFree") or 0)),
                "um_wallet": _num(_d(row.get("umWalletBalance") or 0)),
                "priced": asset in _STABLE,
            }
        )
    priced = sum(1 for item in items if item["priced"])
    return items, f"{priced}/{len(items)}"


def _public_leg(leg):
    if not leg:
        return None
    return {key: value for key, value in leg.items() if not key.startswith("_")}


def _d(value) -> Decimal:
    return Decimal(str(value))


def _num(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _money(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")
