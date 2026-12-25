"use strict";

// Admin console: site status, monitor checks, usage, cost controls and accounts.
const $ = (selector) => document.querySelector(selector);
const ZONE = "Asia/Shanghai";
const LEVELS = {
  ok: ["✓", "正常"],
  warning: ["!", "警告"],
  critical: ["✕", "严重"],
  unknown: ["?", "未知"],
  info: ["i", "信息"],
};
const SETTINGS = [
  ["daily_token_budget", "全站每日 token 上限", "输入+输出合计，北京时间零点重置；0 表示不限", "int"],
  ["daily_cost_budget", "全站每日估算费用上限", "需同时填写单价；0 表示不限", "float"],
  ["currency", "币种", "例如 CNY、USD", "text"],
  ["input_price_per_mtok", "输入单价 / 百万 token", "按服务商账单填写；0 表示未填写", "float"],
  ["output_price_per_mtok", "输出单价 / 百万 token", "未结算的预留按较高单价估算", "float"],
  ["max_concurrent_calls", "模型并发上限", "全站同时进行的模型请求数；0 表示不限", "int"],
  ["queue_wait_s", "排队等待（秒）", "超过并发后最多等待，之后提示稍后重试", "int"],
  ["burst_window_min", "异常检测窗口（分钟）", "下列两项阈值的统计窗口", "int"],
  ["burst_site_tokens", "窗口内全站 token 阈值", "超过即自动暂停全站模型调用；0 关闭", "int"],
  ["burst_account_tokens", "窗口内单账号 token 阈值", "超过即自动暂停该账号；0 关闭", "int"],
  ["auto_resume_min", "自动暂停后自动恢复（分钟）", "0 表示须管理员手动恢复", "int"],
];
const ACTIONS = {
  update_sessions: "调整会话策略",
  reset_sessions: "恢复默认会话策略",
  reclaim_sessions: "手动回收会话",
  update_settings: "修改费用设置",
  reset_settings: "恢复默认设置",
  pause_models: "暂停模型调用",
  resume_models: "恢复模型调用",
  suspend_account: "暂停账号",
  unsuspend_account: "恢复账号",
  grant_tokens: "调整账号额度",
  approve_quota_request: "发放免费体验额度",
  review_quota_request: "处理免费额度申请",
  send_notification: "发送站内通知",
  withdraw_notification: "撤回站内通知",
  quota_requests_setting: "调整免费额度活动",
  set_unlimited_quota: "设置账号不限额",
  registration_allowance: "修改新账号默认额度",
  distribute_tokens: "统一发放账号额度",
  probe_interval: "修改模型检测周期",
  probe_model: "立即测试模型",
  revoke_logins: "强制下线",
  afdian_sync: "同步爱发电订单",
  afdian_bind_order: "手动绑定爱发电订单",
};
const EVENTS = {
  site_paused_auto: "异常消耗，已自动暂停全站模型调用",
  site_paused: "管理员暂停全站模型调用",
  site_resumed: "管理员恢复模型调用",
  site_resumed_auto: "自动暂停到期，已恢复模型调用",
  account_suspended_auto: "单账号异常消耗，已自动暂停该账号",
  budget_exhausted: "今日全站预算已用完",
  afdian_order_credited: "爱发电订阅订单已到账",
  afdian_tip_recorded: "收到爱发电一盏清茶赞赏",
  afdian_order_unmatched: "爱发电订单暂未匹配账号（待人工绑定或自助认领）",
  afdian_webhook_unverified: "收到未能通过爱发电查单核验的 Webhook 请求",
};
let data = null;
let accountOffset = 0;
let timer = null;

function node(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== "") element.textContent = text;
  return element;
}

const number = (value) => Number(value || 0).toLocaleString("zh-CN");
const money = (value, currency) =>
  `${Number(value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 4 })} ${currency}`;
function when(seconds) {
  if (!seconds) return "—";
  return new Date(seconds * 1000).toLocaleString("zh-CN", { timeZone: ZONE, hour12: false });
}
function ago(seconds) {
  const delta = Math.max(0, Date.now() / 1000 - seconds);
  if (delta < 90) return `${Math.round(delta)} 秒前`;
  if (delta < 5400) return `${Math.round(delta / 60)} 分钟前`;
  if (delta < 129600) return `${Math.round(delta / 3600)} 小时前`;
  return `${Math.round(delta / 86400)} 天前`;
}
function duration(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return `${days ? `${days} 天 ` : ""}${hours} 小时 ${minutes} 分钟`;
}
function bytes(value) {
  return `${(value / 1024 ** 3).toFixed(1)} GiB`;
}

function badge(level, text = "") {
  const [icon, fallback] = LEVELS[level] || LEVELS.unknown;
  const label = text || fallback;
  const element = node("span", `adm-badge adm-${LEVELS[level] ? level : "unknown"}`);
  element.append(node("span", "adm-badge-icon", icon), node("span", "", label));
  return element;
}

function showError(message, target = "#error") {
  $(target).textContent = message;
  $(target).hidden = !message;
}

async function call(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      ...options,
      headers: { "Content-Type": "application/json", "X-Zhiming-Client": "web" },
    });
  } catch {
    throw new Error("连接中断，请检查网络后重试。");
  }
  let body = {};
  try {
    body = await response.json();
  } catch {
    // Not JSON (proxy or crash page); the status explains it.
  }
  if (response.status === 404 && path === "/api/admin/replies") expireReplies();
  if (response.status === 404 && path.startsWith("/api/admin/overview")) {
    location.href = "/login?next=/admin";
  }
  if (!response.ok) {
    const error = new Error(body.detail?.message || `请求失败（${response.status}）`);
    error.code = body.detail?.code;
    throw error;
  }
  return body;
}

// ---------- status tiles ----------

function tile(title, value, detail, level, meter) {
  const element = node("article", "adm-tile");
  const head = node("div", "adm-tile-head");
  head.append(node("h3", "", title));
  if (level) head.append(badge(level));
  element.append(head, node("p", "adm-tile-value", value));
  if (meter !== undefined && meter !== null) {
    const bar = node("div", "adm-meter");
    bar.setAttribute("role", "meter");
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    bar.setAttribute("aria-valuenow", String(Math.min(100, meter)));
    bar.setAttribute("aria-label", `${title} ${meter}%`);
    const fill = node("span", meter >= 100 ? "adm-meter-full" : meter >= 80 ? "adm-meter-high" : "");
    fill.style.width = `${Math.min(100, meter)}%`;
    bar.append(fill);
    element.append(bar);
  }
  if (detail) element.append(node("p", "adm-tile-detail", detail));
  return element;
}

function worstMonitorLevel(monitor) {
  if (!monitor?.checks) return "unknown";
  const order = ["ok", "unknown", "warning", "critical"];
  return monitor.checks.reduce(
    (worst, check) => (order.indexOf(check.level) > order.indexOf(worst) ? check.level : worst),
    "ok",
  );
}

