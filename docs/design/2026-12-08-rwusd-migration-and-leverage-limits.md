# 生息资产切换 RWUSD 与主子账号杠杆上限实测结论

**Date**: 2026-12-08
**Status**: Verified & Deployed
**Depends on**: `docs/design/2026-11-10-btc-hedge-realize-solution.md`、`docs/design/2026-11-12-hedge-console-accounts.md`

---

## 1. 背景与结论摘要

在新加坡线上环境（白名单出口 IP `43.156.206.235`）对统一账户（Portfolio Margin `PM_2`）的计息机制、`BFUSD → RWUSD` 替换可行性以及主子账号 100 倍杠杆权限进行了接口实测与上线验证，核心结论如下：

1. **计息与零负债验证通过**：统一账户内多空等量对冲持仓的资金费正负完全抵消（净额为 `0`）；合约未实现亏损不扣减全仓杠杆钱包现金、不产生负余额或借币利息（`crossMarginInterest = 0`、`negativeBalance = 0`），生息资产按全额持仓正常发放每日收益至现货钱包。
2. **默认生息资产已由 `BFUSD` 切换为 `RWUSD`**：`RWUSDUSDT` 与 `BFUSDUSDT` 同样支持统一账户全仓杠杆市价买卖（`POST /papi/v1/margin/order`），抵押率一致（`0.9990`），且 **`RWUSDUSDT` 免交易手续费（`0%`）**、实测年化收益率（稳定 `3.70%`）显著高于 `BFUSD`（近期已降至 `1.00%`）。
3. **100 倍杠杆仅主账号可用（`2026-12-09 17:45` 北京时间解封），子账号最高限 5 倍**：
   - 主账号（`master`）合约开户满 30 天后即可解除新户 `20x` 限制，精确解封时间为 **`2026-12-09 09:45 (UTC)`（北京时间 `2026-12-09 17:45`）**，届时可调至 `100x`。
   - 普通等级（`feeTier: 0` / VIP 0）名下的全部子账号（`sub1`～`sub4`）受币安 `-4421` 规则硬性限制，**合约杠杆最高仅允许 `5x`**，无法开启 `100x`。

---

## 2. 账户计息与费用实测核查

通过统一账户与现货接口交叉核验：

| 检查项 | 核验接口 | 实测结果 |
| :--- | :--- | :--- |
| **正向生息发放** | `GET /sapi/v1/bfusd/history/rewardsHistory`<br>`GET /sapi/v1/asset/assetDividend`<br>`GET /api/v3/account` | 按每日随机快照最低持仓计息，每日收益自动发放至 **现货钱包（Spot）** |
| **统一账户负余额利息** | `GET /papi/v1/portfolio/interest-history`<br>`GET /sapi/v1/portfolio/interest-history` | `0` 条记录；未实现浮亏不影响钱包正余额，不触发负余额罚息 |
| **全仓杠杆借币利息** | `GET /papi/v1/margin/marginInterestHistory`<br>`GET /papi/v1/balance` | `0` 条记录；下单强制 `sideEffectType=NO_SIDE_EFFECT`，`crossMarginBorrowed = 0`、`crossMarginInterest = 0` |
| **永续合约资金费** | `GET /papi/v1/um/income` | 多空两腿数量相等时，每 8 小时结算的一正一负 `FUNDING_FEE` 金额精确相等，净支出为 `0` |

---

## 3. `BFUSD` 与 `RWUSD` 线上参数对比与代码改造

### 3.1 交易所接口实测对比

| 维度 | `BFUSD` | `RWUSD` | 结论 |
| :--- | :--- | :--- | :--- |
| **全仓杠杆交易对** | `BFUSDUSDT`（`isMarginTrade: true`） | `RWUSDUSDT`（`isMarginTrade: true`） | 均直接走 `POST /papi/v1/margin/order`，无需转出现货申购 |
| **统一账户抵押率** | v1: `0.9990`<br>v2: `1000 万` 内 `1.0000` | v1: `0.9990`<br>v2: `300 万` 内 `1.0000` | 对 `accountEquity` 与 `uniMMR` 贡献一致 |
| **数量步长与最小名义** | `stepSize = 1.0`，`minNotional = 5 USDT` | `stepSize = 1.0`，`minNotional = 5 USDT` | 整数份取整与 `< 5 USDT` 跳过规则完全一致 |
| **交易手续费 (`tradeFee`)** | Maker `0.1%` / Taker `0.1%` | **Maker `0%` / Taker `0%`** | `RWUSDUSDT` 买卖零手续费损耗 |
| **近期年化收益率 (`rateHistory`)** | `1.00%` ～ `3.46%`（最新 `1.00%`） | **稳定 `3.70%`** | `RWUSD` 收益率更高且稳定 |

