from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from binance_trader.client import BinanceAPIError

_ASSET = re.compile(r"^[A-Z0-9]{2,12}$")
_WALLETS = {"SPOT", "MARGIN"}
_STABLE = {"USDT", "USDC", "RWUSD", "BFUSD", "FDUSD"}
_DIRECTIONS = {"to_sub": "主账号 → 子账号", "to_master": "子账号 → 主账号"}


def transfer_fields(body: dict, accounts: dict) -> dict:
    direction = body.get("direction")
    if direction not in _DIRECTIONS:
        raise ValueError("方向只能是主账号转子账号，或子账号转主账号")
    sub = accounts.get(str(body.get("sub") or ""))
    if sub is None or sub.role != "sub":
        raise ValueError("请选择一个子账号")
    asset = str(body.get("asset") or "USDT").upper()
    if not _ASSET.fullmatch(asset):
        raise ValueError("币种格式不正确")
    try:
        amount = Decimal(str(body.get("amount") or "").strip())
    except InvalidOperation as exc:
        raise ValueError("金额格式不正确") from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError("金额必须大于 0")
    if -amount.as_tuple().exponent > 8:
        raise ValueError("金额最多 8 位小数")
    from_type = str(body.get("from_type") or "MARGIN").upper()
    to_type = str(body.get("to_type") or "MARGIN").upper()
    if from_type not in _WALLETS or to_type not in _WALLETS:
        raise ValueError("钱包只能是现货 SPOT 或统一账户杠杆钱包 MARGIN")
    source = _master_alias(accounts) if direction == "to_sub" else sub.alias
    return {
        "direction": direction,
        "sub": sub.alias,
        "sub_email": sub.email,
        "source": source,
        "asset": asset,
        "amount": _num(amount),
        "from_type": from_type,
        "to_type": to_type,
    }


def check_source(fields: dict, source_exchange, min_unimmr: Decimal) -> dict:
    """金额不能超过源钱包可用。源是统一账户时，转出后 uniMMR 不能低于下限。"""
    amount = Decimal(fields["amount"])
    available = wallet_free(source_exchange, fields["from_type"], fields["asset"])
    if amount > available:
        raise ValueError(f"源钱包 {fields['from_type']} 可用 {fields['asset']} 只有 {_num(available)}")
    info = {"available": _num(available)}
    if fields["from_type"] == "MARGIN" and fields["asset"] in _STABLE:
        account = source_exchange.account()
        maint = Decimal(str(account.get("accountMaintMargin") or 0))
        equity = Decimal(str(account.get("accountEquity") or 0))
        if maint > 0:
            after = (equity - amount) / maint
            info["unimmr_after"] = _num(after.quantize(Decimal("0.01")))
            if after < min_unimmr:
                raise ValueError(f"转出后保证金率约 {info['unimmr_after']}，低于 {_num(min_unimmr)}，不划")
    return info


def wallet_free(exchange, wallet: str, asset: str) -> Decimal:
    if wallet == "SPOT":
        return exchange.spot_free(asset)
    for row in exchange.balances():
        if row.get("asset") == asset:
            return Decimal(str(row.get("crossMarginFree") or 0))
    return Decimal(0)


def wallet_balances(exchange, asset: str) -> dict:
    found = {}
    for wallet in sorted(_WALLETS):
        try:
            found[wallet] = _num(wallet_free(exchange, wallet, asset))
        except (BinanceAPIError, ValueError) as exc:
            found[wallet] = None
            found[wallet + "_error"] = str(exc)
    return found


def run_transfer(task: dict, exchange, live: bool, events) -> "Result":
    from binance_trader.hedge.machine import Result, _check_guard

    params = task.get("params") or {}
    client_tran_id = f"ht{task['id']}"
    to_sub = params["direction"] == "to_sub"
    request = {
        "from_email": "" if to_sub else params["sub_email"],
        "to_email": params["sub_email"] if to_sub else "",
        "from_type": params["from_type"],
        "to_type": params["to_type"],
        "asset": params["asset"],
        "amount": params["amount"],
        "client_tran_id": client_tran_id,
    }
    detail = {**request, "direction": params["direction"], "sub": params["sub"]}
    if not live:
        events.append({"state": "TRANSFER", "decision": "未发送", "detail": detail})
        return Result("succeeded", "", events)
    _check_guard()
    try:
        result = exchange.universal_transfer(**request)
    except BinanceAPIError as exc:
        if "超时" not in str(exc) and "网络错误" not in str(exc):
            events.append({"state": "TRANSFER", "decision": "划款失败", "detail": {**detail, "error": str(exc)}})
            return Result("failed", str(exc), events)
        found = _query(exchange, request)
        if found is None:
            events.append({"state": "TRANSFER", "decision": "划款未确认", "detail": {**detail, "error": str(exc)}})
            return Result("failed", "请求超时，查不到这笔划款。没有重发，请到币安核对", events)
        result = found
    tran_id = result.get("tranId") if isinstance(result, dict) else None
    status = str(result.get("status") or "SUCCESS") if isinstance(result, dict) else "SUCCESS"
    events.append({"state": "TRANSFER", "decision": "已划款", "detail": {**detail, "tranId": tran_id, "status": status}})
    return Result("succeeded", "", events)


def _query(exchange, request):
    email = request["to_email"] or None
    from_email = request["from_email"] or None
    try:
        rows = exchange.transfer_history(from_email=from_email, to_email=None if from_email else email, client_tran_id=request["client_tran_id"])
    except BinanceAPIError:
        return None
    for row in rows:
        if str(row.get("clientTranId") or "") == request["client_tran_id"]:
            return row
    return None


def _master_alias(accounts: dict) -> str:
    for account in accounts.values():
        if account.role == "master":
            return account.alias
    raise ValueError("没有主账号")


def _num(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
