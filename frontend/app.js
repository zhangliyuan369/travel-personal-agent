const TOKEN_KEY = "travel-agent-console-token";
const SESSION_KEY = "travel-agent-console-session";
const state = {
  token: sessionStorage.getItem(TOKEN_KEY) || "",
  sessionId: sessionStorage.getItem(SESSION_KEY) || `console-${crypto.randomUUID()}`,
  runId: null,
  version: null,
  busy: false,
};
sessionStorage.setItem(SESSION_KEY, state.sessionId);

const $ = (id) => document.getElementById(id);
const loginView = $("login-view");
const appView = $("app-view");
const loginError = $("login-error");
const messages = $("messages");
const tasks = $("tasks");
const evidence = $("evidence");
const events = $("events");
const runStatus = $("run-status");
const connectionState = $("connection-state");
const sendButton = $("send-button");

function setPill(element, text, tone = "neutral") {
  element.textContent = text;
  element.className = `status-pill ${tone}`;
}

function escapeText(value) {
  return String(value ?? "");
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set("Authorization", `Bearer ${state.token}`);
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers });
  let body = null;
  try { body = await response.json(); } catch (_) { /* response without JSON */ }
  if (!response.ok) {
    const detail = body?.detail || body?.message || `HTTP ${response.status}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return body;
}

function showLogin() {
  loginView.classList.remove("hidden");
  appView.classList.add("hidden");
}

function showApp() {
  loginView.classList.add("hidden");
  appView.classList.remove("hidden");
  $("session-label").textContent = `会话 ${state.sessionId}`;
  setPill(connectionState, "已连接", "success");
  renderMeta();
}

function addMessage(role, text) {
  const empty = messages.querySelector(".empty-state");
  if (empty) empty.remove();
  const wrapper = document.createElement("article");
  wrapper.className = `message ${role}`;
  wrapper.innerHTML = `<p class="message-label">${role === "user" ? "你" : "Travel Agent"}</p><div class="message-bubble"></div>`;
  wrapper.querySelector(".message-bubble").textContent = escapeText(text);
  messages.appendChild(wrapper);
  messages.scrollTop = messages.scrollHeight;
}

function renderMeta(durable = null) {
  const rows = [
    ["Session", state.sessionId],
    ["Run", state.runId || "—"],
    ["Version", state.version ?? "—"],
    ["Durable", durable ? (durable.status || "active") : "—"],
  ];
  $("run-meta").innerHTML = rows.map(([key, value]) => `<div><dt>${key}</dt><dd title="${escapeText(value)}">${escapeText(value)}</dd></div>`).join("");
}

function renderTasks(items = []) {
  if (!items.length) {
    tasks.innerHTML = '<div class="empty-state small">本轮没有可展示的任务。</div>';
    return;
  }
  tasks.innerHTML = items.map((task) => {
    const tone = task.status === "SUCCEEDED" ? "success" : task.status === "FAILED" ? "danger" : "warning";
    const flags = [task.reused ? "复用" : "执行", task.attempts ? `${task.attempts} 次调用` : "未调用"];
    return `<div class="task"><div class="task-head"><span class="task-name">${escapeText(task.skill)}</span><span class="status-pill ${tone}">${escapeText(task.status)}</span></div><div class="task-meta">${flags.join(" · ")} · ${escapeText(task.duration_ms || 0)} ms${task.error ? ` · ${escapeText(task.error)}` : ""}</div></div>`;
  }).join("");
}

function renderEvidence(items = []) {
  const citations = [];
  for (const task of items) {
    for (const citation of task.result?.citations || []) citations.push(citation);
  }
  if (!citations.length) {
    evidence.innerHTML = '<div class="empty-state small">本轮没有返回政策引用。</div>';
    return;
  }
  evidence.innerHTML = citations.map((item) => `<div class="evidence"><div class="evidence-title">${escapeText(item.section || item.source)} · ${escapeText(item.version)}</div><div class="evidence-text">${escapeText(item.text)}</div></div>`).join("");
}

function renderEvents(list = []) {
  if (!list.length) {
    events.innerHTML = '<div class="empty-state small">暂无 durable 事件。</div>';
    return;
  }
  events.innerHTML = list.slice(-12).reverse().map((event) => `<div class="event"><div class="event-head"><strong>${escapeText(event.type || event.status || "EVENT")}</strong><span class="event-meta">#${escapeText(event.sequence ?? "—")}</span></div><div class="event-meta">${escapeText(event.created_at || event.updated_at || "")}</div></div>`).join("");
}

