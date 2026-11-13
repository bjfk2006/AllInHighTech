# BTCUSDT 双向对冲兑现方案

**Date**: 2026-11-10
**Author**: agent
**Status**: Draft（2026-11-11 第二版：改正第一版把已实现盈利当成不可花的错误）
**Supersedes**: 不替代 `docs/design/2026-11-09-binance-spot-trader.md`。那份仍是手动交易工具。本方案是其上的策略层，未确认前不写代码。

---

## 1. Problem Statement (问题定义)

**Goal (1 sentence)**: 在统一账户里保持 BTCUSDT 多空对冲，每次单边大波动时平掉盈利腿，把已实现盈利换成 BFUSD 持有生息，再重开该方向；BFUSD 持仓靠另一条腿的未实现亏损支撑，可以远大于账户权益。

用户给出的五步是：开 ±1 的双向、波动后平掉大幅盈利的一边、把浮盈换成 BFUSD、重开被平的一边、并承认平仓到重开之间只剩亏损腿。

放大来自统一账户的记账方式。平掉盈利腿后，盈利以 USDT 进入钱包，是真实可花的现金；亏损腿的浮亏只记在未实现盈亏里，不扣钱包，也不计借款利息。用这笔 USDT 买 BFUSD 只是资产互换，权益几乎不变，生息的本金却变成了「已实现盈利」那么大。第一版写的「浮盈不是可花现金」只对权益成立，对钱包不成立，第二版按钱包重写。

### 1.1 Scope

- **In scope**:
  - 只做 BTCUSDT 永续，统一账户，双向持仓（`positionSide` 为 `LONG` / `SHORT`）。当前账户实测 `dualSidePosition=true`。
  - 开仓、监控、平盈利腿、把已实现 USDT 从 U 本位钱包归集到同一统一账户的杠杆钱包、买 BFUSD、重开。
  - 用 `uniMMR` 和一笔假设反向冲击做下单前闸门。
  - 敞口超时或价格继续向亏损腿不利方向走时，把剩下的一条腿也平掉。
- **Out of scope**:
  - 把资金划转到现货账户、资金账户或其他子账户。统一账户内部的 `POST /papi/v1/asset-collection`（U 本位钱包到杠杆钱包）不算划出，允许使用。
  - 申购理财、赚币或 BFUSD 质押。BFUSD 只通过统一账户内的全仓杠杆买单获得。
  - 币本位、山寨币、网格、做市。
  - 自动调高杠杆。杠杆只允许人工单独命令，且本策略拒绝在杠杆高于配置上限时开仓。
  - 第一版不做前端。先做可开关的单进程策略。

### 1.2 Non-functional Targets

| Dimension | Target |
|---|---|
| Scale | 1 个账户、1 个交易对、每秒 1 次持仓检查。一次兑现最多 5 个写操作（平盈利腿、归集 USDT、买 BFUSD、重开、必要时平亏损腿） |
| Latency | 从决定平仓到重开成交，目标 3 秒内。超过 `max_naked_ms`（默认 3000）视为失败 |
| Availability | 单进程。进程死了不会补开仓，重启后只根据交易所持仓重新识别状态 |
| Consistency | 以交易所持仓和订单状态为准，本地状态只是缓存 |
| Compliance | 个人账户自用。不下单到他人账户 |
| Budget | 不新增服务器。沿用新加坡测试机上的单进程 |

### 1.3 Constraints

- 现有代码：Python 3.9+，统一账户私有接口在 `https://papi.binance.com`，行情在 `https://fapi.binance.com`。
- 仓库没有 `AGENTS.md`。下面三问按本仓库的事实回答，不引用不存在的多站点口径。
- 2026-11-09 实测统一账户权益约 1.70 USDT。按截图里的 100 倍、BTC 约 7.5 万美金，±1 BTC 的单腿名义价值约 7.5 万 USDT，初始保证金量级是数百到上千 USDT。**±1 是数量参数，不是第一笔可以实盘的数量。** 开仓前用可用余额拒绝超限单。
- 截图中的 0.4%、0.5%、100 倍、档位名义价值以 App 杠杆档为准，方案不把这些数字写死。

