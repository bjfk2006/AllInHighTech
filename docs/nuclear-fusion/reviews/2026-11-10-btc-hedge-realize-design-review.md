# Design Review Report — BTCUSDT 双向对冲兑现方案

**Date**: 2026-11-10
**Reviewer**: agent
**Target doc**: `docs/design/2026-11-10-btc-hedge-realize-solution.md`
**Doc status**: Draft

对照币安统一账户（Portfolio Margin）官方文档，以及 2026-11-10 对公开行情接口的实测。本机 IP 不在密钥白名单，`GET /sapi/v1/portfolio/collateralRate` 返回 `-2015`，抵押率数字本次没有读到。

---

## 1. Summary

对冲的开、平、重开可以做，统一账户入口和账户字段也是对的。方案按现在的文字不能直接实现：双向持仓平仓写了 `reduceOnly`，官方接口不接受；BFUSD 的高收益自 2025-08-13 起改走理财，日奖励进现货账户，和「不划转、不申购理财、只在统一账户里买 BFUSD」冲突。

## 2. Dimension Scorecard

| Dimension | Score (1–5 or N/A) | Key Notes |
|---|---|---|
| Architecture | 4 | 单进程、先算后下单，和每秒一轮、最多几笔单匹配。§3 |
| Constraint Compliance | 2 | 平仓参数违反双向持仓契约；BFUSD 获取方式违反 2025-08 之后的产品规则。§5.2、§5.3 |
| Change Impact / Blast Radius | 4 | 方案明确不改现有手动命令。策略自身的最坏情况写在 §10：裸露腿被强平 |
| Feasibility | 2 | 开仓、查仓、杠杆档、按客户订单号查单都有接口。平仓参数和 BFUSD 收益落点过不了 |
| Completeness | 3 | 缺可用 USDT 的钱包拆分、`sideEffectType`、`accountStatus`、5 USDT 最小名义 |
| Performance | 4 | 官方下单上限 1200 次/分钟，IP 权重 6000/分钟。本策略一轮几笔单。§1.5 |
| HA / Reliability | 3 | 单进程、重启以交易所持仓为准。进程死在 NAKED 时没有外部接管。§3.2、§9 |
| Stability | 3 | 裸露预算 3 秒和冲击闸门是对的。B 把买单算进同一窗口，官方撮合延迟没有预算 |
| Security | 4 | 不调用提现和跨账户划转。密钥只在 `.env`。§8 |
| Ops | 3 | 有 JSONL 和 stderr。没有独立告警。`live` 默认关闭。§9、§10 |

## 3. Risk Matrix

| ID | Risk | Impact | Probability | Tier | Cited Section |
|---|---|---|---|---|---|
| R1 | 按方案发送 `reduceOnly`，双向持仓下单被拒，兑现流程一次都走不完 | High | High | Critical | §5.2 |
| R2 | 把 BFUSD 日奖励当成统一账户里的可复利保证金。官方奖励进现货 | High | High | Critical | §5.3、§1.1 |
| R3 | 用 `totalAvailableBalance` 当 `quoteOrderQty`，USDT 实际在合约钱包，杠杆买单余额不足 | High | Medium | High | §5.3 |
| R4 | 裸露窗口内亏损腿被强平 | Critical | Low | High | §5.2、§10 |
| R5 | 截图 100 倍、权益 1000 的例子过不了 2% 冲击闸门，策略长期不成交 | Medium | High | High | §5、§10 |

R4 的概率低，是因为 §10 已经把 2% 冲击后 `uniMMR < 1.5` 的单挡在平仓之前。闸门被改松以后，这项会变成 Critical。

## 4. Findings

### Critical (blocks APPROVE)

