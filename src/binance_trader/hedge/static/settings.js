let accounts = [];

document.querySelectorAll(".tabs button").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    document.querySelectorAll("[id^=tab-]").forEach((item) => item.classList.toggle("hidden", item.id !== "tab-" + button.dataset.tab));
    if (button.dataset.tab === "alerts") loadAlerts();
    if (button.dataset.tab === "audit") loadAudit();
  });
});
document.getElementById("check").addEventListener("click", check);
document.getElementById("save").addEventListener("click", save);
document.getElementById("accounts").addEventListener("click", (event) => {
  const alias = event.target.dataset && event.target.dataset.dual;
  if (alias) switchDual(alias);
});

load();

async function load() {
  const boot = await getJSON("/api/bootstrap");
  paintTop(boot);
  accounts = boot.accounts || [];
  paintAccounts();
  const data = await getJSON("/api/settings");
  paintSettings(data);
  if (accounts.some((item) => !item.health)) check();
}

async function check() {
  const button = document.getElementById("check");
  button.disabled = true;
  document.getElementById("accounts-error").textContent = "";
  try {
    accounts = (await api("/api/accounts/check", {})).accounts;
    paintAccounts();
  } catch (error) {
    document.getElementById("accounts-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function paintAccounts() {
  const box = document.getElementById("accounts");
  if (!accounts.length) { box.className = "empty"; box.textContent = "没有账户"; return; }
  box.className = "";
  box.innerHTML = table(["账户", "角色", "邮箱", "Key", "状态", "uniMMR", "双向持仓", "问题", "提醒"], accounts.map((item) => {
    const health = item.health || {};
    const dual = health.dual === true ? "是" : health.dual === false
      ? (health.can_switch_dual ? `否 <button class="ghost" type="button" data-dual="${esc(item.alias)}">切换为双向</button>` : "否（有持仓或挂单，不能切）")
      : "--";
    return [
      esc(item.alias), item.role === "master" ? "主账号" : "子账号", esc(item.email || ""), item.has_key ? "已配" : `<span class="problem">没配</span>`,
      text(health.status), `<span class="${riskClass(health.uniMMR, null)}">${text(health.uniMMR)}</span>`, dual,
      (health.problems || []).map((p) => `<div class="problem">${esc(p)}</div>`).join("") || (item.health ? `<span class="up">无</span>` : "--"),
      (health.warnings || []).map((p) => `<div class="warning">${esc(p)}</div>`).join(""),
    ];
  })) + `<p class="hint">子账号在服务器 .env 配置：HEDGE_ACCOUNTS=master,sub1，HEDGE_ACCOUNT_SUB1_EMAIL / _KEY / _SECRET。Key 不在页面显示。</p>`;
}

async function switchDual(alias) {
  if (!confirm(`把账户 ${alias} 切换为双向持仓？`)) return;
  try {
    const data = await api("/api/dual", { account: alias });
    alert(data.message);
    check();
  } catch (error) {
    document.getElementById("accounts-error").textContent = error.message;
  }
}

function paintSettings(data) {
  const form = document.getElementById("settings-form");
  Object.entries(data.settings).forEach(([key, value]) => {
    if (form.elements[key]) form.elements[key].value = value;
  });
  document.getElementById("feishu").textContent = data.feishu ? "飞书告警已配置" : "飞书告警未配置：在服务器 .env 填 HEDGE_FEISHU_WEBHOOK（可选 HEDGE_FEISHU_SECRET）后重启";
}

async function save() {
  const form = document.getElementById("settings-form");
  const body = {};
  [...form.elements].forEach((item) => { if (item.name) body[item.name] = item.value.trim(); });
  const error = document.getElementById("settings-error");
  error.textContent = "";
  try {
    const data = await api("/api/settings", body);
    paintSettings({ settings: data.settings, feishu: document.getElementById("feishu").textContent.startsWith("飞书告警已") });
    error.className = "hint";
    error.textContent = "已保存";
  } catch (exc) {
    error.className = "error";
    error.textContent = exc.message;
  }
}

async function loadAlerts() {
  const rows = (await getJSON("/api/alerts")).alerts || [];
  const box = document.getElementById("alerts");
  box.className = rows.length ? "" : "empty";
  box.innerHTML = rows.length ? table(["时间", "账户", "级别", "类型", "内容", "飞书"], rows.map((row) => [
    esc(row.ts), esc(row.account), `<span class="${row.level === "danger" ? "level-danger" : row.level === "warn" ? "level-warn" : "up"}">${esc(row.level)}</span>`,
    esc(row.kind), esc(row.message), row.sent ? "已发" : "未发",
  ])) : "没有告警";
}

async function loadAudit() {
  const rows = (await getJSON("/api/audit")).audit || [];
  const box = document.getElementById("audit");
  box.className = rows.length ? "" : "empty";
  box.innerHTML = rows.length ? table(["时间", "账户", "请求", "参数", "HTTP", "错误码", "订单号", "错误"], rows.map((row) => [
    esc(row.ts), esc(row.account), `${esc(row.method)} ${esc(row.path)}`, `<span class="hint">${esc(JSON.stringify(row.params))}</span>`,
    text(row.http_status), text(row.code), text(row.order_id), esc(row.error || ""),
  ])) : "还没有发单记录";
}
