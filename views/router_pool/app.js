import { createVisibilityPoller, mergeHealthResults } from "./health_refresh.js?v=2.1.0";

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const API_TYPE_LABELS = {
  chat: "聊天",
  image_generation: "文/图生图",
  image_to_text: "图转文",
  embedding: "Embedding",
  rerank: "Rerank",
  stt: "STT",
  tts: "TTS",
  asr: "ASR",
  multimodal: "多模态",
};
const CAPABILITY_LABELS = { text: "文字", image: "图像", audio: "音频", tool_use: "工具调用" };
const CAPABILITY_KEYS = ["text", "image", "audio", "tool_use"];
const CHAT_COMPATIBLE_TYPES = new Set(["chat", "image_to_text", "multimodal"]);
const NODE_PROMPT_LIMIT = 20_000;
const NODE_PROMPT_LIMIT_LABEL = NODE_PROMPT_LIMIT.toLocaleString("zh-CN");
const CAPABILITY_ICONS = {
  text: '<path d="M4 6h16M4 10h16M4 14h12M4 18h10"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m3 17 5-5 4 4 4-6 5 5"/>',
  audio: '<path d="M3 10v4m4-7v10m5-14v18m5-14v10m4-7v4"/>',
  tool_use: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.1-3.1a5.5 5.5 0 0 1-7.3 7.3L6 21a2 2 0 0 1-3-3l7.5-7.5a5.5 5.5 0 0 1 7.3-7.3z"/>',
};
const API_TYPE_CAPABILITIES = {
  chat: { text: true, image: false, audio: false, tool_use: true },
  image_generation: { text: true, image: false, audio: false, tool_use: false },
  image_to_text: { text: true, image: true, audio: false, tool_use: false },
  embedding: { text: true, image: false, audio: false, tool_use: false },
  rerank: { text: true, image: false, audio: false, tool_use: false },
  stt: { text: false, image: false, audio: true, tool_use: false },
  tts: { text: false, image: false, audio: true, tool_use: false },
  asr: { text: false, image: false, audio: true, tool_use: false },
  multimodal: { text: true, image: true, audio: false, tool_use: true },
};
const ERROR_TOKENS = [
  ["timeout", "超时"],
  ["connection", "连接"],
  ["5xx", "5xx"],
  ["429", "429"],
  ["auth", "认证"],
  ["quota", "额度"],
  ["not_found", "404"],
  ["invalid_request", "参数"],
  ["client", "4xx"],
  ["config", "配置"],
  ["unknown", "未知"],
];
const NEW_GROUP_POLICY = {
  per_try_timeout_seconds: 35,
  total_budget_seconds: 100,
  retry_count_per_node: 1,
  retry_interval_seconds: 1,
  max_nodes: 3,
  max_attempts: 4,
  max_input_tokens: 300000,
  max_output_tokens: 100000,
  retry_on: ERROR_TOKENS.map(([token]) => token),
  degrade_on: ERROR_TOKENS.map(([token]) => token),
  empty_response_degrade: false,
};
const TIMEZONE_OFFSETS = [];
for (let minutes = -720; minutes <= 840; minutes += 30) {
  TIMEZONE_OFFSETS.push(minutes);
}
const WEEKDAY_LABELS = [[1, "一"], [2, "二"], [3, "三"], [4, "四"], [5, "五"], [6, "六"], [0, "日"]];

function formatOffset(minutes) {
  const value = Number(minutes) || 0;
  const sign = value >= 0 ? "+" : "-";
  const absolute = Math.abs(value);
  return `UTC${sign}${String(Math.floor(absolute / 60)).padStart(2, "0")}:${String(absolute % 60).padStart(2, "0")}`;
}

function minutesFromTime(value, allowEndOfDay = false) {
  const text = String(value || "");
  if (allowEndOfDay && text === "24:00") return 1440;
  const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(text);
  if (!match) return null;
  return Number(match[1]) * 60 + Number(match[2]);
}

function timeRangeSegments(start, end) {
  if (start < end) return [[start, end]];
  if (start > end) return [[start, 1440], [0, end]];
  return [];
}

function timeRangesOverlap(startA, endA, startB, endB) {
  for (const [aStart, aEnd] of timeRangeSegments(startA, endA)) {
    for (const [bStart, bEnd] of timeRangeSegments(startB, endB)) {
      if (aStart < bEnd && bStart < aEnd) return true;
    }
  }
  return false;
}

function currentTimeLabel(mode, offsetMinutes) {
  const now = new Date();
  if (mode === "offset") {
    const utc = now.getTime() + now.getTimezoneOffset() * 60000;
    const shifted = new Date(utc + Number(offsetMinutes || 0) * 60000);
    return `${shifted.getFullYear()}-${String(shifted.getMonth() + 1).padStart(2, "0")}-${String(shifted.getDate()).padStart(2, "0")} ${String(shifted.getHours()).padStart(2, "0")}:${String(shifted.getMinutes()).padStart(2, "0")}`;
  }
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")} ${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`;
}

let state = { nodes: [], groups: [], stats: {}, hard_cap: {}, migration: {} };
let editingNode = null;
let nodeFormRevision = 0;
let nodePromptLoadState = "ready";
let nodePromptForcedOff = false;
let revealedKey = null;
let healthRevision = 0;
let editingGroup = null;
let memberDraft = [];
let memberSelection = "";
let scheduleDraft = [];
let scheduleSeq = 1;
function readLocalViewPreference() {
  try {
    return localStorage.getItem("routerPoolPublicView");
  } catch {
    // 宿主 iframe 是 sandbox 且没有 allow-same-origin，访问 localStorage 会抛 SecurityError。
    return null;
  }
}
const localViewPreference = readLocalViewPreference();
let publicView = localViewPreference === "list" ? "list" : "cards";
let viewPreferenceReady = Boolean(localViewPreference);
let membershipSaving = false;

function showSaveBar(message, isError = false) {
  if (activeDialog()) {
    showToast(message, isError);
    return;
  }
  const bar = $("#save-bar");
  if (!bar) return;
  $("#save-bar-text").textContent = message;
  bar.classList.toggle("error", Boolean(isError));
  bar.hidden = false;
  clearTimeout(showSaveBar.timer);
  if (!isError) {
    showSaveBar.timer = setTimeout(() => { bar.hidden = true; }, 4200);
  }
}

const $ = (selector) => document.querySelector(selector);
const publicList = $("#public-list");
const groupList = $("#group-list");
const publicSearch = $("#public-search");
const groupSearch = $("#group-search");
const nodeDialog = $("#node-dialog");
const groupDialog = $("#group-dialog");
const confirmDialog = $("#confirm-dialog");
const pageToast = $("#toast");
let activeToast = null;
let toastTimer;