function renderTiles() {
  const { site, monitor } = data;
  const today = site.today;
  const tiles = $("#tiles");
  tiles.replaceChildren();
  tiles.append(
    tile(
      "模型服务",
      site.paused ? "已暂停" : "运行中",
      site.paused
        ? `${site.paused.auto ? "自动" : site.paused.by}暂停于 ${when(site.paused.at)}：${site.paused.reason}`
        : `暂停中的账号 ${site.suspended_accounts} 个`,
      site.paused ? "critical" : "ok",
    ),
  );
  const budget = today.token_budget ? ` / ${number(today.token_budget)}` : "（未设上限）";
  const refused = today.budget_refused_at
    ? `${when(today.budget_refused_at)} 起已拒绝新的模型调用；`
    : "";
  tiles.append(
    tile(
      "今日用量",
      `${number(today.tokens)}${budget}`,
      `${refused}调用 ${number(today.calls)} 次，进行中 ${today.pending}；${when(today.resets_at)} 重置`,
      today.budget_refused_at
        ? "critical"
        : today.budget_percent === null
          ? null
          : today.budget_percent >= 100
            ? "critical"
            : today.budget_percent >= 80
              ? "warning"
              : "ok",
      today.budget_percent,
    ),
  );
  tiles.append(
    tile(
      "今日估算费用",
      today.priced ? money(today.cost, today.currency) : "未填写单价",
      today.cost_budget ? `上限 ${money(today.cost_budget, today.currency)}；估算值，以服务商账单为准` : "估算值，以服务商账单为准",
    ),
  );
  const errors = site.errors;
  const rate = Math.round(errors.rate * 1000) / 10;
  tiles.append(
    tile(
      "近 30 分钟模型错误率",
      errors.calls ? `${rate}%` : "无调用",
      `${errors.errors} / ${errors.calls} 次失败` +
        (Object.keys(errors.kinds).length
          ? `：${Object.entries(errors.kinds).map(([k, v]) => `${k} ×${v}`).join("，")}`
          : ""),
      errors.calls < 5 ? null : rate >= 25 ? "critical" : rate >= 10 ? "warning" : "ok",
    ),
  );
  const gate = site.concurrency;
  tiles.append(
    tile(
      "模型并发",
      `${gate.active} / ${gate.limit > 0 ? gate.limit : "不限"}`,
      `排队 ${gate.waiting}；近 1 小时 ${number(site.last_hour.tokens)} token，7 天小时均值 ${number(site.hourly_average_7d)}`,
    ),
  );
  const level = worstMonitorLevel(monitor);
  const age = monitor?.generated_at ? Date.now() / 1000 - monitor.generated_at : null;
  tiles.append(
    tile(
      "服务器监控",
      monitor?.generated_at ? LEVELS[level][1] : "无报告",
      monitor?.generated_at
        ? `上次检查 ${ago(monitor.generated_at)}${age > 900 ? "，已超过 15 分钟，监控可能未运行" : ""}`
        : "未找到监控状态文件，请确认 zhiming-monitor.timer 已启用",
      age === null || age > 900 ? "warning" : level,
    ),
  );
}

// ---------- live reply delivery ----------

const REPLY_STATES = {
  all: ["info", "全部"],
  processing: ["info", "处理中"],
  success: ["ok", "回复成功"],
  generated: ["warning", "待确认"],
  failed: ["critical", "回复失败"],
};
let replyFilter = "all";
let replyFeed = null;
let replyStream = null;
let replyRetry = null;
let replyWatchdog = null;
let replyGeneration = 0;

function replyConnection(level, label) {
  $("#reply-connection").replaceChildren(badge(level, label));
}

function replyTime(row) {
  const elapsed = row.elapsed_ms ?? Math.max(0, Date.now() - replyFeed.received +
    (replyFeed.generated_at - row.started_at) * 1000);
  return elapsed < 1000 ? `${Math.round(elapsed)} ms` : `${(elapsed / 1000).toFixed(1)} 秒`;
}

for (const [key, [, label]] of Object.entries(REPLY_STATES)) {
  const button = node("button", "adm-reply-filter", label);
  button.type = "button";
  button.dataset.status = key;
  button.append(node("strong", "", "—"));
  button.addEventListener("click", () => {
    replyFilter = key;
    renderReplies();
  });
  $("#reply-filters").append(button);
}

function renderReplies() {
  if (!replyFeed) return;
  const query = $("#reply-query").value.trim().toLowerCase();
  const mode = $("#reply-mode").value;
  const rows = replyFeed.rows.filter((r) => (!mode || r.mode === mode)
    && (!query || r.who.toLowerCase().includes(query) || r.id.includes(query)));
  for (const button of $("#reply-filters").children) {
    const key = button.dataset.status;
    button.setAttribute("aria-pressed", String(key === replyFilter));
    button.lastElementChild.textContent = key === "all" ? rows.length : rows.filter((r) => r.status === key).length;
  }
  const body = $("#reply-rows");
  const visible = rows.filter((row) => replyFilter === "all" || row.status === replyFilter);
  const fragment = document.createDocumentFragment();
  for (const row of visible) {
    const tr = node("tr");
    const [level, status] = REPLY_STATES[row.status];
    const stamp = when(row.started_at).split(" ");
    const time = node("td", "adm-num", stamp.pop());
    time.append(node("small", "", stamp.join(" ")));
    const feature = node("td", "", row.feature);
    feature.append(node("small", "", row.mode));
    const result = node("td");
    result.append(badge(level, status));
    const detail = node("td", "", row.detail);
    if (row.status === "generated") detail.append(node("small", "", "已生成，未收到显示回执"));
    if (row.status === "failed" && row.display === "shown") detail.append(node("small", "", "错误提示已显示"));
    if (row.http_status >= 400) detail.append(node("small", "", `HTTP ${row.http_status}`));
    const elapsed = node("td", "adm-num", replyTime(row));
    if (row.status === "processing") elapsed.dataset.running = row.id;
    tr.append(time, node("td", "adm-reply-who", row.who), feature, result, detail, elapsed,
      node("td", "adm-reply-id", row.id));
    fragment.append(tr);
  }
  if (!visible.length) {
    const cell = node("td", "adm-empty", replyFeed.rows.length ? "没有符合筛选条件的提问。" : "本次服务启动后暂无提问。");
    cell.colSpan = 7;
    const tr = node("tr");
    tr.append(cell);
    fragment.append(tr);
  }
  body.replaceChildren(fragment);
  $("#reply-meta").textContent = `显示 ${visible.length} 条 · 保留处理中及最近 ${replyFeed.limit} 条已结束的提问，服务重启后清空 · 北京时间`;
}

function updateReplies(snapshot) {
  replyFeed = { ...snapshot, received: Date.now() };
  renderReplies();
}

