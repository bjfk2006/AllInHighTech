# 对冲操作台第二版：主子账号、实时行情、一键全平

**Date**: 2026-11-12
**Author**: agent
**Status**: Approved（2026-11-12：±1 指每边数量 1；子账号是统一账户；不自动全平，改为页面变色加飞书告警）
**Depends on**: `docs/design/2026-11-10-btc-hedge-realize-solution.md`（策略方案），`docs/design/2026-11-11-hedge-console.md`（第一版操作台）。策略规则和第一版的任务表、工人进程不变，本文只写新增部分。

---

## 1. Goal (一句话目标)

在操作台上用真实账号验证五件事：主账号和子账号之间划款；在子账号上开双向合约；合约页面按可配置间隔刷新最新价格；单腿盈利平仓、浮盈买 BFUSD、立即重开；一键全平。

## 2. Out of Scope (明确不做的事)

- 不提现，不调用任何 `withdraw` 接口。API Key 的提现权限应保持关闭。
- 不划款到本主账号以外的账户。划款只在同一主账号和它名下的子账号之间。
- 不建子账号、不在页面上创建或修改 API Key。子账号的 Key 在币安网页上建好，写进服务器 `.env`。
- 不做理财申购和赎回。BFUSD 仍按策略方案在统一账户里用杠杆现货市价买卖。
- 不做截图里的盘口挂单条件和单边挂单。建仓仍是市价双边。
- 不做 IBKR、分发收益。告警只发飞书群机器人，不做短信、邮件、推送。
- 不自动全平。风险只告警和变色，平不平由人决定。
- 不做多人账号和权限分级。只有一个管理员 `fukai`。

## 3. 现在的限制（先说清楚）

| 限制 | 来源 | 对本版的影响 |
|---|---|---|
| 主账号统一账户最近测得净值约 1.70 USDT | 2026-11-09 实测 | 开不了 1 BTC。BTCUSDT 最小名义约 100 USDT，最少要先划入几十到上百 USDT，再用 0.002 BTC 一类的小数量验证 |
| 统一账户只能经全仓杠杆钱包转入转出 | 币安统一账户 FAQ | 主账号现货 → 子账号划款时，目标填子账号的 `MARGIN`。合约钱包不能直接收款，也不能直接转出 |
| 子账号的单只能用子账号自己的 Key 下 | 币安子账号规则 | 每个子账号在 `.env` 里要有一组 Key，并加白名单 IP 43.156.206.235 |
| 主账号 Key 要开「允许万向划转」 | `universalTransfer` 文档 | 目前 Key 是否开了这项未知，开之前划款会返回权限错误 |
| 本机 IP 不在白名单 | `-2015` | 所有实盘验证只能在新加坡测试机上做 |
| 页面已经对公网开放，且是明文 HTTP | 2026-11-12 改为 `0.0.0.0` | 本版会加入划款和一键全平。被人登录就能动钱，见 §8 |
| 普通用户（VIP 0）子账号合约限 5 倍杠杆 | 2026-12-08 实测 `-4421` | `100x` 只能在满 30 天解封后的主账号上开，子账号最高 `5x`；默认生息币已切换为 `RWUSD`，详见 `docs/design/2026-12-08-rwusd-migration-and-leverage-limits.md` |

## 4. 功能设计

### 4.1 账户管理（新增，是其余功能的前提）

- 服务器 `.env` 里配置多个账户，每个账户一个别名：

  ```
  HEDGE_ACCOUNTS=master,sub1
  HEDGE_ACCOUNT_MASTER_ROLE=master
  HEDGE_ACCOUNT_MASTER_KEY=...        # 现有 BINANCE_API_KEY 也认作 master
  HEDGE_ACCOUNT_MASTER_SECRET=...
  HEDGE_ACCOUNT_SUB1_ROLE=sub
  HEDGE_ACCOUNT_SUB1_EMAIL=xxx@...
  HEDGE_ACCOUNT_SUB1_KEY=...
  HEDGE_ACCOUNT_SUB1_SECRET=...
  ```