### 3.2 代码与配置改造

- **新增 `earn_asset` 设置项**（`store.py`、`web.py`、`static/settings.html`）：默认值为 `RWUSD`，支持在操作台「设置与告警 → 参数与风控」中切换 `RWUSD` / `BFUSD`。
- **平仓重开、清仓与一键全平兼容**（`machine.py`、`halt.py`、`exchange.py`）：
  - 平仓重开（`realize`）按当前配置的 `earn_asset` 读取抵押率并买入对应交易对（默认 `RWUSDUSDT`）。
  - 清仓（`flatten`）与一键全平（`halt`）补负余额时，优先卖出当前配置的 `earn_asset`；若仍有缺口且账户持有另一生息资产（如残余 `BFUSD`），自动回退继续卖出补足。
- **稳定币定价与划转风控识别**（`math.py`、`transfer.py`）：`_STABLE` 白名单加入 `RWUSD`。
- **分批换仓机制说明**：统一账户下调用 `POST /papi/v1/margin/order` 买入生息资产时，单笔 `quoteOrderQty` 不能超过当前 `totalAvailableBalance`（`accountEquity - accountInitialMargin`）。当待买金额大于单笔 `totalAvailableBalance` 时，按 `<= totalAvailableBalance` 分批市价买入即可——每笔成交后新购入的 `RWUSD` 按抵押率即时计入 `accountEquity`，`totalAvailableBalance` 随即恢复，直至钱包可用 `USDT` 换完。

---

## 4. 主子账号 100 倍杠杆权限实测结论

在无持仓交易对（`BTCUSDT`）上对 `master` 及 `sub1`～`sub4` 实测 `GET /papi/v1/um/leverageBracket`、`GET /papi/v1/um/accountConfig` 与 `POST /papi/v1/um/leverage`：

| 账号 | 角色 / 费率等级 | 第一档理论上限 (`leverageBracket`) | 当前实际可用上限 | 能否调至 100 倍及原因 |
| :--- | :--- | :--- | :--- | :--- |
| **`master`** | 主账号（`feeTier: 0`） | `150x`（名义上限 `300,000 USDT`） | `2026-12-09 09:45 UTC` 前为 **`20x`**；之后可调至 **`100x`～`125x`** | **可以。** 此前受 `-4300` 新开合约满 30 天前限 `20x` 保护，**北京时间 `2026-12-09 17:45` 起自动解除**。 |
| **`sub1`～`sub4`** | 子账号（`feeTier: 0`） | `150x`（档位表静态值） | **`5x`** | **不可以。** 同时受两项限制：<br>1. `-4300`：新户 30 天保护期至 `2026-12-13 06:24 UTC`（北京时间 `14:24`）；<br>2. **`-4421 Subaccounts are restricted from using leverage greater than 5x.`**：币安对普通用户（VIP 0）名下子账号强制限制最高 **5 倍杠杆**。除非主账号升级至符合条件的 VIP / 机构等级，否则满 30 天后仍受 `5x` 上限约束。 |

### 已有持仓调高杠杆的影响说明

`master` 解封后，在**不平仓**的情况下直接将已有对冲持仓（如 `ETHUSDT`）从 `20x` 调高至 `100x`：
- **强平风险不变**：统一账户维持保证金（`accountMaintMargin`）与 `uniMMR` 仅取决于仓位名义价值与 `leverageBracket` 档位维持保证金率（`0.4%`），不受杠杆倍数影响。
- **释放可用保证金**：初始保证金占用（`accountInitialMargin = 两腿名义价值 ÷ 杠杆`）降至原来的 `1/5`，释放出的差额直接进入 `totalAvailableBalance`，有利于后续单次平仓重开一次性买入更高额度的 `RWUSD`。

---

## 5. 运维与安全备忘

- **IP 白名单**：所有主子账号 API Key 均绑定新加坡服务器公网 IP `43.156.206.235`；在非白名单本机直接调用私有接口会返回 `-2015 Invalid API-key, IP, or permissions for action`。
- **API Key 权限规范**：主账号 Key 需开启「读取、现货与杠杆交易、统一账户交易、万向划转」并**建议关闭提现权限**（`enableWithdrawals: false`）；子账号 Key 仅需「读取、现货与杠杆交易、统一账户交易」。