function stopReplies() {
  replyGeneration++;
  clearTimeout(replyRetry);
  clearTimeout(replyWatchdog);
  replyStream?.close();
  replyStream = null;
}

function expireReplies() {
  stopReplies();
  replyFeed = null;
  $("#reply-rows").replaceChildren();
  location.replace("/login?next=/admin");
}

async function fallbackReplies() {
  stopReplies();
  const generation = replyGeneration;
  replyConnection("warning", "正在重连");
  try {
    const snapshot = await call("/api/admin/replies");
    if (generation !== replyGeneration) return;
    updateReplies(snapshot);
    replyConnection("warning", "重连中 · 已刷新");
  } catch {
    if (generation === replyGeneration) replyConnection("critical", "连接中断 · 数据可能过期");
  }
  if (generation === replyGeneration) replyRetry = setTimeout(connectReplies, 3000);
}

function connectReplies() {
  stopReplies();
  if (document.hidden) return;
  replyConnection("info", "正在连接");
  if (!window.EventSource) return fallbackReplies();
  const stream = new EventSource("/api/admin/replies/stream");
  replyStream = stream;
  function watch() {
    clearTimeout(replyWatchdog);
    replyWatchdog = setTimeout(fallbackReplies, 35000);
  }
  watch();
  stream.onmessage = (event) => {
    if (replyStream !== stream) return;
    watch();
    updateReplies(JSON.parse(event.data));
    replyConnection("ok", "实时连接");
  };
  stream.addEventListener("heartbeat", watch);
  stream.addEventListener("expired", expireReplies);
  stream.onerror = () => {
    if (replyStream === stream) fallbackReplies();
  };
}

$("#reply-query").addEventListener("input", renderReplies);
$("#reply-mode").addEventListener("change", renderReplies);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopReplies();
  else connectReplies();
});
window.addEventListener("pagehide", stopReplies);
window.addEventListener("pageshow", (event) => { if (event.persisted) connectReplies(); });
setInterval(() => {
  if (!replyFeed || document.hidden) return;
  for (const cell of $("#reply-rows").querySelectorAll("[data-running]")) {
    const row = replyFeed.rows.find((r) => r.id === cell.dataset.running);
    if (row) cell.textContent = replyTime(row);
  }
}, 1000);
connectReplies();

// ---------- session capacity ----------

const POOLS = { guest: "访客", account: "注册用户" };
const POOL_FIELDS = {
  limit: "会话上限",
  idle_minutes: "常规（分钟）",
  pressure_idle_minutes: "高负载（分钟）",
};
const poolForm = $("#pool-form");
let draftRevision = null;
let savingPools = false;

function initPools(capacity) {
  for (const [key, label] of Object.entries(POOLS)) {
    const card = node("article", "adm-tile");
    const summary = node("div", "adm-pool-summary");
    summary.id = `pool-${key}`;
    const actions = node("div", "adm-pool-actions");
    const count = node("span");
    count.id = `reclaimable-${key}`;
    const button = node("button", "btn btn-ghost", "回收空闲会话");
    button.type = "button";
    button.id = `reclaim-${key}`;
    button.setAttribute("aria-label", `回收${label}空闲会话`);
    button.addEventListener("click", () => reclaimPool(key));
    actions.append(count, button);
    card.append(summary, actions);
    $("#pool-cards").append(card);

    const group = node("fieldset");
    group.append(node("legend", "", label));
    for (const [field, title] of Object.entries(POOL_FIELDS)) {
      const wrap = node("label", "field");
      const input = node("input");
      input.type = "number";
      input.name = `${key}_${field}`;
      input.min = "1";
      input.max = String(field === "limit" ? capacity - 1 : 720);
      input.required = true;
      wrap.append(node("span", "", title), input);
      group.append(wrap);
    }
    $("#pool-fields").append(group);
  }
}

function renderPools() {
  const { session_pools: pools, session_policy: policy, live_sessions: live } = data.system;
  if (!policy) return;
  if (!$("#pool-guest")) initPools(policy.capacity);
  const total = pools.guest.limit + pools.account.limit;
  $("#capacity-meta").textContent = `当前占用 ${live} 个 · 已分配 ${total} / ${policy.capacity} 个名额 · 模型并发另计`;
  const alerts = [];
  for (const [key, label] of Object.entries(POOLS)) {
    const p = pools[key];
    const full = !p.available;
    const high = p.live >= p.high_water;
    const recent = p.last_refused_at && data.site.generated_at - p.last_refused_at < 300;
    const level = full ? "critical" : high || recent ? "warning" : "ok";
    const status = p.live > p.limit ? "超出新上限" : full ? "暂无空位" : high ? "高负载" : recent ? "近期有拒绝" : "正常";
    if (full) alerts.push(`${label}暂无空位，已有会话可继续使用。`);
    else if (recent) alerts.push(`${label}近 5 分钟内出现过容量不足，目前已恢复接入。`);
    const summary = $(`#pool-${key}`);
    const head = node("div", "adm-tile-head");
    head.append(node("h3", "", label + "会话"), badge(level, status));
    const value = node("div", "adm-pool-value");
    value.append(node("strong", "", `${p.live} / ${p.limit}`), node("span", "", `剩余 ${p.available} · 处理中 ${p.busy}`));
    const meter = node("progress", `adm-pool-meter adm-${level}`);
    meter.setAttribute("aria-label", `${label}会话占用`);
    meter.max = p.limit;
    meter.value = Math.min(p.limit, p.live);
    const whenRefused = p.last_refused_at ? ` · 最近拒绝 ${when(p.last_refused_at)}` : "";
    summary.replaceChildren(
      head, value, meter,
      node("p", "adm-tile-detail", `空闲 ${p.idle_s / 60} 分钟回收 · 占用达 ${p.high_water} 个时缩短至 ${p.pressure_idle_s / 60} 分钟`),
      node("p", "adm-tile-detail", `已回收 ${number(p.evictions)} 次 · 满额拒绝 ${number(p.refusals)} 次${whenRefused}`),
    );
    $(`#reclaimable-${key}`).textContent = `可回收 ${p.reclaimable} 个`;
    $(`#reclaim-${key}`).disabled = savingPools || !p.reclaimable;
    if (draftRevision === null) {
      for (const [field, value] of Object.entries({
        limit: p.limit, idle_minutes: p.idle_s / 60, pressure_idle_minutes: p.pressure_idle_s / 60,
      })) poolForm.elements[`${key}_${field}`].value = value;
    }
  }
  showError(alerts.join(" "), "#capacity-alert");
  updatePoolDraft();
}

function poolValues(key) {
  return Object.fromEntries(Object.keys(POOL_FIELDS).map((field) => [
    field, poolForm.elements[`${key}_${field}`].valueAsNumber,
  ]));
}

