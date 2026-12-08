from __future__ import annotations

from decimal import Decimal

from binance_trader.client import BinanceAPIError
from binance_trader.um import build_um_order

_TRANSFER_TYPES = {"SPOT", "MARGIN"}


class HedgeExchange:
    """一个账户的读接口和本策略允许的写操作。不调用提现和理财。划款只在本主账号和名下子账号之间。"""

    def __init__(self, settings=None, um=None, spot=None, account=None, audit=None):
        if um is None:
            from binance_trader.config import load_settings, make_client, make_um_api

            settings = settings or load_settings()
            um = make_um_api(settings)
            spot = make_client(settings, "spot")
        self.um = um
        self.spot = spot
        self.account_info = account
        self.alias = account.alias if account is not None else "master"
        self.audit = audit

    def _write(self, client, method: str, path: str, params: dict):
        try:
            result = client.request(method, path, params, signed=True)
        except BinanceAPIError as exc:
            self._log(method, path, params, exc.http_status, exc.code, None, str(exc))
            raise
        order_id = None
        if isinstance(result, dict):
            order_id = result.get("orderId") or result.get("tranId")
        self._log(method, path, params, 200, None, order_id, "")
        return result

    def _log(self, method, path, params, status, code, order_id, error):
        if self.audit is None:
            return
        try:
            self.audit(account=self.alias, method=method, path=path, params=params, http_status=status, code=code, order_id=order_id, error=error)
        except Exception:
            pass

    def account(self):
        return self.um.account()

    def position_mode(self):
        return self.um.position_mode()

    def positions(self, symbol=None):
        return self.um.positions(symbol)

    def balances(self):
        return self.um.client.request("GET", "/papi/v1/balance", signed=True)

    def book(self, symbol: str):
        return self.um.market.request("GET", "/fapi/v1/depth", {"symbol": symbol, "limit": 5})

    def open_orders(self, symbol: str | None = None):
        if symbol:
            return self.um.open_orders(symbol)
        return self.um.client.request("GET", "/papi/v1/um/openOrders", signed=True)

    def filters(self, symbol: str) -> dict:
        info = self.um.exchange_info(symbol)
        symbols = info.get("symbols") or []
        if not symbols:
            raise ValueError("没有交易规则")
        step = min_qty = None
        for item in symbols[0].get("filters", []):
            if item.get("filterType") == "LOT_SIZE":
                step = Decimal(item["stepSize"])
                min_qty = Decimal(item["minQty"])
        if step is None:
            raise ValueError("没有步长")
        return {"step": step, "min_qty": min_qty}

    def mark_price(self, symbol: str) -> Decimal:
        data = self.um.market.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})
        return Decimal(str(data.get("markPrice") or 0))

    def mm_rate(self, symbol: str, notional) -> Decimal:
        data = self.um.client.request("GET", "/papi/v1/um/leverageBracket", {"symbol": symbol}, signed=True)
        if isinstance(data, list):
            data = data[0] if data else {}
        brackets = data.get("brackets") or []
        chosen = None
        size = Decimal(str(notional))
        for bracket in brackets:
            chosen = bracket
            if size <= Decimal(str(bracket.get("notionalCap"))):
                break
        if not chosen:
            raise ValueError("没有杠杆档")
        return Decimal(str(chosen["maintMarginRatio"]))

    def collateral_rate(self, asset: str = "RWUSD") -> Decimal:
        rows = self.spot.request("GET", "/sapi/v1/portfolio/collateralRate", signed=True)
        for row in rows if isinstance(rows, list) else []:
            if row.get("asset") == asset:
                return Decimal(str(row.get("collateralRate")))
        return Decimal("1")

    def api_restrictions(self):
        return self.spot.request("GET", "/sapi/v1/account/apiRestrictions", signed=True)

    def sub_accounts(self):
        data = self.spot.request("GET", "/sapi/v1/sub-account/list", {"limit": 200}, signed=True)
        return data.get("subAccounts") or [] if isinstance(data, dict) else []

    def spot_free(self, asset: str) -> Decimal:
        data = self.spot.request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)
        for row in data.get("balances") or [] if isinstance(data, dict) else []:
            if row.get("asset") == asset:
                return Decimal(str(row.get("free") or 0))
        return Decimal(0)

    def place_um(self, **order):
        params = build_um_order(
            symbol=order["symbol"],
            side=order["side"],
            order_type=order.get("type") or "MARKET",
            quantity=order["quantity"],
            position_side=order.get("positionSide"),
            new_client_order_id=order.get("new_client_order_id"),
        )
        params["newOrderRespType"] = "RESULT"
        return self._write(self.um.client, "POST", "/papi/v1/um/order", params)

    def query_um(self, symbol: str, client_order_id: str):
        return self.um.get_order(symbol, client_order_id=client_order_id)

    def set_dual(self):
        return self._write(self.um.client, "POST", "/papi/v1/um/positionSide/dual", {"dualSidePosition": "true"})

    def set_leverage(self, symbol: str, leverage: int):
        from binance_trader.um import validate_leverage

        return self._write(self.um.client, "POST", "/papi/v1/um/leverage", {"symbol": symbol, "leverage": validate_leverage(int(leverage))})

    def cancel_all(self, symbol: str):
        return self._write(self.um.client, "DELETE", "/papi/v1/um/allOpenOrders", {"symbol": symbol})

    def collect_usdt(self):
        return self._write(self.um.client, "POST", "/papi/v1/asset-collection", {"asset": "USDT"})

    def margin_order(self, **order):
        params = {key: value for key, value in order.items() if key != "new_client_order_id"}
        params["sideEffectType"] = "NO_SIDE_EFFECT"
        if "newClientOrderId" not in params and order.get("new_client_order_id"):
            params["newClientOrderId"] = order["new_client_order_id"]
        return self._write(self.um.client, "POST", "/papi/v1/margin/order", params)

    def universal_transfer(self, *, from_email, to_email, from_type, to_type, asset, amount, client_tran_id):
        if self.account_info is not None and self.account_info.role != "master":
            raise ValueError("只有主账号能发起主子账号划款")
        if from_type not in _TRANSFER_TYPES or to_type not in _TRANSFER_TYPES:
            raise ValueError("钱包只能是 SPOT 或 MARGIN")
        if bool(from_email) == bool(to_email):
            raise ValueError("划款必须一端是主账号、一端是子账号")
        params = {
            "fromEmail": from_email or None,
            "toEmail": to_email or None,
            "fromAccountType": from_type,
            "toAccountType": to_type,
            "asset": asset,
            "amount": amount,
            "clientTranId": client_tran_id,
        }
        return self._write(self.spot, "POST", "/sapi/v1/sub-account/universalTransfer", params)

    def transfer_history(self, *, from_email=None, to_email=None, client_tran_id=None, limit=50):
        params = {"fromEmail": from_email, "toEmail": to_email, "clientTranId": client_tran_id, "limit": limit}
        data = self.spot.request("GET", "/sapi/v1/sub-account/universalTransfer", params, signed=True)
        if isinstance(data, dict):
            return data.get("result") or []
        return data if isinstance(data, list) else []