- Key 只在 `.env`，SQLite 和页面只看到别名、邮箱、角色。
- 账户页启动时对每个账户做一次「体检」，结果写快照：
  - `GET /sapi/v1/account/apiRestrictions`：读、交易、统一账户、划转、提现五项权限，以及是否限 IP。提现权限开着就在页面标红。
  - `GET /papi/v1/account`：是否统一账户、`accountStatus`、`uniMMR`。
  - `GET /papi/v1/um/positionSide/dual`：是否双向持仓。
  - 主账号额外调 `GET /sapi/v1/sub-account/list`，核对 `.env` 里的子账号邮箱确实在名下。
- 执行页、合约页、划款页的「账户」下拉都来自这里。体检没过的账户不可选，并写原因。

### 4.2 主子账号划款（需求 1）

接口：主账号 Key 调用 `POST /sapi/v1/sub-account/universalTransfer`。

| 方向 | fromEmail | toEmail | fromAccountType | toAccountType |
|---|---|---|---|---|
| 主 → 子 | 不填（主账号） | 子账号邮箱 | `SPOT`，或统一账户时 `MARGIN` | `MARGIN`（子账号是统一账户）或 `SPOT` |
| 子 → 主 | 子账号邮箱 | 不填（主账号） | `MARGIN` 或 `SPOT` | `SPOT` 或 `MARGIN` |

- 页面：「资金划转」页。选方向、币种（默认 USDT）、金额、源钱包、目标钱包。旁边显示两边该钱包的可用余额。
- 金额不能超过源钱包可用余额。子账号转出时，可用余额取统一账户的 `crossMarginFree`，避免把保证金转空。转出后预估的 `uniMMR` 低于闸门值（默认 3）就拒绝。
- 每笔划款带 `clientTranId`（`ht{任务号}`）。超时或报错时，先用 `GET /sapi/v1/sub-account/universalTransfer?clientTranId=` 查有没有成功，不重发。
- 划款是任务 `kind=transfer`，同样走工人、同样需要勾「实盘」。不勾时只做校验，写「未发送」。
- 如果合约钱包里有钱、杠杆钱包没钱，页面提示先「归集」：`POST /papi/v1/asset-collection`，这个已经实现。
- 「划款记录」列表：本地任务加上币安返回的历史，最近 30 天。

### 4.3 子账号开双向合约（需求 2）

- 执行页的「账户」下拉可以选子账号。工人按任务里的账户别名取对应的 Key。
- 开仓前置检查，任何一项不过都不开：
  1. 子账号是统一账户，`accountStatus=NORMAL`。
  2. 双向持仓。不是双向且该账户没有持仓、没有挂单时，页面给一个「切换为双向持仓」按钮，调 `POST /papi/v1/um/positionSide/dual`（`dualSidePosition=true`）。有持仓时币安不允许切换，按钮置灰。
  3. 杠杆：表单里有「杠杆」，默认 100 倍，上限默认 125，都可在设置里改。开仓前调 `POST /papi/v1/um/leverage`。
  4. 保证金估算：取「两腿名义 ÷ 杠杆」和「两腿维持保证金 × 危险线 uniMMR」里较大的那个。不够就拒绝，并写出需要再划入多少 USDT。
- **每边数量默认 0.001**（BTC 最小张数），用来在小资金上验证。表单的单笔数量、目标数量、杠杆都能改，默认值存在 SQLite 的设置里。数量改成 1 就是多 1、空 1，名义约 7 万 USDT，保证金不够会被拒掉。
- 下单仍是第一版的规则：按单笔数量先开多再开空。第二腿失败就平掉本轮第一腿。不带 `reduceOnly`。

### 4.4 合约页面与价格刷新（需求 3）

新页面「合约」，侧栏放在「BN-多空双开」下面。