function updatePoolDraft() {
  const { capacity, revision } = data.system.session_policy;
  const total = poolValues("guest").limit + poolValues("account").limit;
  const stale = draftRevision !== null && draftRevision !== revision;
  const over = total > capacity;
  const budget = $("#pool-budget");
  budget.textContent = stale ? "策略已更新，请放弃修改后重新编辑" : `分配合计 ${Number.isFinite(total) ? total : "—"} / ${capacity}`;
  budget.className = stale || over ? "adm-critical" : "adm-hint";
  $("#pool-save").disabled = savingPools || stale || draftRevision === null || over;
  $("#pool-discard").disabled = savingPools || draftRevision === null;
  $("#pool-reset").disabled = savingPools || stale;
}

poolForm.addEventListener("input", () => {
  draftRevision ??= data.system.session_policy.revision;
  $("#pool-result").textContent = "";
  showError("", "#pool-error");
  updatePoolDraft();
});
$("#pool-discard").addEventListener("click", () => {
  draftRevision = null;
  showError("", "#pool-error");
  renderPools();
});

function describePolicy(policy) {
  return Object.entries(POOLS).map(([key, label]) => {
    const p = policy[key];
    return `${label}上限 ${p.limit}，常规空闲 ${p.idle_minutes} 分钟，高负载空闲 ${p.pressure_idle_minutes} 分钟`;
  }).join("\n");
}

poolForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if ($("#pool-save").disabled) return;
  const values = { guest: poolValues("guest"), account: poolValues("account") };
  for (const [key, label] of Object.entries(POOLS)) {
    if (values[key].pressure_idle_minutes > values[key].idle_minutes) {
      showError(`${label}的高负载空闲时间不能超过常规空闲时间。`, "#pool-error");
      return;
    }
  }
  if (confirm(`保存后立即生效，符合新条件的空闲会话可能被回收。\n${describePolicy(values)}`)) {
    changePools("", { revision: draftRevision, ...values });
  }
});
$("#pool-reset").addEventListener("click", () => {
  const policy = data.system.session_policy;
  if (confirm(`恢复以下默认策略并放弃未保存的修改？\n${describePolicy(policy.defaults)}`)) {
    changePools("/reset", { revision: policy.revision });
  }
});

function reclaimPool(key) {
  const pool = data.system.session_pools[key];
  if (confirm(`回收空闲至少 ${pool.pressure_idle_s / 60} 分钟的${POOLS[key]}会话？当前预计 ${pool.reclaimable} 个。\n将重新检查空闲时间，跳过处理中的会话。未保存的对话上下文会清除。`)) {
    changePools("/reclaim", { pool: key, revision: data.system.session_policy.revision });
  }
}

async function changePools(path, body) {
  if (savingPools) return;
  savingPools = true;
  for (const field of poolForm.querySelectorAll("fieldset")) field.disabled = true;
  renderPools();
  showError("", "#pool-error");
  $("#pool-result").textContent = "正在处理…";
  try {
    const result = await call("/api/admin/session-pools" + path, {
      method: path ? "POST" : "PUT", body: JSON.stringify(body),
    });
    if (!body.pool) draftRevision = null;
    Object.assign(data.system, result);
    $("#pool-result").textContent = body.pool
      ? `已回收 ${result.reclaimed} 个${POOLS[body.pool]}会话。`
      : path ? "已恢复默认会话策略。" : "会话策略已生效。";
  } catch (error) {
    $("#pool-result").textContent = "";
    showError(error.message, "#pool-error");
  } finally {
    savingPools = false;
    for (const field of poolForm.querySelectorAll("fieldset")) field.disabled = false;
    renderPools();
    await load();
  }
}

// ---------- checks and events ----------

function renderChecks() {
  const { monitor, site } = data;
  const rows = $("#check-rows");
  rows.replaceChildren();
  const checks = monitor?.checks || [];
  for (const check of checks) {
    const row = node("tr");
    const status = node("td");
    status.append(badge(check.level));
    row.append(
      node("td", "", check.label || check.name),
      status,
      node("td", "", check.summary || ""),
      node("td", "", check.level === "ok" ? "—" : when(check.since)),
    );
    rows.append(row);
  }
  if (!checks.length) {
    const row = node("tr");
    const cell = node("td", "adm-empty", "暂无服务器监控报告。");
    cell.colSpan = 4;
    row.append(cell);
    rows.append(row);
  }
  const channels = monitor?.channels?.length ? monitor.channels.join("、") : "未配置告警渠道";
  $("#monitor-meta").textContent = monitor?.generated_at
    ? `由服务器监控每 5 分钟生成 · 告警渠道：${channels}` +
      (monitor.delivery?.last_error ? ` · 最近一次发送失败：${monitor.delivery.last_error}` : "")
    : "";
  const events = $("#events");
  events.replaceChildren();
  for (const event of site.events) {
    const item = node("li");
    item.append(badge(event.level === "critical" ? "critical" : event.level === "warning" ? "warning" : "info"));
    const detail = event.detail?.reason ? `：${event.detail.reason}` : "";
    item.append(node("span", "", ` ${when(event.at)} · ${EVENTS[event.kind] || event.kind}${detail}`));
    events.append(item);
  }
  if (!site.events.length) events.append(node("li", "adm-empty", "近 24 小时没有费用事件。"));
}

// ---------- usage chart ----------

function hourLabel(start) {
  return new Date(start * 1000).toLocaleString("zh-CN", {
    timeZone: ZONE,
    hour: "2-digit",
    hour12: false,
  });
}

function renderUsage() {
  const hours = data.hourly;
  const peak = Math.max(1, ...hours.map((hour) => hour.tokens));
  const chart = $("#chart");
  chart.replaceChildren();
  const plot = node("div", "adm-plot");
  const tooltip = $("#tooltip");
  hours.forEach((hour, index) => {
    const column = node("div", "adm-col");
    const bar = node("div", hour.errors ? "adm-bar adm-bar-errors" : "adm-bar");
    bar.style.height = `${hour.tokens ? Math.max(2, (100 * hour.tokens) / peak) : 0}%`;
    column.tabIndex = 0;
    const text = `${hourLabel(hour.start)}：${number(hour.tokens)} token，调用 ${hour.calls} 次${hour.errors ? `，失败 ${hour.errors} 次` : ""}`;
    column.setAttribute("aria-label", text);
    const show = () => {
      tooltip.textContent = text;
      tooltip.hidden = false;
      const box = column.getBoundingClientRect();
      tooltip.style.left = `${Math.min(window.innerWidth - 220, Math.max(8, box.left + window.scrollX - 80))}px`;
      tooltip.style.top = `${box.top + window.scrollY - 40}px`;
    };
    const hide = () => {
      tooltip.hidden = true;
    };
    column.addEventListener("mouseenter", show);
    column.addEventListener("focus", show);
    column.addEventListener("mouseleave", hide);
    column.addEventListener("blur", hide);
    column.append(bar);
    if (index % 4 === 0 || index === hours.length - 1) column.append(node("span", "adm-tick", hourLabel(hour.start)));
    plot.append(column);
  });
  const axis = node("div", "adm-axis");
  axis.append(node("span", "", number(peak)), node("span", "", "0"));
  chart.append(axis, plot);
  const total = hours.reduce((sum, hour) => sum + hour.tokens, 0);
  $("#usage-meta").textContent = `合计 ${number(total)} token；峰值 ${number(peak)} token/小时；有失败调用的小时以斜纹显示。`;
  const rows = $("#hour-rows");
  rows.replaceChildren();
  for (const hour of [...hours].reverse()) {
    const row = node("tr");
    row.append(
      node("td", "", `${when(hour.start)}`),
      node("td", "adm-num", number(hour.tokens)),
      node("td", "adm-num", number(hour.calls)),
      node("td", "adm-num", number(hour.errors)),
    );
    rows.append(row);
  }
  const top = $("#top-rows");
  top.replaceChildren();
  for (const account of data.top_accounts) {
    const row = node("tr");
    row.append(
      node("td", "", account.email || "（已注销）"),
      node("td", "adm-num", number(account.tokens)),
      node("td", "adm-num", number(account.calls)),
    );
    top.append(row);
  }
  if (!data.top_accounts.length) {
    const row = node("tr");
    const cell = node("td", "adm-empty", "今日暂无模型调用。");
    cell.colSpan = 3;
    row.append(cell);
    top.append(row);
  }
}