class SnapshotExchange:
    """网络不可用时，预检只读本地快照，任何下单调用都会拒绝。"""

    def __init__(self, store, alias: str = "master"):
        positions = store.get_snapshot(f"positions:{alias}") or {}
        account = store.get_snapshot(f"account:{alias}") or {}
        self.alias = alias
        self.rows = (positions.get("payload") or {}).get("raw") or []
        self.account_payload = account.get("payload") or {}

    def account(self):
        payload = self.account_payload
        return {
            "accountEquity": payload.get("equity") or "0",
            "uniMMR": payload.get("uniMMR") or "0",
            "accountStatus": payload.get("status") or "NORMAL",
            "accountMaintMargin": payload.get("maint") or "0",
        }

    def position_mode(self):
        return {"dualSidePosition": True}

    def positions(self, symbol=None):
        if symbol is None:
            return list(self.rows)
        return [row for row in self.rows if row.get("symbol") == symbol]

    def balances(self):
        return self.account_payload.get("assets_raw") or []

    def book(self, symbol):
        return {"bids": [], "asks": []}

    def open_orders(self, symbol=None):
        return []

    def filters(self, symbol):
        return {"step": Decimal("0.001"), "min_qty": Decimal("0.001")}

    def mark_price(self, symbol):
        return Decimal(0)

    def mm_rate(self, symbol, notional):
        return Decimal("0.004")

    def collateral_rate(self, asset="RWUSD"):
        return Decimal("1")

    def place_um(self, **order):
        raise BinanceAPIError("预检不会下单")

    def query_um(self, symbol, client_order_id):
        raise BinanceAPIError("预检不会下单")

    def set_leverage(self, symbol, leverage):
        raise BinanceAPIError("预检不会下单")

    def collect_usdt(self):
        raise BinanceAPIError("预检不会下单")

    def margin_order(self, **order):
        raise BinanceAPIError("预检不会下单")