- 顶部：账户、合约、刷新间隔（秒，默认 5，范围 1–60）、最近刷新时间、暂停按钮。
- 行情卡片：最新成交价、标记价、指数价、资金费率和下次结算时间、24 小时涨跌、买一卖一和价差。数据来自公开接口：`GET /fapi/v1/premiumIndex`、`GET /fapi/v1/ticker/bookTicker`、`GET /fapi/v1/ticker/24hr`。
- 持仓卡片：所选账户这个合约的多腿、空腿，以及开仓价、标记价、未实现盈亏、强平价、两腿净额、`uniMMR`。来自签名接口 `GET /papi/v1/um/positionRisk` 和 `GET /papi/v1/account`。
- 平仓重开提示：盈利腿相对开仓价涨跌了百分之几，离 `min_move_pct` 还差多少，冲击闸门现在能不能过。只提示，不自动下单。
- 刷新方式：浏览器每 N 秒请求一次 `GET /api/market?account=&symbol=`。服务端缓存公开行情 1 秒，签名数据按 N 秒缓存。多个浏览器窗口同时打开也只打一份请求到币安。间隔保存在 `settings` 表里，下次打开沿用。
- 不用 WebSocket。标准库没有 WebSocket 客户端。5 秒刷新用轮询足够，请求权重远低于限额。

### 4.5 单腿平仓、浮盈买 BFUSD、重开，压短裸露时间（需求 4）

规则不变，以策略方案 §5.2、§5.3 为准。本版只改执行顺序和计时，让裸露时间最短：

1. **预先算好**：闸门、买入金额、重开数量、客户订单号，在发平仓单之前全部算完。平仓之后不再读余额或费率。
2. **平仓和重开连着发**：平盈利腿用 `MARKET` 且 `newOrderRespType=RESULT`，返回即带成交。确认成交后立即发重开单，中间不做任何其他请求。归集和买 BFUSD 放在重开成交之后，即默认的 A 顺序 `rehedge_first`。
3. **连接复用**：工人对币安保持长连接，省掉第二单的 TCP 和 TLS 握手。从新加坡到币安，一次往返大约几十毫秒，所以裸露时间的目标是 300 毫秒以内。
4. **不能并发发**：重开单和平仓单不能同时发。双向持仓下同一方向的仓位按均价合并，如果重开单先成交，再平仓只实现一半利润。
5. **计时和止损**：事件里记录平仓成交时间、重开成交时间和两者的差值（裸露毫秒）。超过 `max_naked_ms`（默认 3000）时，按第一版规则平掉剩余腿。平仓和重开之间不再读价格，因为多一次查询就多一次往返的裸露时间。只按 `max_naked_ms` 判断，取代第一版的 `abort_move_pct`。
6. B 顺序 `bfusd_first` 保留，但页面写明它的裸露时间更长：中间多了归集和买入两个请求。

**备选，不在本版**：先在另一个合约（例如 BTCUSDC）开新腿，再平 BTCUSDT 的盈利腿，就完全没有裸露时间，只承担两个合约的价差风险。这是另一套持仓结构，以后另写设计。

验证时 `min_move_pct` 默认 20% 等不到。页面允许在单次任务里把它临时调小，例如 0.1%，事件里会写明这是测试参数。

### 4.6 一键全平（需求 5）

页面顶栏常驻一个红色「一键全平」按钮，每个页面都有。

- 点击后弹窗：选账户（默认当前账户，可选全部）、是否同时卖 BFUSD 补亏损。再输入一次登录密码确认。
- 执行顺序：
  1. 在 SQLite `settings` 里写 `halt=1`。工人在每次发单前都检查这个标志；看到 `halt=1` 就停止当前任务，标为 `stopped`，不再发任何新单。
  2. 撤掉所选账户的所有合约挂单：`DELETE /papi/v1/um/allOpenOrders`。
  3. 按持仓逐条市价平：多腿 `SELL`+`LONG`，空腿 `BUY`+`SHORT`，数量取交易所实时持仓。
  4. 勾了「卖 BFUSD」时，平完之后按策略方案 §5.4 卖出 BFUSD，金额够补负余额即可。
  5. 再读一次持仓，仍有残留就重试一次；还有就在页面标红，写出剩下哪些仓位。
