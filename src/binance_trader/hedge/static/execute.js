const page = location.pathname;
const kindTitle = { open: "建仓", realize: "平仓重开", flatten: "清仓", switch: "换币种", transfer: "划款" };
const statusText = { queued: "排队", running: "执行中", succeeded: "完成", failed: "失败", stopped: "停止" };
let kind = "open";
let boot = null;
let account = new URLSearchParams(location.search).get("account") || "";
let defaultsApplied = false;
let pollTimer = null;

const titles = { "/": "执行", "/queue": "队列", "/history": "历史任务" };
document.getElementById("crumb").textContent = titles[page] || "执行";
document.getElementById("title").textContent = "BN-多空双开 · " + (titles[page] || "执行");
if (page !== "/") {
  document.getElementById("execute").classList.add("hidden");
  document.getElementById("list").classList.remove("hidden");
}

document.querySelectorAll(".tabs button").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    kind = button.dataset.kind;
    document.getElementById("open-fields").classList.toggle("hidden", kind !== "open");
    document.getElementById("realize-fields").classList.toggle("hidden", kind !== "realize");
    document.getElementById("flatten-fields").classList.toggle("hidden", kind !== "flatten");
    document.getElementById("switch-fields").classList.toggle("hidden", kind !== "switch");
  });
});

document.getElementById("preview").addEventListener("click", () => submit("preview"));
document.getElementById("start").addEventListener("click", () => submit("start"));
document.getElementById("queue").addEventListener("click", () => submit("queue"));
document.getElementById("symbol").addEventListener("change", () => reload());
document.getElementById("account").addEventListener("change", (event) => { account = event.target.value; reload(); });

load();

async function load() {
  boot = await getJSON("/api/bootstrap" + (account ? "?account=" + encodeURIComponent(account) : ""));
  account = boot.account;
  paintAll();
  await reload();
}

async function reload() {
  const refreshed = await refresh();
  if (refreshed) boot = refreshed;
  paintAll();
}

function paintAll() {
  paintTop(boot);
  applyDefaults();
  paintAccountChoices();
  paintSide();
  paintList();
  schedulePoll();
}

function applyDefaults() {
  if (!boot.settings) return;
  const earn = boot.settings.earn_asset || "RWUSD";
  document.querySelectorAll(".earn-name").forEach((el) => { el.textContent = earn; });
  if (defaultsApplied) return;
  defaultsApplied = true;
  document.getElementById("slice").value = boot.settings.default_slice_qty;
  document.getElementById("target").value = boot.settings.default_target_qty;
  document.getElementById("leverage").value = boot.settings.default_leverage;
}

function paintAccountChoices() {
  const select = document.getElementById("account");
  accountOptions(select, boot.accounts, account);
  const reason = document.getElementById("account-reason");
  document.getElementById("preview").disabled = false;
  if (boot.eligible === false) {
    reason.textContent = boot.reason || "账户不能交易";
    reason.className = "hint problem";
  } else {
    reason.textContent = boot.eligible === true ? "双向持仓，可以下达任务。" : (boot.reason || "还没确认账户状态，只能预检。");
    reason.className = "hint";
  }
  document.getElementById("start").disabled = boot.eligible !== true || boot.halted;
  document.getElementById("queue").disabled = boot.eligible !== true || boot.halted;
}

function paintSide() {
  const info = snapshot("account");
  const book = snapshot("book");
  const accountPanel = document.getElementById("account-panel");
  if (!info) {
    accountPanel.className = "empty";
    accountPanel.textContent = "选好账户和合约后显示保证金与持仓";
  } else {
    accountPanel.className = "";
    accountPanel.innerHTML = `<div>净值 <b>${money(info.equity)}</b> USDT</div>
      <div>uniMMR <b class="${riskClass(info.uniMMR, boot.settings)}">${text(info.uniMMR)}</b></div>
      <div>状态 ${text(info.status)}</div>
      <div class="hint">${boot.worker_online ? "执行进程在线" : "执行进程离线"}${boot.halted ? " · 已暂停交易" : ""}</div>`;
  }
  const bookPanel = document.getElementById("book-panel");
  const bids = (book && book.bids) || [];
  const asks = (book && book.asks) || [];
  if (!bids.length && !asks.length) {
    bookPanel.className = "empty";
    bookPanel.textContent = "选好合约后显示盘口";
  } else {
    bookPanel.className = "book";
    bookPanel.innerHTML = "";
    for (let i = 0; i < Math.min(Math.max(bids.length, asks.length, 1), 5); i += 1) {
      bookPanel.insertAdjacentHTML("beforeend", `<div class="up"><span>${qty(asks[i] && asks[i][1])}</span><span>${text(asks[i] && asks[i][0])}</span></div>
        <div class="down"><span>${text(bids[i] && bids[i][0])}</span><span>${qty(bids[i] && bids[i][1])}</span></div>`);
    }
  }
  paintMonitor(boot.events || []);
}