// ---------- cost controls ----------

function renderControls(force = false) {
  const { site, settings } = data;
  $("#pause-state").textContent = site.paused
    ? `模型调用已暂停（${site.paused.auto ? "异常消耗自动暂停" : `由 ${site.paused.by} 手动暂停`}，${when(site.paused.at)}）：${site.paused.reason}`
    : "模型调用正常运行。";
  $("#pause-box").classList.toggle("adm-paused", Boolean(site.paused));
  $("#pause").hidden = Boolean(site.paused);
  $("#resume").hidden = !site.paused;
  const fields = $("#settings-fields");
  // Keep what the administrator is typing across auto-refreshes.
  if (fields.childElementCount && !force) return;
  fields.replaceChildren();
  for (const [key, label, hint, kind] of SETTINGS) {
    const field = node("label", "field");
    field.append(node("span", "", label));
    const input = node("input");
    input.name = key;
    input.dataset.kind = kind;
    input.value = settings.effective[key];
    if (kind !== "text") {
      input.inputMode = kind === "int" ? "numeric" : "decimal";
    } else {
      input.maxLength = 8;
    }
    const overridden = key in settings.overrides;
    field.append(input);
    field.append(
      node(
        "small",
        "adm-hint",
        `${hint}${overridden ? ` · 已覆盖，配置默认 ${settings.defaults[key]}` : ""}`,
      ),
    );
    fields.append(field);
  }
}

$("#settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("", "#settings-error");
  const changes = {};
  for (const input of $("#settings-fields").querySelectorAll("input")) {
    const current = data.settings.effective[input.name];
    const raw = input.value.trim();
    if (input.dataset.kind === "text") {
      if (raw !== current) changes[input.name] = raw;
      continue;
    }
    const value = Number(raw);
    if (raw === "" || !Number.isFinite(value)) {
      showError(`「${input.closest("label").firstChild.textContent}」需要填写数字。`, "#settings-error");
      input.focus();
      return;
    }
    if (value !== current) changes[input.name] = value;
  }
  if (!Object.keys(changes).length) {
    showError("没有修改。", "#settings-error");
    return;
  }
  try {
    await call("/api/admin/settings", { method: "PUT", body: JSON.stringify(changes) });
    await load(true);
  } catch (error) {
    showError(error.message, "#settings-error");
  }
});

$("#settings-reset").addEventListener("click", async () => {
  if (!confirm("将费用控制恢复为 config.yaml 中的默认设置？会话策略保持不变。")) return;
  try {
    await call("/api/admin/settings/reset", { method: "POST" });
    await load(true);
  } catch (error) {
    showError(error.message, "#settings-error");
  }
});

$("#pause").addEventListener("click", async () => {
  if (!confirm("暂停后，所有账号的真实模型调用都会被拒绝，直到手动恢复。确定暂停？")) return;
  try {
    await call("/api/admin/models/pause", {
      method: "POST",
      body: JSON.stringify({ reason: $("#pause-reason").value.trim() }),
    });
    $("#pause-reason").value = "";
    await load();
  } catch (error) {
    showError(error.message);
  }
});

$("#resume").addEventListener("click", async () => {
  try {
    await call("/api/admin/models/resume", { method: "POST" });
    await load();
  } catch (error) {
    showError(error.message);
  }
});

// ---------- accounts ----------

async function loadAccounts() {
  const query = encodeURIComponent($("#account-query").value.trim());
  const result = await call(`/api/admin/accounts?q=${query}&offset=${accountOffset}&limit=50`);
  const rows = $("#account-rows");
  rows.replaceChildren();
  for (const account of result.items) {
    const row = node("tr");
    const state = node("td");
    state.append(account.suspended ? badge("critical", "已暂停") : badge("ok", "可用"));
    if (account.suspended) state.append(node("small", "adm-hint", ` ${account.suspended.reason}`));
    const actions = node("td", "adm-actions");
    const toggle = node("button", "btn btn-text", account.suspended ? "恢复调用" : "暂停调用");
    toggle.type = "button";
    toggle.addEventListener("click", () => accountAction(account, account.suspended ? "unsuspend" : "suspend"));
    const grant = node("button", "btn btn-text", "调整额度");
    grant.type = "button";
    grant.addEventListener("click", () => accountAction(account, "grant"));
    const logout = node("button", "btn btn-text", "强制下线");
    logout.type = "button";
    logout.disabled = !account.logins;
    logout.addEventListener("click", () => accountAction(account, "logout"));
    actions.append(toggle, grant, logout);
    const quota = account.quota;
    const extras = [];
    if (quota.bonus) extras.push(`追加 ${number(quota.bonus)}`);
    if (quota.subscription_limit) extras.push(`当月订阅剩 ${number(quota.subscription_remaining)}`);
    row.append(
      node("td", "", account.email),
      node("td", "", new Date(account.created_at).toLocaleDateString("zh-CN", { timeZone: ZONE })),
      node("td", "adm-num", number(account.tokens_today)),
      node(
        "td",
        "adm-num",
        `${number(quota.used)} / ${quota.limit === null ? "不限额" : number(quota.limit)}${extras.length ? `（${extras.join("，")}）` : ""}`,
      ),
      node("td", "adm-num", String(account.logins)),
      state,
      actions,
    );
    rows.append(row);
  }
  if (!result.items.length) {
    const row = node("tr");
    const cell = node("td", "adm-empty", "没有匹配的账号。");
    cell.colSpan = 7;
    row.append(cell);
    rows.append(row);
  }
  const end = Math.min(result.total, accountOffset + result.items.length);
  $("#accounts-meta").textContent = `共 ${result.total} 个账号，显示 ${result.total ? accountOffset + 1 : 0}–${end}`;
  $("#accounts-prev").disabled = accountOffset === 0;
  $("#accounts-next").disabled = end >= result.total;
}

