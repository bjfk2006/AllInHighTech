# Binance 现货与 U 本位交易

用个人 API Key 查询行情、余额和持仓，下单或撤单，并按 cron 定时下单。默认打测试下单接口，加上 `--live` 才会进入撮合。

密钥只放在环境变量或本地 `.env`，不要写进代码，也不要开启提币权限。

## 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

在币安 API 管理里创建 HMAC Key。现货和 U 本位可以共用一把 Key，但要分别打开现货交易和合约交易。`PYTHONPATH=src` 用来直接运行源码。

```bash
export PYTHONPATH=src
```

## 命令

公开行情不需要密钥：

```bash
python -m binance_trader --market spot time
python -m binance_trader --market um price BTCUSDT
```

账户、持仓和下单需要密钥。不带 `--live` 时，下单打到 `/api/v3/order/test` 或 `/fapi/v1/order/test`。

```bash
python -m binance_trader --market spot account
python -m binance_trader --market um positions --symbol BTCUSDT
python -m binance_trader --market um position-mode
python -m binance_trader --market spot order --symbol BTCUSDT --side BUY --type LIMIT \
  --quantity 0.001 --price 50000 --time-in-force GTC
python -m binance_trader --market um order --symbol BTCUSDT --side BUY --type MARKET \
  --quantity 0.001 --position-side BOTH
python -m binance_trader --market um leverage --symbol BTCUSDT --leverage 5
python -m binance_trader --market um margin-type --symbol BTCUSDT --margin-type ISOLATED
python -m binance_trader --market spot open-orders --symbol BTCUSDT
python -m binance_trader --market spot cancel --symbol BTCUSDT --order-id 123
```

杠杆和保证金模式不会写进定时任务。改杠杆会影响已有仓位的保证金和强平价，只通过上面的单独命令执行。

先把 `BINANCE_UM_BASE_URL` 设为 `https://demo-fapi.binance.com`，或把现货地址设为 `https://testnet.binance.vision`。确认测试下单的返回之后，再考虑加 `--live`。

## 定时

复制 `config/jobs.example.yaml`，把暂时不用的任务改成 `enabled: false`。`schedule` 使用本机时区的 5 段 cron，`once_at` 是本地时间的 ISO8601，两者只能写一个。进程宕机后不会补跑更早的 cron；单次任务晚于计划时间 1 分钟就放弃。

```bash
python -m binance_trader schedule --jobs config/jobs.yaml
python -m binance_trader schedule --jobs config/jobs.yaml --live
```

每个触发点的客户订单号形如 `u-daily-btc-um-202611090805`。同一分钟重启不会再次下单。下单失败后，这个触发点也不会自动重试，需要先查单确认有没有成交。

单向持仓不用写 `positionSide`，或者写 `BOTH`。双向持仓必须写 `LONG` 或 `SHORT`，并且不要写 `reduceOnly`。

## 测试

```bash
PYTHONPATH=src python -m unittest discover -s tests
```