- **C1** — §5.2 — 平盈利腿写成市价 `reduceOnly`。官方 `POST /papi/v1/um/order` 写明：双向持仓 `positionSide` 只能是 `LONG` 或 `SHORT`，`reduceOnly` 在双开模式下不接受。现有客户端已经按这条拒绝，见 `src/binance_trader/um.py:33-34`。**Fix direction**: 平多仓用 `side=SELL`、`positionSide=LONG`；平空仓用 `side=BUY`、`positionSide=SHORT`。请求里不要出现 `reduceOnly`。重开仍是同方向的开仓单。查单继续用 `GET /papi/v1/um/order`。

- **C2** — §5.3、§1.1 — 「只在统一账户里买 BFUSD，不申购理财、不划到现货，从而锁定高收益」和现行产品不一致。官方变更日志 2025-08-11：`POST /sapi/v1/portfolio/mint` 与 `redeem` 在 2025-08-13 迁移后废弃，统一账户要改走 Binance Earn。BFUSD 说明（2025-08-20 更新）写明日奖励记入现货账户。现货余额不计入统一账户抵押。方案禁止的划转，恰恰是把奖励带回保证金的那一步。**Fix direction**: 保留 A/B 时，把目标改成「买入仍在统一账户内的 BFUSD 余额」，并写明日奖励在现货、不自动提高 `uniMMR`。若目标是奖励也进保证金，就要单列一笔现货到统一账户的划转，不能再写成所有路径都不划转。废弃的 mint/redeem 不要用。

### Major

- **M1** — §5.3 — 买单金额取 `totalAvailableBalance`。该字段是美元可用余额，不是杠杆买单能花的 USDT。`GET /papi/v1/balance` 把 `umWalletBalance` 和 `crossMarginFree` 分开。已实现盈亏在 U 本位钱包时，`POST /papi/v1/margin/order` 仍可能余额不足。同一统一账户内的 `POST /papi/v1/asset-collection` 是把指定资产从合约钱包归集到杠杆钱包，不是划到现货或子账户。**Fix direction**: `quoteOrderQty` 以归集后的 USDT `crossMarginFree` 为准，并明确这笔归集允许还是不允许。归集仍受 §10 的冲击闸门约束。

- **M2** — §5.3 — 杠杆下单的 `sideEffectType` 没写。官方默认 `NO_SIDE_EFFECT`，余额不够就拒绝；`MARGIN_BUY` 会自动借款。**Fix direction**: 显式传 `NO_SIDE_EFFECT`。禁止 `MARGIN_BUY` 和 `AUTO_BORROW_REPAY`。

- **M3** — §6 — 2026-11-10 公开 `GET /api/v3/exchangeInfo?symbol=BFUSDUSDT`：状态 `TRADING`，`isMarginTradingAllowed=true`，`quoteOrderQtyMarketAllowed=true`，最小名义 5 USDT，限价数量步长 1。2026-09-03 下架的是逐仓 BFUSD/USDT，不是这条全仓/统一账户杠杆单。方案写「限价且必须立即成交」。**Fix direction**: 用 `MARKET` 加 `quoteOrderQty`。金额低于 5 USDT 就跳过。不要挂 GTC。

### Minor / Info

- **m1** — §5.2 — 官方标记价格、杠杆档、持仓、流水都在：`GET /fapi/v1/premiumIndex` 或现有行情、`GET /papi/v1/um/leverageBracket`、`GET /papi/v1/um/positionRisk`、`GET /papi/v1/um/income`。`GET /papi/v1/account` 含 `uniMMR`、`accountEquity`、`totalAvailableBalance`、`accountStatus`。基础地址 `https://papi.binance.com` 与方案一致。

- **m2** — §1.4 — 没有要求 `accountStatus == NORMAL`。官方状态还包括 `MARGIN_CALL`、`REDUCE_ONLY`、`FORCE_LIQUIDATION`。非 `NORMAL` 时不应开新对冲。

- **m3** — §2 Reference C、§11 — 资金费按名义价值乘费率，多头付、空头收（费率为正时）。两边数量相同、都按标记价格计名义时，净额接近 0。`GET /papi/v1/um/income?incomeType=FUNDING_FEE` 仍值得核对一次，方案把这项留作待定是对的。

