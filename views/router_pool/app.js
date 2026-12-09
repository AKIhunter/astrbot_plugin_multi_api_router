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
const CAPABILITY_LABELS = { text: "文字", image: "图像", audio: "音频", tool_use: "工具" };
const CAPABILITY_KEYS = ["text", "image", "audio", "tool_use"];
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
  max_input_tokens: 65536,
  max_output_tokens: 4096,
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
let editingGroup = null;
let memberDraft = [];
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

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showToast(message, isError = false) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.toggle("error", Boolean(isError));
  toast.hidden = false;
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => { toast.hidden = true; }, 3200);
}

function capabilityLabel(flags) {
  return CAPABILITY_KEYS
    .filter((key) => key !== "tool_use" && (flags || []).includes(key))
    .map((key) => CAPABILITY_LABELS[key])
    .join("·");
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

function nodeCardHtml(node) {
  const groups = (node.groups || []).map((group) => (
    `<span class="chip">#${escapeHtml(group.number)} ${escapeHtml(group.name)}</span>`
  )).join("") || '<span class="chip muted">未进组</span>';
  return `
    <article class="card" data-node-id="${escapeHtml(node.id)}">
      <div class="card-head">
        <div>
          <h3>${escapeHtml(node.name || node.id)}</h3>
          <p class="card-model">${escapeHtml(node.model || "未填写模型")}</p>
        </div>
        <span class="badge">${escapeHtml(node.api_type_label || API_TYPE_LABELS[node.api_type] || node.api_type)}</span>
      </div>
      <p class="card-base-url">${escapeHtml(node.base_url || "未填写 API Base")}</p>
      <div class="badge-row">
        ${healthBadgeHtml(node)}
        <span class="chip">${node.api_key_present ? "Key 已保存" : "未保存 Key"}</span>
        <span class="chip">${escapeHtml(node.capability_label || capabilityLabel(node.capabilities))}</span>
        ${groups}
      </div>
      <div class="card-actions">${nodeActionsHtml(node)}</div>
    </article>
  `;
}

function nodeRowHtml(node) {
  const groups = (node.groups || []).map((group) => (
    `<span class="chip">#${escapeHtml(group.number)} ${escapeHtml(group.name)}</span>`
  )).join("") || '<span class="chip muted">未进组</span>';
  return `
    <div class="api-row" data-node-id="${escapeHtml(node.id)}">
      <div class="api-row-main">
        <strong>${escapeHtml(node.name || node.id)}</strong>
        <span class="api-row-model">${escapeHtml(node.model || "未填写模型")}</span>
        <small class="api-row-base">${escapeHtml(node.base_url || "未填写 API Base")}</small>
      </div>
      <div class="api-row-meta">
        <span class="badge">${escapeHtml(node.api_type_label || API_TYPE_LABELS[node.api_type] || node.api_type)}</span>
        ${healthBadgeHtml(node)}
        <div class="badge-row">${groups}</div>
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
  const select = $("#member-select");
  if (!select) return;
  const existing = new Set(memberDraft.map((item) => item.api_id));
  select.innerHTML = '<option value="">从公共池选择 API…</option>' + state.nodes
    .filter((node) => !existing.has(node.id))
    .map((node) => `<option value="${escapeHtml(node.id)}">${escapeHtml(node.name || node.id)} · ${escapeHtml(node.model || "")}</option>`)
    .join("");
}

function renderMemberRows() {
  const list = $("#member-list");
  if (!list) return;
  if (!memberDraft.length) {
    list.innerHTML = '<p class="empty">还没有成员。先从公共池添加，列表从上到下就是尝试顺序。</p>';
    return;
  }
  list.innerHTML = memberDraft.map((member, index) => `
    <div class="member-row" data-index="${index}">
      <span class="member-position">#${index + 1}</span>
      <div class="member-main">
        <strong>${escapeHtml(member.name || member.api_id)}</strong>
        <code>${escapeHtml(member.api_id)}</code>
      </div>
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
  const numberHtml = numberFields.map(([key, label, min, max, hint]) => `
    <label class="field">
      <span>${label}</span>
      <input type="number" class="policy-number" data-key="${key}" min="${min}" max="${max}" step="${key === "retry_interval_seconds" ? "0.1" : "1"}" value="${escapeHtml(policy[key] ?? NEW_GROUP_POLICY[key])}" />
      ${hint ? `<small>${hint}</small>` : ""}
    </label>
  `).join("");
  const tokenNotice = isTimeSlot
    ? ""
    : `<div class="token-group">
        <span>错误重试 / 降级条件</span>
        <p class="panel-hint">默认全部错误分类生效：超时、连接、5xx、429、认证、额度、404、参数、4xx、配置、未知。无需逐项勾选。</p>
      </div>`;
  container.innerHTML = numberHtml + tokenNotice;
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
      <div class="day-row">
        ${WEEKDAY_LABELS.map(([value, label]) => `
          <label class="inline-check token">
            <input type="checkbox" class="schedule-day" value="${value}" ${(item.days || []).includes(value) ? "checked" : ""} />
            <span>${label}</span>
          </label>
        `).join("")}
      </div>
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
  const notes = [];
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
    if ((item.days || []).length) {
      notes.push(`第 ${index + 1} 个时间段设置了星期；工作日/周末后续支持，保存后执行会明确拒绝。`);
    }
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
  if (errors.length || notes.length) {
    warning.hidden = false;
    warning.classList.toggle("danger-notice", errors.length > 0);
    warning.innerHTML = errors.length
      ? `<strong>无法保存</strong><span>${errors.map(escapeHtml).join(" ")}</span>`
      : `<strong>扩展配置提示</strong><span>${notes.map(escapeHtml).join(" ")}</span>`;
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

function resetNodeForm(node = null) {
  editingNode = node;
  $("#node-dialog-title").textContent = node ? "编辑 API 连接" : "新建 API";
  $("#node-name").value = node ? node.name || "" : "";
  $("#node-api-type").value = node ? node.api_type || "chat" : "chat";
  $("#node-base-url").value = node ? node.base_url || "" : "";
  $("#node-api-key").value = node ? node.api_key_masked || "" : "";
  $("#node-model").value = node ? node.model || "" : "";
  const capabilities = new Set(node ? node.capabilities || [] : ["text", "tool_use"]);
  $("#node-cap-text").checked = capabilities.has("text");
  $("#node-cap-image").checked = capabilities.has("image");
  $("#node-cap-audio").checked = capabilities.has("audio");
  $("#node-cap-tools").checked = capabilities.has("tool_use");
  $("#node-key-hint").textContent = node
    ? "当前显示掩码；不修改会沿用原 Key。清空输入框会删除 Key。"
    : "新增 API 默认只进公共池，不自动加入任何组。";
  $("#node-provider-preview").textContent = node
    ? `Provider ID：${providerId(node)}`
    : "Provider ID：保存后生成 multi_api_router:api_upstream_N";
  resetModelPicker();
  applyCapabilitiesForType();
}

function applyCapabilitiesForType() {
  const apiType = $("#node-api-type").value;
  const flags = API_TYPE_CAPABILITIES[apiType] || API_TYPE_CAPABILITIES.chat;
  const editable = apiType === "multimodal";
  for (const [key, inputId] of [["text", "#node-cap-text"], ["image", "#node-cap-image"], ["audio", "#node-cap-audio"], ["tool_use", "#node-cap-tools"]]) {
    const input = $(inputId);
    input.disabled = !editable;
    if (!editable) input.checked = Boolean(flags[key]);
  }
}

function resetGroupForm(group = null) {
  editingGroup = group;
  memberDraft = group
    ? (group.members || [])
        .map((item) => ({ ...item }))
        .sort((left, right) => Number(left.order || 0) - Number(right.order || 0))
    : [];
  scheduleDraft = group ? (group.schedule || []).map((item) => ({ ...item, days: [...(item.days || [])] })) : [];
  scheduleSeq = scheduleDraft.length + 1;
  const isDefault = Boolean(group && group.default);
  $("#group-dialog-title").textContent = group ? `编辑组 #${group.number}` : "新建路由组";
  $("#group-name").value = group ? group.name || "" : "";
  $("#group-name").disabled = isDefault;
  $("#group-name-hint").textContent = isDefault ? "“默认路由”组禁止改名。" : "";
  $("#group-type").value = group ? group.type || "standard" : "standard";
  $("#group-type").disabled = Boolean(group);
  $("#group-type-hint").textContent = group
    ? "类型创建后不可切换。"
    : "标准组按顺序路由；时段组按当前时间段选 API，失败转默认 API。";
  $("#group-number").value = group ? `#${group.number}` : "自动分配";
  $("#group-provider-id").value = group ? group.provider_id : "保存后生成 multi_api_router:group_N";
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
  const apiKey = $("#node-api-key").value;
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
  const apiType = $("#node-api-type").value;
  const payload = {
    name: $("#node-name").value.trim(),
    api_type: apiType,
    api_base: $("#node-base-url").value.trim(),
    api_key: $("#node-api-key").value,
    model: $("#node-model").value.trim(),
    supports_text: $("#node-cap-text").checked,
    supports_image: $("#node-cap-image").checked,
    supports_audio: $("#node-cap-audio").checked,
    supports_tools: $("#node-cap-tools").checked,
  };
  if (editingNode) payload.id = editingNode.id;
  try {
    await bridge.apiPost("pool/node/save", payload);
    nodeDialog.close();
    await load();
    showToast(editingNode ? "API 连接已保存" : "API 已加入公共池；未自动加入任何组");
    showSaveBar(editingNode ? "API 连接已保存并生效" : "API 已加入公共池并生效");
  } catch (error) {
    showToast(error.message || "保存 API 失败", true);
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
      payload.schedule = scheduleDraft.map((item, index) => ({
        id: item.id || `slot_${index + 1}`,
        api_id: item.api_id,
        start: item.start,
        end: item.end,
        days: item.days,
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
        ? "时段组已保存并生效；跨天/星期配置待确认"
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

async function deleteGroup() {
  if (!editingGroup || !editingGroup.deletable) return;
  const message = `确认删除路由组 #${editingGroup.number}「${editingGroup.name}」？`;
  const dialog = $("#confirm-dialog");
  $("#confirm-message").textContent = message;
  dialog.returnValue = "";
  dialog.showModal();
  const confirmed = await new Promise((resolve) => {
    dialog.addEventListener(
      "close",
      () => resolve(dialog.returnValue === "confirm"),
      { once: true },
    );
  });
  if (!confirmed) return;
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
    resetNodeForm(node);
    nodeDialog.showModal();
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
  if (event.target.classList.contains("schedule-day")) {
    const days = new Set(scheduleDraft[index].days || []);
    const value = Number(event.target.value);
    if (event.target.checked) days.add(value); else days.delete(value);
    scheduleDraft[index].days = Array.from(days).sort();
  }
  validateScheduleUi();
});
$("#schedule-list").addEventListener("click", (event) => {
  if (event.target.dataset.scheduleAction !== "remove") return;
  const row = event.target.closest(".schedule-row");
  scheduleDraft.splice(Number(row.dataset.index), 1);
  renderScheduleRows();
});

$("#member-add").addEventListener("click", () => {
  const apiId = $("#member-select").value;
  if (!apiId) return;
  const node = state.nodes.find((item) => item.id === apiId);
  memberDraft.push({
    api_id: apiId,
    name: node ? node.name || apiId : apiId,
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
    days: [],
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
$("#legacy-entry-button").addEventListener("click", () => {
  $("#legacy-notice").hidden = false;
});
$("#legacy-notice-close").addEventListener("click", () => {
  $("#legacy-notice").hidden = true;
});
$("#new-node-button").addEventListener("click", () => {
  resetNodeForm();
  nodeDialog.showModal();
});
$("#new-group-button").addEventListener("click", () => {
  resetGroupForm();
  groupDialog.showModal();
});
$("#node-form").addEventListener("submit", saveNode);
$("#group-form").addEventListener("submit", saveGroup);
$("#node-close").addEventListener("click", () => nodeDialog.close());
$("#node-cancel").addEventListener("click", () => nodeDialog.close());
$("#group-close").addEventListener("click", () => groupDialog.close());
$("#group-cancel").addEventListener("click", () => groupDialog.close());
$("#group-delete").addEventListener("click", deleteGroup);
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

load();