- 一键全平由网页进程直接执行，不进队列。这样工人进程挂了也能平。为防止和工人同时下单，工人在发单前也会检查 `halt`。
- `halt=1` 之后，所有新任务都拒绝。要在页面上手动点「恢复交易」才清零。
- 每一步都写审计记录（§4.7）。

### 4.7 参考成熟平台，补充的基础能力

按重要性排序。前 4 项本版一起做，后面的是可选。

| # | 能力 | 为什么要 | 做法 |
|---|---|---|---|
| 1 | 风险告警（不自动平仓） | 人不在页面前时，一个方向暴涨也会爆仓 | 见下面「风险告警」 |
| 2 | 下单审计 | 出问题时要知道谁在什么时候发了什么 | 新表 `audit`，记录每一次签名的 POST 和 DELETE：时间、账户、接口、参数（不含签名）、返回码、订单号 |
| 3 | 二次确认 | 防误操作 | 实盘任务、划款、切换持仓模式、一键全平都要弹窗确认。划款和一键全平还要再输一次密码 |
| 4 | 风控上限 | 防止输错数量 | 每个账户设单笔最大数量、最大名义、最大杠杆，超过就拒绝。默认值保守，页面可改 |
| 5 | 成交和资金费记录 | 核算真实收益 | 合约页加页签：`GET /papi/v1/um/userTrades` 和 `GET /papi/v1/um/income`，按合约和时间筛选 |
| 6 | 订单查询和撤单 | 市价单之外的残留挂单 | 列出挂单，单笔撤单 |

**风险告警**

- 工人每个刷新周期读各账户的 `uniMMR`，分三档：正常（≥ `warn_unimmr`，默认 3）、警告（< 3）、危险（< `danger_unimmr`，默认 1.5）。两个阈值在设置页可改。
- 页面：警告时顶栏和该账户的数字变成橙底深色粗体，危险时变成红底白字粗体并闪烁。所有页面的顶栏都显示最差那个账户的状态，点进去直接到合约页。
- 飞书：服务器 `.env` 配 `HEDGE_FEISHU_WEBHOOK`（群机器人地址），开了签名校验时再配 `HEDGE_FEISHU_SECRET`。进入警告、进入危险、恢复正常各发一条。同一账户同一档位 10 分钟内只发一次。
- 另外也发飞书：任务失败、裸露超时被平掉剩余腿、执行了一键全平、划款成功或失败、执行进程离线超过 1 分钟。
- 告警记录写在 `alerts` 表里，页面可查。webhook 地址不进 SQLite、不进日志。
- 不自动平仓。

## 5. Affected Files (影响面 with file:line)

- **Create** `src/binance_trader/hedge/accounts.py`：读取 `.env` 里的多账户配置，为每个别名构造 `UmAPI` 和现货客户端。
- **Create** `src/binance_trader/hedge/transfer.py`：划款的校验、发送、查单。
- **Create** `src/binance_trader/hedge/market.py`：公开行情和签名数据的缓存。
- **Create** `src/binance_trader/hedge/halt.py`：一键全平，网页和工人共用。
- **Create** `src/binance_trader/hedge/alerts.py`：风险分档、去重、飞书发送。
- **Create** `src/binance_trader/hedge/static/market.html`、`market.js`、`transfer.html`、`transfer.js`、`settings.html`。
- **Modify** `src/binance_trader/hedge/exchange.py`：构造时接受账户别名；新增 `set_dual`、`set_leverage`、`cancel_all`、`api_restrictions`、`sub_accounts`、`universal_transfer`、`query_transfer`。`place_um` 加 `newOrderRespType=RESULT`，复用连接。
- **Modify** `src/binance_trader/hedge/machine.py`：任务带账户别名；平仓重开改成 §4.5 的预计算和计时；每次发单前检查 `halt`。
- **Modify** `src/binance_trader/hedge/store.py`：新增表，`tasks` 加列（见 §6）。
- **Modify** `src/binance_trader/hedge/worker.py`：按账户取 Key；风险轮询和告警。
- **Modify** `src/binance_trader/hedge/web.py`：新路由和 CSRF 校验。
- **Modify** `src/binance_trader/hedge/static/index.html`、`execute.js`、`account.html`、`account.js`：账户下拉、顶栏一键全平。
- **Modify** `src/binance_trader/client.py`：用长连接发请求（`http.client` 保持连接），其余行为不变。
- **Test**：`tests/test_hedge_transfer.py`、`tests/test_hedge_halt.py`、`tests/test_hedge_accounts.py`，扩展 `test_hedge_machine.py`。

