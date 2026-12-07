const CODEX_FAILURE = "Codex 上游模型服务过载";
const STATUS = {
  pending: "未开始", queued: "进行中", running: "进行中", cancelling: "进行中",
  waiting: "等待人工处理", completed: "已完成", skipped: "未执行", failed: "未完成", cancelled: "未完成", interrupted: "未完成"
};
const TERMINAL = new Set(["completed", "failed", "cancelled", "interrupted"]);
const ACTIVE = new Set(["queued", "running", "cancelling"]);
const FAILED = new Set(["failed", "cancelled", "interrupted"]);
const state = {
  workflowId: new URLSearchParams(location.search).get("workflowId")?.trim() || "",
  showDetails: false, eventGeneration: 0, fetchingGeneration: null,
  cursor: 0, timer: null, durationTimer: null, messages: [], snapshot: null,
  refreshError: null, refreshRetrying: false, refreshing: false, sending: false,
  advanceAction: null, revision: null, eventsLoaded: false, oldestCursor: null,
  historyEvents: new Map(), loadingOlder: false, messageRows: new Map(), stepRows: new Map()
};
const $ = selector => document.querySelector(selector);
const text = value => value == null ? "" : String(value);
const zh = status => STATUS[status] || "状态未知";
const fmt = value => value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "—";

function waitObstacle(advance) {
  return advance.reasonCategory === "external_condition_limited" ? "外部条件受限，等待人工处理" : "当前步骤遇到阻碍，等待人工处理";
}

