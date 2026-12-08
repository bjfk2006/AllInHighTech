from __future__ import annotations

import argparse
import json
import sys

from binance_trader.client import BinanceAPIError
from binance_trader.config import load_settings, make_client, make_um_api
from binance_trader.spot import SpotAPI


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        return args.func(args)
    except (BinanceAPIError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("定时任务已停止", file=sys.stderr)
        return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="binance_trader", description="个人现货与 U 本位账户的查询、下单和定时任务")
    parser.add_argument("--market", choices=["spot", "um"], default="spot")
    sub = parser.add_subparsers(dest="command", required=True)

    _add(sub, "ping", _ping)
    _add(sub, "time", _time)

    price = _add(sub, "price", _price)
    price.add_argument("symbol")

    klines = _add(sub, "klines", _klines)
    klines.add_argument("--symbol", required=True)
    klines.add_argument("--interval", required=True)
    klines.add_argument("--limit", type=int)

    info = _add(sub, "exchange-info", _exchange_info)
    info.add_argument("--symbol")

    _add(sub, "account", _account)

    positions = _add(sub, "positions", _positions)
    positions.add_argument("--symbol")
    _add(sub, "position-mode", _position_mode)

    leverage = _add(sub, "leverage", _leverage)
    leverage.add_argument("--symbol", required=True)
    leverage.add_argument("--leverage", required=True, type=int)

    margin = _add(sub, "margin-type", _margin_type)
    margin.add_argument("--symbol", required=True)
    margin.add_argument("--margin-type", required=True, choices=["ISOLATED", "CROSSED"])

    order = _add(sub, "order", _order)
    order.add_argument("--symbol", required=True)
    order.add_argument("--side", required=True, choices=["BUY", "SELL"])
    order.add_argument("--type", required=True, dest="order_type")
    order.add_argument("--quantity")
    order.add_argument("--quote-order-qty")
    order.add_argument("--price")
    order.add_argument("--time-in-force")
    order.add_argument("--position-side", choices=["BOTH", "LONG", "SHORT"])
    order.add_argument("--reduce-only", choices=["true", "false"])
    order.add_argument("--live", action="store_true")

    cancel = _add(sub, "cancel", _cancel)
    cancel.add_argument("--symbol", required=True)
    cancel.add_argument("--order-id", type=int)
    cancel.add_argument("--client-order-id")

    cancel_all = _add(sub, "cancel-all", _cancel_all)
    cancel_all.add_argument("--symbol", required=True)

    opened = _add(sub, "open-orders", _open_orders)
    opened.add_argument("--symbol", required=True)

    schedule = sub.add_parser("schedule", help="按 jobs.yaml 到点下单，默认测试下单")
    schedule.add_argument("--jobs", required=True)
    schedule.add_argument("--live", action="store_true")
    schedule.add_argument("--state", default="data/scheduler-state.json")
    schedule.set_defaults(func=_schedule)

    web = sub.add_parser("hedge-web", help="打开对冲操作台，默认只监听 127.0.0.1")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--db", default="data/hedge.sqlite")
    web.set_defaults(func=_hedge_web)

    worker = sub.add_parser("hedge-worker", help="执行 SQLite 里的对冲任务，默认不下实盘单")
    worker.add_argument("--db", default="data/hedge.sqlite")
    worker.add_argument("--interval", type=float, default=1.0)
    worker.set_defaults(func=_hedge_worker)
    return parser


def _add(sub, name: str, func):
    command = sub.add_parser(name)
    command.set_defaults(func=func)
    return command


def _api(args):
    settings = load_settings()
    if args.market == "spot":
        return SpotAPI(make_client(settings, "spot"))
    return make_um_api(settings)


def _require_um(args):
    if args.market != "um":
        raise ValueError("这个命令只用于 --market um")
    return _api(args)


def _reject_um_only_flags(args):
    if args.market == "spot" and (args.position_side or args.reduce_only):
        raise ValueError("现货订单不能带 positionSide 或 reduceOnly")


def _ping(args) -> int:
    return _print(_api(args).ping())


def _time(args) -> int:
    return _print(_api(args).time())


def _price(args) -> int:
    return _print(_api(args).ticker_price(args.symbol))


def _klines(args) -> int:
    return _print(_api(args).klines(args.symbol, args.interval, args.limit))


def _exchange_info(args) -> int:
    return _print(_api(args).exchange_info(args.symbol))


def _account(args) -> int:
    api = _api(args)
    api.sync_time()
    return _print(api.account())


def _positions(args) -> int:
    api = _require_um(args)
    api.sync_time()
    return _print(api.positions(args.symbol))


def _position_mode(args) -> int:
    api = _require_um(args)
    api.sync_time()
    return _print(api.position_mode())


def _leverage(args) -> int:
    api = _require_um(args)
    api.sync_time()
    return _print(api.change_leverage(args.symbol, args.leverage))


def _margin_type(args) -> int:
    api = _require_um(args)
    api.sync_time()
    return _print(api.change_margin_type(args.symbol, args.margin_type))


def _order(args) -> int:
    _reject_um_only_flags(args)
    api = _api(args)
    api.sync_time()
    if args.live:
        print("真实下单已打开，订单会进入撮合", file=sys.stderr)
    reduce_only = None if args.reduce_only is None else args.reduce_only == "true"
    kwargs = dict(
        symbol=args.symbol,
        side=args.side,
        order_type=args.order_type,
        quantity=args.quantity,
        quote_order_qty=args.quote_order_qty,
        price=args.price,
        time_in_force=args.time_in_force,
        live=args.live,
    )
    if args.market == "um":
        kwargs["position_side"] = args.position_side
        kwargs["reduce_only"] = reduce_only
    return _print(api.new_order(**kwargs))


def _cancel(args) -> int:
    api = _api(args)
    api.sync_time()
    return _print(api.cancel_order(args.symbol, order_id=args.order_id, client_order_id=args.client_order_id))


def _cancel_all(args) -> int:
    api = _api(args)
    api.sync_time()
    return _print(api.cancel_open_orders(args.symbol))


def _open_orders(args) -> int:
    api = _api(args)
    api.sync_time()
    return _print(api.open_orders(args.symbol))


def _hedge_web(args) -> int:
    from binance_trader.hedge.web import serve

    serve(args.db, args.host, args.port)
    return 0


def _hedge_worker(args) -> int:
    from binance_trader.hedge.worker import serve

    serve(args.db, args.interval)
    return 0


def _schedule(args) -> int:
    from binance_trader.scheduler import load_jobs, serve

    jobs = load_jobs(args.jobs)
    serve(jobs, load_settings(), live=args.live, state_path=args.state)
    return 0


def _print(payload) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0
