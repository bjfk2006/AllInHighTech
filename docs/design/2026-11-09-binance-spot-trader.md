# Binance 现货与 U 本位合约交易、定时下单 Design Document

**Date**: 2026-11-09
**Author**: agent
**Status**: Implemented

---

## 1. Goal (一句话目标)

用 Python 调用 Binance 现货和 U 本位合约 REST API，在个人账号上查行情、余额和持仓，下单或撤单，并按配置在指定时间重复或单次下单。

文档依据：

- 入口页 [https://www.binance.com/zh-CN/binance-api](https://www.binance.com/zh-CN/binance-api)（本机直接抓取返回 403，页面是开放平台入口）。
- 现货：[binance-spot-api-docs `rest-api.md`](https://github.com/binance/binance-spot-api-docs/blob/master/rest-api.md)，鉴权见 [请求鉴权类型](https://developers.binance.com/docs/zh-CN/binance-spot-api-docs/rest-api/request-security)。
- U 本位：[General Info](https://developers.binance.com/docs/derivatives/usds-margined-futures)，下单见 [New Order](https://developers.binance.com/docs/zh-CN/derivatives/usds-margined-futures/trade/rest-api/New-Order)。官方连接器路径对照 `binance/um_futures/account.py`。

## 2. Out of Scope (明确不做的事)

- 提币、万向划转、子账户、杠杆全仓/逐仓借贷、币本位（COIN-M）。
- WebSocket 用户数据流、做市、现货 OCO / OTO / SOR、冰山单。
- 条件单：`STOP`、`STOP_MARKET`、`TAKE_PROFIT`、`TAKE_PROFIT_MARKET`、`TRAILING_STOP_MARKET`。这类单正在迁到 Algo Service，打到 `/fapi/v1/order` 会返回 `-4120`。
- 切换持仓模式（`POST /fapi/v1/positionSide/dual`）。有持仓时切换会失败，也不在定时任务里做。
- 定时任务里自动改杠杆或保证金模式。这两项会改变强平价，只提供单独命令。
- RSA / Ed25519。个人账号使用 HMAC API Key。
- 把 API Key 或 Secret 写入源码、日志、示例配置。
- 网格、信号、自动止盈止损。定时任务按配置原样下单。

## 3. Affected Files (影响面 with file:line)

仓库当前为空，全部新建。

- **Create**: `src/binance_trader/client.py` — 共用 HMAC 签名、服务器时间偏移、429/418 退避。现货和 U 本位只是 base URL 与路径不同。
- **Create**: `src/binance_trader/spot.py` — `/api/v3/*` 行情、账户、下单、撤单。
- **Create**: `src/binance_trader/um.py` — `/fapi/v1/*` 与 `/fapi/v3/*` 行情、账户、持仓、下单、撤单、杠杆、保证金模式。
- **Create**: `src/binance_trader/scheduler.py` — 读取任务，到点按 `market` 调用现货或 U 本位下单。
- **Create**: `src/binance_trader/cli.py` — `--market spot|um`。
- **Create**: `src/binance_trader/__init__.py` / `__main__.py`。
- **Create**: `config/jobs.example.yaml`、`.env.example`、`.gitignore`、`requirements.txt`、`README.md`。
- **Test**: `tests/test_sign.py` — 现货与 U 本位官方 HMAC 样例向量。
- **Test**: `tests/test_orders.py` — 两边的参数校验，不访问网络。
- **Test**: `tests/test_scheduler.py` — `newClientOrderId` 长度与同一触发点只提交一次。

## 4. Data Changes (数据结构变更)

无数据库。

环境变量（`.env`，不入库）。现货和 U 本位可以用同一把已开通对应权限的 Key：

| Key | 含义 |
|---|---|
| `BINANCE_API_KEY` | 请求头 `X-MBX-APIKEY` |
| `BINANCE_API_SECRET` | HMAC-SHA256 密钥 |
| `BINANCE_SPOT_BASE_URL` | 默认 `https://api.binance.com`；现货测试网 `https://testnet.binance.vision` |
| `BINANCE_PAPI_BASE_URL` | 统一账户，默认 `https://papi.binance.com`。账户、持仓、U 本位下单走这里 |
| `BINANCE_FAPI_BASE_URL` | 仅 U 本位公开行情和时间，默认 `https://fapi.binance.com` |
| `BINANCE_RECV_WINDOW` | 默认 `5000`，上限 `60000` |

`config/jobs.yaml`：

```yaml
jobs:
  - id: daily-btc-spot
    market: spot                 # spot | um
    enabled: true
    schedule: "0 8 * * *"        # 标准 5 段 cron，本地时区；与 once_at 二选一
    symbol: BTCUSDT
    side: BUY
    type: MARKET
    quoteOrderQty: "10"          # 现货市价可用 quoteOrderQty 或 quantity

  - id: daily-btc-um
    market: um
    enabled: true
    schedule: "5 8 * * *"
    symbol: BTCUSDT
    side: BUY
    type: MARKET
    quantity: "0.001"            # U 本位按张/基础资产数量，不用 quoteOrderQty
    positionSide: BOTH           # 单向持仓 BOTH；双向持仓必须 LONG 或 SHORT
    reduceOnly: false            # 仅单向持仓可传；双向持仓不要写这个字段
```

调度状态 `data/scheduler-state.json`（gitignore）：记录该触发点是否已提交。

`newClientOrderId` 两边都限制在 36 字符内，并满足 U 本位正则 `^[\.A-Z:/a-z0-9_-]{1,36}$`：

```
{s|u}-{jobId 截断到 16}-{yyyyMMddHHmm}
```

示例：`u-daily-btc-um-202611090805`。

## 5. Core Flow (主流程)

```
启动
  → 读环境变量；缺密钥则只允许公开行情
  → 按 market 请求 /api/v3/time 或 /fapi/v1/time，记下 serverTime - localTime
  → SIGNED 请求：
       totalParams = percent-encode(query) 直接拼接 body
       signature = hex(HMAC_SHA256(secret, totalParams))，放在参数末尾
       Header: X-MBX-APIKEY
       timestamp 毫秒，recvWindow 默认 5000

手动
  python -m binance_trader --market spot account
  python -m binance_trader --market um account
  python -m binance_trader --market um positions --symbol BTCUSDT
  python -m binance_trader --market um leverage --symbol BTCUSDT --leverage 5
  python -m binance_trader --market um margin-type --symbol BTCUSDT --margin-type ISOLATED
  python -m binance_trader --market spot order --symbol BTCUSDT --side BUY --type LIMIT \
      --quantity 0.001 --price 50000 --time-in-force GTC
  python -m binance_trader --market um order --symbol BTCUSDT --side BUY --type MARKET \
      --quantity 0.001 --position-side BOTH
  # 上面两条默认打测试下单；加 --live 才进入撮合

定时
  python -m binance_trader schedule --jobs config/jobs.yaml
  python -m binance_trader schedule --jobs config/jobs.yaml --live
  到点 → 生成 newClientOrderId
       → state 已有则跳过
       → spot 走 /api/v3/order/test 或 /api/v3/order
       → um 走 /fapi/v1/order/test 或 /fapi/v1/order
       → 成功后写 state
```

现货接口：

| 方法 | 路径 | 权限 | Weight |
|---|---|---|---|
| GET | `/api/v3/ping` `/time` | NONE | 1 |
| GET | `/api/v3/exchangeInfo` | NONE | 20 |
| GET | `/api/v3/ticker/price` | NONE | 2（单交易对） |
| GET | `/api/v3/klines` | NONE | 2 |
| GET | `/api/v3/account` | USER_DATA | 20，默认 `omitZeroBalances=true` |
| POST | `/api/v3/order/test` | TRADE | 1 |
| POST | `/api/v3/order` | TRADE | 1 |
| GET | `/api/v3/order` | USER_DATA | 4 |
| GET | `/api/v3/openOrders` | USER_DATA | 6（带 symbol） |
| DELETE | `/api/v3/order` | TRADE | 1 |
| DELETE | `/api/v3/openOrders` | TRADE | 1 |

统一账户接口。私有请求发到 `https://papi.binance.com`。公开行情仍发到 `https://fapi.binance.com`，因为 `papi` 不提供价格和服务器时间。`papi` 没有 `/order/test`，U 本位下单必须 `--live`。

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `fapi` `/fapi/v1/ping` `/time` `/exchangeInfo` `/ticker/price` `/klines` | NONE | 公开行情 |
| GET | `/papi/v1/account` | USER_DATA | 统一账户 |
| GET | `/papi/v1/um/positionRisk` | USER_DATA | 可带 `symbol` |
| GET | `/papi/v1/um/positionSide/dual` | USER_DATA | 只读，看是单向还是双向 |
| POST | `/papi/v1/um/leverage` | TRADE | 单独命令，1–125，不进定时任务 |
| POST | `/papi/v1/um/order` | TRADE | 仅 `--live`。官方没有测试下单接口 |
| GET | `/papi/v1/um/order` `/um/openOrders` | USER_DATA | 查单、当前挂单 |
| DELETE | `/papi/v1/um/order` | TRADE | 撤一单 |
| DELETE | `/papi/v1/um/allOpenOrders` | TRADE | 撤销该交易对全部挂单 |

下单参数：

- 现货 `LIMIT`：`timeInForce` + `quantity` + `price`。`MARKET`：`quantity` 与 `quoteOrderQty` 二选一。`LIMIT_MAKER`：`quantity` + `price`。
- U 本位只做 `LIMIT` 和 `MARKET`。`LIMIT` 同样要 `timeInForce`、`quantity`、`price`。`MARKET` 只收 `quantity`。
- 单向持仓不传 `positionSide` 时，交易所默认 `BOTH`。双向持仓必须显式 `LONG` 或 `SHORT`，且不能带 `reduceOnly`。
- `reduceOnly` 仅在单向持仓、且调用方写了该字段时才发送。

## 6. Error Handling (异常处理)

| Error condition | Handling | User-visible effect |
|---|---|---|
| 缺少 API Key / Secret | 签名接口直接失败 | 提示设置环境变量，不发请求 |
| `-1021` 时间窗外 | 重拉对应市场的 time 后重试 1 次 | 日志写偏移毫秒数 |
| HTTP 429 | 读 `Retry-After`，睡眠后重试 1 次 | 打印等待秒数 |
| HTTP 418 | 不重试 | 打印封禁剩余秒数并退出该请求 |
| 业务错误 `{code, msg}`，含 `-1121` `-2010` `-2019` `-4061` | 不重试 | 原样打印 code 与 msg。`-4061` 表示持仓方向和账户模式不一致 |
| 限价缺价格；现货市价数量和金额同时给出；U 本位市价带了 `quoteOrderQty` | 本地拒绝 | 不打到交易所 |
| 双向持仓任务写了 `reduceOnly`，或没写 `positionSide` | 本地拒绝 | 提示改配置 |
| 同一触发点重复运行 | state 已有该 `clientOrderId` | 跳过并打印 already submitted |
| 下单超时（10s）或业务错误 | 不自动重发，并把该触发点记入 state 的 `failed` | 提示先查单；同一分钟不会再打一次 |
| 改杠杆或保证金模式失败（有持仓、超档位） | 不重试，不影响其他命令 | 打印交易所 msg |

## 7. Approach Alternatives (备选方案与权衡)

**Option A (recommended)**：一个签名客户端，`spot.py` 与 `um.py` 各管自己的路径。定时任务用 `market` 字段分流。真实下单必须 `--live`。杠杆和保证金模式是显式命令。代价是条件单和币本位以后要另加。

**Option B**：依赖 `binance-connector`。接入快，但现货和 U 本位的签名、限频、错误被库包住，和这两份官方文档对照更难，库版本也不由本仓库控制。旧的 `binance-futures-connector` 已标记废弃。

**Option C**：现货和合约分成两个互不调用的脚本。边界清楚，但 HMAC、时间同步、429 退避和定时状态会写两遍。

## 8. Open Questions (待定问题)

- [ ] 确认按本方案写代码：现货 + U 本位，HMAC，定时任务默认测试下单，`--live` 才真实下单；杠杆和保证金模式只做单独命令。

## 9. Implementation Plan (任务拆解)

- [ ] Task 1: `tests/test_sign.py` 写入现货与 U 本位官方 HMAC 向量，先失败。
- [ ] Task 2: 实现 `client.py`，跑通签名测试。
- [ ] Task 3: `tests/test_orders.py` 覆盖参数拒绝，再实现 `spot.py` 与 `um.py`。
- [ ] Task 4: `tests/test_scheduler.py`，再实现 `scheduler.py` 与 state 文件。
- [ ] Task 5: `cli.py`、示例配置、`README.md`、`requirements.txt`。
- [ ] Task 6: `python -m unittest discover -s tests` 通过。不用真实密钥打生产下单。

## 10. Verification Plan (验证方案)

- 单测覆盖两条官方签名向量、参数拒绝、调度幂等和 36 字符订单号。
- 不在本轮用真实资金下单。公开接口可手测 `GET /api/v3/time` 与 `GET /fapi/v1/time`。
- 有密钥时先查账户和持仓，再用不带 `--live` 的下单打到 `/order/test`。U 本位优先把 `BINANCE_UM_BASE_URL` 指到 `https://demo-fapi.binance.com`。

## 11. Rollout / Rollback (上线与回滚)

- API Key 只开需要的权限：现货交易、U 本位交易。不要开提币。
- 先走现货测试网或 U 本位模拟盘，再考虑主网 `--live`。
- 停掉 `schedule` 进程即可停止后续定时单。未成交挂单用撤单命令取消。已经成交的市价单和已经开出的合约仓位不能靠停进程回滚，需要单独下反向单或平仓。
- 日志只打印 market、symbol、side、orderId，不打印密钥和签名。

## 12. HA / Ops Considerations (高可用与运维)

- 单进程每秒检查一次到期任务，不做多实例抢锁。
- 幂等键是 `newClientOrderId`。同一客户订单号在前一单仍挂着时会被交易所拒绝，所以重复触发不会变成第二张新单。
- `recvWindow` 默认 5000ms。现货和 U 本位上限都是 60000ms。
- 429 必须退避。连续违规会变成 418，封禁从 2 分钟到 3 天。U 本位下单还受 10 秒和 1 分钟订单次数限制，IP weight 为 0 不代表可以连打。
- 下单超时后禁止自动重试。
- 改杠杆不会出现在定时任务里，避免重启调度器时把杠杆重设一遍。

## 影响面

最坏影响：🟢 仅影响本次新增功能自身。仓库为空，无既有调用方、存量数据或在途请求。`--live` 会在个人现货或 U 本位账户上下单，杠杆命令会改变该交易对的初始杠杆。
必须一起改：无
明确不改：提币、划转、杠杆借贷、币本位、条件单、持仓模式切换、定时任务内改杠杆
不改但有风险：U 本位市价单和现货市价单一经 `--live` 成交，工具内不能自动反向平仓；双向持仓账户若任务漏了 `positionSide` 会被本地或交易所拒绝
迁移/刷数专项：不适用
