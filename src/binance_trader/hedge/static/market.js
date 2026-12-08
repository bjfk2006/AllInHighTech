const query = new URLSearchParams(location.search);
let account = query.get("account") || "";
let symbol = query.get("symbol") || "BTCUSDT";
let boot = null;
let timer = null;
let paused = false;
let seconds = 5;

document.getElementById("symbol").value = symbol;
document.getElementById("account").addEventListener("change", (event) => { account = event.target.value; tick(); });
document.getElementById("symbol").addEventListener("change", (event) => { symbol = event.target.value; tick(); });
document.getElementById("interval").addEventListener("change", saveInterval);
document.getElementById("pause").addEventListener("click", () => {
  paused = !paused;
  document.getElementById("pause").textContent = paused ? "继续刷新" : "暂停刷新";
  if (!paused) tick();
});
document.getElementById("realize-preview").addEventListener("click", () => realize(false));
document.getElementById("realize-live").addEventListener("click", () => realize(true));

start();

async function start() {
  boot = await getJSON("/api/bootstrap" + (account ? "?account=" + encodeURIComponent(account) : ""));
  account = boot.account;
  accountOptions(document.getElementById("account"), boot.accounts, account);
  paintTop(boot);
  const earnEl = document.getElementById("earn-name");
  if (earnEl && boot.settings) earnEl.textContent = boot.settings.earn_asset || "RWUSD";
  tick();
}

async function tick() {
  clearTimeout(timer);
  document.getElementById("symbol-title").textContent = symbol;
  try {
    const data = await getJSON(`/api/market?account=${encodeURIComponent(account)}&symbol=${encodeURIComponent(symbol)}`);
    seconds = Number(data.refresh_seconds) || 5;
    document.getElementById("interval").value = String(seconds);
    paint(data);
  } catch (error) {
    document.getElementById("ticker-error").textContent = error.message;
  }
  if (!paused) timer = setTimeout(tick, seconds * 1000);
}

function paint(data) {
  const ticker = data.ticker || {};
  document.getElementById("ticker-error").textContent = data.ticker_error || "";
  document.getElementById("last").textContent = price(ticker.last);
  const change = document.getElementById("change");
  change.textContent = ticker.change_pct === undefined ? "--" : `24h ${Number(ticker.change_pct).toFixed(2)}%`;
  change.className = sign(ticker.change_pct);
  document.getElementById("mark").textContent = price(ticker.mark);
  document.getElementById("index").textContent = price(ticker.index);
  document.getElementById("bidask").textContent = `${price(ticker.bid)} / ${price(ticker.ask)}`;
  document.getElementById("spread").textContent = price(ticker.spread);
  document.getElementById("funding").textContent = ticker.funding_rate === undefined ? "--" : (Number(ticker.funding_rate) * 100).toFixed(4) + "%";
  document.getElementById("next-funding").textContent = ticker.next_funding ? new Date(Number(ticker.next_funding)).toLocaleTimeString() : "--";
  document.getElementById("stamp").textContent = "更新于 " + new Date().toLocaleTimeString();

  document.getElementById("pos-account").textContent = account;
  document.getElementById("pos-error").textContent = data.position_error || "";
  const position = data.position || {};
  const uni = document.getElementById("pos-uni");
  uni.textContent = text(position.uniMMR);
  uni.className = riskClass(position.uniMMR, boot.settings);
  const levelText = { ok: "正常", warn: `低于警戒线 ${boot.settings.warn_unimmr}`, danger: `低于危险线 ${boot.settings.danger_unimmr}，考虑一键全平` };
  document.getElementById("pos-level").textContent = levelText[data.risk] || "--";
  document.getElementById("pos-equity").textContent = money(position.equity);
  document.getElementById("pos-net").textContent = text(position.net_qty);
  document.getElementById("pos-status").textContent = text(position.status);
  document.body.classList.toggle("risk-warn", data.risk === "warn");
  document.body.classList.toggle("risk-danger", data.risk === "danger");

  const hint = position.hint;
  document.getElementById("legs").innerHTML = ["long", "short"].map((side) => {
    const leg = position[side];
    const name = side === "long" ? "多头" : "空头";
    if (!leg) return `<div class="leg"><b>${name}</b><p class="empty">没有仓位</p></div>`;
    const role = hint ? (hint.winner === side.toUpperCase() ? "win" : "lose") : "";
    return `<div class="leg ${role}"><b>${name} ${text(leg.qty)}</b> <span class="hint">${text(leg.leverage)}x</span>
      <div>开仓价 ${price(leg.entry)}</div><div>标记价 ${price(leg.mark)}</div>
      <div>未实现盈亏 <b class="${sign(leg.upnl)}">${money(leg.upnl)}</b></div>
      <div class="hint">强平价 ${price(leg.liquidation)}</div></div>`;
  }).join("");
  const box = document.getElementById("hint");
  if (!hint) {
    box.className = "wait";
    box.textContent = "两腿都在时才判断能否平仓重开。";
  } else {
    const ready = hint.move_ready && hint.gate_ready;
    box.className = ready ? "ready" : "wait";
    box.textContent = `盈利腿 ${hint.winner === "LONG" ? "多头" : "空头"}，浮盈 ${money(hint.winner_upnl)}，偏离开仓价 ${hint.move_pct}%。`
      + ` 平仓后逆向冲击下 uniMMR 约 ${text(hint.gate_unimmr)}（闸门 ${hint.kill_unimmr}）。`
      + (ready ? " 浮盈够付平仓和重开的手续费，点击就会执行。" : " 浮盈不够付手续费。");
  }
  document.getElementById("realize-live").disabled = !!data.halted;
}

async function saveInterval() {
  const value = document.getElementById("interval").value;
  try {
    const data = await api("/api/settings", { refresh_seconds: value });
    boot.settings = data.settings;
    seconds = Number(value);
    tick();
  } catch (error) {
    document.getElementById("ticker-error").textContent = error.message;
  }
}

async function realize(live) {
  const earn = (boot && boot.settings && boot.settings.earn_asset) || "RWUSD";
  if (live && !confirm(`账户 ${account} 实盘平仓重开 ${symbol}：平掉盈利腿，立刻重开同等数量，再用浮盈买 ${earn}。确认？`)) return;
  const error = document.getElementById("pos-error");
  error.textContent = "";
  try {
    const data = await api("/api/tasks", { action: live ? "start" : "preview", kind: "realize", account, symbol, live, realize_mode: "rehedge_first" });
    const last = (data.events || []).slice(-1)[0];
    error.className = "hint";
    error.textContent = `任务 ${data.task.id}：${live ? "已排队，执行进程马上处理" : (last ? last.decision : "预检完成")}。详情看「执行」页的执行监控。`;
  } catch (exc) {
    error.className = "error";
    error.textContent = exc.message;
  }
}