async function accountAction(account, action) {
  const base = `/api/admin/accounts/${encodeURIComponent(account.user_id)}`;
  let body = {};
  if (action === "suspend") {
    const reason = prompt(`暂停账号「${account.email}」的模型调用。原因（可选）：`, "");
    if (reason === null) return;
    body = { reason };
  } else if (action === "grant") {
    const raw = prompt(
      `为账号「${account.email}」追加额度（token，可为负数以收回追加部分）：`,
      "100000",
    );
    if (raw === null) return;
    const tokens = Number(raw);
    if (!Number.isInteger(tokens) || tokens === 0) {
      showError("额度需要填写非零整数。");
      return;
    }
    body = { tokens };
  } else if (action === "logout") {
    if (!confirm(`结束账号「${account.email}」在所有设备上的登录？`)) return;
  }
  try {
    await call(`${base}/${action}`, { method: "POST", body: JSON.stringify(body) });
    showError("");
    await Promise.all([loadAccounts(), load()]);
  } catch (error) {
    showError(error.message);
  }
}

$("#account-search").addEventListener("submit", (event) => {
  event.preventDefault();
  accountOffset = 0;
  loadAccounts().catch((error) => showError(error.message));
});
$("#accounts-prev").addEventListener("click", () => {
  accountOffset = Math.max(0, accountOffset - 50);
  loadAccounts().catch((error) => showError(error.message));
});
$("#accounts-next").addEventListener("click", () => {
  accountOffset += 50;
  loadAccounts().catch((error) => showError(error.message));
});

// ---------- system ----------

function auditDetail({ action, detail }) {
  if (action === "update_sessions" || action === "reset_sessions") {
    return Object.entries(POOLS).map(([key, label]) => {
      const before = detail.before[key], after = detail.after[key];
      const changes = Object.keys(POOL_FIELDS)
        .filter((field) => before[field] !== after[field])
        .map((field) => `${POOL_FIELDS[field]} ${before[field]} → ${after[field]}`);
      return changes.length ? `${label} · ${changes.join("，")}` : "";
    }).filter(Boolean).join(" / ") || "生效值未变";
  }
  if (action === "reclaim_sessions") {
    return `${POOLS[detail.pool]} · 空闲至少 ${detail.idle_minutes} 分钟 · 回收 ${detail.reclaimed} 个`;
  }
  return Object.entries(detail).map(([key, value]) => `${key}=${value}`).join("，");
}

function renderSystem() {
  const system = data.system;
  const facts = [
    ["进程启动", `${when(system.started_at)}（已运行 ${duration(system.uptime_s)}）`],
    ["实例编号", system.instance],
    ["内存中的会话", String(system.live_sessions)],
    ["账号总数", number(system.accounts)],
    ["Python", system.python],
  ];
  if (system.disk) {
    const percent = Math.round((100 * system.disk.free) / system.disk.total);
    facts.push(["数据盘可用", `${bytes(system.disk.free)} / ${bytes(system.disk.total)}（${percent}%）`]);
  }
  if (system.release) {
    const release = system.release;
    facts.push([
      "发布版本",
      release.commit || release.error || JSON.stringify(release).slice(0, 160),
    ]);
    if (release.deployed_at) facts.push(["部署时间", String(release.deployed_at)]);
  }
  const list = $("#system-facts");
  list.replaceChildren();
  for (const [term, value] of facts) {
    const item = node("div");
    item.append(node("dt", "", term), node("dd", "", value));
    list.append(item);
  }
  const rows = $("#audit-rows");
  rows.replaceChildren();
  for (const entry of data.audit) {
    const row = node("tr");
    const detail = auditDetail(entry);
    row.append(
      node("td", "", when(entry.at)),
      node("td", "", entry.admin),
      node("td", "", ACTIONS[entry.action] || entry.action),
      node("td", "adm-detail", detail || "—"),
    );
    rows.append(row);
  }
  if (!data.audit.length) {
    const row = node("tr");
    const cell = node("td", "adm-empty", "暂无操作记录。");
    cell.colSpan = 4;
    row.append(cell);
    rows.append(row);
  }
}

let overviewRequest = 0;
async function load(force = false) {
  const request = ++overviewRequest;
  try {
    const overview = await call("/api/admin/overview");
    if (request !== overviewRequest) return;
    data = overview;
  } catch (error) {
    if (request !== overviewRequest) return;
    showError(error.message);
    return;
  }
  showError("");
  $("#meta").textContent = `已登录管理员 ${data.admin} · 更新于 ${when(data.site.generated_at)}`;
  renderTiles();
  renderPools();
  notices.refresh(data.system.accounts);
  renderChecks();
  renderUsage();
  renderControls(force);
  renderSystem();
  renderAccountSettings(force);
  renderProbe(force);
  renderAfdianMeta(data.afdian);
}

function renderAccountSettings(force = false) {
  const input = $("#registration-tokens");
  if (force || !input.dataset.dirty) input.value = data.registration_free_tokens;
}

function renderProbe(force = false) {
  const probe = data.model_probe;
  if (!probe) return;
  const input = $("#probe-interval");
  if (force || !input.dataset.dirty) input.value = probe.interval_min;
  const latest = probe.latest;
  const labels = {success: "成功", failure: "失败", skipped: "被全站保护阻止"};
  $("#probe-result").textContent = (probe.running ? "检测进行中… " : "") +
    (latest ? `最近检测 ${when(latest.completed_at)}：${labels[latest.status]} · ${latest.latency_ms} ms${latest.error ? ` · ${latest.error}` : ""}` : "尚未执行检测") +
    (probe.next_at ? `；下次约 ${when(probe.next_at)}` : "；定时检测已关闭");
  const rows = $("#probe-history");
  rows.replaceChildren();
  for (const result of probe.history) {
    const row = node("tr");
    for (const value of [when(result.completed_at), result.model || result.provider, labels[result.status] + (result.error ? `（${result.error}）` : ""), `${result.latency_ms} ms`, result.by === "timer" ? "定时" : result.by]) row.append(node("td", "", value));
    rows.append(row);
  }
}

for (const id of ["#registration-tokens", "#probe-interval"]) $(id).addEventListener("input", () => { $(id).dataset.dirty = "true"; });

$("#registration-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#registration-tokens");
  if (!event.target.reportValidity()) return;
  try {
    await call("/api/admin/registration-allowance", {method: "PUT", body: JSON.stringify({tokens: Number(input.value)})});
    delete input.dataset.dirty;
    $("#allowance-result").textContent = "新账号默认免费额度已保存。";
    await load();
  } catch (error) { showError(error.message); }
});