### 1.4 Success Criteria

- 每次兑现后，新增 BFUSD 约等于本次已实现盈利减手续费；两边都开着时不下 BFUSD 单。
- 平盈利腿之前，用「只剩亏损腿 + 再逆向波动 `shock_pct`」估算，`uniMMR` 仍不低于 `kill_unimmr`。`realize_mode: bfusd_first` 时，这笔估算还要扣掉 BFUSD 抵押折价 `buy × (1 − 抵押率)`。过不了就保持对冲。
- BFUSD 持仓与权益之比不超过 `max_bfusd_multiple`，并且 BFUSD 价格下跌 `bfusd_shock_pct` 后 `uniMMR` 仍不低于 `kill_unimmr`。
- 重开失败或裸露超时，剩余单腿被平掉，账户回到空仓，而不是停在单边。
- 任何路径都不调用划转接口。
- 实盘开关默认关闭。没有 `--live` 时只打印决策，不发送 `POST /papi/v1/um/order`。

### 1.5 系统约束三问

1. **版本可用性**：只用已经在本仓库接通的 `papi` v1 与 `fapi` v1 公开行情。不使用组合保证金专业版那套 `api.binance.com` 入口，也不使用未提供的 `/papi/v1/um/order/test`。
2. **多站点 / 配置同步**：只有一个账户、一台机器。策略参数放在本地 `config/hedge.yaml`，不进数据库，没有跨站点同步。密钥仍只在 `.env`。
3. **吞吐容量 / 全表扫描**：每秒最多查询一次 `GET /papi/v1/um/positionRisk?symbol=BTCUSDT` 和一次 `GET /papi/v1/account`。带 `symbol`，不是全市场扫描。下单频率受币安 10 秒 / 1 分钟订单次数限制，本策略一轮最多几笔，远低于限制。

---

## 2. Reference Landscape (参考主流开源 / 行业标准)

### Reference A — Binance 统一账户 uniMMR

