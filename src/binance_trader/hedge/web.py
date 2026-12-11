from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from binance_trader.client import BinanceAPIError
from binance_trader.config import load_env_file
from binance_trader.hedge.accounts import Exchanges, master_of
from binance_trader.hedge.alerts import Alerter, risk_level
from binance_trader.hedge.exchange import SnapshotExchange
from binance_trader.hedge.halt import flatten_all
from binance_trader.hedge.machine import _DEFAULTS, run_task
from binance_trader.hedge.market import MarketCache, position_view
from binance_trader.hedge.math import eligibility, summarize_assets, summarize_positions
from binance_trader.hedge.store import DEFAULT_SETTINGS, Store
from binance_trader.hedge.transfer import check_source, transfer_fields, wallet_balances

_STATIC = Path(__file__).resolve().parent / "static"
_FILES = {
    "layout.css": "text/css; charset=utf-8",
    "common.js": "text/javascript; charset=utf-8",
    "execute.js": "text/javascript; charset=utf-8",
    "account.js": "text/javascript; charset=utf-8",
    "market.js": "text/javascript; charset=utf-8",
    "transfer.js": "text/javascript; charset=utf-8",
    "settings.js": "text/javascript; charset=utf-8",
}
_PAGES = {
    "/": "index.html",
    "/queue": "index.html",
    "/history": "index.html",
    "/account": "account.html",
    "/market": "market.html",
    "/transfer": "transfer.html",
    "/settings": "settings.html",
}
_SNAPSHOT_KINDS = ("account", "positions", "book", "orders", "health", "risk")
_EARN_ASSETS = {"RWUSD", "BFUSD"}