## 6. Data Changes (数据结构变更)

只新增表和列，不改已有列的含义。旧库启动时自动 `ALTER TABLE ... ADD COLUMN`，旧任务的账户记为 `master`。

- `tasks` 加 `account TEXT NOT NULL DEFAULT 'master'`；`kind` 增加 `transfer`。
- 新表 `transfers`：`task_id`、`direction`、`from_email`、`to_email`、`from_type`、`to_type`、`asset`、`amount`、`client_tran_id`、`tran_id`、`status`。
- 新表 `settings`（键值）：`refresh_seconds=5`、`default_target_qty=0.001`、`default_slice_qty=0.001`、`default_leverage=100`、`max_leverage=125`、`halt=0`、`warn_unimmr=3`、`danger_unimmr=1.5`，以及每个账户的风控上限。
- 新表 `alerts`：`ts`、`account`、`level`、`kind`、`message`、`sent`（飞书是否发送成功）。
- 新表 `audit`：`ts`、`account`、`method`、`path`、`params_json`（不含 `signature`）、`http_status`、`code`、`order_id`。
- `snapshots` 的键改成「种类:账户」，例如 `account:sub1`。

## 7. Approach Alternatives (备选方案与权衡)

**一键全平由谁执行**

- **A（推荐）网页进程直接执行，工人检查 `halt`**：工人挂了也能平。代价是两个进程都可能下单，所以要靠 `halt` 标志和「发单前再读持仓」防重复。
- B 只写高优先级任务，交给工人：只有一个进程下单，逻辑简单。但工人挂了就平不了，违背「避免风险」。

**价格刷新**

- **A（推荐）浏览器轮询 + 服务端缓存**：不加依赖，间隔可配，多个窗口共用一份请求。
- B 服务端订阅币安 WebSocket，再推给浏览器：延迟最低，但要引入第三方 WebSocket 库并处理断线重连。5 秒刷新用不着。

**压短裸露时间**

- **A（推荐）同合约，先平后开，预计算 + 长连接**：结构不变，裸露时间约一次往返。
- B 跨合约先开后平：裸露时间为零，但持仓变成两个合约，有价差风险，清仓也要处理两个合约。本版不做，以后另写设计。

## 8. 安全（页面已对公网开放）

本版之后，页面能划款、能平仓。登录密码一旦泄露，别人就能把子账号的钱转回主账号，或者下单。他提不了现。

- 必须做：表单和接口加 CSRF 令牌；登录失败锁定已经有了；划款和一键全平要求再输一次密码；会话 Cookie 加 `Secure`（启用 HTTPS 后）。
- 强烈建议：给 43.156.206.235 的安全组只放行你自己的出口 IP；或者在前面放 Nginx 加 HTTPS。明文 HTTP 下，密码和会话在网络上可以被截获。
- Key 权限：主账号 Key 开「读、交易、统一账户、万向划转」，关「提现」。子账号 Key 只开「读、交易、统一账户」，不需要划转权限。两组 Key 都限 IP 43.156.206.235。

## 9. Open Questions (待定问题)

- [x] 「合约价格默认 ±1」原先指每边数量默认 1。验证时默认改为 0.001，页面和设置里都能改。
- [x] 子账号是统一账户，走 `papi`，划款钱包用 `MARGIN`。
- [x] 不自动全平。保证金率过低时页面变色并发飞书告警。
- [ ] 飞书群机器人的 webhook 地址由你在服务器 `.env` 里填写，不发到聊天里。没填时只在页面上告警。

