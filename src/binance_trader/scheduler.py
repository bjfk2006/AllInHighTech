from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from binance_trader.client import BinanceAPIError, validate_client_order_id
from binance_trader.config import Settings, make_client, make_um_api
from binance_trader.spot import SpotAPI, build_spot_order
from binance_trader.um import build_um_order

_CLIENT_ID_CHARS = re.compile(r"[^A-Za-z0-9_.:/-]")


@dataclass
class Job:
    id: str
    market: str
    enabled: bool
    schedule: str | None
    once_at: datetime | None
    symbol: str
    side: str
    order_type: str
    quantity: str | None = None
    quote_order_qty: str | None = None
    price: str | None = None
    time_in_force: str | None = None
    position_side: str | None = None
    reduce_only: bool | None = None


class State:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.ids: set[str] = set()
        self.failed: set[str] = set()
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.ids = set(data.get("submitted", []))
            self.failed = set(data.get("failed", []))

    def has(self, client_order_id: str) -> bool:
        return client_order_id in self.ids or client_order_id in self.failed

    def add(self, client_order_id: str, *, failed: bool = False) -> None:
        if failed:
            self.failed.add(client_order_id)
        else:
            self.ids.add(client_order_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"submitted": sorted(self.ids), "failed": sorted(self.failed)}, indent=2)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(self.path)


def client_order_id(market: str, job_id: str, when: datetime) -> str:
    prefix = {"spot": "s", "um": "u"}[market]
    cleaned = _CLIENT_ID_CHARS.sub("", job_id)[:16]
    if not cleaned:
        raise ValueError("job id 在去掉非法字符后为空")
    return validate_client_order_id(f"{prefix}-{cleaned}-{when.strftime('%Y%m%d%H%M')}")


def load_jobs(path: str | Path) -> list[Job]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    items = raw.get("jobs")
    if not isinstance(items, list) or not items:
        raise ValueError("jobs.yaml 里需要一个非空 jobs 列表")
    return [_job(item) for item in items]


def order_params(job: Job, client_id: str) -> dict:
    common = dict(
        symbol=job.symbol,
        side=job.side,
        order_type=job.order_type,
        quantity=job.quantity,
        quote_order_qty=job.quote_order_qty,
        price=job.price,
        time_in_force=job.time_in_force,
        new_client_order_id=client_id,
    )
    if job.market == "spot":
        return build_spot_order(**common)
    return build_um_order(position_side=job.position_side, reduce_only=job.reduce_only, **common)


def is_due(job: Job, now: datetime) -> bool:
    if job.schedule:
        return cron_matches(job.schedule, now)
    assert job.once_at is not None
    return _same_minute(now, job.once_at)


def trigger_time(job: Job, now: datetime) -> datetime:
    return job.once_at if job.once_at is not None else now


def tick(jobs: list[Job], now: datetime, live: bool, state: State, executor) -> list[dict]:
    results = []
    for job in jobs:
        if not job.enabled:
            continue
        when = trigger_time(job, now)
        client_id = client_order_id(job.market, job.id, when)
        if job.once_at is not None and now > job.once_at + timedelta(seconds=60) and not _same_minute(now, job.once_at):
            missed = "missed-" + client_id
            if not state.has(missed):
                print(f"已错过 {job.id} 的 once_at，不再补单", file=sys.stderr)
                state.add(missed)
            continue
        if not is_due(job, now):
            continue
        if client_id in state.failed:
            print(f"already failed {client_id}", file=sys.stderr)
            continue
        if client_id in state.ids:
            print(f"already submitted {client_id}", file=sys.stderr)
            continue
        try:
            result = executor(job, client_id, live)
        except BinanceAPIError as exc:
            state.add(client_id, failed=True)
            print(f"{client_id} 下单失败，本触发点不再自动重试，请先查单：{exc}", file=sys.stderr)
            continue
        state.add(client_id)
        order_id = result.get("orderId") if isinstance(result, dict) else None
        print(f"{job.market} {job.symbol} {job.side} clientOrderId={client_id} orderId={order_id}", file=sys.stderr)
        results.append(result if isinstance(result, dict) else {"raw": result})
    return results


def serve(jobs: list[Job], settings: Settings, *, live: bool, state_path: str | Path, sleep=time.sleep) -> None:
    if live:
        print("真实下单已打开，订单会进入撮合", file=sys.stderr)
    apis = {}
    markets = {job.market for job in jobs if job.enabled}
    if "spot" in markets:
        spot = SpotAPI(make_client(settings, "spot"))
        spot.sync_time()
        apis["spot"] = spot
    if "um" in markets:
        um = make_um_api(settings)
        um.sync_time()
        apis["um"] = um
    state = State(state_path)

    def executor(job: Job, client_id: str, live_flag: bool):
        api = apis[job.market]
        params = order_params(job, client_id)
        params.pop("newClientOrderId", None)
        return api.new_order(live=live_flag, new_client_order_id=client_id, **_python_order(params, job))

    while True:
        tick(jobs, datetime.now(), live, state, executor)
        sleep(1)


