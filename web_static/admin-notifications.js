"use strict";

function initAdminNotices() {
  const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("zhiming-inbox") : null;
  const endpoint = "/api/admin/notifications";
  const form = $("#mail-form");
  const title = $("#mail-title"), body = $("#mail-body"), kind = $("#mail-kind");
  const toggle = $("#mail-history"), send = $("#mail-send");
  const picked = new Map();
  const templates = [
    ["六爻问事上线了", "现在可以在知命摇卦了。写下想问的事，点「连掷六次」就能成卦，也可以录入自己掷出的结果。起卦和查看卦象不消耗额度，使用真实模型解读或追问时才会消耗额度。", "功能更新", "/liuyao"],
    ["明晚将短暂停机维护", "明晚 23:00 至 23:20，知命将暂停生成新解读。已保存的解读和足迹会保留。维护结束后，刷新页面即可继续使用。", "系统公告", ""],
    ["你的免费额度申请需要补充信息", "请在「额度申请」中补充反馈内容，截图中请遮挡个人信息。", "账号消息", "/quota-request"],
  ];
  let total = null, preview = null, searchId = 0, historyId = 0;
  let offset = 0, query = "", sending = false, lastPage = 0;
  const error = (text = "") => showError(text, "#mail-error");
  const status = (text = "") => showError(text, "#mail-status");
  const selected = () => form.elements.audience.value === "selected";
  const post = (path, payload) => call(endpoint + path, {method: "POST", body: JSON.stringify(payload)});

  function mode(view) {
    form.hidden = view !== "form";
    $("#mail-confirm").hidden = view !== "confirm";
    $("#mail-log").hidden = view !== "log";
    toggle.hidden = view === "confirm";
    toggle.textContent = view === "log" ? "新建通知" : "发送记录";
    $("#mail-mode").textContent = {form:"新建通知", confirm:"确认通知", log:"发送记录"}[view];
    $("#mail-mode").focus({preventScroll:true});
    $("#mail-mode").scrollIntoView({block:"nearest"});
    error();
  }

  function counts() {
    $("#mail-title-count").textContent = title.value.length + " / 40";
    $("#mail-body-count").textContent = body.value.length + " / 300";
    $("#mail-count").textContent = selected()
      ? "已选 " + picked.size + " 个账号"
      : total === null ? "以预览为准" : "当前 " + number(total) + " 个账号";
  }

  function selection() {
    const chips = $("#mail-selected");
    chips.replaceChildren();
    for (const [id, email] of picked) {
      const remove = node("button", "btn btn-tag", email + " ×");
      remove.type = "button";
      remove.setAttribute("aria-label", "移除 " + email);
      remove.onclick = () => { picked.delete(id); selection(); };
      chips.append(remove);
    }
    for (const c of form.querySelectorAll("#mail-results input")) c.checked = picked.has(c.value);
    counts();
  }

  async function search(more = false) {
    const turn = ++searchId;
    const box = $("#mail-results");
    if (!more) {
      offset = 0;
      query = $("#mail-query").value.trim();
      box.replaceChildren();
    }
    error();
    $("#mail-next").hidden = true;
    try {
      const result = await call("/api/admin/accounts?q=" + encodeURIComponent(query) + "&limit=20&offset=" + offset);
      if (turn !== searchId) return;
      if (!result.total) box.textContent = "没有匹配的注册账号。";
      for (const account of result.items) {
        const label = node("label", "check");
        const c = node("input");
        c.type = "checkbox";
        c.value = account.user_id;
        c.checked = picked.has(c.value);
        c.onchange = () => {
          if (c.checked) picked.set(c.value, account.email);
          else picked.delete(c.value);
          selection();
        };
        label.append(c, node("span", "", account.email));
        box.append(label);
      }
      offset += result.items.length;
      $("#mail-next").hidden = offset >= result.total;
    } catch (e) { if (turn === searchId) error(e.message); }
  }

  function audience() {
    const personal = kind.value === "账号消息";
    form.querySelector('[value="all"]').disabled = personal;
    if (personal) form.elements.audience.value = "selected";
    $("#mail-picker").hidden = !selected();
    if (selected()) search();
    else ++searchId;
    counts();
  }
  form.oninput = () => { status(); error(); counts(); };
  kind.onchange = audience;
  for (const radio of form.elements.audience) radio.onchange = audience;
  $("#mail-search").onclick = () => search();
  $("#mail-next").onclick = () => search(true);
  $("#mail-query").onkeydown = (e) => {
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); search(); }
  };
  Array.from($("#mail-presets").children).forEach((button, i) => {
    button.onclick = () => {
      [title.value, body.value, kind.value, $("#mail-dest").value] = templates[i];
      error(); status(); audience();
    };
  });

  form.onsubmit = async (event) => {
    event.preventDefault();
    if (form.hidden || $("#mail-fields").disabled) return;
    const draft = {
      title: title.value.trim(), body: body.value.trim(), kind: kind.value,
      destination: $("#mail-dest").value, audience: form.elements.audience.value,
      users: selected() ? [...picked.keys()] : [],
    };
    if (!draft.title || !draft.body) return error("请填写标题和正文。");
    if (selected() && !picked.size) return error("请至少选择一个接收账号。");
    $("#mail-fields").disabled = toggle.disabled = true;
    status(); error();
    try {
      preview = await post("/preview", draft);
      ++searchId;
      $("#mail-reach").textContent = (draft.audience === "all" ? "全部注册账号" : "指定账号")
        + " · 共 " + number(preview.count) + " 个账号"
        + (draft.audience === "selected" ? "　" + [...picked.values()].join("、") : "（不含访客和之后注册的账号）");
      $("#mail-type").textContent = preview.draft.kind + " · 知命管理台";
      $("#mail-subject").textContent = preview.draft.title;
      $("#mail-content").textContent = preview.draft.body;
      $("#mail-link").textContent = draft.destination ? "前往" + $("#mail-dest").selectedOptions[0].textContent + " →" : "";
      send.textContent = "确认发送给 " + number(preview.count) + " 个账号";
      send.disabled = false;
      mode("confirm");
    } catch (e) { error(e.message); }
    finally { $("#mail-fields").disabled = toggle.disabled = false; }
  };
  $("#mail-back").onclick = () => { preview = null; mode("form"); };
  send.onclick = async () => {
    if (sending || !preview) return;
    sending = send.disabled = $("#mail-back").disabled = true;
    error();
    try {
      const result = await post("", {draft: preview.draft, confirmation: preview.confirmation});
      preview = null;
      form.reset();
      picked.clear();
      selection();
      audience();
      mode("log");
      channel?.postMessage("changed");
      status("已发送至 " + number(result.recipients) + " 个账号。");
      historyPage();
    } catch (e) {
      error(e.message);
      send.disabled = e.code === "audience_changed";
    } finally { sending = $("#mail-back").disabled = false; }
  };

  async function historyPage(before = 0) {
    const turn = ++historyId;
    const list = $("#mail-list");
    $("#mail-more").disabled = true;
    error();
    try {
      const page = await call(endpoint + (before ? "?before=" + before : ""));
      if (turn !== historyId) return;
      if (!before) list.replaceChildren();
      if (!before && !page.items.length) list.textContent = "尚未发送过通知。";
      for (const item of page.items) {
        const row = node("article", "mail-record");
        const audience = item.audience === "all" ? "全部注册账号" :
          "指定账号 · " + (item.names.join("、") || "已注销") + (item.names.length && item.names.length < item.recipients ? " 等" : "");
        const state = item.withdrawn_at ? "已撤回" : "已发送";
        row.append(node("span", "adm-hint", item.kind + " · " + when(item.sent_at) + " · " + state),
          node("h4", "", item.title), node("p", "", audience + " · 已读 " + number(item.readers) + " / " + number(item.recipients)));
        if (!item.withdrawn_at) {
          const cancel = node("button", "btn btn-text", "撤回");
          cancel.onclick = async () => {
            if (!confirm("确认撤回「" + item.title + "」？用户将不再看到通知，已读人数仍保留。")) return;
            cancel.disabled = true;
            try {
              await post("/" + item.id + "/withdraw", {});
              channel?.postMessage("changed");
              status("已撤回「" + item.title + "」。");
              historyPage();
            } catch (e) { cancel.disabled = false; error(e.message); }
          };
          row.append(cancel);
        }
        list.append(row);
      }
      lastPage = before;
      $("#mail-more").hidden = !page.more;
      $("#mail-more").onclick = () => historyPage(page.items.at(-1).id);
    } catch (e) { if (turn === historyId) error(e.message); }
    finally { if (turn === historyId) $("#mail-more").disabled = false; }
  }
  toggle.onclick = () => {
    ++historyId;
    status();
    if ($("#mail-log").hidden) { mode("log"); historyPage(); }
    else mode("form");
  };
  counts();
  return {
    refresh(accounts) {
      total = accounts;
      counts();
      if (!$("#mail-log").hidden && !lastPage && !$("#mail-more").disabled) historyPage();
    },
  };
}
