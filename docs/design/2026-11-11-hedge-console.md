# 对冲操作台：页面 + SQLite

**Date**: 2026-11-11
**Author**: agent
**Status**: Approved（2026-11-11：只做双向市价，不做单边挂单）
**Depends on**: `docs/design/2026-11-10-btc-hedge-realize-solution.md`（下称「策略方案」）。策略规则以那份第二版为准，本文只补操作台、存储和进程。

---

## 1. Goal (一句话目标)

做一个本机网页。执行页按第一张截图下达建仓、平仓重开、清仓并查看进度。账户详情页按第二张截图查看净值、保证金率、分币种名义和多空两腿。任务、流水和账户快照存在 SQLite。下单由独立进程完成，关掉页面不影响正在跑的任务。

## 2. Out of Scope (明确不做的事)

- 不实现第一张截图左侧里和本策略无关的产品：IBKR、分发收益、入金、操作组、告警渠道。这些菜单照布局显示，点进去只说明本版不做。
- 账户详情要做。它对应侧栏「净值与账户」，布局按第二张截图：顶栏净值、保证金率、币种定价数、采集时间；页签为资产明细、合约持仓、委托与成本、保证金率。合约持仓按报价币种汇总，再按合约列出多空两腿。
- 不实现截图「建仓」里的盘口微观条件（价差 ≤ 1 tick、买卖盘深度、500 毫秒波动、中间价偏离）和「B 单边挂单」。建仓按策略方案 §5.1 用市价单把两边做到目标数量。B 在页面上可见但不可选，避免和策略方案的 A/B 搞混。
- 策略方案里的 `realize_mode` 仍是平仓重开的 A/B：默认 `rehedge_first`。它不出现在建仓表单上。
- 不存 API Key。账户只有 `.env` 里的这一把。下拉框在双向持仓校验通过后只有这一项。
- 不调用提现、理财申购、跨账户划转。同一统一账户内的 `POST /papi/v1/asset-collection` 仍按策略方案允许。
- 不改现有 `order`、`schedule` 命令的行为。
- 页面默认只监听 `127.0.0.1`。需要从别的机器打开时，用 `--host 0.0.0.0`。打开页面前要登录，账号在本地 `.env` 的 `HEDGE_ADMIN_USER` 和 `HEDGE_ADMIN_PASSWORD`，密码不进仓库。

## 3. Affected Files (影响面 with file:line)

- **Create**: `src/binance_trader/hedge/store.py` — SQLite 表和任务状态。
- **Create**: `src/binance_trader/hedge/math.py` — 纯计算：冲击闸门、买入金额、分批数量。不发网络请求。
- **Create**: `src/binance_trader/hedge/machine.py` — 建仓、平仓重开、清仓的状态推进。只返回下一步动作。
- **Create**: `src/binance_trader/hedge/exchange.py` — 在现有 `UmAPI` 之外补余额、归集、杠杆买单。平仓仍走 `UmAPI.new_order`，不带 `reduceOnly`。
- **Create**: `src/binance_trader/hedge/worker.py` — 轮询 `queued` / `running` 任务并执行。
- **Create**: `src/binance_trader/hedge/web.py` — 本机 HTTP。页面只读写 SQLite 和只读行情。
- **Create**: `src/binance_trader/hedge/static/index.html` — 执行页，布局按第一张截图。
- **Create**: `src/binance_trader/hedge/static/account.html` — 账户详情，布局按第二张截图。只读。
- **Modify**: `src/binance_trader/cli.py:26-86` — 增加 `hedge-web` 和 `hedge-worker` 两个子命令。不改已有子命令。
- **Test**: `tests/test_hedge_math.py`、`tests/test_hedge_store.py`、`tests/test_hedge_machine.py`。

## 4. Data Changes (数据结构变更)

库文件默认 `data/hedge.sqlite`。三张表：

`tasks`

| 列 | 含义 |
|---|---|
| id | 整数主键 |
| kind | `open` / `realize` / `flatten` |
| symbol | 如 `BTCUSDT` |
| slice_qty | 建仓每笔数量。平仓重开、清仓可空 |
| target_qty | 建仓每边目标数量 |
| realize_mode | `rehedge_first` 或 `bfusd_first`，仅 `realize` 使用 |
| live | 0 或 1。0 时工人只写决策，不发 `POST` |
| status | `queued` / `running` / `succeeded` / `failed` / `stopped` |
| params_json | 闸门参数：`shock_pct`、`kill_unimmr`、`max_bfusd_multiple`、`bfusd_shock_pct`、`max_naked_ms` |
| last_error | 失败原因，给页面 |
| created_at / updated_at | 文本时间 |

