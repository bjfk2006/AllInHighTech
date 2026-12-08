const NAV = [
  ["link", "/stub?title=仪表盘", "仪表盘"],
  ["group", "BN 总览"],
  ["link", "/account", "净值与账户"],
  ["link", "/market", "合约行情"],
  ["link", "/transfer", "主子划款"],
  ["group", "BN-多空双开"],
  ["link", "/", "执行"],
  ["link", "/queue", "队列"],
  ["link", "/history", "历史任务"],
  ["group", "系统"],
  ["link", "/settings", "设置与告警"],
];

let csrf = "";
let topState = null;

renderSidebar();
renderTopbar();

function renderSidebar() {
  const aside = document.getElementById("sidebar");
  if (!aside) return;
  const here = location.pathname;
  aside.innerHTML = `<div class="brand">BN Personal Platform</div><nav class="nav">${NAV.map((item) => {
    if (item[0] === "group") return `<div class="nav-group">${item[1]}</div>`;
    return `<a href="${item[1]}"${item[1] === here ? ' class="current"' : ""}>${item[2]}</a>`;
  }).join("")}</nav>`;
}

function renderTopbar() {
  const bar = document.getElementById("topbar");
  if (!bar) return;
  bar.innerHTML = `<span id="risk-badge" class="risk-badge">风险 --</span>
    <span id="halt-badge" class="halt-badge hidden">已暂停交易</span>
    <button class="ghost hidden" id="resume" type="button">恢复交易</button>
    <button class="danger" id="halt" type="button">一键全平</button>
    <button class="ghost" id="logout" type="button">退出</button>`;
  document.getElementById("logout").addEventListener("click", logout);
  document.getElementById("halt").addEventListener("click", openHalt);
  document.getElementById("resume").addEventListener("click", resume);
  document.body.insertAdjacentHTML("beforeend", `<div class="modal hidden" id="halt-modal"><div class="modal-card">
    <h2 class="down">一键全平</h2>
    <p>会立刻：暂停交易、停止所有排队和运行中的任务、撤掉所有挂单、市价平掉所选账户的每一条腿。之后需要手动点「恢复交易」。</p>
    <label>账户</label><div id="halt-accounts" class="modes"></div>
    <label class="check-line"><input type="checkbox" id="halt-bfusd"> USDT 为负时卖生息币（RWUSD / BFUSD）补上</label>
    <label class="req">再输一次登录密码</label><input type="password" id="halt-password" autocomplete="current-password">
    <p class="error" id="halt-error"></p>
    <div class="actions"><button class="ghost" type="button" id="halt-cancel">取消</button><button class="danger" type="button" id="halt-go">确认全平</button></div>
    <pre id="halt-report" class="report hidden"></pre></div></div>`);
  document.getElementById("halt-cancel").addEventListener("click", () => document.getElementById("halt-modal").classList.add("hidden"));
  document.getElementById("halt-go").addEventListener("click", doHalt);
}

function paintTop(boot) {
  if (!boot) return;
  topState = boot;
  const badge = document.getElementById("risk-badge");
  const risk = boot.risk || {};
  document.body.classList.remove("risk-warn", "risk-danger");
  if (badge) {
    const label = { ok: "风险正常", warn: "风险警戒", danger: "风险危险" }[risk.level] || "风险 --";
    badge.textContent = risk.level && risk.level !== "ok" ? `${label} · ${risk.account} uniMMR ${risk.uniMMR}` : label;
    badge.className = "risk-badge " + (risk.level || "");
  }
  if (risk.level === "warn") document.body.classList.add("risk-warn");
  if (risk.level === "danger") document.body.classList.add("risk-danger");
  const halted = !!boot.halted;
  const haltBadge = document.getElementById("halt-badge");
  if (haltBadge) haltBadge.classList.toggle("hidden", !halted);
  const resumeButton = document.getElementById("resume");
  if (resumeButton) resumeButton.classList.toggle("hidden", !halted);
}