function activeDialog() {
  // Only the confirmation can be opened over another dialog.
  return [confirmDialog, groupDialog, nodeDialog].find((dialog) => dialog.open);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function clearToast() {
  clearTimeout(toastTimer);
  if (!activeToast) return;
  if (activeToast === pageToast) activeToast.hidden = true;
  activeToast.textContent = "";
  activeToast.classList.remove("error");
  activeToast = null;
}

function showToast(message, isError = false) {
  clearToast();
  // showModal() places the dialog above all page content, including the page toast.
  activeToast = activeDialog()?.querySelector(".dialog-toast") || pageToast;
  if (activeToast === pageToast) activeToast.hidden = false;
  activeToast.classList.toggle("error", Boolean(isError));
  activeToast.textContent = message;
  toastTimer = setTimeout(clearToast, 3200);
}

function capabilityIconsHtml(capabilities) {
  const icons = CAPABILITY_KEYS.map((key) => {
    const enabled = (capabilities || []).includes(key);
    const label = `${CAPABILITY_LABELS[key]}：${enabled ? "已启用" : "未启用"}`;
    return `<span class="capability-icon${enabled ? " is-enabled" : ""}" role="img" aria-label="${label}" title="${label}">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${CAPABILITY_ICONS[key]}</svg>
    </span>`;
  }).join("");
  return `<span class="capability-icons" role="group" aria-label="API 能力">${icons}</span>`;
}

function providerId(node) {
  return node.provider_id || `multi_api_router:${node.id}`;
}

function healthInfo(node) {
  const health = node && node.health;
  if (!health || typeof health !== "object") {
    return { state: "unknown", label: "未检测", detail: "", title: "尚未执行健康检查" };
  }
  if (health.ok === true) {
    const latency = Number(health.latency_ms || 0);
    return {
      state: "ok",
      label: "正常",
      detail: latency > 0 ? `${latency}ms` : "",
      title: health.status || "正常",
    };
  }
  if (health.disposition === "not_an_error") {
    return { state: "unknown", label: "未判定", detail: health.status || "", title: health.status || "未判定" };
  }
  const statusCode = Number(health.http_status || 0);
  const detail = statusCode >= 400
    ? `HTTP ${statusCode}`
    : (health.status || "异常");
  return {
    state: "error",
    label: "异常",
    detail,
    title: [health.status, health.error_type].filter(Boolean).join(" · ") || detail,
  };
}

function healthBadgeHtml(node) {
  const info = healthInfo(node);
  const dotClass = info.state === "ok" ? "ok" : info.state === "error" ? "off" : "";
  return `
    <span class="health-line" title="${escapeHtml(info.title || info.detail || info.label)}">
      <span class="dot ${dotClass}"></span>
      <span class="muted">${escapeHtml(info.label)}${info.detail ? ` · ${escapeHtml(info.detail)}` : ""}</span>
    </span>
  `;
}

async function refreshHealth() {
  const snapshot = state;
  const revision = healthRevision;
  const { health } = await bridge.apiGet("pool/health");
  if (snapshot !== state || revision !== healthRevision) return;
  const changed = mergeHealthResults(state.nodes, health);
  for (const card of publicList.children) {
    const node = changed.get(card.dataset.nodeId);
    if (node) card.querySelector(".health-line").outerHTML = healthBadgeHtml(node);
  }
}

async function load() {
  try {
    state = await bridge.apiGet("pool");
    if (!viewPreferenceReady) {
      const serverView = state.preferences?.public_view;
      if (serverView === "cards" || serverView === "list") {
        publicView = serverView;
      }
      viewPreferenceReady = true;
    }
    renderAll();
  } catch (error) {
    showToast(error.message || "读取公共池失败", true);
  }
}

function renderAll() {
  const version = String(state.plugin_version || "").trim();
  const badge = $("#plugin-version");
  badge.textContent = version ? `v${version.replace(/^v/i, "")}` : "";
  badge.hidden = !version;
  $("#node-count").textContent = state.stats.node_count ?? state.nodes.length;
  $("#assigned-count").textContent = state.stats.assigned_count ?? 0;
  $("#group-count").textContent = state.stats.group_count ?? state.groups.length;
  $("#hard-cap-state").textContent = state.hard_cap.enabled ? "开启" : "关闭";
  $("#hard-cap-enabled").checked = Boolean(state.hard_cap.enabled);
  $("#hard-cap-seconds").value = state.hard_cap.seconds ?? 600;
  $("#subtitle").textContent = `公共池 ${state.nodes.length} 个 API · 组池 ${state.groups.length} 个组`;
  renderPublicList();
  renderGroupList();
  renderMemberOptions();
}

function filteredNodes() {
  const query = publicSearch.value.trim().toLowerCase();
  if (!query) return state.nodes;
  return state.nodes.filter((node) => (
    String(node.name || "").toLowerCase().includes(query)
    || String(node.id || "").toLowerCase().includes(query)
    || String(node.model || "").toLowerCase().includes(query)
  ));
}

function groupPickerHtml(node) {
  const standardGroups = state.groups.filter((group) => group.type === "standard");
  if (!standardGroups.length) {
    return '<details class="group-picker"><summary>加入标准组</summary><div class="group-picker-menu"><span class="muted">还没有标准组</span></div></details>';
  }
  const rows = standardGroups.map((group) => {
    const checked = (node.groups || []).some((item) => item.id === group.id);
    return `
      <label class="group-picker-row">
        <input type="checkbox" class="node-group-toggle" data-node-id="${escapeHtml(node.id)}" data-group-id="${escapeHtml(group.id)}" ${checked ? "checked" : ""} />
        <span class="group-picker-name">#${escapeHtml(group.number)} ${escapeHtml(group.name)}</span>
      </label>
    `;
  }).join("");
  return `<details class="group-picker"><summary>加入标准组</summary><div class="group-picker-menu">${rows}</div></details>`;
}

function nodeActionsHtml(node) {
  return `
    <button class="button secondary small" type="button" data-action="edit">编辑连接</button>
    <button class="button secondary small" type="button" data-action="test">测试 API</button>
    ${groupPickerHtml(node)}
  `;
}

function nodeGroupChipsHtml(node) {
  return (node.groups || []).map((group) => (
    `<span class="chip">#${escapeHtml(group.number)} ${escapeHtml(group.name)}</span>`
  )).join("") || '<span class="chip muted">未进组</span>';
}

function nodeCardHtml(node) {
  return `
    <article class="card" data-node-id="${escapeHtml(node.id)}">
      <div class="card-head">
        <div>
          <h3>${escapeHtml(node.name || node.id)}</h3>
          <p class="card-model">${escapeHtml(node.model || "未填写模型")}</p>
        </div>
        <span class="badge">${escapeHtml(node.api_type_label || API_TYPE_LABELS[node.api_type] || node.api_type)}</span>
      </div>
      <div class="api-card-connection">
        <p class="card-base-url">${escapeHtml(node.base_url || "未填写 API Base")}</p>
        <span class="chip">${node.api_key_present ? "Key 已保存" : "未保存 Key"}</span>
      </div>
      <div class="api-card-meta">
        <div class="api-card-status">${healthBadgeHtml(node)}</div>
        ${capabilityIconsHtml(node.capabilities)}
      </div>
      <div class="badge-row node-groups" role="group" aria-label="已加入的路由组">${nodeGroupChipsHtml(node)}</div>
      <div class="card-actions">${nodeActionsHtml(node)}</div>
    </article>
  `;
}

function nodeRowHtml(node) {
  return `
    <div class="api-row" data-node-id="${escapeHtml(node.id)}">
      <div class="api-row-main">
        <strong>${escapeHtml(node.name || node.id)}</strong>
        <span class="api-row-model">${escapeHtml(node.model || "未填写模型")}</span>
        <small class="api-row-base">${escapeHtml(node.base_url || "未填写 API Base")}</small>
      </div>
      <div class="api-row-meta">
        ${capabilityIconsHtml(node.capabilities)}
        <span class="badge">${escapeHtml(node.api_type_label || API_TYPE_LABELS[node.api_type] || node.api_type)}</span>
        ${healthBadgeHtml(node)}
        <div class="badge-row node-groups" role="group" aria-label="已加入的路由组">${nodeGroupChipsHtml(node)}</div>
      </div>
      <div class="api-row-actions">${nodeActionsHtml(node)}</div>
    </div>
  `;
}

function renderPublicList() {
  const nodes = filteredNodes();
  for (const button of document.querySelectorAll("[data-public-view]")) {
    button.classList.toggle("active", button.dataset.publicView === publicView);
  }
  if (!nodes.length) {
    publicList.className = publicView === "list" ? "api-list" : "card-grid";
    publicList.innerHTML = '<p class="empty">没有匹配的 API。新增 API 默认只进公共池，不会自动加入路由组。</p>';
    return;
  }
  if (publicView === "list") {
    publicList.className = "api-list";
    publicList.innerHTML = nodes.map(nodeRowHtml).join("");
  } else {
    publicList.className = "card-grid";
    publicList.innerHTML = nodes.map(nodeCardHtml).join("");
  }
}

function filteredGroups() {
  const query = groupSearch.value.trim().toLowerCase().replace(/^#/, "");
  if (!query) return state.groups;
  return state.groups.filter((group) => (
    String(group.name || "").toLowerCase().includes(query)
    || String(group.number || "").includes(query)
  ));
}

function renderGroupList() {
  const groups = filteredGroups();
  if (!groups.length) {
    groupList.innerHTML = '<p class="empty">还没有路由组。新建标准组后，从公共池选择 API 加入。</p>';
    return;
  }
  groupList.innerHTML = groups.map((group) => {
    const policy = group.policy || {};
    const memberCount = (group.members || []).length;
    const scheduleCount = (group.schedule || []).length;
    const isTimeSlot = group.type === "time_slot";
    return `
      <article class="card group-card" data-group-id="${escapeHtml(group.id)}">
        <div class="card-head">
          <div>
            <h3><span class="group-number">#${escapeHtml(group.number)}</span> ${escapeHtml(group.name)}</h3>
            <p class="card-model">${isTimeSlot ? "时段路由组" : "标准路由组"}${group.default ? " · 默认入口" : ""}</p>
          </div>
          <div class="badge-stack">
            ${group.default ? '<span class="badge strong">默认路由</span>' : ""}
            <span class="badge ${isTimeSlot && group.schedule_pending ? "warn" : ""}">${escapeHtml(group.type_label)}</span>
          </div>
        </div>
        <div class="badge-row">
          <span class="chip">${isTimeSlot ? `${scheduleCount} 个时间段` : `${memberCount} 个成员`}</span>
          ${isTimeSlot
            ? `<span class="chip">默认 ${escapeHtml(group.default_api_name || "未设置")}</span>
               <span class="chip">${escapeHtml(group.timezone_label || "服务器本地")}</span>
               <span class="chip">单次 ${escapeHtml(policy.per_try_timeout_seconds ?? "-")}s</span>
               <span class="chip">总预算 ${escapeHtml(policy.total_budget_seconds ?? "-")}s</span>
               ${group.schedule_pending ? '<span class="chip warn">待确认配置</span>' : ""}`
            : `<span class="chip">单次 ${escapeHtml(policy.per_try_timeout_seconds ?? "-")}s</span>
               <span class="chip">总预算 ${escapeHtml(policy.total_budget_seconds ?? "-")}s</span>
               <span class="chip">重试 ${escapeHtml(policy.retry_count_per_node ?? 0)} 次</span>`}
        </div>
        <div class="card-actions">
          <button class="button secondary" type="button" data-action="edit">编辑组</button>
        </div>
      </article>
    `;
  }).join("");
}

function renderMemberOptions() {
  const existing = new Set(memberDraft.map((item) => item.api_id));
  const available = state.nodes.filter((node) => !existing.has(node.id));
  const selected = available.find((node) => node.id === memberSelection);
  memberSelection = selected?.id || "";
  $("#member-selection").textContent = selected
    ? (selected.name || selected.id)
    : available.length ? "从公共池选择 API…" : "没有可添加的 API";
  $("#member-select").disabled = available.length === 0;
  $("#member-add").disabled = !selected;
  $("#member-options").innerHTML = available.map((node) => `
    <button type="button" class="member-option" data-member-id="${escapeHtml(node.id)}" aria-pressed="${node === selected}">
      <span class="member-option-identity">
        <strong>${escapeHtml(node.name || node.id)}</strong>
        ${node.model ? `<small>${escapeHtml(node.model)}</small>` : ""}
      </span>
      ${capabilityIconsHtml(node.capabilities)}
    </button>
  `).join("");
}

function renderMemberRows() {
  const list = $("#member-list");
  if (!list) return;
  if (!memberDraft.length) {
    list.innerHTML = '<p class="empty">还没有成员，请从公共池添加 API。</p>';
    return;
  }
  const nodes = new Map(state.nodes.map((node) => [node.id, node]));
  list.innerHTML = memberDraft.map((member, index) => `
    <div class="member-row" data-index="${index}">
      <span class="member-position">#${index + 1}</span>
      <div class="member-main">
        <strong>${escapeHtml(member.name || member.api_id)}</strong>
        <code>${escapeHtml(member.api_id)}</code>
      </div>
      ${capabilityIconsHtml(nodes.get(member.api_id)?.capabilities)}
      <label class="inline-check">
        <input type="checkbox" class="member-enabled" ${member.enabled ? "checked" : ""} />
        <span>启用</span>
      </label>
      <div class="member-actions">
        <button class="button secondary small" type="button" data-member-action="up" ${index === 0 ? "disabled" : ""} aria-label="上移">↑</button>
        <button class="button secondary small" type="button" data-member-action="down" ${index === memberDraft.length - 1 ? "disabled" : ""} aria-label="下移">↓</button>
        <button class="button secondary small" type="button" data-member-action="remove">移除</button>
      </div>
    </div>
  `).join("");
}

function renderPolicyFields() {
  const container = $("#policy-fields");
  if (!container) return;
  const policy = editingGroup ? editingGroup.policy || {} : NEW_GROUP_POLICY;
  const isTimeSlot = $("#group-type").value === "time_slot";
  const numberFields = isTimeSlot
    ? [
        ["per_try_timeout_seconds", "单次超时（秒）", 1, 600, ""],
        ["total_budget_seconds", "组总预算（秒）", 1, 600, ""],
        ["retry_count_per_node", "默认 API 重试次数", 0, 5, "重试完仍失败就直接报错，不再换其他节点。"],
        ["retry_interval_seconds", "重试间隔（秒）", 0, 3600, ""],
        ["max_input_tokens", "输入上限（tokens）", 1000, 2000000, "按 AstrBot 粗粒度估算，含图片 token。"],
        ["max_output_tokens", "输出上限（tokens）", 1, 131072, "作为请求的 max_tokens 上限。"],
      ]
    : [
        ["per_try_timeout_seconds", "单节点超时（秒）", 1, 600, ""],
        ["total_budget_seconds", "组总预算（秒）", 1, 600, ""],
        ["retry_count_per_node", "单节点重试次数", 0, 5, ""],
        ["retry_interval_seconds", "重试间隔（秒）", 0, 3600, ""],
        ["max_nodes", "最多尝试节点数", 1, 50, "一次请求里按顺序最多尝试几个节点，不是组内 API 总数。"],
        ["max_attempts", "最多调用数", 1, 100, "包含重试在内的总调用次数上限。"],
        ["max_input_tokens", "输入上限（tokens）", 1000, 2000000, "按 AstrBot 粗粒度估算，含图片 token。"],
        ["max_output_tokens", "输出上限（tokens）", 1, 131072, "作为请求的 max_tokens 上限。"],
      ];
  container.innerHTML = numberFields.map(([key, label, min, max, hint]) => {
    const id = `policy-${key}`;
    return `
      <div class="field">
        <div class="field-heading">
          <label for="${id}">${label}</label>
          ${hint ? `
            <button class="help-button" type="button" aria-label="${label}说明" popovertarget="${id}-hint">?</button>
            <span class="group-help" id="${id}-hint" popover>${hint}</span>
          ` : ""}
        </div>
        <input id="${id}" type="number" class="policy-number" data-key="${key}"
          min="${min}" max="${max}" step="${key === "retry_interval_seconds" ? "0.1" : "1"}"
          value="${escapeHtml(policy[key] ?? NEW_GROUP_POLICY[key])}" ${hint ? `aria-describedby="${id}-hint"` : ""} />
      </div>
    `;
  }).join("");
  $("#group-error-policy").hidden = isTimeSlot;
  $("#empty-response-label").textContent = isTimeSlot ? "空响应按失败处理" : "空响应也降级到下一个成员";
  $("#empty-response-degrade").checked = Boolean(policy.empty_response_degrade);
}

function renderScheduleRows() {
  const list = $("#schedule-list");
  if (!list) return;
  if (!scheduleDraft.length) {
    list.innerHTML = '<p class="empty">还没有时间段。未命中任何时段时会直接使用默认 API。</p>';
    validateScheduleUi();
    return;
  }
  list.innerHTML = scheduleDraft.map((item, index) => `
    <div class="schedule-row" data-index="${index}">
      <label class="field">
        <span>开始</span>
        <input type="text" class="schedule-start" maxlength="5" placeholder="HH:MM" value="${escapeHtml(item.start || "08:00")}" />
      </label>
      <label class="field">
        <span>结束</span>
        <input type="text" class="schedule-end" maxlength="5" placeholder="HH:MM 或 24:00" value="${escapeHtml(item.end || "20:00")}" />
      </label>
      <label class="field schedule-api">
        <span>API</span>
        <select class="schedule-api-select">
          ${state.nodes.map((node) => `<option value="${escapeHtml(node.id)}" ${node.id === item.api_id ? "selected" : ""}>${escapeHtml(node.name || node.id)}</option>`).join("")}
        </select>
      </label>
      <label class="inline-check">
        <input type="checkbox" class="schedule-enabled" ${item.enabled ? "checked" : ""} />
        <span>启用</span>
      </label>
      <button class="button secondary small" type="button" data-schedule-action="remove">移除</button>
    </div>
  `).join("");
  validateScheduleUi();
}

function renderTimeSlotMeta() {
  const select = $("#slot-default-api");
  if (!select) return;
  const group = editingGroup || {};
  const selected = select.value || group.default_api_id || "";
  select.innerHTML = '<option value="">请选择默认 API</option>' + state.nodes.map((node) => (
    `<option value="${escapeHtml(node.id)}">${escapeHtml(node.name || node.id)} · ${escapeHtml(node.model || "")}</option>`
  )).join("");
  if (selected && state.nodes.some((node) => node.id === selected)) {
    select.value = selected;
  } else {
    select.value = "";
  }
  const mode = $("#slot-timezone-mode").value || group.timezone_mode || "local";
  $("#slot-timezone-mode").value = mode;
  const offsetSelect = $("#slot-timezone-offset");
  offsetSelect.innerHTML = TIMEZONE_OFFSETS.map((minutes) => (
    `<option value="${minutes}">${formatOffset(minutes)}</option>`
  )).join("");
  const offset = Number(group.timezone_offset_minutes || 0);
  offsetSelect.value = String(TIMEZONE_OFFSETS.includes(offset) ? offset : 0);
  updateTimezoneDisplay();
  validateScheduleUi();
}

function updateTimezoneDisplay() {
  const mode = $("#slot-timezone-mode").value;
  const offset = Number($("#slot-timezone-offset").value || 0);
  const server = state.server_timezone || { label: "服务器本地" };
  $("#slot-offset-field").hidden = mode !== "offset";
  $("#slot-timezone-hint").textContent = mode === "offset"
    ? "按指定 UTC 偏移计算，不受服务器时区影响。"
    : `跟随服务器本地时区：${server.label || "服务器本地"}`;
  const serverOffset = Number(server.offset_minutes);
  const effectiveOffset = mode === "offset"
    ? offset
    : (Number.isFinite(serverOffset) ? serverOffset : 0);
  $("#slot-now-label").textContent = Number.isFinite(serverOffset) || mode === "offset"
    ? currentTimeLabel("offset", effectiveOffset)
    : currentTimeLabel("local", 0);
  $("#slot-timezone-label").textContent = mode === "offset"
    ? formatOffset(offset)
    : (server.label || "服务器本地");
}

function validateScheduleUi() {
  const warning = $("#schedule-warning");
  const saveButton = $("#group-save");
  if (!warning || !saveButton) return true;
  if ($("#group-type").value !== "time_slot") {
    warning.hidden = true;
    saveButton.disabled = false;
    return true;
  }
  const errors = [];
  const defaultApi = $("#slot-default-api").value;
  if (!defaultApi) {
    errors.push("请选择默认 API；未命中时段或时段 API 失败时需要使用。");
  }
  const enabled = scheduleDraft.filter((item) => item.enabled);
  const ranges = [];
  enabled.forEach((item, index) => {
    const start = minutesFromTime(item.start);
    const end = minutesFromTime(item.end, true);
    if (start === null || end === null) {
      errors.push(`第 ${index + 1} 个时间段格式无效；开始用 00:00–23:59，结束用 00:00–24:00。`);
      return;
    }
    if (start === end) {
      errors.push(`第 ${index + 1} 个时间段开始和结束不能相同。`);
      return;
    }
    ranges.push({ start, end, index });
  });
  for (let left = 0; left < ranges.length; left += 1) {
    for (let right = left + 1; right < ranges.length; right += 1) {
      if (timeRangesOverlap(
        ranges[left].start,
        ranges[left].end,
        ranges[right].start,
        ranges[right].end,
      )) {
        errors.push(
          `第 ${ranges[left].index + 1} 与第 ${ranges[right].index + 1} 个时间段重叠，禁止保存（跨午夜也参与检测）。`
        );
      }
    }
  }
  if (errors.length) {
    warning.hidden = false;
    warning.innerHTML = `<strong>无法保存</strong><span>${errors.map(escapeHtml).join(" ")}</span>`;
  } else {
    warning.hidden = true;
    warning.innerHTML = "";
  }
  saveButton.disabled = errors.length > 0;
  return errors.length === 0;
}

function toggleGroupEditors() {
  const isTimeSlot = $("#group-type").value === "time_slot";
  $("#standard-editor").hidden = isTimeSlot;
  $("#timeslot-editor").hidden = !isTimeSlot;
  renderPolicyFields();
  if (isTimeSlot) renderTimeSlotMeta();
  validateScheduleUi();
}

function isCurrentNodeForm(revision) {
  return revision === nodeFormRevision && nodeDialog.open;
}

function updateNodePromptCount() {
  const prompt = $("#node-prompt");
  let length = 0;
  for (const character of prompt.value) length += 1;
  const count = $("#node-prompt-count");
  const tooLong = length > NODE_PROMPT_LIMIT;
  count.textContent = `${length.toLocaleString("zh-CN")} / ${NODE_PROMPT_LIMIT_LABEL} 字${tooLong ? "（超过上限）" : ""}`;
  count.classList.toggle("capability-error", tooLong);
  prompt.setAttribute("aria-invalid", String(tooLong));
  return length;
}

function updateNodePromptUi() {
  const compatible = CHAT_COMPATIBLE_TYPES.has($("#node-api-type").value);
  const enabled = $("#node-prompt-enabled");
  if (!compatible) {
    // A type change must also turn off an enabled value from a pending read.
    enabled.checked = false;
    nodePromptForcedOff = true;
  }
  const editable = compatible && nodePromptLoadState === "ready" && !$("#node-save").disabled;
  $("#node-prompt-field").hidden = !compatible;
  enabled.disabled = !editable;
  $("#node-prompt").disabled = !editable;
  $("#node-prompt-status").textContent = nodePromptLoadState === "failed"
    ? "读取失败。保存其他设置不会覆盖提示词；重新打开此窗口可重试。"
    : nodePromptLoadState === "ready" ? "" : "正在读取提示词；此时保存不会覆盖提示词。";
}

async function loadNodePrompt() {
  if (nodePromptLoadState !== "unloaded" || !CHAT_COMPATIBLE_TYPES.has($("#node-api-type").value)) return;
  const revision = nodeFormRevision;
  const id = editingNode.id;
  nodePromptLoadState = "loading";
  try {
    const data = await bridge.apiGet("pool/node/prompt", { id });
    if (!isCurrentNodeForm(revision)) return;
    if (typeof data?.system_prompt_enabled !== "boolean" || typeof data?.system_prompt !== "string") {
      throw new Error("Invalid node prompt response");
    }
    const prompt = $("#node-prompt");
    prompt.value = data.system_prompt;
    $("#node-prompt-enabled").checked = data.system_prompt_enabled && !nodePromptForcedOff && Boolean(prompt.value.trim());
    nodePromptLoadState = "ready";
    updateNodePromptCount();
  } catch {
    if (!isCurrentNodeForm(revision)) return;
    nodePromptLoadState = "failed";
  }
  updateNodePromptUi();
}

function resetNodeForm(node = null) {
  editingNode = node;
  nodeFormRevision += 1;
  revealedKey = null;
  $("#node-dialog-title").textContent = node ? "编辑 API 连接" : "新建 API";
  $("#node-name").value = node ? node.name || "" : "";
  $("#node-api-type").value = node ? node.api_type || "chat" : "chat";
  $("#node-base-url").value = node ? node.base_url || "" : "";
  $("#node-api-key").value = node ? node.api_key_masked || "" : "";
  setNodeKeyVisible(false);
  $("#node-key-toggle").disabled = false;
  $("#node-thinking").checked = Boolean(node?.enable_thinking);
  $("#node-thinking-field").hidden = !CHAT_COMPATIBLE_TYPES.has($("#node-api-type").value);
  $("#node-reasoning").value = node ? node.reasoning_effort || "" : "";
  $("#node-reasoning-field").hidden = !CHAT_COMPATIBLE_TYPES.has($("#node-api-type").value);
  nodePromptLoadState = node ? "unloaded" : "ready";
  nodePromptForcedOff = false;
  $("#node-prompt-enabled").checked = false;
  $("#node-prompt").value = "";
  $("#node-save").disabled = false;
  updateNodePromptCount();
  updateNodePromptUi();
  $("#node-delete").hidden = !node;
  $("#node-delete").disabled = false;
  $("#node-model").value = node ? node.model || "" : "";
  const capabilities = new Set(node ? node.capabilities || [] : ["text", "tool_use"]);
  $("#node-cap-text").checked = capabilities.has("text");
  $("#node-cap-image").checked = capabilities.has("image");
  $("#node-cap-audio").checked = capabilities.has("audio");
  $("#node-cap-tools").checked = capabilities.has("tool_use");
  $("#node-capability-error").hidden = true;
  $("#node-key-hint").textContent = node
    ? "保留掩码即可沿用原 Key，替换时直接输入新 Key。"
    : "新增 API 默认只进公共池，不自动加入任何组。";
  $("#node-provider-preview").textContent = node
    ? `Provider ID：${providerId(node)}`
    : "Provider ID：保存后生成 multi_api_router:api_upstream_N";
  resetModelPicker();
}

function openNodeForm(node = null) {
  resetNodeForm(node);
  nodeDialog.showModal();
  loadNodePrompt();
}

function setNodeKeyVisible(visible) {
  const input = $("#node-api-key");
  const toggle = $("#node-key-toggle");
  input.type = visible ? "text" : "password";
  toggle.textContent = visible ? "隐藏 Key" : "显示 Key";
  toggle.setAttribute("aria-pressed", String(visible));
  toggle.hidden = !visible && !(editingNode?.api_key_present && input.value === editingNode.api_key_masked);
}

async function toggleNodeKey() {
  const input = $("#node-api-key");
  const toggle = $("#node-key-toggle");
  if (input.type === "text") {
    if (input.value === revealedKey) input.value = editingNode.api_key_masked;
    revealedKey = null;
    setNodeKeyVisible(false);
    return;
  }
  if (!editingNode?.api_key_present || input.value !== editingNode.api_key_masked) return;
  const revision = nodeFormRevision;
  const masked = input.value;
  toggle.disabled = true;
  try {
    const { api_key: key } = await bridge.apiPost("pool/node/reveal", { id: editingNode.id });
    if (revision !== nodeFormRevision || !nodeDialog.open || input.value !== masked) return;
    if (typeof key !== "string" || !key) throw new Error("此 API 没有可显示的 Key");
    revealedKey = key;
    input.value = key;
    setNodeKeyVisible(true);
  } catch (error) {
    if (revision === nodeFormRevision && nodeDialog.open) {
      showToast(error.message || "查看 API Key 失败", true);
    }
  } finally {
    if (revision === nodeFormRevision) toggle.disabled = false;
  }
}

function nodeKeyToSubmit() {
  const key = $("#node-api-key").value;
  return revealedKey !== null && key === revealedKey ? editingNode.api_key_masked : key;
}

function applyCapabilitiesForType() {
  const apiType = $("#node-api-type").value;
  $("#node-thinking-field").hidden = !CHAT_COMPATIBLE_TYPES.has(apiType);
  $("#node-reasoning-field").hidden = !CHAT_COMPATIBLE_TYPES.has(apiType);
  const flags = API_TYPE_CAPABILITIES[apiType] || API_TYPE_CAPABILITIES.chat;
  for (const [key, inputId] of [["text", "#node-cap-text"], ["image", "#node-cap-image"], ["audio", "#node-cap-audio"], ["tool_use", "#node-cap-tools"]]) {
    $(inputId).checked = Boolean(flags[key]);
  }
  $("#node-capability-error").hidden = true;
  updateNodePromptUi();
  loadNodePrompt();
}

function resetGroupForm(group = null) {
  editingGroup = group;
  memberSelection = "";
  memberDraft = group
    ? (group.members || [])
        .map((item) => ({ ...item }))
        .sort((left, right) => Number(left.order || 0) - Number(right.order || 0))
    : [];
  scheduleDraft = group ? (group.schedule || []).map((item) => ({ ...item })) : [];
  const weekdays = new Set(group?.active_weekdays ?? WEEKDAY_LABELS.map(([value]) => value));
  $("#slot-weekday-options").innerHTML = WEEKDAY_LABELS.map(([value, label]) => `
    <label class="inline-check">
      <input type="checkbox" value="${value}" ${weekdays.has(value) ? "checked" : ""} />
      <span>周${label}</span>
    </label>
  `).join("");
  scheduleSeq = scheduleDraft.length + 1;
  const isDefault = Boolean(group && group.default);
  $("#group-dialog-title").textContent = group ? `编辑组 #${group.number}` : "新建路由组";
  $("#group-name").value = group ? group.name || "" : "";
  $("#group-name").disabled = isDefault;
  $("#group-name-help").hidden = !isDefault;
  $("#group-type").value = group ? group.type || "standard" : "standard";
  $("#group-type").disabled = Boolean(group);
  $("#group-type-hint").textContent = group
    ? "类型创建后不可切换。"
    : "标准组按成员顺序路由；时段组按当前时段选 API，失败转默认 API。类型创建后不可切换。";
  $("#group-number").value = group ? `#${group.number}` : "自动分配";
  $("#group-provider-id").value = group ? group.provider_id : "保存后生成";
  $("#group-delete").hidden = !group || !group.deletable;
  $("#slot-timezone-mode").value = group ? group.timezone_mode || "local" : "local";
  $("#slot-default-api").value = group ? group.default_api_id || "" : "";
  renderMemberRows();
  renderPolicyFields();
  renderScheduleRows();
  renderMemberOptions();
  toggleGroupEditors();
  renderTimeSlotMeta();
}

function collectPolicy() {
  const policy = {};
  document.querySelectorAll(".policy-number").forEach((input) => {
    const value = Number(input.value);
    if (!Number.isFinite(value)) {
      throw new Error(`${input.dataset.key} 必须是数字`);
    }
    policy[input.dataset.key] = value;
  });
  for (const key of ["retry_on", "degrade_on"]) {
    const inputs = document.querySelectorAll(`.policy-token[data-key="${key}"]`);
    if (inputs.length) {
      policy[key] = Array.from(inputs)
        .filter((input) => input.checked)
        .map((input) => input.value);
    }
  }
  policy.empty_response_degrade = $("#empty-response-degrade").checked;
  return policy;
}

function resetModelPicker() {
  $("#node-model-options").hidden = true;
  $("#node-model-options").innerHTML = "";
  $("#node-model-hint").textContent = "可手动填写，或从当前 API 的模型列表点选。";
}

async function fetchModels() {
  const apiBase = $("#node-base-url").value.trim();
  const apiKey = nodeKeyToSubmit();
  const button = $("#node-fetch-models");
  const select = $("#node-model-options");
  const hint = $("#node-model-hint");
  if (!apiBase) {
    showToast("请先填写 API Base", true);
    return;
  }
  if (!apiKey && !editingNode) {
    showToast("请先填写 API Key", true);
    return;
  }
  button.disabled = true;
  hint.textContent = "正在获取模型列表…";
  try {
    const payload = { api_base: apiBase, api_key: apiKey };
    if (editingNode) payload.node_id = editingNode.id;
    const data = await bridge.apiPost("upstreams/models", payload);
    const models = Array.isArray(data.models) ? data.models : [];
    if (!models.length) {
      select.hidden = true;
      hint.textContent = "接口没有返回可用模型。";
      showToast("没有获取到模型", true);
      return;
    }
    select.innerHTML = '<option value="">选择模型（共 ' + models.length + " 个）</option>"
      + models.map((model) => (
        `<option value="${escapeHtml(model)}">${escapeHtml(model)}</option>`
      )).join("");
    select.hidden = false;
    hint.textContent = data.truncated
      ? `已显示前 ${models.length} 个模型。`
      : `共 ${models.length} 个模型，点选后填入模型 ID。`;
    showToast(`已获取 ${models.length} 个模型`);
  } catch (error) {
    select.hidden = true;
    hint.textContent = error.message || "获取模型列表失败，请检查 API Base、Key 和网络。";
    showToast(error.message || "获取模型列表失败", true);
  } finally {
    button.disabled = false;
  }
}

async function saveNode(event) {
  event.preventDefault();
  const saveButton = $("#node-save");
  if (saveButton.disabled || !nodeDialog.open) return;
  const revision = nodeFormRevision;
  const apiType = $("#node-api-type").value;
  const payload = {
    name: $("#node-name").value.trim(),
    api_type: apiType,
    api_base: $("#node-base-url").value.trim(),
    api_key: nodeKeyToSubmit(),
    model: $("#node-model").value.trim(),
    supports_text: $("#node-cap-text").checked,
    supports_image: $("#node-cap-image").checked,
    supports_audio: $("#node-cap-audio").checked,
    supports_tools: $("#node-cap-tools").checked,
  };
  if (CHAT_COMPATIBLE_TYPES.has(apiType)) {
    payload.enable_thinking = $("#node-thinking").checked;
    payload.reasoning_effort = $("#node-reasoning").value;
  }
  if (CHAT_COMPATIBLE_TYPES.has(apiType) && !(
    payload.supports_text || payload.supports_image || payload.supports_audio
  )) {
    $("#node-capability-error").hidden = false;
    $("#node-cap-text").focus();
    return;
  }
  if (nodePromptLoadState === "ready") {
    const prompt = $("#node-prompt");
    const compatible = CHAT_COMPATIBLE_TYPES.has(apiType);
    if (updateNodePromptCount() > NODE_PROMPT_LIMIT) {
      showToast(compatible
        ? `节点提示词最多 ${NODE_PROMPT_LIMIT_LABEL} 字。`
        : `节点提示词超过 ${NODE_PROMPT_LIMIT_LABEL} 字，请切回聊天类 API 修改。`, true);
      (compatible ? prompt : $("#node-api-type")).focus();
      return;
    }
    payload.system_prompt = prompt.value;
    payload.system_prompt_enabled = compatible && $("#node-prompt-enabled").checked && Boolean(prompt.value.trim());
  }
  if (editingNode) payload.id = editingNode.id;
  saveButton.disabled = true;
  updateNodePromptUi();
  try {
    await bridge.apiPost("pool/node/save", payload);
    const current = isCurrentNodeForm(revision);
    if (current) nodeDialog.close();
    await load();
    if (!current || nodeDialog.open) return;
    showToast(payload.id ? "API 连接已保存" : "API 已加入公共池；未自动加入任何组");
    showSaveBar(payload.id ? "API 连接已保存并生效" : "API 已加入公共池并生效");
  } catch (error) {
    if (isCurrentNodeForm(revision)) showToast(error.message || "保存 API 失败", true);
  } finally {
    if (isCurrentNodeForm(revision)) {
      saveButton.disabled = false;
      updateNodePromptUi();
    }
  }
}

async function saveGroup(event) {
  event.preventDefault();
  const type = $("#group-type").value;
  const payload = {
    name: $("#group-name").value.trim(),
    type,
  };
  if (editingGroup) payload.group_id = editingGroup.id;
  try {
    if (type === "time_slot") {
      if (!validateScheduleUi()) return;
      payload.default_api_id = $("#slot-default-api").value;
      payload.timezone_mode = $("#slot-timezone-mode").value;
      payload.timezone_offset_minutes = Number($("#slot-timezone-offset").value || 0);
      payload.active_weekdays = [...document.querySelectorAll("#slot-weekday-options input:checked")]
        .map((input) => Number(input.value));
      payload.schedule = scheduleDraft.map((item, index) => ({
        id: item.id || `slot_${index + 1}`,
        api_id: item.api_id,
        start: item.start,
        end: item.end,
        enabled: item.enabled,
      }));
      payload.policy = collectPolicy();
    } else {
      payload.members = memberDraft.map((item, index) => ({
        api_id: item.api_id,
        order: (index + 1) * 10,
        enabled: item.enabled,
      }));
      payload.policy = collectPolicy();
    }
    await bridge.apiPost("pool/group/save", payload);
    groupDialog.close();
    await load();
    showToast(
      type === "time_slot"
        ? "时段组已保存并生效"
        : "路由组已保存并生效"
    );
    showSaveBar(
      type === "time_slot"
        ? "时段组已保存并生效"
        : "路由组已保存并生效"
    );
  } catch (error) {
    showToast(error.message || "保存路由组失败", true);
  }
}

function confirmDeletion(message) {
  $("#confirm-message").textContent = message;
  confirmDialog.returnValue = "";
  confirmDialog.showModal();
  return new Promise((resolve) => {
    confirmDialog.addEventListener(
      "close",
      () => resolve(confirmDialog.returnValue === "confirm"),
      { once: true },
    );
  });
}

async function deleteNode() {
  if (!editingNode) return;
  const node = editingNode;
  const button = $("#node-delete");
  button.disabled = true;
  try {
    if (!await confirmDeletion(`删除「${node.name || node.id}」？它会从公共池、标准组和已配置的时段中移除。`)) return;
    state = await bridge.apiPost("pool/node/delete", { id: node.id });
    nodeDialog.close();
    renderAll();
    showToast("API 已删除");
  } catch (error) {
    showToast(error.message || "删除 API 失败", true);
  } finally {
    button.disabled = false;
  }
}

async function deleteGroup() {
  if (!editingGroup || !editingGroup.deletable) return;
  if (!await confirmDeletion(`确认删除路由组 #${editingGroup.number}「${editingGroup.name}」？`)) return;
  try {
    await bridge.apiPost("pool/group/delete", { group_id: editingGroup.id });
    groupDialog.close();
    await load();
    showToast("路由组已删除");
  } catch (error) {
    showToast(error.message || "删除路由组失败", true);
  }
}

async function toggleNodeGroup(nodeId, groupId, checked, checkbox) {
  const node = state.nodes.find((item) => item.id === nodeId);
  const group = state.groups.find((item) => item.id === groupId);
  if (!node || !group || membershipSaving) {
    if (checkbox) checkbox.checked = !checked;
    return;
  }
  const baseMembers = (group.members || []).map((item, index) => ({
    api_id: item.api_id,
    order: (index + 1) * 10,
    enabled: item.enabled,
  }));
  const members = checked
    ? [...baseMembers, {
        api_id: nodeId,
        order: (baseMembers.length + 1) * 10,
        enabled: true,
      }]
    : baseMembers.filter((item) => item.api_id !== nodeId);
  membershipSaving = true;
  if (checkbox) checkbox.disabled = true;
  try {
    await bridge.apiPost("pool/group/save", {
      group_id: group.id,
      name: group.name,
      type: group.type,
      members,
      policy: group.policy || {},
    });
    await load();
    showSaveBar(
      checked
        ? `${node.name || node.id} 已加入 #${group.number} ${group.name}，更改已自动保存并生效`
        : `${node.name || node.id} 已移出 #${group.number} ${group.name}，更改已自动保存并生效`,
    );
  } catch (error) {
    if (checkbox) checkbox.checked = !checked;
    showSaveBar(error.message || "保存失败，未生效", true);
    showToast(error.message || "保存分组失败", true);
  } finally {
    membershipSaving = false;
    if (checkbox) checkbox.disabled = false;
  }
}

async function testNode(node) {
  showToast(`正在测试 ${node.name || node.id}…`);
  try {
    const response = await bridge.apiPost("pool/node/test", { id: node.id });
    const result = response.result || {};
    if (response.node && response.node.id) {
      healthRevision += 1;
      const index = state.nodes.findIndex((item) => item.id === response.node.id);
      if (index >= 0) state.nodes[index] = response.node;
      renderPublicList();
    }
    const ok = Boolean(result.ok);
    showToast(
      ok
        ? `测试通过：${node.name || node.id}，${result.latency_ms ?? 0}ms`
        : `测试失败：${node.name || node.id}，${result.status || result.error_type || "未知错误"}`,
      !ok,
    );
  } catch (error) {
    showToast(error.message || "测试 API 失败", true);
  }
}

async function saveGlobal() {
  const seconds = Number($("#hard-cap-seconds").value);
  if (!Number.isFinite(seconds) || seconds < 1 || seconds > 3600) {
    showToast("硬上限必须是 1 到 3600 秒", true);
    return;
  }
  try {
    await bridge.apiPost("pool/global/save", {
      standalone_hard_timeout_enabled: $("#hard-cap-enabled").checked,
      standalone_hard_timeout_seconds: seconds,
    });
    await load();
    showToast("散节点硬上限已保存");
    showSaveBar("散节点硬上限已保存并生效");
  } catch (error) {
    showToast(error.message || "保存全局设置失败", true);
  }
}

function switchTab(tab) {
  for (const button of document.querySelectorAll(".tab")) {
    button.classList.toggle("active", button.dataset.tab === tab);
  }
  $("#public-panel").hidden = tab !== "public";
  $("#group-panel").hidden = tab !== "groups";
}

publicList.addEventListener("click", (event) => {
  const action = event.target.closest("[data-action]")?.dataset.action;
  const nodeId = event.target.closest("[data-node-id]")?.dataset.nodeId;
  const node = state.nodes.find((item) => item.id === nodeId);
  if (!action || !node) return;
  if (action === "edit") {
    openNodeForm(node);
  } else if (action === "test") {
    testNode(node);
  }
});

publicList.addEventListener("change", (event) => {
  const checkbox = event.target.closest(".node-group-toggle");
  if (!checkbox) return;
  toggleNodeGroup(
    checkbox.dataset.nodeId,
    checkbox.dataset.groupId,
    checkbox.checked,
    checkbox,
  );
});

groupList.addEventListener("click", (event) => {
  const action = event.target.closest("[data-action]")?.dataset.action;
  const groupId = event.target.closest("[data-group-id]")?.dataset.groupId;
  const group = state.groups.find((item) => item.id === groupId);
  if (!action || !group) return;
  if (action === "edit") {
    resetGroupForm(group);
    groupDialog.showModal();
  }
});

$("#member-list").addEventListener("change", (event) => {
  const row = event.target.closest(".member-row");
  if (!row) return;
  const index = Number(row.dataset.index);
  if (event.target.classList.contains("member-enabled")) {
    memberDraft[index].enabled = event.target.checked;
  }
});
$("#member-list").addEventListener("click", (event) => {
  const action = event.target.dataset.memberAction;
  if (!action) return;
  const row = event.target.closest(".member-row");
  const index = Number(row.dataset.index);
  if (action === "remove") {
    memberDraft.splice(index, 1);
  } else if (action === "up" && index > 0) {
    [memberDraft[index - 1], memberDraft[index]] = [memberDraft[index], memberDraft[index - 1]];
  } else if (action === "down" && index < memberDraft.length - 1) {
    [memberDraft[index + 1], memberDraft[index]] = [memberDraft[index], memberDraft[index + 1]];
  } else {
    return;
  }
  renderMemberRows();
  renderMemberOptions();
});

$("#schedule-list").addEventListener("input", (event) => {
  const row = event.target.closest(".schedule-row");
  if (!row) return;
  const index = Number(row.dataset.index);
  if (event.target.classList.contains("schedule-start")) scheduleDraft[index].start = event.target.value;
  if (event.target.classList.contains("schedule-end")) scheduleDraft[index].end = event.target.value;
  validateScheduleUi();
});
$("#schedule-list").addEventListener("change", (event) => {
  const row = event.target.closest(".schedule-row");
  if (!row) return;
  const index = Number(row.dataset.index);
  if (event.target.classList.contains("schedule-api-select")) scheduleDraft[index].api_id = event.target.value;
  if (event.target.classList.contains("schedule-enabled")) scheduleDraft[index].enabled = event.target.checked;
  validateScheduleUi();
});
$("#schedule-list").addEventListener("click", (event) => {
  if (event.target.dataset.scheduleAction !== "remove") return;
  const row = event.target.closest(".schedule-row");
  scheduleDraft.splice(Number(row.dataset.index), 1);
  renderScheduleRows();
});

$("#member-options").addEventListener("click", (event) => {
  const option = event.target.closest("[data-member-id]");
  if (!option) return;
  memberSelection = option.dataset.memberId;
  $("#member-options").hidePopover();
  renderMemberOptions();
  $("#member-select").focus();
});
$("#member-add").addEventListener("click", () => {
  const node = state.nodes.find((item) => item.id === memberSelection);
  if (!node || memberDraft.some((member) => member.api_id === node.id)) return;
  memberDraft.push({
    api_id: node.id,
    name: node.name || node.id,
    order: Math.max(0, ...memberDraft.map((item) => Number(item.order) || 0)) + 10,
    enabled: true,
  });
  renderMemberRows();
  renderMemberOptions();
});

$("#schedule-add").addEventListener("click", () => {
  const node = state.nodes[0];
  scheduleDraft.push({
    id: `slot_${scheduleSeq++}`,
    api_id: node ? node.id : "",
    start: "08:00",
    end: "20:00",
    enabled: true,
  });
  renderScheduleRows();
});

$("#group-type").addEventListener("change", toggleGroupEditors);
$("#slot-default-api").addEventListener("change", validateScheduleUi);
$("#slot-timezone-mode").addEventListener("change", () => {
  updateTimezoneDisplay();
  validateScheduleUi();
});
$("#slot-timezone-offset").addEventListener("change", () => {
  updateTimezoneDisplay();
  validateScheduleUi();
});
$("#node-api-type").addEventListener("change", applyCapabilitiesForType);
$("#node-prompt").addEventListener("input", updateNodePromptCount);
$(".capability-fieldset").addEventListener("change", () => { $("#node-capability-error").hidden = true; });
$("#node-fetch-models").addEventListener("click", fetchModels);
$("#node-model-options").addEventListener("change", (event) => {
  if (event.target.value) {
    $("#node-model").value = event.target.value;
    $("#node-model-hint").textContent = `已选择模型：${event.target.value}`;
  }
});
for (const selector of ["#node-base-url", "#node-api-key"]) {
  $(selector).addEventListener("input", () => {
    $("#node-model-options").hidden = true;
  });
}
$("#node-api-key").addEventListener("input", () => {
  setNodeKeyVisible($("#node-api-key").type === "text");
});
$("#node-key-toggle").addEventListener("click", toggleNodeKey);
$("#new-node-button").addEventListener("click", () => openNodeForm());
$("#new-group-button").addEventListener("click", () => {
  resetGroupForm();
  groupDialog.showModal();
});
$("#node-form").addEventListener("submit", saveNode);
$("#group-form").addEventListener("submit", saveGroup);
$("#node-close").addEventListener("click", () => nodeDialog.close());
$("#node-cancel").addEventListener("click", () => nodeDialog.close());
$("#node-delete").addEventListener("click", deleteNode);
nodeDialog.addEventListener("close", () => {
  if (nodeDialog.open) return;
  nodeFormRevision += 1;
  revealedKey = null;
  $("#node-api-key").value = "";
  setNodeKeyVisible(false);
  $("#node-prompt-enabled").checked = false;
  $("#node-prompt").value = "";
});
$("#group-close").addEventListener("click", () => groupDialog.close());
$("#group-cancel").addEventListener("click", () => groupDialog.close());
$("#group-delete").addEventListener("click", deleteGroup);
for (const dialog of [nodeDialog, groupDialog, confirmDialog]) {
  dialog.addEventListener("close", () => {
    if (!dialog.open && dialog.contains(activeToast)) clearToast();
  });
}
$("#save-global-button").addEventListener("click", saveGlobal);
$("#save-bar-dismiss").addEventListener("click", () => { $("#save-bar").hidden = true; });
$("#refresh-button").addEventListener("click", load);
publicSearch.addEventListener("input", renderPublicList);
groupSearch.addEventListener("input", renderGroupList);
for (const button of document.querySelectorAll("[data-public-view]")) {
  button.addEventListener("click", () => {
    publicView = button.dataset.publicView === "list" ? "list" : "cards";
    viewPreferenceReady = true;
    try {
      localStorage.setItem("routerPoolPublicView", publicView);
    } catch {
      // 宿主 iframe 禁止本地存储时，用后端偏好文件持久化。
    }
    bridge.apiPost("pool/preference", { public_view: publicView }).catch(() => {});
    renderPublicList();
  });
}
for (const button of document.querySelectorAll(".tab")) {
  button.addEventListener("click", () => switchTab(button.dataset.tab));
}

const healthPoller = createVisibilityPoller({ refresh: refreshHealth });
document.addEventListener("visibilitychange", healthPoller.onVisibilityChange);
healthPoller.start();
load();