`task_events`

| 列 | 含义 |
|---|---|
| id | 整数主键 |
| task_id | 外键 |
| ts | 时间 |
| state | 策略状态，如 `HEDGED`、`NAKED` |
| decision | 本步动作 |
| detail_json | 价格、数量、uniMMR、订单号。不含密钥 |

`snapshots`

一行一个种类：`account`、`positions`、`book`、`orders`、`worker`。`payload_json` 加 `updated_at`。工人或页面的只读刷新写入，两个页面都只拿来展示。

`positions` 的结构跟第二张截图对齐：先按报价币种（USDT、USDC）汇总多头名义、空头名义、两腿合计、浮盈、浮亏、盈亏净额；再按合约列出多腿和空腿的数量、杠杆、开仓均价、相对标记价的涨跌幅、标记价、名义价值、未实现盈亏。数量相等的两腿标成「两腿已平」，净额为 0。这里的「平」是两腿数量相等，不是没有持仓。

状态只允许：`queued → running → succeeded|failed|stopped`。同一时刻最多一个 `running`。

## 5. Core Flow (主流程)

页面和工人分开。页面挂了，工人继续；工人没开，任务停在 `queued`，页面照样能看到。

```
浏览器 --HTTP--> hedge-web --读写--> SQLite <--轮询-- hedge-worker --签名请求--> papi / fapi
```

三种任务对应策略方案：

| 页面 | kind | 策略方案 | 工人做什么 |
|---|---|---|---|
| 建仓 | `open` | §5.1 | 按 `slice_qty` 市价开多、开空，直到两边都达到 `target_qty`。第二笔失败则平掉本轮第一笔 |
| 平仓重开 | `realize` | §5.2、§5.3 | 冲击闸门通过才平盈利腿；A 先重开再归集买 BFUSD；B 先买再重开。失败出口平掉剩余腿 |
| 清仓 | `flatten` | §5.4 | 先卖 BFUSD 补两腿浮亏，再平两腿 |

建仓表单字段与截图一致：账户、合约、单笔数量、目标仓位、执行模式。执行模式 A 固定为市价双边。高级参数放平仓重开用的闸门，建仓不读这些闸门。

「预检」把任务写成 `live=0` 并立即由页面调用同一套 `machine` 算一步，不发单，结果进 `task_events`。「开始执行」只有勾上「实盘」才写 `live=1`。截图没有这个勾选；统一账户没有测试下单接口（`um.py:120-123`），所以必须单独勾。没勾时「开始执行」与「预检」相同。「加入队列」只插入 `queued`。

平仓不带 `reduceOnly`：平多用 `SELL` + `LONG`，平空用 `BUY` + `SHORT`。BFUSD 用 `MARKET` + `quoteOrderQty` + `sideEffectType=NO_SIDE_EFFECT`，小于 5 USDT 跳过。

账户详情不下达任务。四个页签都是读接口：

| 页签 | 数据 |
|---|---|
| 资产明细 | `GET /papi/v1/balance`。列出余额不为 0 的资产，含 BFUSD |
| 合约持仓 | `GET /papi/v1/um/positionRisk` 加标记价。汇总和明细见上面的 `positions` |
| 委托与成本 | `GET /papi/v1/um/openOrders`，加上各腿的开仓名义（数量 × 开仓均价） |
| 保证金率 | `GET /papi/v1/account` 的 `uniMMR`、`accountEquity`、维持保证金。页面写明数值越大越安全，约 1.00 强平 |

顶栏不显示邮箱。截图里的邮箱是示例，本仓库的接口不返回邮箱。标题用本地名称，默认「统一账户」，旁边是 `accountStatus`。采集时间是最近一次成功读取的时间。合约筛选默认「全部合约」。页底保留截图那段说明：对冲时两腿各自占用维持保证金，净额为 0 并不表示没有风险；浮盈和浮亏按腿分开看。

## 6. Error Handling (异常处理)