def serve(db: str, host: str, port: int) -> None:
    bind = _bind_host(host)
    server = make_server(db, port, host=bind)
    print(f"对冲操作台 http://{bind}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            self._get()
        except (ValueError, BinanceAPIError) as exc:
            self._json(400, {"error": str(exc)})

    def _get(self):
        url = urlparse(self.path)
        path = url.path
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if path == "/login":
            if self._user():
                self._redirect("/")
                return
            self._file("login.html", "text/html; charset=utf-8")
            return
        if path == "/static/layout.css":
            self._file("layout.css", _FILES["layout.css"])
            return
        if not self._user():
            if path.startswith("/api/"):
                self._json(401, {"error": "请先登录"})
            else:
                self._redirect("/login")
            return
        server = self.server
        store = server.store
        if path in _PAGES:
            self._file(_PAGES[path], "text/html; charset=utf-8")
        elif path == "/stub":
            self._stub()
        elif path.startswith("/static/"):
            name = path.split("/", 2)[-1]
            if name not in _FILES:
                self._json(404, {"error": "没有这个文件"})
                return
            self._file(name, _FILES[name])
        elif path == "/api/session":
            self._json(200, {"user": self._user(), "csrf": self._csrf()})
        elif path == "/api/bootstrap":
            self._json(200, _bootstrap(server, self._alias(query.get("account"))))
        elif path == "/api/tasks":
            status = query.get("status") or None
            limit = int(query.get("limit") or "50")
            self._json(200, {"tasks": store.list_tasks(status=status, limit=limit)})
        elif path.startswith("/api/tasks/") and path.endswith("/events"):
            task_id = int(path.split("/")[3])
            self._json(200, {"events": store.events(task_id, limit=100)})
        elif path == "/api/market":
            self._json(200, _market(server, self._alias(query.get("account")), _symbol(query.get("symbol") or "BTCUSDT")))
        elif path == "/api/accounts":
            self._json(200, {"accounts": _accounts_view(server)})
        elif path == "/api/transfer/balances":
            self._json(200, _transfer_balances(server, query.get("sub") or "", (query.get("asset") or "USDT").upper()))
        elif path == "/api/transfers":
            self._json(200, _transfer_history(server))
        elif path == "/api/settings":
            self._json(200, {"settings": store.settings(), "feishu": server.alerter.configured})
        elif path == "/api/alerts":
            self._json(200, {"alerts": store.alerts(limit=100)})
        elif path == "/api/audit":
            self._json(200, {"audit": store.audit(limit=100)})
        else:
            self._json(404, {"error": "没有这个地址"})

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            body = self._body()
            if path == "/api/login":
                self._login(body)
                return
            if path == "/api/logout":
                self._json(200, {"ok": True}, cookie=_clear_cookie())
                return
            if not self._user():
                self._json(401, {"error": "请先登录"})
                return
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token") or "", self._csrf()):
                self._json(403, {"error": "页面已过期，请刷新后再操作"})
                return
            routes = {
                "/api/tasks": self._create_task,
                "/api/refresh": self._refresh,
                "/api/accounts/check": self._check_accounts,
                "/api/dual": self._dual,
                "/api/collect": self._collect,
                "/api/transfer": self._transfer,
                "/api/halt": self._halt,
                "/api/resume": self._resume,
                "/api/settings": self._settings,
            }
            handler = routes.get(path)
            if handler is None:
                self._json(404, {"error": "没有这个地址"})
                return
            handler(body)
        except (ValueError, KeyError, json.JSONDecodeError, BinanceAPIError) as exc:
            self._json(400, {"error": str(exc)})

    def log_message(self, fmt, *args):
        return

    def _alias(self, value) -> str:
        accounts = self.server.exchanges.accounts
        if value:
            if value not in accounts:
                raise ValueError(f"没有账户 {value}")
            return value
        return master_of(accounts).alias

    def _create_task(self, body: dict) -> None:
        server = self.server
        alias = self._alias(body.get("account"))
        fields = _fields(body, server.store.settings())
        fields["account"] = alias
        exchange, state, reason = _probe(server, alias)
        if state is False:
            self._json(400, {"error": reason or "账户不能交易"})
            return
        action = body.get("action") or "preview"
        live = bool(body.get("live"))
        if action == "start" and not live:
            action = "preview"
        if action in {"queue", "start"}:
            if state is not True:
                self._json(400, {"error": reason or "还没确认账户是双向持仓"})
                return
            if live and server.store.halted():
                self._json(400, {"error": "已暂停交易。先在顶栏点「恢复交易」"})
                return
            if live and fields["kind"] == "open":
                _check_notional(server, fields)
        if action == "preview":
            task = _preview(server.store, fields, exchange)
        elif action in {"queue", "start"}:
            task = server.store.create_task(**fields, live=live)
        else:
            self._json(400, {"error": "动作只能是预检、加入队列或开始执行"})
            return
        self._json(200, {"task": task, "events": server.store.events(task["id"], limit=20)})

    def _refresh(self, body: dict) -> None:
        server = self.server
        alias = self._alias(body.get("account"))
        symbol = _symbol(body.get("symbol") or "BTCUSDT")
        try:
            _write_snapshots(server, alias, symbol)
        except Exception as exc:
            self._json(200, {"ok": False, "error": str(exc), "bootstrap": _bootstrap(server, alias)})
            return
        self._json(200, {"ok": True, "bootstrap": _bootstrap(server, alias)})

    def _check_accounts(self, body: dict) -> None:
        server = self.server
        for alias in server.exchanges.accounts:
            server.store.set_snapshot(f"health:{alias}", _health(server, alias))
        self._json(200, {"accounts": _accounts_view(server)})

    def _dual(self, body: dict) -> None:
        server = self.server
        alias = self._alias(body.get("account"))
        exchange = server.exchanges.get(alias)
        if exchange.position_mode().get("dualSidePosition"):
            self._json(200, {"ok": True, "message": "已经是双向持仓"})
            return
        open_positions = [row for row in exchange.positions() if Decimal(str(row.get("positionAmt") or 0)) != 0]
        if open_positions or exchange.open_orders():
            self._json(400, {"error": "账户还有持仓或挂单，币安不允许切换持仓模式"})
            return
        exchange.set_dual()
        server.store.set_snapshot(f"health:{alias}", _health(server, alias))
        self._json(200, {"ok": True, "message": "已切换为双向持仓"})

    def _collect(self, body: dict) -> None:
        alias = self._alias(body.get("account"))
        result = self.server.exchanges.get(alias).collect_usdt()
        self._json(200, {"ok": True, "result": result})

    def _transfer(self, body: dict) -> None:
        server = self.server
        store = server.store
        fields = transfer_fields(body, server.exchanges.accounts)
        action = body.get("action") or "check"
        live = bool(body.get("live"))
        if action == "submit" and live:
            if not self._password_ok(body.get("password")):
                return
            if store.halted():
                self._json(400, {"error": "已暂停交易。先在顶栏点「恢复交易」"})
                return
        source = server.exchanges.get(fields["source"])
        info = check_source(fields, source, Decimal(_DEFAULTS["min_unimmr_hedged"]))
        if action == "check":
            self._json(200, {"ok": True, "fields": fields, "info": info})
            return
        if action != "submit":
            raise ValueError("动作只能是校验或提交")
        master = master_of(server.exchanges.accounts).alias
        if not live:
            task = store.create_task(kind="transfer", account=master, symbol=fields["asset"], live=False, params=fields, initial_status="succeeded")
            from binance_trader.hedge.transfer import run_transfer

            for event in run_transfer(task, None, False, []).events:
                store.add_event(task["id"], state=event["state"], decision=event["decision"], detail=event.get("detail") or {})
        else:
            task = store.create_task(kind="transfer", account=master, symbol=fields["asset"], live=True, params=fields)
        self._json(200, {"ok": True, "task": task, "info": info, "events": store.events(task["id"], limit=20)})

    def _halt(self, body: dict) -> None:
        server = self.server
        if not self._password_ok(body.get("password")):
            return
        wanted = body.get("accounts") or "all"
        aliases = list(server.exchanges.accounts) if wanted == "all" else [self._alias(item) for item in wanted]
        report = flatten_all(server.store, server.exchanges, aliases, sell_bfusd=bool(body.get("sell_bfusd")))
        for alias, result in report["accounts"].items():
            level = "ok" if result.get("ok") else "danger"
            text = "一键全平完成" if result.get("ok") else f"一键全平后还有问题：{result.get('error')}，剩余 {result.get('left')}"
            server.alerter.notify(alias, "halt", level, text, dedupe=False)
        self._json(200, {"ok": all(item.get("ok") for item in report["accounts"].values()), "report": report})

    def _resume(self, body: dict) -> None:
        self.server.store.set_setting("halt", "0")
        self._json(200, {"ok": True})

    def _settings(self, body: dict) -> None:
        store = self.server.store
        values = _settings_fields(body, store.settings())
        for key, value in values.items():
            store.set_setting(key, value)
        self._json(200, {"settings": store.settings()})

    def _password_ok(self, password) -> bool:
        server = self.server
        now = time.time()
        if now < server.login_locked_until:
            self._json(401, {"error": "请稍后再试"})
            return False
        if not credentials_match(self._user() or "", str(password or "")):
            server.login_failures += 1
            if server.login_failures >= 5:
                server.login_locked_until = now + 30
                server.login_failures = 0
            self._json(401, {"error": "密码不正确"})
            return False
        server.login_failures = 0
        return True

    def _stub(self) -> None:
        title = (parse_qs(urlparse(self.path).query).get("title") or ["未实现"])[0]
        safe = str(title).replace("&", "").replace("<", "").replace(">", "")[:40]
        html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>{safe}</title>
        <link rel="stylesheet" href="/static/layout.css"></head><body><div class="shell">
        <p class="stub">「{safe}」本版不做。执行页和账户详情可以用。</p></div></body></html>"""
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _file(self, name: str, content_type: str) -> None:
        data = (_STATIC / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length > 65536:
            raise ValueError("请求过大")
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _login(self, body: dict) -> None:
        now = time.time()
        if now < self.server.login_locked_until:
            self._json(401, {"error": "请稍后再试"})
            return
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        if not credentials_match(username, password):
            self.server.login_failures += 1
            if self.server.login_failures >= 5:
                self.server.login_locked_until = now + 30
                self.server.login_failures = 0
            self._json(401, {"error": "用户名或密码不正确"})
            return
        self.server.login_failures = 0
        token = issue_session(username, self.server.session_secret, now=now)
        self._json(200, {"ok": True}, cookie=_set_cookie(token))

    def _user(self) -> str | None:
        return read_session(self._cookie("hedge_session"), self.server.session_secret)

    def _csrf(self) -> str:
        return csrf_token(self._cookie("hedge_session"), self.server.session_secret)

    def _cookie(self, name: str) -> str:
        header = self.headers.get("Cookie") or ""
        for part in header.split(";"):
            if "=" not in part:
                continue
            key, value = part.strip().split("=", 1)
            if key == name:
                return value
        return ""

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.end_headers()

    def _json(self, status: int, payload: dict, cookie: str | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)


def _symbol(value) -> str:
    symbol = str(value or "").upper()
    if not symbol.isalnum() or not symbol.endswith(("USDT", "USDC")):
        raise ValueError("合约只支持 U 本位永续，例如 BTCUSDT、BTCUSDC")
    return symbol


def _fields(body: dict, settings: dict) -> dict:
    kind = body.get("kind")
    if kind not in {"open", "realize", "flatten", "switch"}:
        raise ValueError("任务类型只能是建仓、平仓重开、清仓或换币种")
    symbol = _symbol(body.get("symbol"))
    mode = body.get("realize_mode") or "rehedge_first"
    if mode not in {"rehedge_first", "bfusd_first"}:
        raise ValueError("平仓重开只支持先重开或先买生息币")
    earn_asset = _earn_asset(body.get("earn_asset") or settings.get("earn_asset") or "RWUSD")
    params = {
        "shock_pct": _pct(body.get("shock_pct"), "0.01"),
        "kill_unimmr": _positive(body.get("kill_unimmr") or "1.5", "闸门 uniMMR"),
        "bfusd_shock_pct": _pct(body.get("bfusd_shock_pct"), "0.03"),
        "max_naked_ms": str(_int(body.get("max_naked_ms") or "3000", 100, 60000, "裸露最长毫秒")),
        "min_move_pct": _pct(body.get("min_move_pct"), "0.2"),
        "earn_asset": earn_asset,
    }
    if kind == "realize":
        params["min_unimmr_hedged"] = settings["warn_unimmr"]
    slice_qty = body.get("slice_qty") or None
    target_qty = body.get("target_qty") or None
    if kind == "open":
        if not slice_qty or not target_qty:
            raise ValueError("建仓需要单笔数量和目标仓位")
        target = Decimal(_positive(target_qty, "目标仓位"))
        if target > Decimal(settings["max_qty"]):
            raise ValueError(f"目标仓位超过风控上限 {settings['max_qty']}")
        leverage = _int(body.get("leverage") or settings["default_leverage"], 1, 125, "杠杆")
        if leverage > int(settings["max_leverage"]):
            raise ValueError(f"杠杆超过风控上限 {settings['max_leverage']}")
        params["leverage"] = str(leverage)
        params["min_unimmr_hedged"] = settings["danger_unimmr"]
    if kind == "switch":
        target_symbol = _symbol(body.get("target_symbol"))
        if target_symbol == symbol:
            raise ValueError("新合约不能和当前合约相同")
        leverage = _int(body.get("leverage") or settings["default_leverage"], 1, 125, "杠杆")
        if leverage > int(settings["max_leverage"]):
            raise ValueError(f"杠杆超过风控上限 {settings['max_leverage']}")
        params["target_symbol"] = target_symbol
        params["margin_ratio"] = _pct(body.get("margin_ratio"), "0.5")
        params["leverage"] = str(leverage)
        params["min_unimmr_hedged"] = settings["danger_unimmr"]
    return {
        "kind": kind,
        "symbol": symbol,
        "slice_qty": str(slice_qty) if slice_qty else None,
        "target_qty": str(target_qty) if target_qty else None,
        "realize_mode": mode,
        "params": params,
    }


def _check_notional(server, fields: dict) -> None:
    limit = Decimal(server.store.get_setting("max_notional"))
    try:
        mark = Decimal(str(server.market.ticker(fields["symbol"])["mark"]))
    except Exception as exc:
        raise ValueError(f"读不到标记价，不能检查名义上限：{exc}") from exc
    notional = Decimal(fields["target_qty"]) * mark
    if notional > limit:
        raise ValueError(f"每边名义约 {notional:.2f}，超过风控上限 {limit}")


def _settings_fields(body: dict, current: dict) -> dict:
    values = {}
    for key, raw in body.items():
        if key not in DEFAULT_SETTINGS or key == "halt":
            continue
        if key in {"refresh_seconds"}:
            values[key] = str(_int(raw, 1, 60, "刷新间隔"))
        elif key in {"default_leverage", "max_leverage"}:
            values[key] = str(_int(raw, 1, 125, "杠杆"))
        elif key == "earn_asset":
            values[key] = _earn_asset(raw)
        else:
            values[key] = _positive(raw, key)
    merged = {**current, **values}
    if Decimal(merged["danger_unimmr"]) >= Decimal(merged["warn_unimmr"]):
        raise ValueError("危险线必须低于警戒线")
    target, slice_qty = Decimal(merged["default_target_qty"]), Decimal(merged["default_slice_qty"])
    if target % slice_qty != 0:
        raise ValueError("默认目标数量必须是默认单笔数量的整数倍")
    return values


def _earn_asset(value) -> str:
    asset = str(value or "").strip().upper()
    if asset not in _EARN_ASSETS:
        raise ValueError("生息币种只支持 RWUSD 或 BFUSD")
    return asset


def _pct(value, default: str) -> str:
    """页面上的百分比输入，一律按百分数换算：2 是 2%，0.1 是 0.1%。"""
    if value is None or value == "":
        return default
    number = Decimal(_positive(value, "百分比"))
    return _plain(number / 100)


def _positive(value, name: str) -> str:
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"{name} 格式不正确") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return _plain(number)


def _int(value, low: int, high: int, name: str) -> int:
    try:
        number = int(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if not low <= number <= high:
        raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
    return number


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _preview(store: Store, fields: dict, exchange) -> dict:
    virtual = {"id": 0, "live": 0, **fields}
    result = run_task(virtual, exchange, live=False, max_actions=1)
    task = store.create_task(
        **fields,
        live=False,
        initial_status="succeeded" if result.status == "succeeded" else "failed",
        last_error=result.error or "",
    )
    for event in result.events:
        store.add_event(task["id"], state=event["state"], decision=event["decision"], detail=event.get("detail") or {})
    return task


def _probe(server, alias: str):
    try:
        exchange = server.exchanges.get(alias)
        mode = exchange.position_mode()
        account = exchange.account()
    except Exception as exc:
        return SnapshotExchange(server.store, alias), *eligibility(None, None, str(exc))
    return exchange, *eligibility(bool(mode.get("dualSidePosition")), account.get("accountStatus"), "")


def _health(server, alias: str) -> dict:
    account_info = server.exchanges.accounts[alias]
    result = {
        **account_info.public(),
        "problems": [],
        "warnings": [],
        "dual": None,
        "status": None,
        "uniMMR": None,
        "can_switch_dual": False,
        "transfer_ok": None,
    }
    try:
        exchange = server.exchanges.get(alias)
    except (BinanceAPIError, ValueError) as exc:
        result["problems"].append(str(exc))
        result["trade_ok"] = False
        return result
    try:
        rights = exchange.api_restrictions()
        if rights.get("enableWithdrawals"):
            result["warnings"].append("Key 开着提现权限，建议关掉")
        if not rights.get("ipRestrict"):
            result["warnings"].append("Key 没有限制 IP")
        if not rights.get("enableReading"):
            result["problems"].append("Key 没开读取权限")
        if rights.get("enablePortfolioMarginTrading") is False:
            result["problems"].append("Key 没开统一账户交易权限")
        if account_info.role == "master":
            result["transfer_ok"] = bool(rights.get("permitsUniversalTransfer") or rights.get("enableInternalTransfer"))
            if not result["transfer_ok"]:
                result["problems"].append("主账号 Key 没开万向划转，不能主子划款")
    except BinanceAPIError as exc:
        result["problems"].append(f"读不到 Key 权限：{exc}")
    try:
        account = exchange.account()
        result["status"] = account.get("accountStatus")
        result["uniMMR"] = account.get("uniMMR")
        result["equity"] = account.get("accountEquity")
        result["dual"] = bool(exchange.position_mode().get("dualSidePosition"))
        if result["status"] != "NORMAL":
            result["problems"].append(f"账户状态为 {result['status']}")
        if not result["dual"]:
            positions = [row for row in exchange.positions() if Decimal(str(row.get("positionAmt") or 0)) != 0]
            result["can_switch_dual"] = not positions and not exchange.open_orders()
            result["problems"].append("不是双向持仓")
    except BinanceAPIError as exc:
        result["problems"].append(f"读不到统一账户：{exc}")
    if account_info.role == "master":
        subs = [item for item in server.exchanges.accounts.values() if item.role == "sub"]
        if subs:
            try:
                emails = {str(item.get("email") or "").lower() for item in exchange.sub_accounts()}
                for sub in subs:
                    if sub.email.lower() not in emails:
                        result["problems"].append(f"子账号 {sub.alias}（{sub.email}）不在本主账号名下")
            except BinanceAPIError as exc:
                result["warnings"].append(f"读不到子账号列表：{exc}")
    result["trade_ok"] = result["status"] == "NORMAL" and result["dual"] is True
    result["checked_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return result


def _accounts_view(server) -> list[dict]:
    snapshots = server.store.snapshots()
    found = []
    for alias, account in server.exchanges.accounts.items():
        health = (snapshots.get(f"health:{alias}") or {}).get("payload")
        risk = (snapshots.get(f"risk:{alias}") or {}).get("payload")
        found.append({**account.public(), "health": health, "risk": risk})
    return found


def _write_snapshots(server, alias: str, symbol: str) -> None:
    store = server.store
    exchange = server.exchanges.get(alias)
    account = exchange.account()
    balances = exchange.balances()
    positions = exchange.positions()
    assets, priced = summarize_assets(balances if isinstance(balances, list) else [])
    summary = summarize_positions(positions if isinstance(positions, list) else [])
    summary["raw"] = positions if isinstance(positions, list) else []
    orders = []
    book = {"bids": [], "asks": [], "symbol": symbol}
    try:
        orders = exchange.open_orders()
    except BinanceAPIError:
        orders = []
    try:
        fetched = exchange.book(symbol)
        if isinstance(fetched, dict):
            book = {"bids": fetched.get("bids") or [], "asks": fetched.get("asks") or [], "symbol": symbol}
    except BinanceAPIError:
        pass
    costs = []
    for contract in summary["contracts"]:
        for key, side in (("long", "LONG"), ("short", "SHORT")):
            leg = contract.get(key)
            if not leg:
                continue
            costs.append({"symbol": contract["symbol"], "side": side, "qty": leg["qty"], "entry": leg["entry"], "cost": leg["cost"]})
    name = server.account_name if server.exchanges.accounts[alias].role == "master" else alias
    store.set_snapshot(
        f"account:{alias}",
        {
            "name": name,
            "alias": alias,
            "equity": account.get("accountEquity"),
            "uniMMR": account.get("uniMMR"),
            "maint": account.get("accountMaintMargin"),
            "status": account.get("accountStatus"),
            "assets": assets,
            "assets_raw": balances if isinstance(balances, list) else [],
            "priced": priced,
        },
    )
    store.set_snapshot(f"positions:{alias}", summary)
    store.set_snapshot(f"book:{alias}", book)
    store.set_snapshot(f"orders:{alias}", {"open": orders if isinstance(orders, list) else [], "costs": costs})


def _bootstrap(server, alias: str) -> dict:
    store = server.store
    _, state, reason = _probe(server, alias)
    snapshots = store.snapshots()
    selected = {kind: snapshots.get(f"{kind}:{alias}") for kind in _SNAPSHOT_KINDS if snapshots.get(f"{kind}:{alias}")}
    if snapshots.get("worker"):
        selected["worker"] = snapshots["worker"]
    tasks = store.list_tasks(limit=20)
    events = store.events(tasks[0]["id"], limit=20) if tasks else []
    _worker_offline_alert(server, snapshots.get("worker"))
    return {
        "account": alias,
        "account_name": server.account_name,
        "accounts": _accounts_view(server),
        "eligible": state,
        "reason": reason,
        "worker_online": _worker_online(snapshots.get("worker")),
        "snapshots": selected,
        "tasks": tasks,
        "events": events,
        "settings": store.settings(),
        "halted": store.halted(),
        "risk": _worst_risk(server, snapshots),
    }


def _worst_risk(server, snapshots) -> dict:
    settings = server.store.settings()
    order = {"danger": 3, "warn": 2, "ok": 1}
    worst = {"level": None, "account": None, "uniMMR": None}
    for alias in server.exchanges.accounts:
        payload = (snapshots.get(f"risk:{alias}") or {}).get("payload") or {}
        level = risk_level(payload.get("uniMMR"), settings["warn_unimmr"], settings["danger_unimmr"])
        if level and order[level] > order.get(worst["level"] or "", 0):
            worst = {"level": level, "account": alias, "uniMMR": payload.get("uniMMR")}
    return worst


def _worker_offline_alert(server, snapshot) -> None:
    if not snapshot:
        return
    try:
        stamp = datetime.fromisoformat(snapshot["updated_at"])
    except (TypeError, ValueError, KeyError):
        return
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - stamp > timedelta(seconds=60):
        server.alerter.notify("worker", "worker_offline", "danger", f"执行进程离线，最后心跳 {snapshot['updated_at']}")


def _market(server, alias: str, symbol: str) -> dict:
    settings = server.store.settings()
    refresh = int(settings["refresh_seconds"])
    result = {"account": alias, "symbol": symbol, "refresh_seconds": refresh, "fetched_at": datetime.now(timezone.utc).isoformat()}
    try:
        result["ticker"] = server.market.ticker(symbol)
    except Exception as exc:
        result["ticker_error"] = str(exc)
    try:
        exchange = server.exchanges.get(alias)
        data = server.market.account(exchange, alias, symbol, refresh)
        mark = Decimal(str((result.get("ticker") or {}).get("mark") or 0))
        rate = server.market.mm_rate(exchange, alias, symbol, mark)
        result["position"] = position_view(
            data["account"],
            data["positions"],
            min_move_pct=_DEFAULTS["min_move_pct"],
            shock_pct="0.01",
            kill_unimmr=_DEFAULTS["kill_unimmr"],
            mm_rate=rate,
        )
        result["risk"] = risk_level(data["account"].get("uniMMR"), settings["warn_unimmr"], settings["danger_unimmr"])
    except Exception as exc:
        result["position_error"] = str(exc)
    result["halted"] = server.store.halted()
    return result


def _transfer_balances(server, sub_alias: str, asset: str) -> dict:
    accounts = server.exchanges.accounts
    sub = accounts.get(sub_alias)
    if sub is None or sub.role != "sub":
        raise ValueError("请选择一个子账号")
    master = master_of(accounts)
    found = {}
    for label, alias in (("master", master.alias), ("sub", sub.alias)):
        try:
            found[label] = wallet_balances(server.exchanges.get(alias), asset)
        except (BinanceAPIError, ValueError) as exc:
            found[label] = {"error": str(exc)}
    return {"asset": asset, "balances": found}


def _transfer_history(server) -> dict:
    accounts = server.exchanges.accounts
    local = server.store.transfers(limit=50)
    remote, errors = [], []
    try:
        master = server.exchanges.get(master_of(accounts).alias)
        for sub in (item for item in accounts.values() if item.role == "sub"):
            for kwargs in ({"to_email": sub.email}, {"from_email": sub.email}):
                try:
                    remote.extend(master.transfer_history(**kwargs, limit=50))
                except BinanceAPIError as exc:
                    errors.append(str(exc))
    except (BinanceAPIError, ValueError) as exc:
        errors.append(str(exc))
    unique = {str(row.get("tranId")): row for row in remote}
    rows = sorted(unique.values(), key=lambda row: int(row.get("createTimeStamp") or 0), reverse=True)
    return {"local": local, "remote": rows[:50], "errors": sorted(set(errors))}


_MAX_AGE = 12 * 60 * 60
_BIND_HOSTS = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "0.0.0.0": "0.0.0.0"}


def _bind_host(host: str) -> str:
    bind = _BIND_HOSTS.get(host)
    if bind is None:
        raise ValueError("监听地址只能是 127.0.0.1 或 0.0.0.0")
    return bind


def make_server(db: str, port: int, host: str = "127.0.0.1", exchanges=None) -> ThreadingHTTPServer:
    load_env_file()
    if not os.environ.get("HEDGE_ADMIN_PASSWORD"):
        raise ValueError("缺少 HEDGE_ADMIN_PASSWORD")
    server = ThreadingHTTPServer((_bind_host(host), port), Handler)
    server.daemon_threads = True
    server.store = Store(db)
    server.account_name = os.environ.get("HEDGE_ACCOUNT_NAME", "统一账户")
    server.session_secret = _session_secret(db)
    server.login_failures = 0
    server.login_locked_until = 0
    server.exchanges = exchanges if exchanges is not None else Exchanges(audit=server.store.add_audit)
    server.market = MarketCache(server.exchanges.public)
    server.alerter = Alerter(server.store)
    return server


def credentials_match(username: str, password: str) -> bool:
    expected_password = os.environ.get("HEDGE_ADMIN_PASSWORD", "")
    if not expected_password:
        return False
    user_ok = hmac.compare_digest(_digest(username), _digest(os.environ.get("HEDGE_ADMIN_USER", "fukai")))
    password_ok = hmac.compare_digest(_digest(password), _digest(expected_password))
    return user_ok and password_ok


def issue_session(username: str, secret: bytes, now: float | None = None) -> str:
    if not username or "." in username:
        raise ValueError("用户名不能包含点")
    stamp = int(time.time() if now is None else now)
    body = f"{username}.{stamp + _MAX_AGE}"
    signature = hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def read_session(token: str, secret: bytes, now: float | None = None) -> str | None:
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None
    username, expiry, signature = parts
    expected = hmac.new(secret, f"{username}.{expiry}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        expires_at = int(expiry)
    except ValueError:
        return None
    if expires_at < int(time.time() if now is None else now):
        return None
    if not hmac.compare_digest(_digest(username), _digest(os.environ.get("HEDGE_ADMIN_USER", "fukai"))):
        return None
    return username


def csrf_token(session_token: str, secret: bytes) -> str:
    return hmac.new(secret, f"csrf:{session_token}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _session_secret(db: str) -> bytes:
    path = Path(db).resolve().parent / "session.key"
    if path.is_file():
        raw = path.read_bytes()
        if len(raw) >= 32:
            return raw
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = os.urandom(32)
    path.write_bytes(raw)
    return raw


def _set_cookie(token: str) -> str:
    return f"hedge_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={_MAX_AGE}"


def _clear_cookie() -> str:
    return "hedge_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"


def _worker_online(snapshot: dict | None) -> bool:
    if not snapshot:
        return False
    try:
        stamp = datetime.fromisoformat(snapshot["updated_at"])
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - stamp < timedelta(seconds=5)