function openHalt() {
  const box = document.getElementById("halt-accounts");
  const accounts = (topState && topState.accounts) || [];
  box.innerHTML = accounts.map((item) => `<label><input type="checkbox" value="${esc(item.alias)}" checked> ${esc(item.alias)}（${item.role === "master" ? "主" : "子"}）</label>`).join("")
    || `<span class="hint">全部账户</span>`;
  document.getElementById("halt-error").textContent = "";
  document.getElementById("halt-report").classList.add("hidden");
  document.getElementById("halt-password").value = "";
  document.getElementById("halt-modal").classList.remove("hidden");
}

async function doHalt() {
  const picked = [...document.querySelectorAll("#halt-accounts input:checked")].map((item) => item.value);
  const all = document.querySelectorAll("#halt-accounts input").length;
  if (all && !picked.length) { document.getElementById("halt-error").textContent = "至少选一个账户"; return; }
  const button = document.getElementById("halt-go");
  button.disabled = true;
  try {
    const data = await api("/api/halt", {
      accounts: !all || picked.length === all ? "all" : picked,
      sell_bfusd: document.getElementById("halt-bfusd").checked,
      password: document.getElementById("halt-password").value,
    });
    const report = document.getElementById("halt-report");
    report.textContent = JSON.stringify(data.report, null, 2);
    report.classList.remove("hidden");
    document.getElementById("halt-error").textContent = data.ok ? "已全平" : "有账户没平干净，看下面的明细";
    paintTop({ ...(topState || {}), halted: true });
  } catch (error) {
    document.getElementById("halt-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function resume() {
  if (!confirm("恢复交易后，排队任务会继续发单。确认恢复？")) return;
  await api("/api/resume", {});
  paintTop({ ...(topState || {}), halted: false });
}

async function session() {
  if (csrf) return csrf;
  const data = await getJSON("/api/session");
  csrf = (data && data.csrf) || "";
  return csrf;
}

async function api(url, body) {
  const token = await session();
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
    body: JSON.stringify(body || {}),
  });
  if (response.status === 401 && url !== "/api/halt" && url !== "/api/transfer") { location.href = "/login"; throw new Error("请先登录"); }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

async function getJSON(url) {
  const response = await fetch(url);
  if (response.status === 401) { location.href = "/login"; return null; }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

async function logout() {
  await fetch("/api/logout", { method: "POST" });
  location.href = "/login";
}

function esc(value) {
  return String(value === undefined || value === null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function money(value) {
  const number = Number(value);
  if (value === null || value === undefined || value === "" || !Number.isFinite(number)) return "--";
  return number.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function price(value) {
  const number = Number(value);
  if (value === null || value === undefined || value === "" || !Number.isFinite(number)) return "--";
  return number.toLocaleString("en-US", { maximumFractionDigits: 4 });
}
function qty(value) {
  const number = Number(value);
  if (value === null || value === undefined || value === "" || !Number.isFinite(number)) return "--";
  return number.toLocaleString("en-US", { maximumFractionDigits: 4 });
}
function text(value) { return value === undefined || value === null || value === "" ? "--" : esc(value); }
function sign(value) {
  const number = Number(value);
  if (number > 0) return "up";
  if (number < 0) return "down";
  return "";
}
function riskClass(uni, settings) {
  const number = Number(uni);
  if (!Number.isFinite(number) || number <= 0 || !settings) return "";
  if (number < Number(settings.danger_unimmr)) return "level-danger";
  if (number < Number(settings.warn_unimmr)) return "level-warn";
  return "up";
}
function accountOptions(select, accounts, current) {
  select.innerHTML = (accounts || []).map((item) =>
    `<option value="${esc(item.alias)}"${item.alias === current ? " selected" : ""}>${esc(item.alias)}（${item.role === "master" ? "主账号" : "子账号"}${item.has_key ? "" : "，没配 Key"}）</option>`).join("");
}
function table(headers, rows) {
  return `<table><thead><tr>${headers.map((item) => `<th>${item}</th>`).join("")}</tr></thead><tbody>${
    rows.map((row) => `<tr>${row.map((cell) => `<td>${cell}</td>`).join("")}</tr>`).join("")
  }</tbody></table>`;
}
