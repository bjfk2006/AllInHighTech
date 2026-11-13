from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass

from binance_trader.client import BinanceAPIError, BinanceClient, KeepAliveTransport

_ALIAS = re.compile(r"^[a-z0-9_]{1,16}$")
_ROLES = {"master", "sub"}


@dataclass(frozen=True)
class Account:
    alias: str
    role: str
    email: str
    key: str
    secret: str

    def public(self) -> dict:
        return {"alias": self.alias, "role": self.role, "email": self.email, "has_key": bool(self.key and self.secret)}


def load_accounts(env=None) -> dict[str, Account]:
    env = os.environ if env is None else env
    names = [item.strip().lower() for item in (env.get("HEDGE_ACCOUNTS") or "").split(",") if item.strip()]
    if not names:
        return {
            "master": Account("master", "master", env.get("HEDGE_ACCOUNT_MASTER_EMAIL", ""), env.get("BINANCE_API_KEY", ""), env.get("BINANCE_API_SECRET", ""))
        }
    found: dict[str, Account] = {}
    for name in names:
        if not _ALIAS.fullmatch(name):
            raise ValueError(f"账户别名 {name} 只能是 1 到 16 位小写字母、数字、下划线")
        if name in found:
            raise ValueError(f"账户别名 {name} 重复")
        prefix = f"HEDGE_ACCOUNT_{name.upper()}_"
        role = (env.get(prefix + "ROLE") or ("master" if name == "master" else "sub")).lower()
        if role not in _ROLES:
            raise ValueError(f"账户 {name} 的角色只能是 master 或 sub")
        key = env.get(prefix + "KEY", "")
        secret = env.get(prefix + "SECRET", "")
        if role == "master" and not key:
            key = env.get("BINANCE_API_KEY", "")
            secret = env.get("BINANCE_API_SECRET", "")
        email = env.get(prefix + "EMAIL", "")
        if role == "sub" and not email:
            raise ValueError(f"子账号 {name} 需要 {prefix}EMAIL")
        found[name] = Account(name, role, email, key, secret)
    masters = [item for item in found.values() if item.role == "master"]
    if len(masters) != 1:
        raise ValueError("HEDGE_ACCOUNTS 里必须有且只有一个主账号")
    return found


def master_of(accounts: dict[str, Account]) -> Account:
    for account in accounts.values():
        if account.role == "master":
            return account
    raise ValueError("没有主账号")


class Exchanges:
    """按账户别名缓存交易所对象。每个账户一组长连接，下单时少一次握手。"""

    def __init__(self, accounts: dict[str, Account] | None = None, settings=None, audit=None):
        from binance_trader.config import load_settings

        self.settings = settings or load_settings()
        self.accounts = accounts if accounts is not None else load_accounts()
        self.audit = audit
        self._lock = threading.Lock()
        self._cache: dict = {}
        self.public = BinanceClient(
            "", "", self.settings.fapi_base_url, recv_window=self.settings.recv_window, time_path="/fapi/v1/time", timeout=8, transport=KeepAliveTransport()
        )

    def get(self, alias: str):
        from binance_trader.hedge.exchange import HedgeExchange
        from binance_trader.um import UmAPI

        account = self.accounts.get(alias)
        if account is None:
            raise ValueError(f"没有账户 {alias}")
        if not account.key or not account.secret:
            raise BinanceAPIError(f"账户 {alias} 没有配置 API Key")
        with self._lock:
            found = self._cache.get(alias)
            if found is not None:
                return found
            transport = KeepAliveTransport()
            settings = self.settings
            market = BinanceClient(account.key, account.secret, settings.fapi_base_url, recv_window=settings.recv_window, time_path="/fapi/v1/time", transport=transport)
            trade = BinanceClient(account.key, account.secret, settings.papi_base_url, recv_window=settings.recv_window, time_path="/papi/v1/ping", transport=transport, time_source=market)
            spot = BinanceClient(account.key, account.secret, settings.spot_base_url, recv_window=settings.recv_window, time_path="/api/v3/time", transport=transport)
            exchange = HedgeExchange(um=UmAPI(trade, market), spot=spot, account=account, audit=self.audit)
            try:
                offset = market.sync_time()
                trade.offset_ms = spot.offset_ms = offset
            except (BinanceAPIError, KeyError, ValueError):
                pass
            self._cache[alias] = exchange
            return exchange
