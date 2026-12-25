"use strict";

// The inbox never opens on its own and does not refresh the consultation or its draft.
function createInbox() {
  const bell = button("", "inbox-bell");
  const icon = svgNode("svg", {viewBox: "0 0 24 24", width: 21, height: 21, "aria-hidden": "true"});
  icon.append(svgNode("path", {d: "M5 10a7 7 0 0 1 14 0c0 5 2.5 6 2.5 7H2.5C2.5 16 5 15 5 10M10 20a2.3 2.3 0 0 0 4 0M12 1v2",
    fill: "none", stroke: "currentColor", "stroke-width": "1.6", "stroke-linecap": "round", "stroke-linejoin":"round"}));
  const count = node("span", "inbox-count");
  bell.id = "open-inbox";
  bell.title = "站内通知";
  bell.hidden = true;
  bell.setAttribute("aria-haspopup", "dialog");
  bell.append(icon, count);
  $("#open-history").after(bell);

  const box = node("dialog", "zm-dialog inbox-panel");
  box.setAttribute("aria-labelledby", "inbox-title");
  const head = node("header");
  const title = node("h2", "", "站内通知");
  title.id = "inbox-title";
  const action = button("全部标为已读", "btn btn-text");
  const close = button("×", "inbox-close");
  close.setAttribute("aria-label", "关闭通知");
  head.append(title, action, close);
  const error = node("div", "inbox-error");
  error.setAttribute("role", "alert");
  const list = node("div", "inbox-content");
  list.tabIndex = -1;
  box.append(head, error, list);
  document.body.append(box);

  let owner = null, epoch = 0, viewing = 0, latest = 0, before = 0, snapshot = "";
  let loading = false, checked = 0;
  const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("zhiming-inbox") : null;
  function badge(n) {
    count.hidden = !n;
    count.textContent = n > 99 ? "99+" : String(n);
    bell.setAttribute("aria-label", "站内通知，" + n + " 条未读");
  }
  function clear() {
    ++epoch;
    loading = false;
    viewing = latest = before = 0;
    snapshot = error.textContent = "";
    list.replaceChildren();
    action.disabled = true;
    title.textContent = "站内通知";
    action.textContent = "全部标为已读";
  }
  function bind(key) {
    if (owner === key) return;
    if (box.open) box.close();
    clear();
    owner = key;
    badge(0);
    bell.hidden = !owner;
    if (owner) update();
  }
  function displayPage(data) {
    if (viewing && data.active) return;
    if (viewing) error.textContent = "这条通知已撤回。";
    viewing = 0;
    title.textContent = "站内通知";
    action.textContent = "全部标为已读";
    action.disabled = !data.unread;
    if (!before) latest = data.items[0]?.id || 0;
    const stamp = JSON.stringify(data.items);
    if (snapshot === stamp) return;
    snapshot = stamp;
    list.replaceChildren();
    if (!data.items.length) list.append(node("p","inbox-empty",before ? "没有更早的通知。" : "暂无站内通知"));
    for (const n of data.items) {
      const row = button("", "inbox-row");
      const meta = node("span", "inbox-meta");
      meta.append(node("span", "inbox-kind", n.kind), node("span","",formatShanghaiTime(n.sent_at)),
        node("span", n.read_at ? "" : "inbox-unread", n.read_at ? "已读" : "未读"));
      row.append(meta, node("strong", "", n.title), node("span", "inbox-summary", n.summary));
      row.onclick = () => update(n.id);
      list.append(row);
    }
    function pager(label, cursor) {
      const b = button(label, "btn btn-text");
      b.onclick = () => { before = cursor; snapshot = ""; update(); };
      list.append(b);
    }
    if (before) pager("返回最新", 0);
    if (data.more) pager("更早的通知", data.items.at(-1).id);
  }
  function detail(n) {
    viewing = n.id;
    snapshot = "";
    title.textContent = "通知详情";
    action.textContent = "← 返回列表";
    action.disabled = false;
    list.replaceChildren(node("span","inbox-kind",n.kind), node("h3","",n.title),
      node("div","inbox-meta","知命管理台 · " + formatShanghaiTime(n.sent_at)), node("p","inbox-body",n.body));
    const label = {"/liuyao":"六爻问事", "/quota-request":"额度申请"}[n.destination];
    if (label && ["/liuyao", "/quota-request"].includes(n.destination)) {
      const link = node("a","btn btn-primary","前往" + label + " →");
      link.href = n.destination;
      link.target = "_blank";
      link.rel = "noopener";
      link.title = "在新标签页打开";
      list.append(link);
    }
    action.focus({preventScroll:true});
  }
  async function update(read = null, background = false) {
    if (!owner || (background && (loading || document.hidden))) return;
    const turn = ++epoch;
    const opened = box.open;
    const page = "/api/inbox?viewing=" + viewing + (before ? "&before=" + before : "");
    const path = read === "all" ? "/api/inbox/read-all?through=" + latest :
      read ? "/api/inbox/" + read + "/read" : opened ? page : "/api/inbox/unread";
    loading = true;
    checked = Date.now();
    if (read) action.disabled = true;
    try {
      const data = await api(path, {method: read ? "POST" : "GET", headers: {"X-Zhiming-Inbox":owner}});
      if (turn !== epoch) return;
      badge(data.unread);
      bell.title = "站内通知";
      error.textContent = "";
      if (!opened) return;
      if (read) channel?.postMessage("changed");
      if (read === "all") { before = 0; snapshot = ""; return update(); }
      if (read) detail(data);
      else displayPage(data);
      if (!background) list.scrollTop = 0;
    } catch (e) {
      if (turn !== epoch) return;
      if (e.status === 403 || e.status === 409) { bind(null); return; }
      if (!opened) { bell.title = "通知暂时无法更新，点击重试"; return; }
      if (e.status === 404 && typeof read === "number") { viewing = read; return update(); }
      action.disabled = !viewing && !latest;
      const retry = button("重新加载", "btn btn-text");
      retry.onclick = () => update();
      error.replaceChildren(e.message, retry);
    } finally { if (turn === epoch) loading = false; }
  }
  action.onclick = () => {
    if (viewing) { clear(); update(); }
    else if (latest) update("all");
  };
  bell.onclick = () => { clear(); box.showModal(); update(); };
  close.onclick = () => box.close();
  box.addEventListener("close", () => { if (!box.open) { clear(); update(null,true); } });
  if (channel) channel.onmessage = () => update(null,true);
  window.addEventListener("storage", (e) => {
    if (e.key === "zhiming.account" && e.newValue !== state?.account?.email) bind(null);
  });
  window.addEventListener("pagehide", () => bind(null));
  window.addEventListener("pageshow", (e) => { if (e.persisted) bind(state?.inbox_key); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && Date.now() - checked > 5000) update(null,true);
  });
  setInterval(() => update(null,true), 30000);
  return {bind};
}