def cron_matches(expr: str, when: datetime) -> bool:
    minute, hour, dom, month, dow = _cron_fields(expr)
    dow_value = (when.weekday() + 1) % 7
    dom_ok = _field_matches(dom, when.day)
    dow_ok = _field_matches(dow, dow_value)
    if dom != "*" and dow != "*":
        day_ok = dom_ok or dow_ok
    else:
        day_ok = dom_ok and dow_ok
    return (
        _field_matches(minute, when.minute)
        and _field_matches(hour, when.hour)
        and _field_matches(month, when.month)
        and day_ok
    )


def _job(raw: dict) -> Job:
    if not isinstance(raw, dict):
        raise ValueError("每个任务都必须是映射")
    if "leverage" in raw or "marginType" in raw:
        raise ValueError("定时任务不能修改杠杆或保证金模式，请用单独命令")
    job_id = str(raw.get("id", "")).strip()
    market = str(raw.get("market", "")).strip()
    enabled = _flag(raw.get("enabled", True), "enabled")
    if market not in {"spot", "um"}:
        raise ValueError("market 只能是 spot 或 um")
    schedule = raw.get("schedule") or None
    once_at = _parse_once(raw.get("once_at"))
    if bool(schedule) == bool(once_at):
        raise ValueError("schedule 和 once_at 必须二选一")
    if schedule:
        _cron_fields(str(schedule))
    reduce_only = _optional_bool(raw.get("reduceOnly")) if "reduceOnly" in raw and raw.get("reduceOnly") is not None else None
    job = Job(
        id=job_id,
        market=market,
        enabled=enabled,
        schedule=str(schedule) if schedule else None,
        once_at=once_at,
        symbol=str(raw.get("symbol", "")),
        side=str(raw.get("side", "")),
        order_type=str(raw.get("type", "")),
        quantity=raw.get("quantity"),
        quote_order_qty=raw.get("quoteOrderQty"),
        price=raw.get("price"),
        time_in_force=raw.get("timeInForce"),
        position_side=raw.get("positionSide"),
        reduce_only=reduce_only,
    )
    client_order_id(job.market, job.id, datetime(2026, 1, 1, 0, 0))
    order_params(job, client_order_id(job.market, job.id, datetime(2026, 1, 1, 0, 0)))
    return job


def _parse_once(value) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _optional_bool(value) -> bool:
    return _flag(value, "reduceOnly")


def _flag(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError(f"{name} 只能是 true 或 false")


def _python_order(params: dict, job: Job) -> dict:
    mapped = {
        "symbol": params["symbol"],
        "side": params["side"],
        "order_type": params["type"],
        "quantity": params.get("quantity"),
        "quote_order_qty": params.get("quoteOrderQty"),
        "price": params.get("price"),
        "time_in_force": params.get("timeInForce"),
    }
    if job.market == "um":
        mapped["position_side"] = params.get("positionSide")
        if "reduceOnly" in params:
            mapped["reduce_only"] = params["reduceOnly"] == "true"
    return mapped


def _same_minute(left: datetime, right: datetime) -> bool:
    return left.replace(second=0, microsecond=0) == right.replace(second=0, microsecond=0)


def _cron_fields(expr: str) -> tuple[str, str, str, str, str]:
    parts = str(expr).split()
    if len(parts) != 5:
        raise ValueError("schedule 必须是 5 段 cron")
    ranges = (0, 59), (0, 23), (1, 31), (1, 12), (0, 7)
    for part, (low, high) in zip(parts, ranges):
        _validate_field(part, low, high)
    return parts[0], parts[1], parts[2], parts[3], parts[4]


def _validate_field(expr: str, low: int, high: int) -> None:
    if expr == "*":
        return
    for part in expr.split(","):
        if part.startswith("*/"):
            step = int(part[2:])
            if step <= 0:
                raise ValueError(f"cron 步长不正确: {expr}")
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            if not low <= int(start) <= int(end) <= high:
                raise ValueError(f"cron 字段超出范围: {expr}")
            continue
        number = int(part)
        if not low <= number <= high:
            raise ValueError(f"cron 字段超出范围: {expr}")


def _field_matches(expr: str, value: int) -> bool:
    if expr == "*":
        return True
    for part in expr.split(","):
        if part.startswith("*/"):
            if value % int(part[2:]) == 0:
                return True
            continue
        if "-" in part:
            start, end = (int(item) for item in part.split("-", 1))
            if start <= value <= end:
                return True
            continue
        number = int(part)
        if number == value or (number == 7 and value == 0):
            return True
    return False