function elapsed(start, end) {
  if (!start) return "—";
  const seconds = Math.floor(Math.max(0, new Date(end || Date.now()) - new Date(start)) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  if (hours) return `${hours}小时 ${minutes}分`;
  if (minutes) return `${minutes}分 ${rest}秒`;
  return `${rest}秒`;
}

function visualState(status) {
  if (ACTIVE.has(status)) return "running";
  if (status === "completed") return "completed";
  if (status === "skipped") return "skipped";
  if (FAILED.has(status)) return "failed";
  return "pending";
}

function isInitializing(snapshot) {
  if (!snapshot || !["queued", "running"].includes(snapshot.status)) return false;
  const nodes = snapshot.nodes || [];
  return nodes.length > 0 && nodes.every(node => node.status === "pending" && !node.startedAt);
}

function initializationMessage(snapshot) {
  const createdAt = new Date(snapshot?.createdAt || snapshot?.startedAt || 0).getTime();
  const waitingTooLong = Number.isFinite(createdAt) && createdAt > 0 && Date.now() - createdAt >= 30000;
  return waitingTooLong
    ? "准备时间较长，系统仍在尝试，请稍候…"
    : "任务已接收，正在准备运行环境和第 1 步…";
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  const raw = await response.text();
  let body = {};
  try { body = raw ? JSON.parse(raw) : {}; } catch { body = {error: raw}; }
  if (!response.ok) {
    const error = new Error(body.error || `请求失败（${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function toast(message) {
  const element = $("#toast");
  element.textContent = message;
  element.style.display = "block";
  setTimeout(() => element.style.display = "none", 3500);
}

async function gateway() {
  try {
    await api("/api/gateway/ready");
    $("#gateway").className = "connection online";
    $("#gateway").textContent = "● 网关连接正常";
  } catch {
    $("#gateway").className = "connection offline";
    $("#gateway").textContent = "● 网关暂时无法连接";
  }
}

async function refresh() {
  if (state.refreshing || (state.refreshError && !state.refreshRetrying)) return;
  state.refreshing = true;
  try {
    const query = new URLSearchParams();
    if (state.revision) query.set("knownRevision", state.revision);
    if (state.snapshot) query.set("knownResults", JSON.stringify(state.snapshot.nodes.map(node => node.resultRevision || 0)));
    const response = await api(`/api/workflows/${encodeURIComponent(state.workflowId)}?${query}`);
    const recovered = !!state.refreshError;
    if (!response.unchanged) {
      const previous = new Map((state.snapshot?.nodes || []).map(node => [node.id, node]));
      response.nodes = (response.nodes || []).map(node => {
        if (!node.resultUnchanged) return node;
        const cached = previous.get(node.id);
        const merged = {...cached, ...node};
        if (!node.executorIp) delete merged.executorIp;
        delete merged.resultUnchanged;
        return merged;
      });
      state.snapshot = response;
    } else if (state.snapshot && response.lastEventSequence != null) {
      state.snapshot.lastEventSequence = response.lastEventSequence;
    }
    state.revision = response.revision || null;
    const snapshot = state.snapshot;
    state.refreshError = null;
    state.refreshRetrying = false;
    if (!response.unchanged || recovered || isInitializing(snapshot)) render(snapshot);
    await events();
    const idle = TERMINAL.has(snapshot.status) && Number(snapshot.pendingChatCount || 0) === 0 && !state.sending;
    scheduleRefresh(idle ? 15000 : 2000);
  } catch (error) {
    const firstFailure = !state.refreshError;
    state.refreshError = error.status === 404
      ? "找不到该任务，请到配置中心查看提交结果或核对任务编号。"
      : "暂时无法读取任务信息，请稍后重新加载。";
    state.refreshRetrying = !error.status || error.status >= 500 || [408, 429].includes(error.status);
    renderRefreshError();
    if (state.refreshRetrying) {
      scheduleRefresh(5000);
      if (firstFailure) toast("连接暂时中断，正在自动重试");
    } else {
      stop();
      if (firstFailure) toast(state.refreshError);
    }
  } finally {
    state.refreshing = false;
  }
}

function eventView() { return state.showDetails ? "monitor_details" : "monitor"; }

async function setExecutionDetails(enabled) {
  state.showDetails = enabled;
  state.eventGeneration++;
  state.eventsLoaded = false;
  state.cursor = 0;
  state.oldestCursor = null;
  state.loadingOlder = false;
  // 两个视图共享正式消息；切换只重载详情，失败时也不抹去已读对话。
  for (const [sequence, event] of state.historyEvents) {
    if (event.type === "monitor.execution.detail" || event.type === "chat.assistant.progress") {
      state.historyEvents.delete(sequence);
    }
  }
  rebuildMessages();
  $("#olderMessages").hidden = true;
  $("#olderMessages").disabled = false;
  renderMessages();
  try { localStorage.setItem("monitor.executionDetails", String(enabled)); }
  catch { /* 浏览器禁用存储时仍可在当前页面切换。 */ }
  if (state.workflowId && !state.refreshError) {
    try { await events(); }
    catch { toast("执行详情加载失败，请稍后重试"); }
  }
}

async function events() {
  const generation = state.eventGeneration;
  if (state.fetchingGeneration === generation) return;
  state.fetchingGeneration = generation;
  try {
    let changed = false;
    // 每轮只处理一页，历史按需回看，持续输出不能独占刷新循环。
    if (!state.eventsLoaded || Number(state.snapshot?.lastEventSequence || 0) > state.cursor) {
      const batch = await api(`/api/workflows/${encodeURIComponent(state.workflowId)}/events?view=${eventView()}&limit=200&${state.eventsLoaded ? `after=${state.cursor}` : "tail=true"}`);
      if (generation !== state.eventGeneration) return;
      const list = batch.events || [];
      changed = list.length > 0;
      const initialPage = !state.eventsLoaded;
      list.forEach(event => {
        if (!initialPage && !state.historyEvents.has(event.sequence)) consume(event);
        state.historyEvents.set(event.sequence, event);
      });
      if (initialPage) {
        rebuildMessages();
        state.oldestCursor = batch.oldestCursor;
        $("#olderMessages").hidden = !batch.hasOlder;
      }
      state.eventsLoaded = true;
      state.cursor = Number(batch.nextCursor ?? (list.at(-1)?.sequence || state.cursor));
      // 保持长期打开页面的内存有界；较早事件仍可从数据库重新加载。
      if (state.historyEvents.size > 2000 && !state.loadingOlder) {
        const entries = [...state.historyEvents.entries()].sort((a, b) => a[0] - b[0]);
        entries.slice(0, entries.length - 1000).forEach(([id]) => state.historyEvents.delete(id));
        state.oldestCursor = entries[entries.length - 1000][0];
        $("#olderMessages").hidden = false;
        rebuildMessages();
      }
    }
    if (changed || !state.messages.length || state.renderedMessageStatus !== state.snapshot?.status) {
      renderMessages();
      state.renderedMessageStatus = state.snapshot?.status;
    }
  } catch (error) {
    if (generation === state.eventGeneration) throw error;
  } finally {
    if (state.fetchingGeneration === generation) state.fetchingGeneration = null;
  }
}

function rebuildMessages() {
  const local = state.messages.filter(message => message.role === "user"
    && ["accepted", "failed"].includes(message.status));
  state.messages = [];
  [...state.historyEvents.values()].sort((a, b) => a.sequence - b.sequence).forEach(consume);
  local.forEach(message => { if (!findMessage(message.id)) state.messages.push(message); });
}

async function loadOlderMessages() {
  if (state.loadingOlder || !state.oldestCursor) return;
  state.loadingOlder = true;
  const generation = state.eventGeneration;
  const button = $("#olderMessages");
  button.disabled = true;
  try {
    const batch = await api(`/api/workflows/${encodeURIComponent(state.workflowId)}/events?view=${eventView()}&limit=200&before=${state.oldestCursor}`);
    if (generation !== state.eventGeneration) return;
    (batch.events || []).forEach(event => state.historyEvents.set(event.sequence, event));
    state.oldestCursor = batch.oldestCursor;
    button.hidden = !batch.hasOlder;
    const box = $("#messages"), previousHeight = box.scrollHeight, previousTop = box.scrollTop;
    rebuildMessages();
    renderMessages();
    box.scrollTop = previousTop + box.scrollHeight - previousHeight;
  } catch (error) { if (generation === state.eventGeneration) toast(error.message); }
  finally { if (generation === state.eventGeneration) { state.loadingOlder = false; button.disabled = false; } }
}

function placeRow(parent, row, index) {
  if (parent.children[index] !== row) parent.insertBefore(row, parent.children[index] || null);
}

function consume(event) {
  const payload = event.payload || {};
  if (event.type === "monitor.execution.detail") {
    if (!state.showDetails) return;
    const id = "detail-" + payload.key;
    if (findMessage(id)?.completed && !payload.completed) return;
    upsertMessage({id, role: "detail", time: event.createdAt, nodeId: event.nodeId,
      title: payload.title, text: payload.text + (payload.truncated ? "\n【原记录已截断】" : ""),
      completed: payload.completed});
    return;
  }
  if (event.type === "chat.assistant.progress") {
    const user = findMessage(payload.messageId);
    if (state.showDetails && payload.text) upsertMessage({id: "discussion-detail-" + event.sequence,
      role: "detail", title: "讨论过程", text: payload.text, time: event.createdAt, nodeId: event.nodeId});
    if (user && (user.status === "completed" || user.status === "failed")) return;
    if (user && user.status !== "completed" && user.status !== "failed") user.status = "processing";
    return;
  }
  if (event.type === "chat.user.accepted") {
    upsertMessage({id: payload.messageId, role: "user", time: event.createdAt,
      text: text(payload.text), imageIds: payload.imageIds || [], status: "accepted", streaming: false});
    return;
  }
  if (event.type === "chat.user.forwarded") {
    const value = findMessage(payload.messageId);
    if (value) value.status = "processing";
    return;
  }
  if (event.type === "chat.assistant.delta") {
    let value = findMessage(payload.assistantMessageId);
    if (!value) {
      value = {id: payload.assistantMessageId, replyTo: payload.messageId, role: "assistant",
        time: event.createdAt, text: "", status: "processing", streaming: true};
      state.messages.push(value);
    }
    value.text += text(payload.delta);
    value.streaming = true;
    return;
  }
  if (event.type === "chat.assistant.completed") {
    state.messages = state.messages.filter(item => item.id !== "consult-progress-" + payload.messageId);
    let value = findMessage(payload.assistantMessageId);
    if (!value) {
      value = {id: payload.assistantMessageId, replyTo: payload.messageId,
        role: "assistant", time: event.createdAt, text: ""};
      state.messages.push(value);
    }
    value.text = text(payload.text);
    value.stepNumber = payload.stepNumber;
    value.status = "completed";
    value.streaming = false;
    const user = findMessage(payload.messageId);
    if (user) user.status = "completed";
    return;
  }
  if (event.type === "chat.message.failed") {
    state.messages = state.messages.filter(item => item.id !== "consult-progress-" + payload.messageId);
    const value = findMessage(payload.messageId);
    if (value) {
      value.status = "failed";
      value.error = text(payload.error);
    }
    state.messages.filter(item => item.replyTo === payload.messageId && item.streaming)
      .forEach(item => { item.streaming = false; item.status = "failed"; item.error = text(payload.error); });
    return;
  }
  const lifecycle = {
    "workflow.created": "任务已受理，正在准备执行。",
    "workflow.completed": "本轮流程已结束，请查看步骤结果和产出文档确认业务结论。",
    "workflow.failed": "本轮流程未能完成，请查看步骤结果。",
    "workflow.cancelled": "本轮流程已终止，已完成步骤的结果仍保留。",
    "node.failed": "步骤未能完成，请查看步骤结果。",
    "node.timed_out": "步骤执行超时，请查看步骤结果。",
    "node.cancelled": "步骤已停止。",
  };
  let notice = lifecycle[event.type];
  const node = state.snapshot?.nodes?.find(value => value.id === (event.nodeId || payload.nodeId));
  if (event.type === "node.started") {
    if (node?.dependsOn?.length === 0 && !(payload.attemptNumber ?? node.attemptCount)) return;
    notice = `步骤「${node?.displayName || "当前步骤"}」已开始执行。`;
    if (state.snapshot?.advanceMode === "automatic") {
      const previous = (node?.dependsOn || []).map(id => state.snapshot.nodes.find(value => value.id === id));
      const summaries = previous.filter(value => value?.response).map(value => {
        const result = text(value.response);
        return "上一步结果：" + (result.length > 300 ? result.slice(0, 300) + "…（完整结果见步骤详情）" : result);
      });
      notice = [...summaries, notice].join("\n");
    }
  }
  if (event.type === "workflow.completed" || event.type === "workflow.failed") {
    const terminalStatus = event.type.slice("workflow.".length);
    const snapshot = state.snapshot?.status === terminalStatus ? state.snapshot : null;
    const termination = payload.termination || snapshot?.termination;
    if (termination?.reasonCategory === "external_condition_limited") notice = "本轮流程因外部条件受限结束。";
    else if (termination?.outcome === "blocked") notice = "本轮流程因阻断结束。";
    if (termination?.outcome === "no_task") notice = "无待处理任务，本轮流程已结束。";
    if (!termination && (payload.error === CODEX_FAILURE || snapshot?.error === CODEX_FAILURE)) notice = CODEX_FAILURE;
    const result = payload.response || snapshot?.response;
    if (result) notice += "\n" + text(result);
  }
  if (event.type === "node.failed" && payload.error === CODEX_FAILURE) notice = CODEX_FAILURE;
  // 等待内容与操作统一在当前等待卡片展示，不再追加聊天消息。
  if (notice) upsertMessage({id: `progress-${event.sequence}`, role: "progress",
    time: event.createdAt, text: notice, streaming: false, terminal: ["workflow.completed", "workflow.failed", "workflow.cancelled"].includes(event.type)});
}

function findMessage(id) { return state.messages.find(item => item.id === id); }
function upsertMessage(value) {
  const existing = findMessage(value.id);
  if (existing) Object.assign(existing, value);
  else state.messages.push(value);
}

function make(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value != null) element.textContent = value;
  return element;
}

function renderMessages() {
  const box = $("#messages");
  const stayAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  if (!state.messages.length) {
    box.replaceChildren();
    state.messageRows.clear();
    const empty = make("div", "chat-empty");
    const message = state.refreshError
      ? state.refreshRetrying ? "连接暂时中断，正在自动重试" : "暂时无法读取任务信息"
      : isInitializing(state.snapshot)
        ? "系统正在准备任务，完成后将在这里显示进展"
        : "正在等待任务消息";
    empty.append(make("span", "", "···"), make("p", "", message));
    box.append(empty);
    return;
  }
  state.messages.forEach((message, index) => {
    const signature = JSON.stringify([message, index === state.messages.length - 1, state.snapshot?.status]);
    const cached = state.messageRows.get(message.id);
    if (cached?.signature === signature) { placeRow(box, cached.row, index); return; }
    const row = make("article", `chat-row ${message.role || "progress"}${message.streaming ? " streaming" : ""}${message.status === "failed" ? " failed" : ""}`);
    const isUser = message.role === "user";
    const avatar = make("div", "avatar", isUser ? "我" : "AI");
    const content = make("div", "chat-content");
    const meta = make("div", "chat-meta");
    const isFinal = message.terminal;
    const detailNode = state.snapshot?.nodes?.find(node => node.id === message.nodeId);
    const sourceLabel = message.role === "detail" ? (detailNode?.displayName || (message.title === "讨论过程" ? "任务助手" : "执行详情")) : message.role === "progress" ? (isFinal ? "任务结果" : "任务进度") : (message.stepNumber ? `第${message.stepNumber}步执行者` : "任务助手");
    meta.append(make("strong", "", isUser ? "我" : sourceLabel), make("time", "", fmt(message.time)));
    const bubble = make("div", "bubble");
    if (message.role === "detail") {
      const disclosure = make("details", "execution-detail");
      disclosure.open = cached?.row.querySelector("details")?.open || false;
      const summary = make("summary", "", message.title);
      disclosure.append(summary, make("p", "", message.text));
      bubble.append(disclosure);
    } else bubble.append(make("p", "", message.text));
    for (const imageId of message.imageIds || []) {
      const link = make("a", "");
      link.href = `/api/workflows/${encodeURIComponent(state.workflowId)}/input-images/${encodeURIComponent(imageId)}`;
      link.target = "_blank";
      link.rel = "noopener";
      const image = make("img", "conversation-image");
      image.src = link.href;
      image.alt = "对话输入图片";
      image.loading = "lazy";
      image.style.cssText = "max-width:240px;max-height:180px;object-fit:contain";
      link.append(image);
      bubble.append(link);
    }
    if (message.streaming) bubble.append(make("i", "typing-caret"));
    if (message.status === "failed") {
      bubble.append(make("span", "chat-error", message.error || "发送失败，请重试"));
      const retry = make("button", "retry-message", "重试");
      retry.type = "button";
      retry.onclick = () => sendChatMessage(message.id, message.text);
      bubble.append(retry);
    }
    content.append(meta, bubble);
    row.append(avatar, content);
    if (cached?.row.parentNode === box) cached.row.remove();
    state.messageRows.set(message.id, {signature, row});
    placeRow(box, row, index);
  });
  while (box.children.length > state.messages.length) box.lastElementChild.remove();
  const ids = new Set(state.messages.map(message => message.id));
  for (const id of state.messageRows.keys()) if (!ids.has(id)) state.messageRows.delete(id);
  if (stayAtBottom) box.scrollTop = box.scrollHeight;
}

function addDetail(grid, label, value) {
  const item = make("div", "detail-item");
  const content = make("strong", "", value || "—");
  item.append(make("span", "", label), content);
  grid.append(item);
  return content;
}

function resultTextWithoutImageLinks(value, hasArtifacts) {
  const valueText = text(value);
  if (!hasArtifacts) return valueText;
  return valueText
    .replace(/\[[^\]]*\]\([^)]+\.(?:png|jpe?g|gif|webp)\)/gi, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function appendStepArtifacts(result, node) {
  const artifacts = Array.isArray(node.artifacts) ? node.artifacts : [];
  if (!artifacts.length) return;
  const gallery = make("div", "step-artifacts");
  artifacts.forEach((artifact, index) => {
    const artifactUrl = `/api/workflows/${encodeURIComponent(state.workflowId)}/artifacts/${encodeURIComponent(artifact.id)}`;
    const isImage = String(artifact.mediaType || "").toLowerCase().startsWith("image/");
    if (!isImage) {
      const file = make("a", "step-file-link");
      file.href = artifactUrl;
      file.download = artifact.filename || "artifact.bin";
      const description = make("span", "step-file-copy");
      description.append(
        make("strong", "", artifact.filename || `步骤文件 ${index + 1}`),
        make("small", "", `${formatBytes(artifact.byteSize)} · ${artifact.mediaType || "application/octet-stream"}`)
      );
      file.append(make("b", "step-file-icon", "↓"), description, make("em", "", "下载"));
      gallery.append(file);
      return;
    }
    const figure = make("figure", "step-artifact");
    const link = make("a", "step-image-link");
    link.href = artifactUrl;
    link.target = "_blank";
    link.rel = "noopener";
    link.title = "打开原图";
    const image = make("img", "step-image");
    image.src = artifactUrl;
    image.alt = artifacts.length === 1 ? "本步骤生成的图片" : `本步骤生成的第 ${index + 1} 张图片`;
    image.loading = "lazy";
    image.decoding = "async";
    image.addEventListener("error", () => {
      figure.classList.add("failed");
      link.replaceChildren(make("span", "step-image-error", "图片暂时无法加载"));
    }, {once: true});
    link.append(image);
    figure.append(link, make("figcaption", "", artifacts.length === 1 ? "查看生成图片" : `查看生成图片 ${index + 1}`));
    gallery.append(figure);
  });
  result.append(gallery);
}

function formatBytes(value) {
  const bytes = Number(value) || 0;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderSteps(nodes, initializing = false) {
  const list = $("#steps");
  nodes.forEach((node, index) => {
    const chatEnabled = Boolean(node.canContinueChat);
    const taskEnded = TERMINAL.has(state.snapshot?.status);
    const signature = JSON.stringify([taskEnded, chatEnabled, node.resultRevision == null ? node : [node.id, node.resultRevision, node.status, node.executorIp],
      initializing ? initializationMessage(state.snapshot) : null,
      state.snapshot?.pendingAdvance?.completedNodeId === node.id ? state.snapshot.pendingAdvance : null]);
    const cached = state.stepRows.get(node.id);
    if (cached?.signature === signature) { placeRow(list, cached.row, index); return; }
    const stateName = visualState(node.status);
    const row = make("article", `step ${stateName}`);
    const rail = make("div", "step-rail");
    const marker = make("span", "step-marker");
    if (stateName === "running") marker.append(make("i", "spinner"));
    else if (stateName === "completed") marker.textContent = "✓";
    else if (stateName === "failed") marker.textContent = "!";
    else marker.textContent = String(index + 1);
    rail.append(marker);
    if (index < nodes.length - 1) rail.append(make("i", "rail-line"));

    const card = make("div", "step-card");
    const head = make("div", "step-head");
    const title = make("div", "step-title");
    title.append(make("span", "step-number", `第 ${index + 1} 步`), make("h3", "", node.displayName || "任务步骤"));
    head.append(title, make("span", `step-state ${stateName}`, zh(node.status)));

    const details = make("div", "step-details");
    addDetail(details, "执行机", node.agentId || "未指定");
    if (!taskEnded && stateName === "running") {
      addDetail(details, "执行机 IP", node.executorIp || "未登记").className = "executor-ip";
    }
    addDetail(details, "负责角色", node.roleName || "未指定角色");
    addDetail(details, "开始时间", fmt(node.startedAt));
    addDetail(details, "结束时间", fmt(node.finishedAt));
    const duration = addDetail(details, "执行耗时", elapsed(node.startedAt, node.finishedAt));
    if (node.startedAt) {
      duration.dataset.elapsedStart = node.startedAt;
      if (node.finishedAt) duration.dataset.elapsedEnd = node.finishedAt;
    }
    const chat = make(chatEnabled ? "a" : "button", "step-chat-link", "继续沟通");
    chat.ariaLabel = `第 ${index + 1} 步 · 继续沟通`;
    if (chatEnabled) {
      const query = new URLSearchParams({workflowId: state.workflowId, step: String(index + 1)});
      chat.href = `step-chat.html?${query}`;
    } else {
      chat.disabled = true;
      chat.title = taskEnded ? "缺少原会话记录，或原执行尚未确认停止" : "任务结束后可用";
    }
    head.append(chat);
    card.append(head, details);

    if (Array.isArray(node.documents) && node.documents.length) {
      const list = make("div", "step-documents");
      list.append(make("strong", "", "交付文档"));
      for (const doc of node.documents) {
        const available = doc.available && !doc.removed;
        const label = (doc.primary ? "【主文档】" : "") + doc.name + (doc.removed ? "（已移除）" : doc.error ? (available ? "（最新版本未同步） · 查看上次成功版本" : "（未同步）") : " · 查看文档");
        const link = make(available ? "a" : "span", "", label);
        if (available) {
          link.href = `document.html?workflowId=${encodeURIComponent(state.workflowId)}&documentId=${encodeURIComponent(doc.id)}`;
          link.target = "_blank"; link.rel = "noopener";
        }
        list.append(link);
      }
      card.append(list);
    }
    const hasArtifacts = Array.isArray(node.artifacts) && node.artifacts.length > 0;
    if (node.response || node.error || hasArtifacts) {
      const result = make("div", `step-result${node.error ? " error" : ""}`);
      const resultText = resultTextWithoutImageLinks(node.error || node.response, hasArtifacts);
      result.append(make("span", "", node.error ? "未完成原因" : "步骤结果"));
      if (resultText) result.append(make("p", "", resultText));
      if (!node.error) appendStepArtifacts(result, node);
      card.append(result);
    } else if (stateName === "running" || (initializing && index === 0)) {
      const waiting = make("div", "step-waiting");
      const message = initializing && index === 0
        ? initializationMessage(state.snapshot)
        : "正在执行，请稍候…";
      waiting.append(make("i", "pulse-dot"), make("span", "", message));
      card.append(waiting);
    }
    const advance = state.snapshot?.pendingAdvance;
    if (advance?.completedNodeId === node.id) {
      const next = nodes.find(item => item.id === advance.nextNodeId);
      const held = advance.state === "held";
      const policy = advance.kind && advance.kind !== "legacy";
      const blocked = advance.kind === "blocked";
      const finalWait = advance.kind === "finish";
      const gate = make("div", "advance-waiting");
      const copy = make("div", "advance-copy");
      copy.append(
        make("strong", "", advance.state === "busy" ? "正在处理步骤操作，请稍候" : policy ? (blocked ? waitObstacle(advance) : finalWait ? "最终结果等待确认" : "等待进入下一步") : held
          ? `保持等待：暂不进入${next?.displayName || "下一步骤"}`
          : `等待进入下一步：${next?.displayName || "下一步骤"}`),
        make("span", "", policy ? (advance.state === "busy" ? "正在处理，请等待处理结果。" : held ? "等待人工处理，不会自动流转或结束，请通过按钮操作。" : `无人回复将在 ${new Date(advance.expiresAt).toLocaleString()} 自动${blocked?"阻断结束":finalWait?"正常结束":"进入下一步"}。回复后取消倒计时。`) + (blocked && advance.state !== "busy" ? "请通过钉钉卡片“重新执行”处理本步骤，或在配置中心终止任务。" : "") : held
          ? "正在与本步骤执行者讨论。明确提出修改或采纳后更新交接总结，完成后请点击继续。"
          : "两分钟内未回复将自动继续。收到讨论消息后保持等待，点击继续交接最新版总结。")
      );
      const actions = make("div", "advance-actions");
      const confirm = make(
        "button",
        "advance-confirm",
        "确认继续"
      );
      confirm.type = "button";
      confirm.dataset.advanceGate = advance.gateId;
      confirm.dataset.advanceState = advance.state || "countdown";
      confirm.dataset.advanceExpires = advance.expiresAt;
      confirm.dataset.advanceAction = "confirm";
      confirm.onclick = () => confirmAdvance(advance.gateId);
      if (!blocked) actions.append(confirm);
      if (!held && advance.state !== "busy") {
        const hold = make("button", "advance-hold", "保持等待");
        hold.type = "button";
        hold.dataset.advanceGate = advance.gateId;
        hold.dataset.advanceState = "countdown";
        hold.dataset.advanceExpires = advance.expiresAt;
        hold.dataset.advanceAction = "hold";
        hold.onclick = () => holdAdvance(advance.gateId);
        actions.append(hold);
      }
      gate.append(copy, actions);
      card.append(gate);
    }
    row.append(rail, card);
    if (cached?.row.parentNode === list) cached.row.remove();
    state.stepRows.set(node.id, {signature, row});
    placeRow(list, row, index);
  });
  while (list.children.length > nodes.length) list.lastElementChild.remove();
  const ids = new Set(nodes.map(node => node.id));
  for (const id of state.stepRows.keys()) if (!ids.has(id)) state.stepRows.delete(id);
}

function render(snapshot) {
  $("#name").textContent = snapshot.name || "未命名任务";
  const jiraKey = snapshot.jiraContext?.issueKey || "";
  $("#jiraKey").textContent = jiraKey;
  $("#jira").hidden = !jiraKey;
  $("#id").textContent = snapshot.workflowId || state.workflowId;
  $("#refreshNotice").hidden = true;
  $(".live-badge").hidden = false;
  $("#executionDetails").disabled = false;
  const status = $("#status");
  status.textContent = snapshot.termination ? (TERMINAL.has(snapshot.status) ? (snapshot.termination.reasonCategory === "external_condition_limited" ? "外部条件受限" : snapshot.termination.outcome === "blocked" ? "因阻断结束" : "无待处理任务，已结束") : "正在结束") : isInitializing(snapshot) ? "准备中" : zh(snapshot.status);
  status.className = `status ${visualState(snapshot.status)}`;
  const nodes = snapshot.nodes || [];
  const initializing = isInitializing(snapshot);
  const active = nodes.find(node => ACTIVE.has(node.status));
  const failed = nodes.find(node => FAILED.has(node.status));
  const allStepsFinished = nodes.length > 0
    && nodes.every(node => node.status === "completed" || node.status === "skipped");
  const allStepsPending = nodes.length === 0 || nodes.every(node => node.status === "pending");
  $("#current").textContent = snapshot.termination ? snapshot.response
    : snapshot.error === CODEX_FAILURE || nodes.some(node => node.status === "failed" && node.error === CODEX_FAILURE)
    ? CODEX_FAILURE : initializing
    ? initializationMessage(snapshot)
    : snapshot.pendingAdvance?.state === "busy"
    ? "正在处理步骤操作，请稍候"
    : snapshot.pendingAdvance?.kind === "blocked"
    ? waitObstacle(snapshot.pendingAdvance)
    : snapshot.pendingAdvance?.kind === "finish"
    ? "最终结果等待确认结束"
    : snapshot.pendingAdvance?.state === "held"
    ? `任务已暂停，暂不进入第 ${nodes.findIndex(node => node.id === snapshot.pendingAdvance.nextNodeId) + 1} 步`
    : snapshot.pendingAdvance
    ? `上一步已完成，等待进入第 ${nodes.findIndex(node => node.id === snapshot.pendingAdvance.nextNodeId) + 1} 步`
    : active
    ? `第 ${nodes.indexOf(active) + 1} 步：${active.displayName || "正在执行"}`
    : failed ? `第 ${nodes.indexOf(failed) + 1} 步未完成`
      : allStepsFinished && snapshot.status === "completed" ? "全部步骤已完成"
      : allStepsFinished && TERMINAL.has(snapshot.status) ? "所有步骤已完成，但任务总结未完成"
      : allStepsFinished ? "所有步骤已完成，正在生成任务总结"
      : allStepsPending ? "尚未开始" : "等待任务继续";
  $("#progress").textContent = `${snapshot.progress?.completed || 0} / ${snapshot.progress?.total || nodes.length}`;
  renderDuration();
  $("#updated").textContent = new Date().toLocaleString("zh-CN", {hour12: false});
  renderSteps(nodes, initializing);
  renderAdvanceCountdown();
  renderComposer();
}

function renderRefreshError() {
  const status = $("#status");
  status.textContent = state.refreshRetrying ? "重新连接中" : "无法加载";
  status.className = "status failed";
  $("#current").textContent = state.refreshRetrying
    ? "连接暂时中断，正在自动重试…"
    : state.refreshError;
  $("#updated").textContent = new Date().toLocaleString("zh-CN", {hour12: false});
  if (!state.snapshot) {
    $("#name").textContent = "任务信息无法加载";
    $("#steps").replaceChildren(make("p", "", "暂时无法读取步骤信息。"));
    $("#progress").textContent = "—";
    $("#id").textContent = state.workflowId;
  }
  $("#refreshNotice").hidden = false;
  $("#refreshReason").textContent = state.refreshRetrying
    ? "连接暂时中断，正在自动重试。" : state.refreshError + " 已停止自动查询。";
  $(".live-badge").hidden = true;
  $("#executionDetails").disabled = true;
  renderComposer();
  renderAdvanceCountdown();
  renderMessages();
}

function renderDuration() {
  if (!state.snapshot) return;
  $("#duration").textContent = elapsed(state.snapshot.startedAt, state.snapshot.finishedAt);
  document.querySelectorAll("[data-elapsed-start]").forEach(element => {
    element.textContent = elapsed(element.dataset.elapsedStart, element.dataset.elapsedEnd);
  });
  renderAdvanceCountdown();
}

function renderAdvanceCountdown() {
  document.querySelectorAll("[data-advance-gate]").forEach(button => {
    if (state.refreshError) { button.disabled = true; return; }
    const action = state.advanceAction;
    const acting = action?.gateId === button.dataset.advanceGate;
    const held = button.dataset.advanceState === "held";
    const remaining = Math.max(0, Math.ceil((new Date(button.dataset.advanceExpires) - Date.now()) / 1000));
    const gate = state.snapshot?.pendingAdvance;
    if (gate?.kind && gate.kind !== "legacy") {
      const confirm = button.dataset.advanceAction === "confirm";
      const label = gate.kind === "finish" ? "确认结束" : "进入下一步";
      const busy = gate.state === "busy" || (state.snapshot.discussionBusy && confirm);
      button.disabled = !!acting || busy || (!held && remaining <= 0);
      button.textContent = acting ? "正在处理…" : busy ? "正在处理…" : confirm ? label + (!held && remaining > 0 ? `（剩余 ${remaining} 秒）` : "") : "保持等待";
      return;
    }
    if (state.snapshot?.discussionBusy && button.dataset.advanceAction === "confirm") {
      button.textContent = "讨论处理中…";
      button.disabled = true;
    } else if (acting) {
      if (action.type === button.dataset.advanceAction) {
        button.textContent = action.type === "hold" ? "正在保持等待…" : "正在确认…";
      }
      button.disabled = true;
    } else if (held) {
      button.textContent = "确认继续";
      button.disabled = false;
    } else if (remaining > 0) {
      if (button.dataset.advanceAction === "confirm") {
        button.textContent = `确认继续（${remaining} 秒后自动继续）`;
      } else {
        button.textContent = "保持等待";
      }
      button.disabled = false;
    } else {
      if (button.dataset.advanceAction === "confirm") {
        button.textContent = "正在自动进入下一步…";
      }
      button.disabled = true;
    }
  });
}

async function confirmAdvance(gateId) {
  await runAdvanceAction(gateId, "confirm");
}

async function holdAdvance(gateId) {
  await runAdvanceAction(gateId, "hold");
}

async function runAdvanceAction(gateId, action) {
  if (!gateId || state.advanceAction) return;
  state.advanceAction = {gateId, type: action};
  renderAdvanceCountdown();
  try {
    await api(`/api/workflows/${encodeURIComponent(state.workflowId)}/advance/${encodeURIComponent(gateId)}/${action}`, {method: "POST"});
    toast(action === "hold" ? "已保持等待，可与本步骤执行者讨论修改" : "已确认，正在交接最新总结");
  } catch (error) {
    toast(error.message);
  } finally {
    state.advanceAction = null;
    await refresh();
  }
}

function renderComposer() {
  const input = $("#chatInput");
  const button = $("#sendMessage");
  input.disabled = state.sending || !state.snapshot || !!state.refreshError;
  button.disabled = input.disabled || !input.value.trim();
  button.textContent = state.sending ? "发送中…" : "发送";
  $("#chatHint").textContent = TERMINAL.has(state.snapshot?.status)
    ? "任务已结束，仍可只读咨询"
    : state.snapshot?.pendingAdvance ? "与刚完成步骤的执行者讨论；明确要求才更新交接总结，点击按钮继续" : "可只读咨询进度；聊天不操作流程";
}

async function sendChatMessage(messageId, originalText) {
  if (state.sending || !state.snapshot || state.refreshError) return;
  const input = $("#chatInput");
  const value = text(originalText ?? input.value).trim();
  if (!value) return;
  if (value.length > 4000) { toast("消息不能超过 4000 个字符"); return; }
  const id = messageId || newMessageId();
  upsertMessage({id, role: "user", time: new Date().toISOString(), text: value,
    status: "accepted", streaming: false, error: null});
  renderMessages();
  state.sending = true;
  if (!originalText) input.value = "";
  renderComposer();
  try {
    await api(`/api/workflows/${encodeURIComponent(state.workflowId)}/messages`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({messageId: id, text: value})
    });
    const message = findMessage(id);
    if (message) message.status = "accepted";
    scheduleRefresh(2000);
    if (!state.durationTimer) state.durationTimer = setInterval(renderDuration, 1000);
    await refresh();
  } catch (error) {
    const message = findMessage(id);
    if (message) { message.status = "failed"; message.error = error.message; }
    if (error.status === 409) await refresh();
    toast(error.message);
  } finally {
    state.sending = false;
    renderComposer();
    renderMessages();
  }
}

function newMessageId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = [...bytes].map(value => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function scheduleRefresh(delay) {
  if (state.timer) clearTimeout(state.timer);
  state.timer = setTimeout(refresh, document.hidden ? Math.max(delay, 15000) : delay);
}

function start() {
  stop();
  state.refreshRetrying = true;
  refresh();
  state.durationTimer = setInterval(renderDuration, 1000);
}
function stop() {
  if (state.timer) clearTimeout(state.timer);
  if (state.durationTimer) clearInterval(state.durationTimer);
  state.timer = null;
  state.durationTimer = null;
}

$("#lookupForm").onsubmit = event => {
  event.preventDefault();
  const id = $("#workflowInput").value.trim();
  if (id) location.href = `/?workflowId=${encodeURIComponent(id)}`;
};

$("#chatForm").onsubmit = event => {
  event.preventDefault();
  sendChatMessage();
};
$("#chatInput").addEventListener("input", renderComposer);
$("#olderMessages").onclick = loadOlderMessages;
$("#reloadWorkflow").onclick = start;
try { state.showDetails = localStorage.getItem("monitor.executionDetails") === "true"; }
catch { /* 无本地存储时默认精简。 */ }
$("#executionDetails").checked = state.showDetails;
$("#executionDetails").onchange = event => setExecutionDetails(event.target.checked);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && state.workflowId) refresh();
});
window.addEventListener("focus", () => { if (state.workflowId) refresh(); });
$("#chatInput").addEventListener("keydown", event => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    sendChatMessage();
  }
});

if (state.workflowId) {
  $("#lookup").hidden = true;
  $("#monitor").hidden = false;
  $("#id").textContent = state.workflowId;
  start();
} else {
  $("#lookup").hidden = false;
  $("#monitor").hidden = true;
}
gateway();
setInterval(gateway, 15000);