- **m4** — §10 — 抵押率接口是 `GET /sapi/v1/portfolio/collateralRate`，现在调用需要 API Key。本次从本机读取被 `-2015` 拒绝，没有拿到 BFUSD 的当前抵押率。实现时用白名单 IP 读，买入前比较 BFUSD 与 USDT 的抵押率。官方组合保证金说明里的 open loss 规则会在两种资产抵押率不同时降低调整后权益，本地闸门不能只算价格冲击。

- **m5** — §10 的截图例子 — 100 倍、单腿名义约 4.8 万、再逆向 2%，闸门拒绝兑现。这是方案自己的结论，和官方「维持保证金随名义价值上升、多空分开相加」一致。接口做得到，这个参数组合下策略不会动。

## 5. Strengths (值得保留的设计)

- §5 的账：平掉盈利腿后权益仍约等于原权益，8000 浮盈不是可花现金。这和统一账户「权益含全部未实现盈亏、可用余额还要扣保证金」一致。
- §5.3 的 A/B 配置、买到 0 就跳过、B 不放宽 1.5 的 `uniMMR`。
- §10 把「2% 冲击后低于 1.5 就不拆对冲」放在下单之前。
- §1.1 排除提现、子账户划转和自动加杠杆。官方 `POST /papi/v1/um/leverage` 存在，方案不让策略去调它，这个边界应保留。

## 6. Verdict

**REVISE**

**Rationale**: 统一账户能开 BTCUSDT 双向、能按 `LONG`/`SHORT` 平掉一边并重开，也能查 `uniMMR` 和杠杆档。方案里的平仓参数会被接口拒绝。BFUSD 高收益的官方路径是理财，奖励进现货，不能在「零划转」的前提下当成统一账户里自动复利的现金。这两处改完之前不应进入实现。

### If REVISE — required changes before re-review

- [ ] §5.2 平仓改为 `side` + `positionSide`，删除 `reduceOnly`。
- [ ] §5.3 写明 BFUSD 日奖励进入现货，不自动提高统一账户权益；在「接受奖励留在现货」和「允许一笔现货划回」之间选一个。
- [ ] 买单改为 `MARKET` + `quoteOrderQty` + `sideEffectType=NO_SIDE_EFFECT`，金额取 USDT 可花余额，小于 5 USDT 跳过。
- [ ] 写明是否允许同一统一账户内的 `POST /papi/v1/asset-collection`。跨账户划转和理财申购维持禁止，除非上一条明确放开奖励划回。
- [ ] 开仓前要求 `accountStatus=NORMAL`，并读取抵押率后再做买入后的 `uniMMR` 估算。

### If REJECT — suggested alternative direction

- 未选用。对冲本身不需要换一条路线。

## 7. Open Questions for the Author

- 奖励留在现货，还是允许划回统一账户？这决定 B 分支还算不算「锁定到保证金里」。
- 同一账户内的合约钱包归集到杠杆钱包，算不算方案里禁止的划转？
- `q` 和杠杆上限仍未定。按 §10，100 倍和当前约 1.70 USDT 权益不会通过闸门。

---

## 影响面

最坏影响：🟢 本评审只新增报告，不改下单代码。已核对本次没有改 `src/` 和设计原文。若按未修订的 §5.2 去实现，消费方是这个账户的实盘进程，平仓请求会被交易所拒绝，策略停在对冲上，不会因此强平。
必须一起改：无
明确不改：`src/binance_trader`、`docs/design/2026-11-10-btc-hedge-realize-solution.md`
不改但有风险：设计原文仍写着 `reduceOnly` 和「统一账户内锁定 BFUSD 收益」。后续实现若照原文做，会在第一笔平仓或收益落点上失败。修订交给设计文档，不在本评审里改。
迁移/刷数专项：不适用