- **Link**: [uniMMR 怎么算](https://www.binance.com/en/support/faq/what-is-the-unified-account-maintenance-margin-ratio-unimmr-and-how-is-it-calculated-4868b2f1aa6c4d08af973328462bb0bd)，[组合保证金交易规则](https://www.binance.com/en/support/faq/detail/174861644e7049aaa64845f1db2e4376)
- **Why comparable**: 这就是本账户的强平规则。
- **What we borrow**: `uniMMR = 调整后权益 / 维持保证金`。维持保证金低于约 1.05 开始强平。多空两边的维持保证金分开算再相加，不会因为对冲而抵消。
- **What does NOT apply**: 文档里的全产品抵押率表不在第一版复制进代码。第一版只读账户接口返回的 `uniMMR`、`accountEquity`、`totalAvailableBalance`，再用一笔价格冲击做本地估算。

### Reference B — Binance U 本位对冲模式强平公式

- **Link**: [U 本位强平价格](https://www.binance.com/en/support/faq/detail/b3c689c1f50a44cabb3a84e663b81d93)
- **Why comparable**: 截图里的「单腿 100 倍，大约 2% 波动会强平」来自这个结构。
- **What we borrow**: 对冲模式下多仓、空仓各自有数量、开仓价、维持保证金率和累计减项。维持保证金 = 名义价值 × 该档费率 − 累计额。平掉一边后，公式里只剩另一边。
- **What does NOT apply**: 第一版不在本地精确复刻全部档位的 `cum`。档位以 `GET /papi/v1/um/leverageBracket?symbol=BTCUSDT` 为准。本地冲击模型用当前档的费率做保守估计，并在文档里标明它是闸门，不是交易所的强平价。

### Reference C — 现金持有套利（cash-and-carry）与截图算术

- **Link**: 截图中的 1000 USDT、100 倍、0.5 BTC 例子；行业里对应的锁收益做法是期现基差 / 资金费套利，而不是平掉一条腿。
- **Why comparable**: 用户要「锁定资产」。真正锁定收益的行业做法是让净敞口保持为 0，赚资金费或基差，而不是在价格波动时拆掉对冲。
- **What we borrow**: 净敞口为 0 时，权益对价格不敏感。截图例子里价格从 8 万涨到 9.6 万，权益仍按 1000 计，变的是维持保证金。
- **What does NOT apply**: 本方案不承诺资金费收入。币安对冲模式下资金费通常按净持仓计；两边数量相等时资金费应接近 0。这一点实现前用收入流水核对一次，未核对前不当成收益来源。

---

## 3. Implementation Architecture (实现架构)

### 3.1 Architecture Style

单进程模块，挂在现有 `binance_trader` 上。

**Why**: 只有一个账户、一轮最多几笔单。Reference A 的风险是账户级的，不需要独立风控服务。拆成微服务只会拉长裸露窗口。

### 3.2 Deployment Topology

新加坡测试机上一个前台进程。默认只读。`hedge.yaml` 里 `live: false`。人工改成 `true` 才下单。进程退出即停止后续动作，不会在后台偷偷重开。

### 3.3 Components

| Component | Responsibility | Inputs | Outputs | Owner |
|---|---|---|---|---|
| `quote` | 标记价格、杠杆档 | `fapi` 行情、`papi` leverageBracket | 价格、当前档 MMR | 策略进程 |
| `book` | 读多空数量、开仓价、未实现盈亏、uniMMR、可用余额 | `GET /papi/v1/um/positionRisk`、`GET /papi/v1/account` | 持仓快照 | 策略进程 |
| `gate` | 决定能否平盈利腿、能否买 BFUSD | 快照、冲击参数 | 允许或拒绝及原因 | 策略进程 |
| `executor` | 下单、查单 | 决策 | 订单号或失败 | 现有 `UmAPI` / 新增保证金买单 |
| `journal` | 每笔决策和订单落本地日志 | 上述输出 | `data/hedge-journal.jsonl` | 策略进程 |

### 3.4 Dependency Graph

```
quote ─┐
book  ─┼─> gate ─> executor ─> papi / fapi
config ┘              │
                      └─> journal
```

`gate` 不依赖下单结果之外的状态。`executor` 不能绕过 `gate`。

### 3.5 Tech Selection

- Python 3.9 与现有 HMAC 客户端：Reference A 的接口已经接在 `UmAPI`。
- 本地 JSONL 日志，不引入数据库：一天几十条决策，文件够用。
- 不引入消息队列：裸露窗口以秒计，多一跳队列会吃掉 3 秒预算。

---

## 4. Module Layering (模块分层)

分层：配置 → 纯计算 → 交易所适配。纯计算不发网络请求。

| Layer | May depend on | May not |
|---|---|---|
| `config/hedge.yaml` | 无 | 密钥 |
| `hedge/math.py` | 标准库 | `requests`、时间、随机数 |
| `hedge/machine.py` | `math.py` | 直接拼 HTTP |
| `hedge/runner.py` | machine、`UmAPI`、日志 | 在闸门拒绝后仍下单 |
| CLI | runner | 策略公式 |

建议目录（确认后才建）：

```
src/binance_trader/hedge/math.py
src/binance_trader/hedge/machine.py
src/binance_trader/hedge/runner.py
config/hedge.example.yaml
```

日志只打交易对、方向、数量、价格、uniMMR、订单号。不打密钥和签名。

---

## 5. Flows (核心流程)

数量记为 `q`。用户说的 ±1 表示多 `q`、空 `q`，`q` 来自配置。下面用截图的数字说明账，不代表实盘下 0.5 BTC。

截图账本（价格 8 万，多 0.5、空 0.5，权益 1000，费率按 0.4% 估算）：

| 标记价格 | 多仓浮盈 | 空仓浮盈 | 权益 | 两边维持保证金合计 | 保证金率 |
|---|---|---|---|---|---|
| 8.0 万 | 0 | 0 | 1000 | 320 | 3.1 |
| 6.4 万（-20%） | -8000 | +8000 | 1000 | 256 | 3.9 |
| 9.6 万（+20%） | +8000 | -8000 | 1000 | 384 | 2.6 |
| 12 万（+50%） | +20000 | -20000 | 1000 | 500（进入更高档后） | 2.0 |
| 约 22 万 | 两边名义价值继续升 | 抵消 | 1000 | 约 1000 | 1.0，强平 |

平掉盈利的多仓之后：钱包从 1000 变成约 9000，空仓未实现亏损 -8000 仍在，权益仍约 1000。钱包里这 8000 USDT 是真实余额，可以买 BFUSD。剩下空仓名义价值 4.8 万。再涨 2% 约亏 960，权益掉到几十 USDT，按截图会接近强平，所以截图的 100 倍、0.5 BTC 过不了冲击闸门。

#### 放大的账（100 USDT 权益）

价格 73730.70，100 倍，单腿约 0.041 BTC（名义约 3036 USDT，这是冲击闸门在 100 USDT 下允许的上限）。价格涨 20% 后：

| 步骤 | U 本位钱包 USDT | BFUSD | 未实现盈亏 | 权益 |
|---|---|---|---|---|
| 开对冲（扣开仓费） | 约 97 | 0 | 0 | 约 97 |
| 涨 20% | 约 97 | 0 | 多 +607，空 -607 | 约 97 |
| 平多仓 | 约 702 | 0 | 空 -607 | 约 95 |
| 归集并买 BFUSD | 约 97 | 约 605 | 空 -607 | 约 95 |
| 重开多仓 | 约 95 | 约 605 | 空 -607 | 约 93 |

BFUSD 约 605，是权益的 6.5 倍。年化 3%、5%、10% 时，一年分别约 18、30、60 USDT，相当于权益的 20%、32%、65%。下一次单边波动再达到阈值，再兑现一次，BFUSD 继续累加。这里年化只是代入的参数，本方案没有读到当前 BFUSD 收益率。

这 605 BFUSD 的对价是空仓的 607 浮亏。之后价格回落，空仓浮亏减少，重开的多仓开始亏，两者之和不变，权益始终约 93。全部平仓时，浮亏变成已实现亏损，要卖掉 BFUSD 来补。所以净收益是 BFUSD 持有期间的奖励减去手续费，不是 605 本身。

### 5.1 开对冲

- **Trigger**: 操作者启动，且当前多空数量都为 0。
- **Sequence**: 读可用余额和杠杆档 → `gate` 检查两腿初始保证金和冲击后 uniMMR → 先开一边再开另一边，两边都用 `newClientOrderId`。
- **Failure**: 第二腿失败则立刻平掉第一腿，回到空仓。
- **Idempotency**: 客户订单号 `h-open-{L|S}-{yyyyMMddHHmmss}`，长度不超过 32。
- **Latency**: 两腿合计目标 3 秒。

### 5.2 兑现盈利腿

- **Trigger**: 每秒检查。触发条件同时满足：
  - 多空数量都等于 `q`（允许 1 个最小下单单位的尘埃差）。
  - 价格相对两腿开仓均价的波动达到 `min_move_pct`（默认 20%，与截图的第一档例子一致）。
  - 盈利腿未实现盈亏为正，亏损腿为负。
  - 冲击闸门通过：假设只留亏损腿，价格再向不利方向移动 `shock_pct`（默认 2%），估算 uniMMR 仍 ≥ `kill_unimmr`（默认 1.5）。1.05 是交易所强平线，1.5 是闸门，留出滑点和手续费。
  - 配置为分支 B 时，闸门还要扣掉 BFUSD 抵押折价 `buy × (1 − 抵押率)`，扣完后仍要满足同一个冲击条件，否则这次不拆对冲。
- **Sequence**: 平仓用市价单，不带 `reduceOnly`：平多仓 `side=SELL` + `positionSide=LONG`，平空仓 `side=BUY` + `positionSide=SHORT`。客户订单号 `h-close-{L|S}-{minute}`。超时先查单，查到成交才进入 NAKED；查不到则留在 HEDGED，禁止再发第二张平仓单。
- **然后按 `realize_mode` 分叉**，见 5.3。

### 5.3 两个分支

配置项 `realize_mode`，只接受两个值。别的值拒绝启动。默认 `rehedge_first`。

```yaml
realize_mode: rehedge_first   # A：先重开，再用已实现盈利买 BFUSD
# realize_mode: bfusd_first   # B：平仓后先买 BFUSD，再重开
max_bfusd_multiple: 5         # BFUSD 持仓 / 权益 上限
bfusd_shock_pct: 3            # BFUSD 价格假设下跌 3%
```

两个分支的买入金额相同：

```
buy = min(本次已实现盈利 − 手续费,
          max_bfusd_multiple × 权益 − 现有 BFUSD,
          通过 BFUSD 冲击与抵押折价检查的最大值)
```

金额来自钱包里的已实现 USDT，不来自 `totalAvailableBalance`。买入是 USDT 换 BFUSD，权益只变化 `buy × (1 − 抵押率)` 加手续费，不占新的初始保证金。

买入步骤：

1. `POST /papi/v1/asset-collection`，`asset=USDT`，把 U 本位钱包的已实现 USDT 归集到同一统一账户的杠杆钱包。
2. `GET /papi/v1/balance?asset=USDT`，以 `crossMarginFree` 为可花额。
3. `POST /papi/v1/margin/order`：`symbol=BFUSDUSDT`、`side=BUY`、`type=MARKET`、`quoteOrderQty=buy`、`sideEffectType=NO_SIDE_EFFECT`。小于 5 USDT 不发。

归集被拒或金额被限制（U 本位仍有未实现亏损时，交易所可能只允许归集一部分），就按实际到账的 USDT 买，不借款。下单失败记日志，不重试到把余额打穿。理财申购和跨账户划转仍然禁止。

**A — `rehedge_first`（默认）**

```
HEDGED → 平盈利腿 → NAKED
  → 立即按数量 q 重开原方向
  → 两边数量恢复，HEDGED
  → 归集 USDT → 买 BFUSD
```

裸露窗口里只有平仓和重开两笔单。100 USDT 的例子里，A 在买入前后对冲状态的 `uniMMR` 约 3.2（抵押率 1）或 3.0（抵押率 0.99）。

**B — `bfusd_first`**

```
HEDGED → 平盈利腿 → NAKED
  → 归集 USDT → 买 BFUSD
  → 按数量 q 重开
  → 两边数量恢复，HEDGED
```

B 的 BFUSD 早几秒到手，但裸露窗口多了两次请求，冲击闸门还要扣抵押折价。100 USDT 的例子里，抵押率 0.99 时 B 的冲击后 `uniMMR` 约 1.09，过不了 1.5 的线，只能把仓位缩小。B 的收益和 A 几乎一样，建议只在抵押率为 1 时使用。

两个分支共用失败出口：

- 重开失败、裸露超过 `max_naked_ms`、或平仓后价格又向亏损腿不利方向移动超过 `abort_move_pct`（默认 0.5%）：不再重开，改为平掉剩余腿，回到空仓。
- 客户订单号：`h-reopen-{L|S}-{minute}`、`h-bfusd-{minute}`。同一分钟同一动作只发一次。
- B 的裸露时间更长，冲击闸门在平仓前就把抵押折价算进去。闸门不过就保持两边都在，不会为了走 B 而放宽 1.5 的线。

### 5.4 退出

停止策略不等于平掉全部仓位。两边都开着、BFUSD 继续持有，是正常的持有状态。

要完全退出时，先算 `两腿未实现亏损之和`，卖出同等金额的 BFUSD（`side=SELL`、`sideEffectType=NO_SIDE_EFFECT`），再同时平掉两腿。剩下的 USDT 约等于初始权益减全部手续费，再加上持有期间领到的 BFUSD 奖励。

### 5.5 价格单边上行时的另一条动作

截图的结论是：涨得多会让两腿名义价值升档，维持保证金率上升，uniMMR 下降，最后强平。这件事发生时两边都还在，权益并没有增加。

对应动作不是兑现一条腿，而是按比例缩小两腿，或停止加仓。第一版在 `uniMMR < min_unimmr_hedged` 时拒绝新的兑现，并只打印「应减仓」。自动减两腿放到确认后的第二版，避免第一版同时做两件会改仓位的事。

---

## 6. Protocols (接口与协议)

- **External**: 已有 HMAC REST。统一账户订单 `POST /papi/v1/um/order`。持仓 `GET /papi/v1/um/positionRisk`。账户 `GET /papi/v1/account`。杠杆档 `GET /papi/v1/um/leverageBracket`。归集 `POST /papi/v1/asset-collection`。余额 `GET /papi/v1/balance`。BFUSD `POST /papi/v1/margin/order`。资金费核对 `GET /papi/v1/um/income`。抵押率 `GET /sapi/v1/portfolio/collateralRate`。标记价格走 `fapi`。
- **Internal**: 纯函数返回决策对象，没有 RPC。
- **Message format**: JSON。日志一行一个 JSON 对象。
- **Versioning**: 策略配置带 `version: 1`。不认识的版本拒绝启动。
- **Error model**: 业务错误 `-2010`、`-2019`、`-4061`、`-2022` 不重试。超时不自动再发同一张单，先按 `newClientOrderId` 查询。HTTP 429 遵守 `Retry-After`，但裸露期间不再为了重试而多等一轮。
- **Contract**: 官方组合保证金文档。本仓库不维护第二份 OpenAPI。

客户订单号继续满足 `^[\.A-Z:/a-z0-9_-]{1,32}$`。

---

## 7. Data Handling & Storage (数据处理与存储)

- **Storage**: 只有本地 JSONL。无数据库。
- **Schema**: 每行含 `ts`、`state`、`mark`、`long_qty`、`short_qty`、`long_upnl`、`short_upnl`、`equity`、`uniMMR`、`available`、`decision`、`reason`、`orderId`。
- **Consistency**: 重启后不信任日志里的状态机，重新向交易所拉持仓。日志只用于事后对照。
- **Partitioning**: 单文件按日滚动，`data/hedge-2026-11-10.jsonl`。
- **Retention**: 本地保留 30 天，过期删除。无个人信息以外的账户编号可以不写；订单号保留。
- **Pipelines**: 无批处理。
- **Backup**: 日志不是资金来源。丢日志不影响持仓。RPO 不适用。恢复动作是启动时读持仓。

无全表扫描。持仓查询带 `symbol=BTCUSDT`。

---

## 8. Access Control (权限控制)

- **Authentication**: 现有 HMAC Key，只放 `.env`。
- **Authorization**: 这把 Key 需要统一账户下单和杠杆交易权限。提现权限保持关闭。策略代码不调用提现和划转。
- **Multi-tenancy**: 单账户。N/A — 没有第二个租户。
- **Key management**: 不把密钥写入日志、YAML 或设计文档。轮换密钥时只改 `.env` 并重启进程。
- **Least privilege**: 进程能下单，不能提现。配置文件不能打开提现。
- **Delegation**: 无。

`live: false` 是默认权限边界。改成 `true` 等于允许真实单。

---

## 9. Security Monitoring & Audit (安全监控与审计)

- **Audit log**: JSONL 记录每次状态迁移和订单号。文件只追加。第一版不做哈希链，因为这是个人单机日志，不是对外审计系统。
- **Monitoring**: 每次循环打印 `uniMMR`、两边数量、状态。`uniMMR < kill_unimmr` 或进入 NAKED 时打到 stderr。
- **Telemetry**: 不接 Prometheus。个人进程以日志为唯一遥测。
- **Threat model**:
  - **Spoofing**: 假 API 响应。缓解：只连配置里的 `papi.binance.com` / `fapi.binance.com`，校验 TLS。
  - **Tampering**: 有人改 `hedge.yaml` 把 `q` 或 `live` 改大。缓解：启动时打印数量、杠杆上限、`live`，数量超过权益能覆盖的初始保证金则拒绝启动。
  - **Repudiation**: 本地日志可被删。接受。交易所订单历史才是准绳。
  - **Information disclosure**: 日志不含密钥。
  - **Denial of service**: 429/418。裸露中不再重试平仓以外的请求；重开失败就平掉剩余腿，避免为了「补救下单」打满限制。
  - **Elevation**: 策略不能调用划转。代码审查时这是一条硬限制。
- **Incident**: 人工 `Ctrl-C` 后，若状态是 NAKED，退出前尝试把剩余腿平掉。若这笔也失败，进程退出并在 stderr 写明还剩哪一条腿。

---

## 10. Risk Controls (风险防控)

这是本方案的主体。截图已经指出三个风险：升档、小币种离强平近、两腿不平衡。本策略主动制造第三种，所以闸门比信号重要。

| 风险 | 机制 | 默认 |
|---|---|---|
| 把权益当成变大了 | BFUSD 持仓靠另一腿的浮亏支撑，权益不变。日志分开记 BFUSD 持仓和权益 | 收益只按 BFUSD 奖励算，不把 BFUSD 本金算成利润 |
| BFUSD 价格下跌或脱锚 | 持仓是权益的数倍，BFUSD 跌 1% 就亏掉权益的数个百分点。100 USDT 例子里 BFUSD 下跌约 10% 会触到强平线 | 持仓不超过权益 5 倍；假设 BFUSD 跌 3% 后 uniMMR 仍 ≥ 1.5，否则不再买入 |
| 归集被限制 | U 本位有未实现亏损时，可归集额可能小于已实现盈利 | 按实际到账的 USDT 买，不借款，不重试 |
| 裸露窗口被 2% 波动击穿 | 平仓前用 `shock_pct` 做不利冲击。B 还要扣抵押折价 | 2% 冲击后 uniMMR ≥ 1.5 才允许平仓。B 不放宽这条线 |
| 重开失败，单腿一直留着 | 超时或价格继续不利则平掉剩余腿 | 3000 ms，不利再走 0.5% 则停手并平仓 |
| 只开成一条腿 | 开仓第二腿失败则平第一腿 | 必须两边都成交才算 HEDGED |
| 升档导致对冲本身强平 | `uniMMR < 3.0` 时不做兑现 | 只告警，第一版不自动减双边 |
| BFUSD 抵押率把 uniMMR 打低 | 抵押率 0.99 时 605 BFUSD 折掉约 6 USDT 调整后权益；买入后对冲状态仍要 ≥ 3.0，否则减少买入 | 读取当前抵押率 |
| 划转导致爆仓 | 不调用划转 | 无配置项可以打开 |
| 数量远超权益 | 启动时用杠杆档和可用余额计算最大 `q`，配置更大则拒绝启动 | 上次实测权益约 1.70 USDT 时，±1 BTC 会被拒绝 |
| 重复下单 | 客户订单号 + 本地日志 + 下单前再读一次持仓 | 同一分钟同一动作一次 |

**Kill switch**: 配置 `enabled: false`，或进程收到中断。NAKED 状态下退出前先平剩余腿。

**Blast radius**: 最坏是亏损腿在重开前被强平，该方向仓位被交易所接管，损失可以达到当时权益的大部。这不是可用余额变少，是仓位没了。闸门的作用是使这种单子在 2% 冲击下过不了 1.5 的 uniMMR 时根本不拆对冲。以截图的 100 倍、权益 1000、单腿名义 4.8 万为例，2% 冲击后权益约剩 40，uniMMR 远低于 1.5，**闸门会拒绝这次兑现**。要让闸门通过，要么降低杠杆，要么减小 `q`，要么增大权益，使单腿在 2% 不利波动后权益仍能覆盖 1.5 倍维持保证金。

**Rollout**: 先 `live: false` 跑决策日志，对照 App 上的 uniMMR。再在远小于 ±1 BTC 的数量上人工看一笔。没有这一步不打开 `live`。

回滚：停进程。已成交的单不能撤销。空仓是安全状态。

---

## 11. Open Questions (待定问题)

- [x] 两个分支都保留，用 `realize_mode` 选择。`rehedge_first` 是 A，`bfusd_first` 是 B。默认 A。
- [ ] `q` 的实盘值。±1 BTC 与当前约 1.70 USDT 权益不匹配。确认第一笔用的数量。
- [ ] 杠杆上限。截图用 100 倍说明风险。实盘建议单独定一个上限，开仓前读到的杠杆高于上限就拒绝。
- [ ] 资金费是否按净持仓收取。实现前拉一笔两边数量相等时的资金费记录核对。未核对前，方案不把资金费算进收益。
- [ ] 统一账户杠杆钱包里的 BFUSD 是否计入每日奖励，以及当前年化。先用 5–10 USDT 买一笔，第二天查现货账户的奖励流水。
- [ ] U 本位钱包有未实现亏损时，`POST /papi/v1/asset-collection` 能归集多少已实现 USDT。和上一条一起用小额实测。
- [ ] `GET /sapi/v1/portfolio/collateralRate` 里 BFUSD 的当前抵押率。需要从白名单 IP 调用。

---

## 12. Alternatives Considered (备选方案)

**分支 A `rehedge_first`（默认）**: 平盈利腿后立即重开，再把已实现盈利归集并换成 BFUSD。裸露时间最短，BFUSD 数量与 B 相同。

**分支 B `bfusd_first`**: 平盈利腿后先把已实现盈利换成 BFUSD，再重开。这是用户原文的顺序。闸门与 A 使用同一条 1.5 的 uniMMR 线，并额外扣抵押折价。

**第一版的错误做法（已废弃）**: 只用「权益减保证金」的富余余额买 BFUSD。那等于把自己的保证金换成 BFUSD，买入额和波动无关，没有放大效果。

**Option C**: 不拆对冲。uniMMR 下降时只等比例缩小两腿。这更符合截图第 3 点（涨上去会强平），但完不成「兑现浮盈再锁 BFUSD」。第一版不做自动减双边，只在 uniMMR 低于 3 时拒绝兑现。若确认后的目标其实是防强平而不是锁浮盈，应改走这条。

---

## 影响面

最坏影响：🟢 本次只改设计文档，不改现有下单代码。已核对 `src/binance_trader` 的手动命令和定时任务都不会读本方案。方案若日后打开 `live`，最坏有两种：裸露的亏损腿在重开前被强平；BFUSD 持仓是权益的数倍，BFUSD 大幅下跌会把整个账户打到强平线。对策是冲击闸门、3 秒超时、平掉剩余腿、BFUSD 持仓倍数上限和 BFUSD 价格冲击检查。
必须一起改：无（实现阶段才会改 `hedge` 包和 `config/hedge.example.yaml`，现在不改）
明确不改：现有现货与 `papi` 手动命令、划转、理财申购、自动调杠杆
不改但有风险：文档中的 0.4% 费率和 2% 冲击是截图例子，不是交易所当前档位。实现时必须以 `leverageBracket` 为准，否则闸门会偏松
迁移/刷数专项：不适用
