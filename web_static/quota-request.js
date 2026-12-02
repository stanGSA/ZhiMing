"use strict";

const $ = (selector) => document.querySelector(selector);
const form = $("#quota-form");
const source = $("#quota-source");
const github = $("#quota-github");
const forkUrl = $("#quota-fork-url");
const message = $("#quota-message");
const submit = $("#quota-submit");
const labels = {
  pending: "待审核",
  needs_details: "需补充",
  approved: "已到账",
  closed: "未通过",
};
let current = null;

async function call(options) {
  const response = await fetch("/api/quota-request", {
    ...options,
    headers: { "Content-Type": "application/json", "X-Zhiming-Client": "web" },
  });
  const body = await response.json();
  if (response.status === 403 && body.detail?.code === "account_required") {
    location.assign("/login?next=/quota-request");
  }
  if (!response.ok) throw new Error(body.detail?.message || "请求失败，请稍后重试。");
  return body;
}

function showError(text) {
  $("#quota-error").textContent = text;
  $("#quota-error").hidden = !text;
}

function updateFields() {
  const usesGithub = source.value !== "feedback";
  const isFork = source.value === "fork";
  $("#quota-github-fields").hidden = !usesGithub;
  $("#quota-github-help").textContent = isFork
    ? " Fork 到你的账号，再填写用户名和 Fork 仓库链接。"
    : " 点 Star 后，填写你的 GitHub 用户名。";
  github.disabled = !usesGithub;
  github.required = usesGithub;
  $("#quota-fork-field").hidden = !isFork;
  forkUrl.disabled = !isFork;
  forkUrl.required = isFork;
  message.required = !usesGithub;
  message.minLength = usesGithub ? 0 : 12;
  $("#quota-message-label").textContent = usesGithub
    ? "给站长留言（选填）"
    : "体验反馈（至少 12 个字）";
  message.placeholder = usesGithub ? "" : "例如，我在占星页面修改出生地后，希望看到保存成功提示。";
}

async function load() {
  const { offer, request, quota } = await call();
  current = request;
  $("#quota-terms").textContent = `GitHub 点 Star、Fork 或提交具体的体验反馈，站长审核通过后可获 ${offer.tokens.toLocaleString("zh-CN")} Token。每个账号限领一次。`;
  $("#quota-balance").textContent = quota.remaining === null
    ? "当前账号额度不限"
    : `当前可用额度 ${quota.remaining.toLocaleString("zh-CN")} Token`;
  const notice = $("#quota-notice");
  notice.textContent = !offer.enabled
    ? "免费额度申请暂时关闭，可在这里查看已有申请。"
    : quota.remaining === null
      ? "当前账号已经不限额。"
      : !offer.weekly_remaining
        ? "本周名额已满，提交的申请会保留，待下周继续处理。"
        : "";
  notice.hidden = !notice.textContent;
  $("#quota-current").hidden = !request;
  if (request) {
    $("#quota-state").textContent = request.status === "approved"
      ? `${labels[request.status]} · +${request.awarded_tokens.toLocaleString("zh-CN")} Token`
      : labels[request.status];
    $("#quota-reply").textContent = request.reply;
    $("#quota-reply").hidden = !request.reply;
    $("#quota-updated").textContent = new Date(request.updated_at * 1000).toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      hour12: false,
    });
  }
  form.hidden = !offer.enabled || quota.remaining === null || Boolean(request && request.status !== "needs_details");
  if (!form.hidden && request) {
    source.value = request.fork_url ? "fork" : request.source;
    github.value = request.github_login;
    forkUrl.value = request.fork_url;
    message.value = request.message;
    submit.textContent = "提交补充资料";
  }
  updateFields();
}

source.addEventListener("change", updateFields);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  submit.disabled = true;
  showError("");
  try {
    await call({
      method: "POST",
      body: JSON.stringify({
        source: source.value === "fork" ? "github" : source.value,
        github_login: github.disabled ? "" : github.value.trim(),
        fork_url: forkUrl.disabled ? "" : forkUrl.value.trim(),
        message: message.value.trim(),
        revision: current?.revision ?? null,
      }),
    });
    await load();
  } catch (error) {
    showError(error.message);
  } finally {
    submit.disabled = false;
  }
});

load().catch((error) => showError(error.message));