## 10. Implementation Plan (任务拆解)

按依赖顺序。每一步先写测试，再写实现。

1. 多账户配置 `accounts.py` 和账户体检。页面账户下拉显示各账户的体检结果。
2. `audit` 表，并让所有签名的写请求都经过它。
3. `halt.py`：一键全平和 `halt` 标志；工人发单前检查。顶栏按钮。
4. 划款 `transfer.py` 和「资金划转」页。
5. 子账号建仓：切换双向持仓、设杠杆、风控上限、默认数量设置。
6. 合约页和行情缓存，刷新间隔可配。
7. 平仓重开的预计算、`RESULT` 回包、长连接、裸露计时。
8. 风险告警：页面变色和飞书。
9. CSRF 和二次确认。

## 11. Verification Plan (验证方案)

单测：多账户解析、划款金额和余额校验、`clientTranId` 超时查单不重发、`halt=1` 时工人不发单、一键全平的平仓方向和数量、裸露超时触发平剩余腿、CSRF 拒绝。

实盘验证，在新加坡测试机上按顺序做，每一步你确认后再做下一步：

1. 账户体检：两组 Key 的权限、统一账户、双向持仓。不发写请求。
2. 划款：主 → 子 10 USDT，再子 → 主 10 USDT。核对两边余额和划款记录。
3. 子账号：切换双向持仓，设杠杆，建仓 0.002 BTC 多空各一（名义约 150 USDT），需要先划入足够的 USDT。
4. 合约页：确认每 5 秒刷新一次，把间隔改成 2 秒后生效，刷新后仍保留。
5. 平仓重开：`min_move_pct` 临时设 0.1%，等一条腿盈利后执行。看事件里的裸露毫秒、BFUSD 买入金额、重开后的两腿数量。
6. 一键全平：确认两腿都平掉、挂单撤完、`halt=1` 后新任务被拒、点「恢复交易」后恢复。

这几步都会产生真实手续费，金额很小，但不是零。

## 12. Rollout / Rollback (上线与回滚)

- 新库字段向后兼容：旧任务的账户记为 `master`。
- 先部署、只做体检，不勾实盘；之后按 §11 的顺序逐步打开。
- 回滚：停掉 `hedge-web` 和 `hedge-worker`，换回上一版代码。新加的表留着不影响旧版本。已经成交的单和已经到账的划款不能撤销。

## 13. HA / Ops Considerations (高可用与运维)

### 系统约束三问

1. **版本可用性**：服务器 Python 3.12，本机 3.9。只用标准库，不新增依赖。用到的币安接口都在 `sapi` v1、`papi` v1、`fapi` v1 现有文档里。
2. **多站点 / 配置同步**：只有新加坡一台机器，`.env` 和 `data/hedge.sqlite` 都在那台机器上。本机只开发，不连实盘。
3. **吞吐容量 / 全表扫描**：两个账户、每 5 秒刷新一次，约每分钟 50 次请求，远低于币安限额。审计表按时间带 `LIMIT` 查询；表会一直增长，每月清理一次 90 天以前的记录。

---

## 影响面

最坏影响：🔴 划款和一键全平是不可撤销的真实资金操作。参数错了，钱会转到名下另一个账户，或者在不利价格平仓。不会转到名下以外的账户，也不能提现。
必须一起改：`exchange.py`、`machine.py`、`worker.py` 都要按账户取 Key；`tasks` 加 `account` 列；工人发单前检查 `halt`
明确不改：`um.py` 的下单校验、`spot.py`、`scheduler.py`、`order` 命令、提现、理财
不改但有风险：页面仍是明文 HTTP，对公网开放。本版加了 CSRF 和二次密码，但传输层没加密。建议上线划款前限制安全组来源 IP 或加 HTTPS
迁移/刷数专项：`tasks` 新增 `account` 列，默认 `master`。启动时自动加列，不改旧数据含义。验证方式：升级后旧任务在页面上显示账户为 master，计数和升级前一致