function paintMonitor(events) {
  const monitor = document.getElementById("monitor");
  if (!events.length) {
    monitor.className = "empty";
    monitor.textContent = "还没有任务";
    return;
  }
  monitor.className = "";
  monitor.innerHTML = "<table><tbody>" + events.slice().reverse().map((event) =>
    `<tr><td>${esc(event.decision)}</td><td class="hint">${esc(event.state)}</td><td class="hint">${esc(JSON.stringify(event.detail || {}))}</td></tr>`
  ).join("") + "</tbody></table>";
}

function paintList() {
  const body = document.getElementById("task-rows");
  const wanted = page === "/queue" ? ["queued", "running"] : ["succeeded", "failed", "stopped"];
  const tasks = (boot.tasks || []).filter((task) => page === "/" || wanted.includes(task.status));
  body.innerHTML = tasks.map((task) => `<tr>
    <td>${task.id}</td><td>${kindTitle[task.kind] || esc(task.kind)}</td><td>${esc(task.account)}</td><td>${esc(task.symbol)}</td>
    <td>${statusText[task.status] || esc(task.status)}</td><td>${task.live ? "是" : "否"}</td>
    <td>${esc(task.last_error || "")}</td><td>${esc(task.created_at)}</td></tr>`).join("")
    || `<tr><td colspan="8" class="empty">没有任务</td></tr>`;
}

function schedulePoll() {
  clearTimeout(pollTimer);
  const busy = (boot.tasks || []).some((task) => task.status === "queued" || task.status === "running");
  pollTimer = setTimeout(async () => {
    try {
      boot = await getJSON("/api/bootstrap?account=" + encodeURIComponent(account));
      paintAll();
    } catch (error) {
      schedulePoll();
    }
  }, busy ? 1500 : 10000);
}

async function submit(action) {
  const error = document.getElementById("form-error");
  error.textContent = "";
  const live = document.getElementById("live").checked;
  if (live && action !== "preview") {
    const symbol = document.getElementById("symbol").value;
    const words = kind === "open"
      ? `账户 ${account} 实盘建仓 ${symbol}，每边 ${document.getElementById("target").value}，杠杆 ${document.getElementById("leverage").value}x`
      : kind === "switch"
        ? `账户 ${account} 实盘换币种：平掉 ${symbol}，按保证金 ${document.getElementById("margin-ratio").value}%、${document.getElementById("switch-leverage").value} 倍开 ${document.getElementById("target-symbol").value}`
        : `账户 ${account} 实盘${kindTitle[kind]} ${symbol}`;
    if (!confirm(words + "。确认发单？")) return;
  }
  const payload = {
    action,
    kind,
    account,
    symbol: document.getElementById("symbol").value,
    slice_qty: document.getElementById("slice").value,
    target_qty: document.getElementById("target").value,
    leverage: kind === "switch" ? document.getElementById("switch-leverage").value : document.getElementById("leverage").value,
    target_symbol: document.getElementById("target-symbol").value,
    margin_ratio: document.getElementById("margin-ratio").value,
    realize_mode: document.querySelector("input[name=mode]:checked").value,
    live,
    shock_pct: document.getElementById("shock").value,
    kill_unimmr: document.getElementById("kill").value,
    bfusd_shock_pct: document.getElementById("bfusd-shock").value,
    max_naked_ms: document.getElementById("naked").value,
  };
  try {
    const data = await api("/api/tasks", payload);
    if (data.task && data.task.last_error) error.textContent = data.task.last_error;
    paintMonitor(data.events || []);
    boot = await getJSON("/api/bootstrap?account=" + encodeURIComponent(account));
    paintAll();
  } catch (exc) {
    error.textContent = exc.message;
  }
}

async function refresh() {
  try {
    const data = await api("/api/refresh", { account, symbol: document.getElementById("symbol").value });
    if (data.error) document.getElementById("form-error").textContent = data.error;
    return data.bootstrap || null;
  } catch (exc) {
    document.getElementById("form-error").textContent = exc.message;
    return null;
  }
}

function snapshot(name) {
  const item = boot && boot.snapshots && boot.snapshots[name];
  return item ? item.payload : null;
}
