from __future__ import annotations

import os
import time

from binance_trader.hedge.accounts import Exchanges
from binance_trader.hedge.machine import run_task

_KIND_TEXT = {"open": "建仓", "realize": "平仓重开", "flatten": "清仓", "switch": "换币种", "transfer": "划款"}


def run_once(store, exchange, clock=None, alerter=None):
    """exchange 可以是单个交易所对象，也可以是按账户别名取对象的 Exchanges。"""
    store.set_snapshot("worker", {"online": True, "pid": os.getpid()})
    task = store.claim()
    if task is None:
        return None
    alias = task.get("account") or "master"

    def sink(event):
        store.add_event(task["id"], state=event["state"], decision=event["decision"], detail=event.get("detail") or {})

    def guard():
        return "已暂停交易（一键全平之后需要手动恢复）" if store.halted() else ""

    try:
        target = exchange.get(alias) if isinstance(exchange, Exchanges) else exchange
        result = run_task(task, target, live=bool(task["live"]), clock=clock, guard=guard, sink=sink)
        store.finish(task["id"], result.status, result.error or "")
        _after(store, task, result, alerter)
    except Exception as exc:
        store.finish(task["id"], "failed", str(exc))
        if alerter is not None:
            alerter.notify(alias, f"task:{task['id']}", "danger", f"{_KIND_TEXT.get(task['kind'], task['kind'])}任务 {task['id']} 出错：{exc}", dedupe=False)
    return task["id"]


def _after(store, task, result, alerter) -> None:
    alias = task.get("account") or "master"
    name = _KIND_TEXT.get(task["kind"], task["kind"])
    if task["kind"] == "transfer":
        for event in result.events:
            if event["decision"] in {"已划款", "划款失败", "划款未确认"}:
                detail = event.get("detail") or {}
                store.add_transfer(
                    task_id=task["id"],
                    direction=detail.get("direction", ""),
                    from_email=detail.get("from_email", ""),
                    to_email=detail.get("to_email", ""),
                    from_type=detail.get("from_type", ""),
                    to_type=detail.get("to_type", ""),
                    asset=detail.get("asset", ""),
                    amount=str(detail.get("amount", "")),
                    client_tran_id=detail.get("client_tran_id", ""),
                    tran_id=None if detail.get("tranId") is None else str(detail.get("tranId")),
                    status=detail.get("status") or event["decision"],
                )
    if alerter is None or not task["live"]:
        return
    for event in result.events:
        if event["decision"] in {"裸露超时，平掉剩余腿", "已平掉剩余腿", "剩余腿未平掉"}:
            alerter.notify(alias, f"task:{task['id']}", "danger", f"{name}任务 {task['id']}：{event['decision']}", dedupe=False)
    if task["kind"] == "transfer":
        params = task.get("params") or {}
        text = f"划款 {params.get('amount')} {params.get('asset')}（{params.get('direction')}，子账号 {params.get('sub')}）"
        if result.status == "succeeded":
            alerter.notify(alias, f"task:{task['id']}", "ok", text + " 成功", dedupe=False)
        else:
            alerter.notify(alias, f"task:{task['id']}", "danger", text + f" 失败：{result.error}", dedupe=False)
    elif result.status == "failed":
        alerter.notify(alias, f"task:{task['id']}", "danger", f"{name}任务 {task['id']} 失败：{result.error}", dedupe=False)


def check_risk(store, exchanges, alerter) -> None:
    """读每个账户的 uniMMR 写快照，跨过警戒线或危险线时告警。不自动平仓。"""
    settings = store.settings()
    for alias in exchanges.accounts:
        try:
            account = exchanges.get(alias).account()
        except Exception as exc:
            store.set_snapshot(f"risk:{alias}", {"error": str(exc)})
            continue
        uni = account.get("uniMMR")
        level = alerter.track_risk(alias, uni, settings["warn_unimmr"], settings["danger_unimmr"]) if alerter else None
        store.set_snapshot(
            f"risk:{alias}",
            {"uniMMR": uni, "equity": account.get("accountEquity"), "status": account.get("accountStatus"), "level": level},
        )


def serve(db: str, interval: float = 1.0) -> None:
    from binance_trader.config import load_env_file
    from binance_trader.hedge.alerts import Alerter
    from binance_trader.hedge.store import Store

    load_env_file()
    store = Store(db)
    exchanges = Exchanges(audit=store.add_audit)
    alerter = Alerter(store)
    last_risk = 0.0
    while True:
        try:
            run_once(store, exchanges, alerter=alerter)
            now = time.monotonic()
            if now - last_risk >= float(store.get_setting("refresh_seconds") or 5):
                last_risk = now
                check_risk(store, exchanges, alerter)
        except KeyboardInterrupt:
            return
        except Exception as exc:
            store.set_snapshot("worker", {"online": True, "pid": os.getpid(), "error": str(exc)})
        time.sleep(interval)