async function inspectDurable(durableRunId) {
  if (!durableRunId) {
    renderMeta();
    renderEvents([]);
    return;
  }
  try {
    const status = await api(`/api/v1/executions/${encodeURIComponent(durableRunId)}`);
    renderMeta(status);
    const eventBody = await api(`/api/v1/executions/${encodeURIComponent(durableRunId)}/events`);
    renderEvents(eventBody.events || []);
  } catch (error) {
    events.innerHTML = `<div class="empty-state small">无法读取 durable 状态：${escapeText(error.message)}</div>`;
  }
}

function renderPlan(plan) {
  const tone = plan.status === "SUCCEEDED" ? "success" : plan.status === "FAILED" ? "danger" : "warning";
  setPill(runStatus, plan.status || "UNKNOWN", tone);
  state.runId = plan.run_id || state.runId;
  state.version = plan.version ?? state.version;
  renderMeta();
  renderTasks(plan.tasks || []);
  renderEvidence(plan.tasks || []);
  const answer = plan.answer || (plan.missing?.length ? `请补充：${plan.missing.join("、")}` : "本轮没有生成摘要。");
  addMessage("assistant", answer);
  inspectDurable(plan.durable_run_id);
}

async function submitPlan(message) {
  const payload = { session_id: state.sessionId, message };
  if (state.runId && Number.isInteger(state.version)) {
    payload.run_id = state.runId;
    payload.expected_version = state.version;
  }
  const plan = await api("/api/v1/plans", {
    method: "POST",
    headers: { "Idempotency-Key": crypto.randomUUID() },
    body: JSON.stringify(payload),
  });
  renderPlan(plan);
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.textContent = "";
  state.token = $("token-input").value.trim();
  try {
    await api("/api/v1/skills");
    sessionStorage.setItem(TOKEN_KEY, state.token);
    showApp();
  } catch (error) {
    state.token = "";
    loginError.textContent = `登录失败：${error.message}`;
  }
});

$("logout-button").addEventListener("click", () => {
  sessionStorage.removeItem(TOKEN_KEY);
  state.token = "";
  showLogin();
});

$("new-session-button").addEventListener("click", () => {
  state.sessionId = `console-${crypto.randomUUID()}`;
  state.runId = null;
  state.version = null;
  sessionStorage.setItem(SESSION_KEY, state.sessionId);
  messages.innerHTML = '<div class="empty-state">输入目的地、日期、预算和住宿需求，开始一次可追踪的差旅规划。</div>';
  renderTasks([]); renderEvidence([]); renderEvents([]); setPill(runStatus, "等待请求", "neutral"); renderMeta();
  $("session-label").textContent = `会话 ${state.sessionId}`;
});

$("plan-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.busy) return;
  const input = $("message-input");
  const message = input.value.trim();
  if (!message) return;
  state.busy = true;
  sendButton.disabled = true;
  sendButton.textContent = "执行中…";
  addMessage("user", message);
  input.value = "";
  setPill(runStatus, "RUNNING", "warning");
  try {
    await submitPlan(message);
  } catch (error) {
    setPill(runStatus, "FAILED", "danger");
    addMessage("assistant", `请求失败：${error.message}`);
  } finally {
    state.busy = false;
    sendButton.disabled = false;
    sendButton.textContent = "发送请求";
  }
});

if (state.token) {
  api("/api/v1/skills").then(showApp).catch(() => { sessionStorage.removeItem(TOKEN_KEY); state.token = ""; showLogin(); });
} else {
  showLogin();
}