| 条件 | 处理 | 页面上 |
|---|---|---|
| 不是双向持仓，或 `accountStatus` 不是 `NORMAL` | 不建任务 | 账户下拉为空，并写原因 |
| 目标数量不是单笔的整数倍，或数量小于交易所步长 | 拒绝插入 | 表单错误 |
| `live=0` | 不调用任何 `POST` | 事件写「未发送」 |
| 下单超时 | 先按客户订单号查单，不发第二张 | 事件写查单结果 |
| 业务错误 `-2010`、`-2019`、`-4061`、`-2022` | 不重试，任务 `failed` | `last_error` |
| 重开失败或裸露超过 `max_naked_ms` | 平掉剩余腿 | 状态 `failed` 或 `stopped`，事件写明还剩哪条腿 |
| 归集金额不足 | 按实际到账的 USDT 买，不借款 | 事件写实际金额 |
| 工人进程不在 | 任务留在 `queued` | 右侧「执行进程离线」 |

## 7. Approach Alternatives (备选方案与权衡)

**Option A（推荐）**: 标准库 `http.server` + `sqlite3`，静态单页，工人单独进程。不新增依赖。页面不能自己下单，关掉页面不影响工人。代价是没有框架的路由和模板。

**Option B**: 页面进程里直接下单。少一个进程，但和截图「关掉页面不影响执行」相反，页面一关单就停在裸露腿。

**Option C**: 照截图把盘口挂单条件也做进建仓。那是另一套执行策略，策略方案没有这套规则，也没有对应的失败出口。本版不做。

## 8. Open Questions (待定问题)

- [x] 确认建仓只做市价双边，截图上的「B 单边挂单」和盘口条件本版不做。这是本文和截图唯一的行为差异。

## 9. Implementation Plan (任务拆解)

- [ ] 写 `tests/test_hedge_math.py`，先失败再实现 `math.py`。
- [ ] 写 `tests/test_hedge_store.py`：状态迁移、同一时刻只有一个 `running`、事件按 `task_id` 查。
- [ ] 写 `tests/test_hedge_machine.py`：用假交易所走通建仓、A 分支、清仓、`live=0` 不产生 POST。
- [ ] 实现 `exchange.py`、`worker.py`。
- [ ] 实现 `web.py` 和 `static/index.html`。
- [ ] `cli.py` 增加两个子命令。
- [ ] 浏览器点预检、加入队列、看右侧三块；不勾实盘，确认没有任何 `POST`。

## 10. Verification Plan (验证方案)

- 单测覆盖闸门数字、买入金额、状态机和 SQLite 约束。
- 页面：打开执行页，三个标签都能切；预检写出一条 `live=0` 的事件；队列页和历史页读到同一条任务；未实现的侧栏点进去有说明。
- 账户详情：顶栏有净值、uniMMR 和采集时间；合约持仓能按报价币种汇总，数量相等的两腿显示「两腿已平」；其余三个页签能打开且不发 `POST`。
- 不在验证里勾实盘，不对真实账户下单。

## 11. Rollout / Rollback (上线与回滚)

- 启动：先 `hedge-web`，确认预检；需要实盘时再开 `hedge-worker`。
- 回滚：停掉两个进程。`queued` 任务不会自己执行。已成交的单不能撤销。
- 实盘开关默认关闭。库文件在 `data/`，不进 git。

## 12. HA / Ops Considerations (高可用与运维)

单机、单账户、单工人。工人用客户订单号和「下单前再读持仓」避免重复下单。重启后不信任内存，从 SQLite 的 `running` 任务和交易所持仓继续。列表接口都带 `LIMIT`。

### 系统约束三问

1. **版本可用性**：只用已经接通的 `papi` v1、`fapi` v1，以及 Python 3.9 标准库的 `sqlite3`、`http.server`。不新增第三方包。
2. **多站点 / 配置同步**：一台机器、一个 `.env`、一个 `data/hedge.sqlite`。没有跨站点同步。
3. **吞吐容量 / 全表扫描**：任务列表和事件都按状态或 `task_id` 查询并带 `LIMIT`。不扫全市场。一轮任务最多几笔单。

---

## 影响面

最坏影响：🟡 现有 `order` 和 `schedule` 命令不改。新工人只有在任务 `live=1` 时才会发送真实 `POST`；默认是 0。误勾实盘会按任务数量下市价单。
必须一起改：无
明确不改：`src/binance_trader/um.py` 的下单校验、`spot.py`、`scheduler.py`、提现和理财申购
不改但有风险：截图里的盘口条件和单边挂单本版不做，页面上 B 不可选。若以后要做，另写设计
迁移/刷数专项：不适用
