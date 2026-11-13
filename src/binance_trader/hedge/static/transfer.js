let boot = null;
let pollTimer = null;

document.getElementById("check").addEventListener("click", () => send("check", false));
document.getElementById("preview").addEventListener("click", () => send("submit", false));
document.getElementById("submit").addEventListener("click", openConfirm);
document.getElementById("confirm-cancel").addEventListener("click", () => document.getElementById("confirm-modal").classList.add("hidden"));
document.getElementById("confirm-go").addEventListener("click", () => send("submit", true));
document.getElementById("sub").addEventListener("change", balances);
document.getElementById("asset").addEventListener("change", balances);
document.querySelectorAll("input[name=direction]").forEach((item) => item.addEventListener("change", paintAvail));

load();

async function load() {
  boot = await getJSON("/api/bootstrap");
  paintTop(boot);
  const subs = (boot.accounts || []).filter((item) => item.role === "sub");
  const select = document.getElementById("sub");
  select.innerHTML = subs.map((item) => `<option value="${esc(item.alias)}">${esc(item.alias)}（${esc(item.email)}）</option>`).join("");
  if (!subs.length) {
    document.getElementById("error").textContent = "还没有配置子账号。在服务器 .env 里加 HEDGE_ACCOUNTS 和子账号的邮箱、Key。";
    ["check", "preview", "submit"].forEach((id) => { document.getElementById(id).disabled = true; });
  }
  balances();
  history();
}

function form() {
  return {
    direction: document.querySelector("input[name=direction]:checked").value,
    sub: document.getElementById("sub").value,
    from_type: document.getElementById("from-type").value,
    to_type: document.getElementById("to-type").value,
    asset: document.getElementById("asset").value.trim().toUpperCase(),
    amount: document.getElementById("amount").value.trim(),
  };
}

let lastBalances = null;
async function balances() {
  const body = form();
  if (!body.sub) return;
  const box = document.getElementById("balances");
  try {
    const data = await getJSON(`/api/transfer/balances?sub=${encodeURIComponent(body.sub)}&asset=${encodeURIComponent(body.asset || "USDT")}`);
    lastBalances = data.balances;
    const rows = [["主账号", data.balances.master], [body.sub, data.balances.sub]].map(([name, item]) => [
      esc(name),
      item.error ? `<span class="problem">${esc(item.error)}</span>` : price(item.MARGIN),
      item.error ? "" : (item.SPOT === null ? `<span class="hint">${esc(item.SPOT_error || "读不到")}</span>` : price(item.SPOT)),
    ]);
    box.className = "";
    box.innerHTML = table(["账户", `MARGIN ${esc(data.asset)}`, `SPOT ${esc(data.asset)}`], rows);
  } catch (error) {
    box.className = "error";
    box.textContent = error.message;
  }
  paintAvail();
}

function paintAvail() {
  const body = form();
  const side = body.direction === "to_sub" ? "master" : "sub";
  const item = lastBalances && lastBalances[side];
  const value = item && !item.error ? item[body.from_type] : null;
  document.getElementById("avail").textContent = `转出方 ${side === "master" ? "主账号" : body.sub} 的 ${body.from_type} 可用 ${value === null || value === undefined ? "--" : value} ${body.asset}`;
}

function openConfirm() {
  const body = form();
  const from = body.direction === "to_sub" ? "主账号" : `子账号 ${body.sub}`;
  const to = body.direction === "to_sub" ? `子账号 ${body.sub}` : "主账号";
  document.getElementById("confirm-text").textContent = `${from} 的 ${body.from_type} → ${to} 的 ${body.to_type}，${body.amount} ${body.asset}。提交后由执行进程发出，超时不会重发。`;
  document.getElementById("password").value = "";
  document.getElementById("confirm-error").textContent = "";
  document.getElementById("confirm-modal").classList.remove("hidden");
}

async function send(action, live) {
  const error = live ? document.getElementById("confirm-error") : document.getElementById("error");
  document.getElementById("error").textContent = "";
  error.textContent = "";
  try {
    const data = await api("/api/transfer", { ...form(), action, live, password: live ? document.getElementById("password").value : undefined });
    document.getElementById("confirm-modal").classList.add("hidden");
    const box = document.getElementById("result");
    box.className = "";
    if (action === "check") {
      box.innerHTML = `<p class="up">校验通过。</p><p>转出钱包可用 ${esc(data.info.available)}${data.info.unimmr_after ? `，转出后 uniMMR 约 ${esc(data.info.unimmr_after)}` : ""}。</p>`;
      return;
    }
    box.innerHTML = `<p>任务 ${data.task.id}：${live ? "已排队，执行进程马上发出" : "预检完成，没有发送"}。</p>`
      + table(["结果", "明细"], (data.events || []).map((event) => [esc(event.decision), `<span class="hint">${esc(JSON.stringify(event.detail))}</span>`]));
    if (live) watch(data.task.id);
  } catch (exc) {
    error.textContent = exc.message;
  }
}

function watch(taskId) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    const tasks = (await getJSON("/api/tasks?limit=20")).tasks || [];
    const task = tasks.find((item) => item.id === taskId);
    if (task && (task.status === "queued" || task.status === "running")) { watch(taskId); return; }
    const events = (await getJSON(`/api/tasks/${taskId}/events`)).events || [];
    const box = document.getElementById("result");
    box.innerHTML = `<p class="${task && task.status === "succeeded" ? "up" : "down"}">任务 ${taskId}：${task ? esc(task.status) : "--"} ${esc((task && task.last_error) || "")}</p>`
      + table(["结果", "明细"], events.map((event) => [esc(event.decision), `<span class="hint">${esc(JSON.stringify(event.detail))}</span>`]));
    balances();
    history();
  }, 1500);
}

async function history() {
  const box = document.getElementById("history");
  try {
    const data = await getJSON("/api/transfers");
    const local = (data.local || []).map((row) => [esc(row.created_at), row.direction === "to_sub" ? "主 → 子" : "子 → 主", `${esc(row.from_type)} → ${esc(row.to_type)}`,
      `${esc(row.amount)} ${esc(row.asset)}`, esc(row.status), esc(row.client_tran_id), esc(row.tran_id || "")]);
    const remote = (data.remote || []).map((row) => [new Date(Number(row.createTimeStamp)).toLocaleString(), `${esc(row.fromEmail || "主账号")} → ${esc(row.toEmail || "主账号")}`,
      `${esc(row.fromAccountType)} → ${esc(row.toAccountType)}`, `${esc(row.amount)} ${esc(row.asset)}`, esc(row.status), esc(row.clientTranId || ""), esc(row.tranId)]);
    box.className = "";
    box.innerHTML = `<h2>本平台发起</h2>${local.length ? table(["时间", "方向", "钱包", "金额", "状态", "请求号", "币安单号"], local) : `<p class="empty">没有记录</p>`}
      <h2>币安记录（近 30 天）</h2>${remote.length ? table(["时间", "从 → 到", "钱包", "金额", "状态", "请求号", "币安单号"], remote) : `<p class="empty">没有记录</p>`}
      ${(data.errors || []).map((item) => `<p class="hint problem">${esc(item)}</p>`).join("")}`;
  } catch (error) {
    box.className = "error";
    box.textContent = error.message;
  }
}
