let boot = null;
let tab = "positions";
let account = new URLSearchParams(location.search).get("account") || "";

document.querySelectorAll(".tabs button").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    tab = button.dataset.tab;
    paint();
  });
});

document.getElementById("account").addEventListener("change", (event) => { account = event.target.value; load(); });
load();

async function load() {
  boot = await getJSON("/api/bootstrap" + (account ? "?account=" + encodeURIComponent(account) : ""));
  account = boot.account;
  paint();
  try {
    const data = await api("/api/refresh", { account, symbol: "BTCUSDT" });
    if (data.bootstrap) {
      boot = data.bootstrap;
      paint();
    }
  } catch (error) {
    document.getElementById("panel").insertAdjacentHTML("afterbegin", `<p class="error">${esc(error.message)}</p>`);
  }
}

function paint() {
  paintTop(boot);
  accountOptions(document.getElementById("account"), boot.accounts, account);
  const info = payload("account") || {};
  const positions = payload("positions") || { contracts: [], quotes: [] };
  document.getElementById("account-title").textContent = info.name || account || "统一账户";
  document.getElementById("equity").textContent = money(info.equity);
  const ratio = document.getElementById("unimmr");
  ratio.textContent = text(info.uniMMR);
  ratio.className = riskClass(info.uniMMR, boot.settings);
  document.getElementById("priced").textContent = info.priced || "--";
  const collected = boot.snapshots && boot.snapshots.account && boot.snapshots.account.updated_at;
  document.getElementById("collected").textContent = collected || "--";
  const status = info.status ? ` <span class="status-ok">${esc(info.status)}</span>` : "";
  document.getElementById("account-title").insertAdjacentHTML("beforeend", status);
  document.getElementById("panel").innerHTML = render(info, positions, payload("orders") || { open: [], costs: [] });
}

function render(account, positions, orders) {
  if (tab === "assets") {
    const rows = account.assets || [];
    if (!rows.length) return `<p class="empty">没有余额不为 0 的资产</p>`;
    return table(["资产", "总额", "杠杆钱包可用", "U 本位钱包", "定价"], rows.map((row) =>
      [row.asset, row.total, row.cross_margin_free, row.um_wallet, row.priced ? "已定价" : "未定价"]));
  }
  if (tab === "orders") {
    const open = (orders.open || []).map((row) => [row.symbol, row.side, row.positionSide || "", row.type, row.origQty, row.price || "市价", row.status]);
    const costs = (orders.costs || []).map((row) => [row.symbol, row.side, row.qty, row.entry, row.cost]);
    return `<h2>当前委托</h2>${open.length ? table(["合约", "方向", "持仓方向", "类型", "数量", "价格", "状态"], open) : `<p class="empty">没有未成交委托</p>`}
      <h2>开仓成本</h2>${costs.length ? table(["合约", "方向", "数量", "开仓均价", "成本"], costs) : `<p class="empty">没有持仓成本</p>`}`;
  }
  if (tab === "margin") {
    return `<p>uniMMR <b>${text(account.uniMMR)}</b>，账户权益 ${money(account.equity)} USDT，维持保证金 ${money(account.maint)}。</p>
      <p class="note">数值越大越安全。大约 1.00 开始强平。多空两边的维持保证金分开相加，不会因为对冲而抵消。</p>`;
  }
  const quotes = positions.quotes || [];
  const contracts = positions.contracts || [];
  const quoteHtml = quotes.map((row) => `<div class="quote"><b>${row.quote}</b>
    <div><span>多头名义</span>${money(row.long_notional)}</div>
    <div><span>空头名义</span>${money(row.short_notional)}</div>
    <div><span>两腿合计</span>${money(row.gross)}</div>
    <div><span>浮盈</span><b class="up">${money(row.gain)}</b></div>
    <div><span>浮亏</span><b class="down">${money(row.loss)}</b></div>
    <div><span>盈亏净额</span>${money(row.net)}</div></div>`).join("");
  const head = `<p class="hint">${positions.balanced_count || 0} / ${positions.contract_count || 0} 个合约数量相等</p>`;
  if (!contracts.length) return `${head}<p class="empty">没有合约持仓</p>`;
  const body = contracts.map((contract) => {
    const cells = ["long", "short"].map((side) => {
      const leg = contract[side];
      if (!leg) return "";
      return `<div>${side === "long" ? "多" : "空"} ${leg.qty}<div class="hint">${leg.leverage ? leg.leverage + "x" : ""} 统一账户</div></div>`;
    }).join("");
    const prices = ["long", "short"].map((side) => {
      const leg = contract[side];
      if (!leg) return "";
      return `<div>${leg.entry} <span class="${tone(leg.change_pct)}">${leg.change_pct}%</span></div>`;
    }).join("");
    const pnls = ["long", "short"].map((side) => {
      const leg = contract[side];
      if (!leg) return "";
      return `<div class="${tone(leg.upnl)}">${money(leg.upnl)}</div>`;
    }).join("");
    return `<tr><td>${contract.symbol}</td><td>${cells}</td><td>${contract.balanced ? `<span class="badge">两腿已平</span>` : contract.net_qty}</td>
      <td>${prices}</td><td>${(contract.long || contract.short || {}).mark || ""}</td>
      <td>${(contract.long || {}).notional || ""}<div class="hint">${(contract.short || {}).notional || ""}</div></td><td>${pnls}</td></tr>`;
  }).join("");
  return `${quoteHtml}${head}<table><thead><tr><th>合约</th><th>多 / 空</th><th>净额</th><th>开仓均价 / 涨跌幅</th><th>标记价</th><th>名义价值</th><th>未实现盈亏</th></tr></thead><tbody>${body}</tbody></table>`;
}

function payload(kind) {
  const item = boot && boot.snapshots && boot.snapshots[kind];
  return item ? item.payload : null;
}
function tone(value) { return sign(value); }