let distribution = null;
try { distribution = JSON.parse(sessionStorage.getItem("zhiming.pendingDistribution") || "null"); } catch { /* Optional recovery across a page refresh. */ }
$("#distribution-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!event.target.reportValidity()) return;
  const tokens = Number($("#distribution-tokens").value);
  if (!distribution) {
    if (!confirm(`向所有现有有限额账号每人追加 ${number(tokens)} token？不限额账号跳过。`)) return;
    distribution = {tokens, request_id: crypto.randomUUID()};
    try { sessionStorage.setItem("zhiming.pendingDistribution", JSON.stringify(distribution)); } catch { /* Retry in this page still retains the request id. */ }
  } else if (distribution.tokens !== tokens) {
    showError("上次发放结果尚未确认，请先用相同额度重试，避免重复发放。"); return;
  }
  const button = event.target.querySelector("button"); button.disabled = true;
  try {
    const result = await call("/api/admin/accounts/distribute", {method: "POST", body: JSON.stringify(distribution)});
    distribution = null;
    try { sessionStorage.removeItem("zhiming.pendingDistribution"); } catch { /* Optional storage. */ }
    $("#allowance-result").textContent = `已向 ${result.recipients} 个账号每人追加 ${number(result.tokens)} token${result.replayed ? "（已确认先前提交成功，未重复发放）" : ""}。`;
    await Promise.all([load(), loadAccounts()]);
  } catch (error) { showError(`${error.message}；可用相同额度重试，不会重复发放。`); }
  finally { button.disabled = false; }
});

$("#probe-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!event.target.reportValidity()) return;
  try {
    await call("/api/admin/model-probe", {method: "PUT", body: JSON.stringify({minutes: Number($("#probe-interval").value)})});
    delete $("#probe-interval").dataset.dirty;
    await load();
  } catch (error) { showError(error.message); }
});

$("#probe-run").addEventListener("click", async () => {
  const button = $("#probe-run"); button.disabled = true;
  $("#probe-result").textContent = "正在发送小型真实请求，请稍候…";
  try {
    await call("/api/admin/model-probe/run", {method: "POST", body: "{}"});
    await load();
  } catch (error) { showError(error.message); }
  finally { button.disabled = false; }
});

// ---------- afdian ----------

const AFDIAN_STATUS_LABELS = {
  credited: ["ok", "已到账"],
  tip_recorded: ["info", "清茶赞赏"],
  unmatched: ["warning", "待绑定"],
  ignored: ["unknown", "已忽略"],
};

function renderAfdianMeta(stats) {
  const meta = $("#afdian-meta");
  if (!meta) return;
  if (!stats || !stats.enabled) {
    meta.textContent = "爱发电尚未配置（在服务器环境变量填入 AFDIAN_* 后启用）。";
    return;
  }
  const syncNote = stats.last_sync_at
    ? `上次同步 ${when(stats.last_sync_at)}${stats.last_sync_error ? `（失败：${stats.last_sync_error}）` : ""}`
    : "尚未手动同步";
  meta.textContent =
    `共 ${number(stats.total_orders)} 单（已入账 ${number(stats.fulfilled_orders)}，待绑定 ${number(stats.unmatched_orders)}），` +
    `累计发放 ${number(stats.total_tokens_granted)} token · Webhook ${stats.webhook_configured ? "已配密钥" : "未配密钥"} · ${syncNote}`;
}

async function loadAfdianOrders() {
  const rows = $("#afdian-rows");
  if (!rows) return;
  const status = encodeURIComponent($("#afdian-status")?.value || "");
  const query = encodeURIComponent($("#afdian-query")?.value.trim() || "");
  const result = await call(`/api/admin/afdian/orders?status=${status}&q=${query}&limit=50`);
  renderAfdianMeta(result.stats);
  rows.replaceChildren();
  for (const order of result.items) {
    const row = node("tr");
    const statusCell = node("td");
    const [lvl, label] = AFDIAN_STATUS_LABELS[order.process_status] || ["unknown", order.process_status];
    statusCell.append(badge(lvl, label));
    if (order.tokens_granted > 0) {
      statusCell.append(node("small", "adm-hint", ` +${number(order.tokens_granted)}`));
    }
    const actions = node("td", "adm-actions");
    if (order.process_status === "unmatched") {
      const bindBtn = node("button", "btn btn-text", "手动绑定");
      bindBtn.type = "button";
      bindBtn.addEventListener("click", async () => {
        const target = prompt(`将订单 ${order.out_trade_no}（${order.plan_name} ¥${order.total_amount}）绑定到哪个知命账号（填写注册邮箱或 acct-...）：`, order.remark || "");
        if (!target || !target.trim()) return;
        try {
          const res = await call(`/api/admin/afdian/orders/${encodeURIComponent(order.out_trade_no)}/bind`, {
            method: "POST",
            body: JSON.stringify({ account: target.trim() }),
          });
          $("#afdian-result").textContent = `订单 ${order.out_trade_no} 已绑定并入账（+${number(res.order?.tokens_granted || 0)} token）。`;
          await Promise.all([load(), loadAccounts(), loadAfdianOrders()]);
        } catch (error) {
          showError(error.message);
        }
      });
      actions.append(bindBtn);
    } else {
      actions.append(node("span", "adm-hint", "—"));
    }
    row.append(
      node("td", "", order.out_trade_no),
      node("td", "", order.plan_name),
      node("td", "adm-num", `¥${order.total_amount} / ${order.month} 月`),
      node("td", "", order.email || (order.user_id ? `${order.user_id}（已注销）` : "—")),
      node("td", "", order.remark || "—"),
      statusCell,
      node("td", "", when(order.credited_at || order.received_at)),
      actions,
    );
    rows.append(row);
  }
  if (!result.items.length) {
    const row = node("tr");
    const cell = node("td", "adm-empty", "暂无爱发电订单记录。");
    cell.colSpan = 8;
    row.append(cell);
    rows.append(row);
  }
}

$("#afdian-sync")?.addEventListener("click", async () => {
  const btn = $("#afdian-sync");
  btn.disabled = true;
  $("#afdian-result").textContent = "正在从爱发电拉取近期订单…";
  try {
    const res = await call("/api/admin/afdian/sync", { method: "POST", body: "{}" });
    const s = res.sync || {};
    $("#afdian-result").textContent =
      `同步完成：核查 ${number(s.checked)} 单，新到账 ${number((s.credited || 0) + (s.tip_recorded || 0))} 单，待绑定 ${number(s.unmatched)} 单，已存在跳过 ${number(s.replayed)} 单。`;
    await Promise.all([load(), loadAccounts(), loadAfdianOrders()]);
  } catch (error) {
    showError(error.message);
    $("#afdian-result").textContent = "";
  } finally {
    btn.disabled = false;
  }
});

