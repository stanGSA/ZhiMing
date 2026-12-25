"use strict";

/* Values and rows stay in casting order. Only the displayed figure runs top to bottom. */
function createLiuyaoPage() {
  const labels = ["初爻", "二爻", "三爻", "四爻", "五爻", "上爻"];
  const kinds = ["老阴", "少阳", "少阴", "老阳"];
  const faces = ["三正", "两正一背", "一正两背", "三背"];
  const question = $("#yao-question");
  const note = $("#outcome");
  let method = "coins";
  let values = [];
  let castAt = null;
  let throwing = false;
  let automatic = false;
  let stopping = false;
  let editing = false;
  let loaded = false;
  let vessel = null;
  let previewVersion = 0;
  let round = 0;
  let shownId = null;
  let savedNote = "";
  let saving = false;
  let submitting = false;

  const complete = () => values.filter(Boolean).length === 6;
  const cast = () => ({ method, values, cast_at: castAt });
  const dirty = () => note.value !== savedNote;
  const jump = (element) => element.scrollIntoView({
    behavior: REDUCED_MOTION.matches ? "instant" : "smooth", block: "nearest",
  });

  function error(text = "") {
    $("#cast-error").hidden = !text;
    $("#cast-error").textContent = text;
  }

  function ready() {
    if (!question.value.trim()) {
      question.setCustomValidity("请先写下想问的一件事。");
      question.reportValidity();
      question.setCustomValidity("");
      question.focus();
      return false;
    }
    if (method === "manual" && !$("#cast-at").reportValidity()) return false;
    error();
    return true;
  }

  function sync() {
    const locked = !state || busy || saving;
    const manual = method === "manual";
    const done = Boolean(shownId);
    const safety = Boolean(state?.safety_pending);
    const review = complete() && !throwing && !editing && (!manual || $("#cast-at").validity.valid);
    const reviewing = review || done || safety;
    const confirm = review && !done && !submitting && !safety;
    const fixed = locked || submitting || done || safety;
    question.readOnly = fixed || throwing || (!manual && values.length > 0);
    $("#reset-cast").disabled = locked || throwing;
    $("#toss").disabled = fixed || throwing || complete() || !loaded;
    const run = $("#toss-all");
    run.disabled = fixed || !loaded || (throwing && !automatic) || stopping || complete();
    run.textContent = complete() ? "连掷六次" : stopping ? "本掷后停止" : automatic ? "停止连掷" :
      values.length ? "连掷至成卦" : "连掷六次";
    $("#cast-at").disabled = fixed || review;
    $("#interpret").disabled = locked || !confirm;
    $("#save-outcome").disabled = locked || !dirty();
    note.readOnly = saving;
    $$("#cast-mode button").forEach((b) => {
      b.disabled = fixed || throwing;
      b.setAttribute("aria-pressed", String(b.dataset.mode === method));
    });
    $$("#manual-rows button").forEach((b) => {
      b.disabled = fixed || review;
      b.setAttribute("aria-pressed", String(values[b.dataset.index] === Number(b.dataset.value)));
    });
    question.hidden = done;
    $("#original-question").hidden = !done;
    $("#coin-panel").hidden = manual;
    $("#manual-panel").hidden = !manual;
    $("#finish-edit").hidden = !editing;
    $("#edit-cast").hidden = !manual || !confirm;
    $("#answers").hidden = !reviewing;
    $("#more-facts").hidden = $("#hexagrams").hidden;
    $("#answers").classList.toggle("confirming", confirm);
    $(".cast-actions").hidden = !confirm;
    $("#messages").hidden = $("#chat-form").hidden = confirm;
    $("#dialog-title").textContent = safety ? "先确认当下的安全" :
      done ? "就此卦追问" : submitting ? "正在解读" : "此卦解读";
    $(".dialog-heading p").hidden = safety;
    $(".dialog-heading p").textContent = done ? "沿用原卦，不再掷钱" :
      submitting ? "按原卦解读，请稍候" : "六爻已齐 · 请核对卦象";
    $("#message").placeholder = safety ? "在这里回复，不需要起卦" : "还有什么想问的？";
    $("#send").textContent = safety ? "回复" : "追问";
    $("#reading").hidden = $("#journal").hidden = !done;
    $("#interpret-hint").textContent = state?.provider === "demo"
      ? "离线演示 · 不调用模型" : "确认后调用模型并计入用量，解读保存到足迹";
  }

  // Reveal the bottom of the new controls, leaving the completed board in view.
  function showDesk() {
    sync();
    $("#dialog-title").focus({preventScroll: true});
    jump($("#dialog"));
  }

  function bar(yang) {
    const line = node("span", yang ? "yao-bar yang" : "yao-bar yin");
    line.setAttribute("aria-hidden", "true");
    return line;
  }

  function drawLines() {
    const count = values.filter(Boolean).length;
    const next = labels.findIndex((_, i) => !values[i]);
    $("#cast-count").textContent = `${count} / 6`;
    $$(".yao-progress i").forEach((el, i) => el.classList.toggle("filled", i < count));
    const list = $("#figure-lines");
    list.replaceChildren();
    labels.forEach((label, i) => {
      const value = values[i];
      const row = node("li", i === next ? "next" : value ? "cast" : "");
      const moving = value === 6 || value === 9;
      row.append(node("span", "", label));
      if (value) {
        row.append(bar(value % 2), node("span", "line-value", value + " " + kinds[value - 6]),
          node("b", "change-mark", moving ? (value === 6 ? "× 动" : "○ 动") : ""));
      } else {
        row.append(node("span", "placeholder"), node("span", "", i === next ? "待" + (method === "coins" ? "掷" : "填") : "—"));
      }
      list.prepend(row);
    });
    $("#figure-tip").textContent = count === 6 ? "六爻已齐 · 自下而上成卦" :
      count === 0 ? "自下而上，从初爻开始" : `已成 ${count} 爻 · 接下来是${labels[next]}`;
    $("#toss-step").textContent = count ? `已掷 ${count} / 6` : "第一掷 · 初爻";
    sync();
  }

  function renderChart(result) {
    $("#hexagrams").hidden = false;
    const pair = $("#hex-pair");
    pair.replaceChildren();
    for (const side of ["base", "changed"]) {
      const hex = result[side];
      if (!hex) continue;
      const original = side === "base";
      if (!original) pair.append(node("span", "change-arrow", "→"));
      const figure = node("div", "hex");
      const diagram = node("div", "hex-lines");
      for (const line of result.lines) {
        const stripe = bar(original ? line.yang : line.after_yang);
        if (line.moving) stripe.classList.add("moving");
        diagram.prepend(stripe);
      }
      const data = node("div");
      data.append(node("small", "", (original ? "本卦" : "变卦") + " · 第" + hex.number + "卦"),
        node("h3", "", hex.name), node("small", "", hex.upper + "上" + hex.lower + "下"));
      figure.append(diagram, data);
      pair.append(figure);
    }
    const moving = result.lines.filter((l) => l.moving);
    $("#moving").replaceChildren(...moving.map((line) => {
      const change = line.value === 6 ? "变阳" : "变阴";
      const mark = line.value === 6 ? "×" : "○";
      const detail = moving.length > 2 ? change : line.kind + " " + mark + " " + change;
      return node("span", "", line.label + " " + detail);
    }));
    if (!moving.length) $("#moving").textContent = "静卦 · 六爻皆不变，无变卦";
    const calendar = result.calendar;
    $("#calendar").textContent = [result.method === "coins" ? "在线掷钱" : "手动录入", result.palace,
      calendar ? result.cast_at.replace("T", " ") + " 北京时间 · " + calendar.month + "月 " + calendar.day + "日 · 旬空" + calendar.void
        : "未填起卦时间，不排月建、日辰与六神"].join(" · ");
    const table = $("#najia");
    table.replaceChildren();
    const head = table.createTHead().insertRow();
    const fields = ["爻位", "爻值", "世应", "六亲纳甲", "动化"];
    if (calendar) fields.unshift("六神");
    for (const field of fields) head.append(node("th", "", field));
    const body = table.createTBody();
    for (const line of [...result.lines].reverse()) {
      const row = body.insertRow();
      const data = [line.label, line.value + line.kind, line.role, line.najia, line.transformed];
      if (calendar) data.unshift(line.spirit);
      for (const item of data) row.insertCell().textContent = item || "—";
    }
  }

  async function preview() {
    const version = ++previewVersion;
    $("#hexagrams").hidden = true;
    if (!complete() || editing || (method === "manual" && !$("#cast-at").reportValidity())) return;
    error();
    try {
      const result = await api("/api/liuyao", {
        method: "POST",
        headers: { "X-Zhiming-Session-Epoch": state.session_epoch },
        body: JSON.stringify(cast()),
      });
      if (previewVersion !== version) return;
      renderChart(result);
    } catch (e) {
      if (previewVersion === version) error(e.message + " 六爻已保留，可以直接点解读重试。");
    }
    if (previewVersion === version) showDesk();
  }

  // The stored cast contains sums, not the individual coins' left-to-right order.
  // Restore the six rows when reopening a reading, never repaint a live throw.
  function restoreCast(result) {
    method = result.method;
    values = [...result.values];
    castAt = result.cast_at;
    $("#cast-at").value = castAt || "";
    editing = false;
    vessel?.reset();
    const last = values[5];
    $("#faces").textContent = "上爻 · " + faces[last - 6] + " = " + last + " " + kinds[last - 6];
    drawLines();
  }

  async function toss(all) {
    if (!state || busy || throwing || shownId || complete() || method !== "coins" || !ready()) return;
    const token = round;
    const valid = () => token === round;
    throwing = true;
    automatic = all;
    stopping = false;
    sync();
    // Keep the throw controls in reach on short screens, without moving each round.
    if (!values.length || all) jump($("#coin-panel"));
    do {
      const coins = Array.from(crypto.getRandomValues(new Uint8Array(3)), (v) => v & 1);
      const value = 6 + coins[0] + coins[1] + coins[2];
      $("#toss-step").textContent = `第${"一二三四五六"[values.length]}掷 · ${labels[values.length]}`;
      $("#faces").textContent = REDUCED_MOTION.matches ? "正在起爻…" : "摇甲出钱…";
      if (vessel) await vessel.roll(coins, REDUCED_MOTION.matches, valid);
      else await new Promise((resolve) => setTimeout(resolve, 300));
      if (!valid()) return;
      $("#faces").textContent = labels[values.length] + " · " + coins.map((v) => v ? "背" : "正").join(" ") +
        " = " + value + " " + kinds[value - 6];
      values.push(value);
      if (complete()) {
        const time = new Intl.DateTimeFormat("sv-SE", {
          timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
          hour: "2-digit", minute: "2-digit",
        });
        castAt = time.format(new Date()).replace(" ", "T");
      }
      drawLines();
      if (complete() || automatic) {
        await new Promise((resolve) => setTimeout(resolve, complete() ? 315 : 175));
        if (!valid()) return;
      }
    } while (automatic && !stopping && !complete());
    automatic = stopping = throwing = false;
    if (complete()) {
      preview();
    } else {
      sync();
      $(all ? "#toss-all" : "#toss").focus({preventScroll: true});
    }
  }

  function clearCast() {
    ++round;
    ++previewVersion;
    throwing = false;
    submitting = false;
    values = [];
    castAt = null;
    $("#cast-at").value = "";
    automatic = stopping = editing = false;
    vessel?.reset();
    $("#faces").textContent = "每掷三钱，得一爻";
    $("#more-facts").open = false;
    $("#hexagrams").hidden = true;
    error();
    drawLines();
  }

  function reset({switching = false} = {}) {
    if (switching && !shownId) {
      error();
      return;
    }
    if (shownId) history.replaceState(null, "", location.pathname);
    shownId = null;
    note.value = savedNote = question.value = "";
    $("#original-question").textContent = "";
    $("#save-status").textContent = "随本卦保存，不参与解读。";
    method = "coins";
    clearCast();
  }

  async function leave() {
    if (saving || throwing || busy) return false;
    if (!dirty() && (shownId || !values.length)) return true;
    return askConfirm({
      title: dirty() ? "放弃未保存的记录？" : "放弃这次起卦？",
      text: dirty() ? "事后记录的改动还没有保存。" : "当前爻值尚未解读，离开后会清空。",
      confirm: "放弃", keep: "继续填写",
    });
  }

  async function saveNote(event) {
    event.preventDefault();
    if (saving || busy || !shownId || !dirty()) return;
    const id = shownId;
    saving = true;
    sync();
    const status = $("#save-status");
    status.textContent = "正在保存…";
    try {
      const data = await api("/api/readings/" + encodeURIComponent(id) + "/outcome", {
        method: "PUT",
        headers: { "X-Zhiming-Session-Epoch": state.session_epoch },
        body: JSON.stringify({note: note.value, previous: savedNote}),
      });
      if (shownId !== id) return;
      currentReading.outcome_note = savedNote = note.value = data.outcome_note;
      status.textContent = savedNote ? "已随本卦保存。" : "记录已清空。";
    } catch (e) {
      if (shownId === id) status.textContent = e.message;
    } finally {
      saving = false;
      sync();
    }
  }

  function init() {
    const controls = node("div", "toss-controls");
    $(".yao-help p").textContent = "每掷三枚铜钱，得一爻，从最下方的初爻开始。可逐次掷，也可连掷至成卦。点停止后，本掷落稳再停，已有爻会保留。";
    const run = button("连掷六次", "btn");
    run.id = "toss-all";
    controls.append($("#toss"), run);
    const status = node("div", "toss-result");
    status.append($("#toss-step"), $("#faces"));
    $("#coin-panel").prepend(controls, status);
    $("#coin-panel").append($(".coins"));
    $("#toss").textContent = "掷一次";
    $("#toss").setAttribute("aria-describedby", "faces");
    run.addEventListener("click", (event) => {
      if (event.detail > 1) return;
      if (automatic) {
        stopping = true;
        sync();
      } else toss(true);
    });
    // Keep the cast in place and put one full-width conversation immediately after it.
    const edit = button("修改爻值或时间", "btn btn-text");
    edit.id = "edit-cast";
    const finish = button("完成修改，查看卦象", "btn btn-primary");
    finish.id = "finish-edit";
    $("#manual-panel").append(finish);
    $(".cast-actions").append(edit);
    $("#dialog-title").tabIndex = -1;
    $("#original-question").setAttribute("aria-label", "所问之事");
    $("#dialog").append($(".cast-actions"), $("#cast-error"));
    question.after($("#original-question"));
    const chat = $("#answers > aside");
    $("#answers").prepend(chat);
    chat.append($("#more-facts"));
    $(".dialog-heading").after($("#hexagrams"));
    edit.addEventListener("click", () => {
      editing = true;
      sync();
      jump($("#manual-panel"));
      $("#manual-rows button[aria-pressed=true]").focus({preventScroll:true});
    });
    finish.addEventListener("click", () => {
      if (!$("#cast-at").reportValidity()) return;
      editing = false;
      preview();
    });
    import("./liuyao-vessel.js").then((art) => art.createVessel($(".coins"))).then((scene) => {
      vessel = scene;
    }).catch(() => {
      $(".coins").textContent = "龟甲图像加载失败，仍可按文字结果起卦。";
    }).finally(() => {
      loaded = true;
      sync();
    });
    labels.forEach((label, index) => {
      $(".yao-progress").append(node("i"));
      const row = node("div", "manual-row");
      row.setAttribute("role", "group");
      row.setAttribute("aria-label", label);
      row.append(node("b", "", label));
      kinds.forEach((kind, k) => {
        const value = k + 6;
        const choice = button(value + " " + kind, "manual-value");
        choice.dataset.index = index;
        choice.dataset.value = value;
        choice.append(node("small", "", faces[k]));
        choice.addEventListener("click", () => {
          values[index] = value;
          error();
          drawLines();
          preview();
        });
        row.append(choice);
      });
      $("#manual-rows").append(row);
    });
    $("#cast-at").addEventListener("change", (e) => {
      castAt = e.target.value || null;
      preview();
    });
    $$("#cast-mode button").forEach((b) => b.addEventListener("click", async () => {
      if (b.dataset.mode === method || !(await leave())) return;
      method = b.dataset.mode;
      clearCast();
    }));
    question.addEventListener("input", () => error());
    const help = $(".yao-help");
    document.addEventListener("click", (event) => {
      if (!help.contains(event.target)) help.open = false;
    });
    help.addEventListener("keydown", (event) => {
      if (event.key === "Escape") help.open = false;
    });
    $("#toss").addEventListener("click", (event) => { if (event.detail < 2) toss(false); });
    $("#interpret").addEventListener("click", async (event) => {
      if (event.detail > 1 || busy || submitting || shownId || !complete() || !ready()) return;
      submitting = true;
      $("#more-facts").open = false;
      sync();
      jump($("#dialog"));
      await send({ message: question.value.trim(), extra: { cast: cast() } });
      submitting = false;
      sync();
    });
    $("#reset-cast").addEventListener("click", async () => {
      if (!(await leave())) return;
      await startNew(state.provider);
      if (!shownId && !values.length) question.focus();
    });
    note.addEventListener("input", () => {
      $("#save-status").textContent = dirty() ? "尚未保存" : "随本卦保存，不参与解读。";
      sync();
    });
    $("#journal").addEventListener("submit", saveNote);
    reset();
  }

  function onReading(reading, fresh) {
    const result = reading?.calculations?.liuyao_result;
    if (!result) {
      if (shownId) reset();
      return;
    }
    ++previewVersion;
    ++round;
    throwing = automatic = stopping = false;
    followupReadingId = reading.reading_id;
    const changed = shownId !== reading.reading_id;
    if (changed || (!dirty() && !saving)) {
      note.value = savedNote = reading.outcome_note || "";
      $("#save-status").textContent = savedNote ? "已随本卦保存。" : "随本卦保存，不参与解读。";
    }
    if (changed) {
      $("#message").value = "";
      $("#more-facts").open = false;
      error();
    }
    if (changed && !submitting) restoreCast(result);
    shownId = reading.reading_id;
    $("#original-question").textContent = reading.question;
    renderChart(result);
    sync();
    // Each historical chart keeps its own conversation.
    if (reading.historical && (reading.reading_id !== state.reading?.reading_id ||
        state.messages[0]?.text !== reading.question)) {
      $("#messages").replaceChildren();
      showMessage({ role: "user", text: reading.question });
      showMessage({ role: "assistant", text: reading.output.summary });
      // A server receipt confirms the exact answer rendered, including on a resumed chart.
      const last = reading.reading_id === state.reading?.reading_id ? state.messages.at(-1) : null;
      const replies = reading.responses || [];
      for (const reply of replies) {
        showMessage({ role: "user", text: reply.question });
        showMessage(reply === replies.at(-1) && last?.status === "submit_reading"
          ? last : { role: "assistant", text: reply.output.summary });
      }
      if (last?.role === "assistant" && last.status !== "submit_reading") showMessage(last);
    }
    if (reading.historical && changed)
      history.replaceState(null, "", location.pathname + "?reading_id=" + encodeURIComponent(shownId));
    if (fresh) error();
  }

  return {
    init, leave, onReading, onBusy: sync, onNewSession: reset,
    canSwitch: () => !throwing && !saving && (!dirty() || leave()),
    compose(text) {
      if (!text) return null;
      if (shownId || state.safety_pending) return {message: text};
      return null;
    },
    onState(next, first) {
      if (!shownId && next.pending_cast && (first || !values.length)) {
        const {result, question: original} = next.pending_cast;
        question.value = original;
        renderChart(result);
        restoreCast(result);
      }
      if (!shownId && !next.busy && next.messages.length) {
        const last = next.messages.at(-1);
        if (last.status === "crisis_support") {
          error(next.safety_pending ? "" : last.text);
          if (next.safety_pending && first) jump($("#dialog"));
        } else if (submitting || first) {
          error(last.text + " 六爻已保留，可再次解读。");
        }
      }
    },
    onSendFailed(e) {
      if (!shownId) error(e.message + " 六爻已保留。可再次解读，或刷新查看是否已完成。");
    },
    onAnswered() {
      // The shared transcript already scrolls to the latest reply.
      return true;
    },
  };
}