$("#afdian-filter")?.addEventListener("click", () => {
  loadAfdianOrders().catch((error) => showError(error.message));
});
$("#afdian-status")?.addEventListener("change", () => {
  loadAfdianOrders().catch((error) => showError(error.message));
});

// ---------- free quota requests ----------

const quotaRequestLabels = {
  pending: "待审核",
  needs_details: "需补充",
  approved: "已到账",
  closed: "未通过",
};
let quotaRequestOffset = 0;
let quotaOffer = null;

function quotaRequestAction(card, item, status, reply, verified) {
  return async (event) => {
    const target = event.currentTarget;
    const buttons = card.querySelectorAll("button");
    const result = $("#quota-request-result");
    const note = reply.value.trim();
    if (status !== "approved" && !note) {
      result.textContent = "请填写给申请人的处理意见。";
      reply.focus();
      return;
    }
    if (status === "approved" && verified && !verified.checked) {
      result.textContent = "请先确认已人工核对 GitHub 申请。";
      verified.focus();
      return;
    }
    buttons.forEach((button) => { button.disabled = true; });
    result.textContent = "";
    try {
      const review = await call("/api/admin/quota-requests/" + encodeURIComponent(item.user_id) + "/review", {
        method: "POST",
        body: JSON.stringify({
          revision: item.revision,
          status,
          reply: note,
          verified_github: verified?.checked ?? false,
        }),
      });
      result.textContent = status === "approved"
        ? "已向 " + item.email + " 发放 " + number(review.awarded_tokens) + " Token。"
        : "已更新 " + item.email + " 的申请。";
      await Promise.all([loadQuotaRequests(), loadAccounts(), load()]);
    } catch (error) {
      result.textContent = error.message;
      buttons.forEach((button) => { button.disabled = false; });
      target.focus();
    }
  };
}

function quotaRequestCard(item) {
  const card = node("article", "adm-quota-card");
  const heading = node("div", "adm-quota-heading");
  heading.append(
    node("strong", "", item.email),
    badge(item.status === "approved" ? "ok" : "info", quotaRequestLabels[item.status]),
  );
  card.append(heading, node("p", "adm-hint", when(item.updated_at)));
  if (item.source === "github") {
    const action = item.fork_url ? "Fork" : "Star";
    const profile = node("a", "", "GitHub " + action + " · @" + item.github_login);
    profile.href = "https://github.com/" + encodeURIComponent(item.github_login);
    profile.target = "_blank";
    profile.rel = "noopener noreferrer";
    card.append(profile);
    if (item.fork_url) {
      const fork = node("a", "adm-quota-fork-link", "查看 Fork 仓库");
      fork.href = item.fork_url;
      fork.target = "_blank";
      fork.rel = "noopener noreferrer";
      card.append(fork);
    }
  } else {
    card.append(node("p", "adm-hint", "体验反馈"));
  }
  if (item.message) card.append(node("p", "adm-quota-message", item.message));
  if (item.reply) card.append(node("p", "adm-quota-message", item.reply));
  if (item.awarded_tokens) {
    card.append(node("p", "adm-hint", "已发放 " + number(item.awarded_tokens) + " Token"));
  }
  if (item.status !== "pending") return card;

  const review = node("details", "adm-quota-review");
  review.append(node("summary", "", "处理申请"));
  let verified = null;
  if (item.source === "github") {
    const check = node("label", "check");
    verified = node("input");
    verified.type = "checkbox";
    const proof = item.fork_url ? "Fork 与原仓库的关系及申请人归属" : "Star 记录与申请人归属";
    check.append(verified, node("span", "", "已核对 " + proof));
    review.append(check);
  }
  const label = node("label", "field");
  const reply = node("textarea");
  reply.rows = 3;
  reply.maxLength = 600;
  label.append(node("span", "", "给申请人的处理意见"), reply);
  review.append(label);
  const actions = node("div", "btn-row");
  for (const [status, text, style] of [
    ["approved", "通过并发放", "btn-primary"],
    ["needs_details", "请用户补充", "btn-ghost"],
    ["closed", "关闭申请", "btn-ghost"],
  ]) {
    const button = node("button", "btn " + style, text);
    button.type = "button";
    button.addEventListener("click", quotaRequestAction(card, item, status, reply, verified));
    actions.append(button);
  }
  review.append(actions);
  card.append(review);
  return card;
}

async function loadQuotaRequests() {
  const filter = $("#quota-request-filter").value;
  const result = await call("/api/admin/quota-requests?status=" + encodeURIComponent(filter) + "&offset=" + quotaRequestOffset);
  quotaOffer = result.offer;
  $("#quota-request-meta").textContent = "待审核 " + number(result.counts.pending)
    + " · 每次审核通过后发放 " + number(quotaOffer.tokens) + " Token";
  const toggle = $("#quota-request-toggle");
  toggle.textContent = quotaOffer.enabled ? "暂停申请" : "开放申请";
  toggle.disabled = false;
  $("#quota-request-list").replaceChildren(...(result.items.length
    ? result.items.map(quotaRequestCard)
    : [node("p", "adm-hint", "这里还没有申请。")]));
  $("#quota-request-prev").disabled = quotaRequestOffset === 0;
  $("#quota-request-next").disabled = !result.more;
}

function refreshQuotaRequests() {
  loadQuotaRequests().catch((error) => {
    $("#quota-request-result").textContent = error.message;
  });
}

$("#quota-request-filter").addEventListener("change", () => {
  quotaRequestOffset = 0;
  refreshQuotaRequests();
});
$("#quota-request-prev").addEventListener("click", () => {
  quotaRequestOffset = Math.max(0, quotaRequestOffset - 50);
  refreshQuotaRequests();
});
$("#quota-request-next").addEventListener("click", () => {
  quotaRequestOffset += 50;
  refreshQuotaRequests();
});
$("#quota-request-toggle").addEventListener("click", async (event) => {
  const toggle = event.currentTarget;
  toggle.disabled = true;
  try {
    await call("/api/admin/quota-requests/setting", {
      method: "PUT",
      body: JSON.stringify({ enabled: !quotaOffer.enabled }),
    });
    await loadQuotaRequests();
  } catch (error) {
    $("#quota-request-result").textContent = error.message;
  } finally {
    toggle.disabled = false;
  }
});

const notices = initAdminNotices();

function schedule() {
  clearInterval(timer);
  if ($("#auto-refresh").checked) timer = setInterval(() => load(), 30000);
}

$("#refresh").addEventListener("click", () => {
  connectReplies();
  load();
  loadAccounts().catch((error) => showError(error.message));
  loadAfdianOrders().catch((error) => showError(error.message));
  refreshQuotaRequests();
});
$("#auto-refresh").addEventListener("change", schedule);

load(true).then(() => {
  loadAccounts().catch((error) => showError(error.message));
  loadAfdianOrders().catch((error) => showError(error.message));
  refreshQuotaRequests();
});
schedule();
