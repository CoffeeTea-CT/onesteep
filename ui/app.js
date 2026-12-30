"use strict";

const nativeWindow = navigator.userAgent.includes("SteepNative");
const byId = (id) => document.getElementById(id);
const backgroundAgents = {codex: "Codex", claude_code: "Claude Code", dsh: "DSH"};
const directAgents = {codex: "Codex", claude_code: "Claude Code", antigravity: "Antigravity", dsh: "DSH"};
const fallbackCapabilities = {
  background_owner: ["codex", "claude_code", "dsh"],
  rename: ["codex", "claude_code", "dsh"],
  aside: ["codex", "claude_code", "antigravity", "dsh"],
  fork: ["codex"],
  subagents: ["codex"],
  questions: ["codex"],
  goals: ["codex", "dsh"],
  open_origin: ["codex", "claude_code", "antigravity"],
  fast_mode: ["codex"],
  turn_review: ["codex", "claude_code", "antigravity"]
};

function agentSupports(agent, feature, catalog = direct.catalog) {
  if (!Object.hasOwn(directAgents, agent) || !Object.hasOwn(fallbackCapabilities, feature)) return false;
  const supported = catalog?.[agent]?.capabilities?.[feature];
  return typeof supported === "boolean" ? supported : fallbackCapabilities[feature].includes(agent);
}

function directViewSupports(view, feature) {
  return agentSupports(view.thread?.agent || view.selection?.agent, feature);
}

const owners = {...directAgents, claude: "Claude Code", system: "系统"};
let workspaceState = null;
let workspaceManagerRead = 0;
let workspaceManagerView = null;
let workspaceManagerListScroll = 0;
const workspaceManagerRows = new Map();
const statuses = {running: "进行中", idle: "本轮已结束", succeeded: "已完成", failed: "执行失败", interrupted: "本轮已中断",
  waiting_user: "等你决定", cancelled: "已取消", starting: "正在启动", queued: "等待开始", skipped: "已跳过"};
const terminal = new Set(["delivered", "completed", "failed", "cancelled", "legacy_readonly"]);
const detail = byId("detail");
let token = "";
let csrf = "";
let tasks = [];
let listRevision = "";
let filter = "all";
let selected = null;
let currentTask = null;
let detailRequest = 0;
let detailBusy = 0;
let detailTab = "chat";
let draftMode = false;
let composer = null;
const drafts = new Map();
const botLabel = "Bot";
const roleLabels = {owner: "主 Agent", peer: `方案 ${botLabel}`, execution: `执行 ${botLabel}`};
let stepsOpen = false;
let refreshPending = false;
const expandedNodes = new Set();
let recordRequest = 0;
let noticeTimer;
let polling = false;
let renewing = false;
const images = new Map();

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (tag === "label") node.classList.add("field-label");
  if (tag === "input" || tag === "textarea" || tag === "select") node.classList.add("field-control");
  if (className) node.classList.add(...className.split(" "));
  node.append(...children.filter((child) => child != null && child !== false).map((child) =>
    typeof child === "string" ? clean(child) : child));
  return node;
}

function replace(node, ...children) {
  node.replaceChildren(...children.filter((child) => child != null && child !== false));
}

function button(label, action, className) {
  if (className === "primary") className = "button button-primary";
  const control = el("button", className || "text-button", label);
  control.type = "button";
  if (action) control.addEventListener("click", action);
  return control;
}

const icons = {
  branch: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="7" r="2"/><path d="M6 7v10m0-5h5a7 7 0 0 0 6-3"/>',
  filter: '<path d="M3 5h18l-7 8v5l-4 2v-7z"/>',
  document: '<path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6"/>',
  sheet: '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M4 9h16M4 14h16M10 9v11"/>',
  code: '<path d="m8 9-4 3 4 3m8-6 4 3-4 3m-2-9-4 12"/>',
  split: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/>',
  refresh: '<path d="M20 7v5h-5m5 0a8 8 0 1 0-2 5"/>',
  search: '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4 4"/>',
  outline: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.1M4 12h.1M4 18h.1"/>',
  pin: '<path d="M9 3h6l-1 6 3 4v2H7v-2l3-4-1-6ZM12 15v6"/>',
  ellipsis: '<path d="M5 12h.1m7 0h.1m7 0h.1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/>',
  shield: '<path d="M12 22c-5-2.3-8-6-8-11V6l8-4 8 4v5c0 5-3 8.7-8 11Z"/>',
  attachment: '<path d="m20 11-8.5 8.5a5 5 0 0 1-7-7l9-9a3.5 3.5 0 0 1 5 5l-9 9a2 2 0 0 1-3-3l8-8"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>',
  arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>',
  spinner: '<path d="M12 3a9 9 0 1 1-9 9"/>',
  emptyCircle: '<circle cx="12" cy="12" r="8"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  bolt: '<path d="m13 2-8 12h6l-1 8 9-12h-6z"/>',
  infinity: '<path d="M12 12C9.8 8.9 8.1 6.9 5.9 6.9a5.1 5.1 0 0 0 0 10.2C8.1 17.1 9.8 15.1 12 12s3.9-5.1 6.1-5.1a5.1 5.1 0 0 1 0 10.2c-2.2 0-3.9-2-6.1-5.1Z"/>',
  send: '<path d="M12 19V5m-6 6 6-6 6 6"/>',
  codex: '<path d="M8 4h8l5 5v6l-5 5H8l-5-5V9zM7 9l3 3-3 3m6 0h4"/>',
  claude_code: '<path d="M12 3v18M3 12h18M6 5l12 14M6 19 18 5"/>',
  dsh: '<path d="M3 15c4 0 4-6 9-6 3 0 5 2 9 0-1 6-5 9-10 9-4 0-6-1-8-3zM14 12h.1"/>',
  antigravity: '<path d="M3 19 10 6a2.3 2.3 0 0 1 4 0l7 13M7 14h10"/>',
  queue: '<path d="M4 5h13M4 10h10M4 15h5m8-3v8m-4-4 4 4 4-4"/>',
  queuedMessage: '<path d="M20 12a7.5 7.5 0 0 1-7.5 7.5H6l-3 2 1-5.5A8 8 0 0 1 12 4a8 8 0 0 1 8 8Z"/><path d="M8 10h8m-8 4h5"/>',
  edit: '<path d="m13.5 6.5 4 4M4 20l4.7-1 11-11a2.8 2.8 0 0 0-4-4l-11 11L4 20Z"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13m-8 3v7m4-7v7"/>',
  stopSend: '<rect x="3" y="7" width="8" height="9" rx="1.5"/><path d="M14 12h7m-3.5-3.5L21 12l-3.5 3.5"/>',
  inserted: '<path d="M5 4v6a4 4 0 0 0 4 4h10m-5-5 5 5-5 5"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3 2"/>',
  alert: '<path d="m11 4-8 14a1.4 1.4 0 0 0 1.2 2h15.6a1.4 1.4 0 0 0 1.2-2L13 4a1.2 1.2 0 0 0-2 0Z"/><path d="M12 9v4m0 3v.1"/>',
  stop: '<rect x="4.5" y="4.5" width="15" height="15" rx="3" fill="currentColor" stroke="none"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2"/>',
  collaboration: '<rect x="9" y="3" width="6" height="5" rx="1"/><rect x="3" y="16" width="6" height="5" rx="1"/><rect x="15" y="16" width="6" height="5" rx="1"/><path d="M12 8v4m-6 4v-4h12v4"/>',
  routing: '<path d="M4 12h7m0 0V6h9m-9 6v6h9m-3-15 3 3-3 3m0 6 3 3-3 3"/>',
  health: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m7 9 3 3-3 3m6 0h4"/>',
  usage: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 4 16 4 16 0V5M4 12c0 4 16 4 16 0"/>',
  external: '<path d="M13 5h6v6m0-6-8 8m6 0v5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1h5"/>'
};

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = icons[name];
  return svg;
}

function setControlLabel(control, label) {
  control.title = label;
  control.setAttribute("aria-label", label);
  return control;
}

function workspaceEntries() {
  return workspaceState?.workspaces || [];
}

function canonicalWorkspaceID(id) {
  const mapping = workspaceState?.workspace_id_map;
  return mapping && Object.hasOwn(mapping, id) ? mapping[id] : id;
}

function workspaceEntry(id) {
  return workspaceEntries().find((entry) => entry.id === id);
}

function workspaceName(id) {
  return workspaceEntry(id)?.name || clean(id);
}

function workspacePath(id) {
  return workspaceEntry(id)?.path;
}

function pickWorkspace(create) {
  const bridge = window.webkit?.messageHandlers?.steepWorkspace;
  if (!bridge) { workspaceFeedback("请在 Mac App 中选择本机目录"); return; }
  workspaceFeedback();
  bridge.postMessage(create ? "create" : "bind");
}

function workspacePickerButtons() {
  return el("div", "workspace-picker-actions",
    button("绑定已有目录…", () => pickWorkspace(false), "button button-quiet"),
    button("新建空白工作区…", () => pickWorkspace(true), "primary"));
}

function workspaceGuide() {
  return el("div", "workspace-guide", el("h3", null, "先添加一个工作区"),
    el("p", "muted", "选择已有项目目录，或新建空白目录后开始对话与任务。"), workspacePickerButtons());
}

function workspaceFeedback(error) {
  if (byId("workspaces-dialog").open) message(byId("workspace-manager-error"), error);
  else if (error) notice(error);
}

function workspaceManagementList(entries) {
  workspaceManagerRows.clear();
  return el("ul", "workspace-manager-rows", ...entries.map((item) => {
    const settings = button("设置", () => showWorkspaceManagerView(item), "text-button workspace-manager-settings");
    settings.setAttribute("aria-label", `工作区设置 · ${item.name}`);
    workspaceManagerRows.set(item.id, settings);
    return el("li", null, el("div", "workspace-row-label", el("strong", null, item.name),
      el("span", "muted", item.path)), settings);
  }));
}

function workspaceUnbindControls(item) {
  const controls = el("div", "buttons workspace-unbind-actions");
  const note = el("p", "muted workspace-unbind-note", "只从 App 移除目录关联。目录、文件和原生记录都会保留。");
  note.hidden = true;
  const start = button("移除绑定…", () => {
    workspaceFeedback();
    note.hidden = false;
    replace(controls, cancel, remove);
    cancel.focus();
  }, "text-button button-danger");
  const cancel = button("取消", () => {
    note.hidden = true;
    replace(controls, start);
    start.focus();
  });
  const remove = button("确认移除", async () => {
    cancel.disabled = remove.disabled = true;
    workspaceFeedback();
    try {
      const result = await request("/v2/workspaces/unbind", {body: {id: item.id}});
      if (workspaceManagerView?.workspace.id === item.id) showWorkspaceManagerView();
      applyWorkspaceState(result, true);
      byId("workspace-manager-actions").querySelector("button")?.focus({preventScroll: true});
    } catch (error) {
      workspaceFeedback(`无法移除 ${item.name} · ${error.message}`);
    } finally { cancel.disabled = remove.disabled = false; }
  }, "text-button button-danger");
  controls.append(start);
  return el("div", "workspace-manager-unbind", note, controls);
}

function leaveWorkspaceManagerView(action) {
  const editor = workspaceManagerView?.editor;
  const confirmation = byId("workspace-manager-confirmation");
  if (!confirmation.hidden) return confirmation.querySelector("button")?.focus({preventScroll: true});
  if (editor?.isBusy?.()) return workspaceFeedback("正在保存设置，请稍等。");
  if (!editor?.hasUnsavedChanges?.()) return action();
  const previousFocus = document.activeElement;
  const viewport = byId("workspace-manager-body");
  const scrollTop = viewport.scrollTop;
  const keep = button("继续编辑", () => {
    confirmation.hidden = true;
    replace(confirmation);
    editor.inert = false;
    viewport.scrollTop = scrollTop;
    previousFocus?.focus({preventScroll: true});
  });
  const discard = button("放弃修改", () => {
    confirmation.hidden = true;
    replace(confirmation);
    editor.inert = false;
    action();
  }, "text-button button-danger");
  replace(confirmation, el("p", null, "离开此页会放弃未保存的修改。"), el("div", "buttons", keep, discard));
  confirmation.hidden = false;
  editor.inert = true;
  confirmation.scrollIntoView({block: "nearest"});
  keep.focus({preventScroll: true});
}

function showWorkspaceManagerView(workspace, section = "overview", restore = null) {
  const actions = byId("workspace-manager-actions");
  const list = byId("workspace-manager-list");
  const detail = byId("workspace-manager-detail");
  const confirmation = byId("workspace-manager-confirmation");
  const viewport = byId("workspace-manager-body");
  if (workspace && !workspaceManagerView) workspaceManagerListScroll = viewport.scrollTop;
  actions.hidden = list.hidden = Boolean(workspace);
  detail.hidden = !workspace;
  confirmation.hidden = true;
  replace(confirmation);
  workspaceFeedback();
  if (!workspace) {
    workspaceManagerView = null;
    replace(detail);
    if (restore) {
      viewport.scrollTop = workspaceManagerListScroll;
      workspaceManagerRows.get(restore)?.focus({preventScroll: true});
    } else viewport.scrollTop = 0;
    return;
  }

  const back = button(section === "overview" ? "返回工作区列表" : "返回工作区设置", () => leaveWorkspaceManagerView(() => {
    if (section === "overview") showWorkspaceManagerView(null, null, workspace.id);
    else showWorkspaceManagerView(workspace, "overview", section);
  }), "text-button workspace-manager-back");
  const options = new Map([
    ["owner", "默认接单 Agent"], ["rules", "分工规则"], ["workflows", "工作流"],
  ].map(([key, label]) => [key, button(label, () => showWorkspaceManagerView(workspace, key),
    "text-button workspace-manager-option")]));
  let editor = null;
  if (section === "workflows") editor = buildRoleWorkflows({workspace, request, useInConversation: openWorkflowDraft});
  if (section === "rules") editor = buildWorkspaceRoleRules({workspace, request, confirmDiscard: leaveWorkspaceManagerView});
  if (section === "owner") editor = buildWorkspaceDefaultOwner({workspace, request});
  workspaceManagerView = {workspace, editor};
  replace(detail, el("div", "workspace-manager-scope", back,
    el("div", "workspace-row-label", el("h3", null, workspace.name), el("span", "muted", workspace.path))),
  editor || el("div", "workspace-manager-options", ...options.values()),
  section === "overview" ? workspaceUnbindControls(workspace) : null);
  viewport.scrollTop = 0;
  (options.get(restore) || back).focus({preventScroll: true});
}

function renderWorkspaceManager() {
  const entries = workspaceState?.workspaces;
  const list = byId("workspace-manager-list");
  let invalidated = false;
  if (workspaceManagerView && entries) {
    const {workspace} = workspaceManagerView;
    if (!entries.some(({id, path}) => id === workspace.id && path === workspace.path)) {
      showWorkspaceManagerView();
      invalidated = true;
    }
  }
  if (!entries) {
    workspaceManagerRows.clear();
    replace(list, el("p", "muted", "正在读取本机工作区…"));
  } else {
    const focused = [...workspaceManagerRows].find(([, button]) => button === document.activeElement)?.[0];
    if (!entries.length) workspaceManagerRows.clear();
    replace(list, entries.length ? workspaceManagementList(entries) : el("p", "muted", "尚未绑定工作区。"));
    if (!list.hidden && focused) workspaceManagerRows.get(focused)?.focus({preventScroll: true});
  }
  if (invalidated) workspaceFeedback("此工作区当前不可用，请重新选择工作区。");
}

async function loadWorkspaceManager() {
  const dialog = byId("workspaces-dialog");
  const serial = ++workspaceManagerRead;
  const previous = workspaceState;
  workspaceFeedback();
  renderWorkspaceManager();
  try {
    const data = await request("/v2/workspaces");
    if (serial !== workspaceManagerRead || !dialog.open || workspaceState !== previous) return;
    if (!previous || JSON.stringify(previous.workspaces) !== JSON.stringify(data?.workspaces))
      applyWorkspaceState(data, true);
  } catch (error) {
    if (!dialog.open || serial !== workspaceManagerRead) return;
    workspaceFeedback(`无法读取本机工作区 · ${error.message}`);
    if (!workspaceState) replace(byId("workspace-manager-list"));
    if (!workspaceManagerView) byId("workspace-manager-list").append(button("重试", loadWorkspaceManager));
  }
}

function openWorkspaceManager(event) {
  const dialog = byId("workspaces-dialog");
  if (dialog.open) return;
  closeComposerPopover();
  // macOS 上鼠标点击按钮未必会聚焦它；让原生弹窗关闭时回到实际入口。
  const opener = event?.currentTarget;
  opener?.focus({preventScroll: true});
  dialog.returnValue = "";
  dialog.showModal();
  const title = document.title;
  document.title = "工作区管理 · OneSteep";
  dialog.addEventListener("close", () => {
    document.title = title;
    showWorkspaceManagerView();
    if (dialog.returnValue !== "use-workflow" && opener?.isConnected) opener.focus({preventScroll: true});
  }, {once: true});
  replace(byId("workspace-manager-actions"), workspacePickerButtons());
  showWorkspaceManagerView();
  return loadWorkspaceManager();
}

function toggleSwitch(label, checked, change, withBolt = false) {
  const control = setControlLabel(button("", () => {
    const enabled = control.getAttribute("aria-checked") !== "true";
    control.setAttribute("aria-checked", String(enabled));
    change(enabled);
  }, "dsh-switch"), label);
  control.setAttribute("role", "switch");
  control.setAttribute("aria-checked", String(checked));
  return {control, row: el("div", "dsh-switch-row",
    el("span", null, withBolt ? icon("bolt") : null, label), control)};
}

function badge(text, quiet = false) {
  return el("span", quiet ? "badge neutral" : "badge", text);
}

function json(raw, fallback = null) {
  try { return raw ? JSON.parse(raw) : fallback; }
  catch { return fallback; }
}

function clean(value) {
  if (value == null) return "";
  const str = String(value);
  return /^(?:(?:null|undefined)\s*)+$/i.test(str.trim()) ? "" : str;
}

function display(value) {
  return value == null ? "" : typeof value === "string" ? clean(value) : JSON.stringify(value, null, 2) ?? "";
}

function message(node, text = "") {
  node.textContent = clean(text);
  node.hidden = !text;
}

function notice(text) {
  byId("notice").replaceChildren(el("div", "toast", text));
  byId("notice").hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => message(byId("notice")), 4500);
}

function stamp(value) {
  return value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "未记录";
}

function clockTime(value) {
  return value ? new Date(value).toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false}) : "";
}

function age(value) {
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000));
  if (!Number.isFinite(minutes)) return "未记录";
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes}分钟前`;
  if (minutes < 1440) return clockTime(value);
  return new Date(value).toLocaleDateString("zh-CN");
}

async function request(path, {body, encodedBody, format = "json", signal, scope, mentionGrant} = {}) {
  const headers = {Authorization: `Bearer ${token}`};
  if (scope) headers["X-Runner-Window"] = scope;
  if (mentionGrant) headers["X-Runner-Mention-Grant"] = mentionGrant;
  const options = {headers, cache: "no-store", credentials: "omit", signal};
  if (body !== undefined) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    if (csrf) headers["X-Runner-CSRF"] = csrf;
    options.body = encodedBody ?? JSON.stringify(body);
  }
  const response = await fetch(`/api${path}`, options);
  if (!response.ok) {
    if (response.status === 401 && nativeWindow && !renewing) {
      renewing = true;
      location.assign("/renew-native-session");
    }
    const data = await response.json().catch(() => ({}));
    throw Object.assign(new Error(data.error || `本机服务返回 ${response.status}，请重试`), {status: response.status, data});
  }
  return response[format]();
}

function requestDirectContextUsage(view, refresh = false) {
  const thread = view?.thread;
  if (!thread || thread.agent !== "claude_code" || !thread.id || !thread.history_revision ||
      view.run || view.busy || direct.view !== view ||
      (!refresh && Number.isSafeInteger(view.contextUsage?.percent))) return Promise.resolve();
  const threadId = thread.id;
  const revision = thread.history_revision;
  const contextRevision = view.contextRevision;
  const key = `${threadId}/${revision}`;
  const previous = view.contextUsageRequest;
  if (previous?.key === key && previous.status === "pending") return previous.promise;
  if (!refresh && previous?.key === key && previous.status === "done") return previous.promise;

  const query = new URLSearchParams({agent: "claude_code", thread_id: threadId, history_revision: revision,
    ...(view.origin ? {origin: "1"} : {}), ...(refresh ? {refresh: "1"} : {})});
  const state = {key, status: "pending", promise: null};
  view.contextUsageRequest = state;
  state.promise = (async () => {
    let result;
    for (let attempt = 0; attempt < 12; attempt++) {
      result = await request(`/v2/direct/context-usage?${query}`);
      if (!result?.pending) break;
      await new Promise(resolve => setTimeout(resolve, 200));
    }
    if (result?.pending || view.run || view.busy || view.contextRevision !== contextRevision ||
        direct.view !== view || view.thread?.id !== threadId ||
        view.thread?.history_revision !== revision || result?.history_revision !== revision || result?.stale) {
      if (refresh && result?.pending && direct.view === view) notice("Claude Code 上下文仍在读取，请稍后再试。");
      return;
    }
    if (result.model_mismatch || result.session_mismatch) view.contextUsage = view.contextUsagePartial ?? null;
    else if (result.context_usage) view.contextUsage = result.context_usage;
    if (result.supported === false && refresh) notice("当前 Claude Code 版本没有返回本地上下文摘要，保留最近请求输入计量。");
    else if ((result.model_mismatch || result.session_mismatch) && refresh)
      notice("Claude Code 返回的模型或会话与当前历史不一致，保留最近请求输入计量。");
    else if (!result.context_usage && !result.model_mismatch && !result.session_mismatch && refresh)
      notice("Claude Code 没有返回本地上下文摘要，保留最近请求输入计量。");
    view.syncContext?.();
  })().catch((error) => {
    if (refresh && direct.view === view) notice(`读取 Claude Code 上下文失败 · ${error.message}`);
  }).finally(() => {
    if (view.contextUsageRequest === state) state.status = "done";
  });
  return state.promise;
}

async function authenticate() {
  const ticket = new URLSearchParams(location.hash.slice(1)).get("ticket");
  if (ticket) history.replaceState(null, "", location.pathname + location.search);
  try { token = sessionStorage.getItem("runner-auth") || ""; } catch {}
  if (ticket) {
    token = (await request("/auth/exchange", {body: {ticket}})).token;
    try { sessionStorage.setItem("runner-auth", token); } catch {}
  }
  csrf = (await request("/session")).csrf;
}

function section(title, ...contents) {
  return el("section", "panel", el("h2", null, title), ...contents);
}

function facts(rows, className = "facts") {
  const list = el("dl", className);
  for (const [name, value] of rows) {
    if (value != null && value !== "") list.append(el("dt", null, name), el("dd", null, value));
  }
  return list;
}

function fold(label, content) {
  return el("details", null, el("summary", null, label), content);
}

function receipt(task) {
  const value = json(task.delivery_receipt_json);
  return value?.channel === "feishu" && value.message_id ? value : null;
}

function progress(task) {
  const delivered = receipt(task);
  if (delivered) return `结果已送达飞书 ${clockTime(delivered.at || task.delivered_at)}`.trim();
  if (task.status === "delivered" && task.entry_type === "app") return "结论已生成，可在 App 查看";
  if (task.result_summary && task.entry_type === "feishu") {
    if (["failed", "unknown_needs_check"].includes(task.result_outbox_status)) {
      return "请在飞书确认结果是否收到";
    }
    return "结果已生成，等待飞书送达";
  }
  if (task.status === "material_partial" || task.material_readiness === "partial") {
    return task.material_summary || "部分材料已保留，打开详情可查看缺少的附件";
  }
  if (task.status === "waiting_user") return task.needs_user_summary || "打开详情查看要补充的内容";
  if (task.status === "interrupted" && ["中断待核", "中断待核查", "待核验"].includes(task.status_detail)) {
    return "上次执行已中断，打开详情查看最后一步记录";
  }
  if (task.status === "failed" && (!task.status_detail || task.status_detail === "异常需处理")) {
    return "打开详情查看失败节点和原因";
  }
  return task.doing_what || task.status_detail || task.status_label;
}

function matchesFilter(task, view) {
  switch (view) {
    case "needs": return Boolean(task.needs_user && !task.legacy_readonly);
    case "active": return !task.legacy_readonly && !task.turn_ended && !terminal.has(task.status);
    case "done": return ["delivered", "completed"].includes(task.status);
    case "archive": return Boolean(task.legacy_readonly);
    default: return true;
  }
}

function ownerBadge(owner) {
  const kind = owner === "claude" ? "claude_code" : owner;
  return el("span", "owner-tag " + (Object.hasOwn(owners, kind) ? `owner-${kind}` : ""), owners[owner] || "未知");
}

function statusTone(status) {
  if (["delivered", "completed", "succeeded"].includes(status)) return "completed";
  if (["waiting_user", "interrupted", "material_partial", "unknown_needs_check"].includes(status)) return "waiting";
  if (status === "failed") return "error";
  return ["running", "starting", "dispatched"].includes(status) ? "running" : "paused";
}

function taskStatus(task) {
  if (task.legacy_readonly) return ["已归档 · 只读", "paused"];
  if (task.needs_user) return ["等你决定", "waiting"];
  if (task.turn_ended) return [statuses.idle, "paused"];
  const label = task.status === "delivered" ? receipt(task) ? "结果已送达" : "已完成" :
    task.status === "running" ? "处理中" : task.status_label || statuses[task.status] || "待开始";
  return [label, statusTone(task.status)];
}

function renderAttention() {
  const pending = tasks.filter((task) => matchesFilter(task, "needs"));
  byId("attention").classList.toggle("has-items", pending.length > 0);
  message(byId("attention-count"), pending.length ? String(pending.length) : "");
  const target = byId("attention-items");
  if (!pending.length) {
    target.textContent = `当前没有需要你决定的事项 · 进行中 ${tasks.filter((task) => matchesFilter(task, "active")).length} 项`;
    return;
  }
  target.replaceChildren(...pending.map((task) => {
    const link = button(task.title, () => openTask(task.id, true), "text-button");
    link.title = task.title;
    return link;
  }));
}

function renderConnection(online, channels = []) {
  const enabled = channels.filter(channel => channel.enabled !== false && channel.status !== "disabled");
  const connected = enabled.some(channel => channel.connected);
  const degraded = online && enabled.length > 0 && !connected;
  byId("connection-led").className = `status-led${!online ? " is-offline" : degraded ? "" : " is-online"}`;
  const summary = !online ? "本机服务离线" : !channels.length ? "本机在线" :
    connected ? "在线 · 飞书已连" : !enabled.length ? "在线 · 飞书已暂停" :
    enabled.some(channel => channel.status === "reconnecting") ? "在线 · 飞书重连中" :
    enabled.some(channel => ["connecting", "backfill"].includes(channel.status)) ? "在线 · 飞书连接中" : "在线 · 飞书未连";
  byId("connection-label").textContent = summary;
  const details = channels.map((channel) => {
    const account = clean(channel.display_name) || {work: "工作", personal: "个人"}[channel.account] || channel.account;
    const detail = channel.connected ? "已连接" : channel.status === "disabled" || channel.enabled === false ?
      "已暂停" : channel.last_error || "尚未连接";
    return `${account} · ${detail}${channel.dry_run_outbox ? "（模拟保护）" : ""}`;
  });
  const statusBtn = byId("sidebar-status");
  if (statusBtn) statusBtn.title = [online ? "OneSteep 后台服务在线" : "OneSteep 后台服务连接失败", ...details].join(" · ");
}

function renderList() {
  const search = byId("search").value.trim().toLowerCase().split(/\s+/);
  const rows = document.createDocumentFragment();
  for (const task of tasks.filter((item) => matchesFilter(item, filter))) {
    const haystack = [task.title, task.id, task.workspace, workspaceName(task.workspace), task.needs_user_summary,
      task.material_summary, task.result_summary, task.status_detail].filter(Boolean).join(" ").toLowerCase();
    if (!search.every((term) => haystack.includes(term))) continue;
    const row = button("", () => openTask(task.id), "task-row");
    row.dataset.taskId = task.id;
    row.classList.toggle("is-selected", selected === task.id);
    if (selected === task.id) row.setAttribute("aria-current", "true");
    const title = el("span", "task-row-title", task.title);
    title.title = task.title;
    const [status, tone] = taskStatus(task);
    const step = el("span", "task-step", progress(task) || status);
    step.title = step.textContent;
    row.append(
      el("span", "task-row-meta", ownerBadge(task.owner), el("span", "scope-tag", workspaceName(task.workspace))),
      el("span", `status-tag status-${tone}`, status), title,
      el("span", "task-row-meta bottom", step, task.needs_user && !task.legacy_readonly ?
        el("span", "needs-tag", "需你处理") : el("span", "row-date", age(task.updated_at))));
    rows.append(row);
  }
  for (const count of document.querySelectorAll("[data-count]")) {
    count.textContent = tasks.filter((task) => matchesFilter(task, count.dataset.count)).length;
  }
  const list = byId("task-list");
  const position = list.scrollTop;
  const count = rows.childElementCount;
  list.replaceChildren(rows);
  list.scrollTop = position;
  byId("visible-task-count").textContent = count;
  if (!count) list.append(el("div", "empty-state", el("h3", null, "没有符合条件的任务")));
}

function selectFilter(view) {
  filter = view;
  for (const item of byId("filters").children) {
    const active = item.dataset.filter === view;
    item.classList.toggle("is-active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
    if (active) byId("task-list-title").firstChild.textContent = item.children[1].textContent + " ";
  }
  renderList();
}

async function refreshList() {
  if (polling) { refreshPending = true; return; }
  polling = true;
  try {
    const result = await request("/v2/state");
    tasks = result.tasks;
    renderConnection(result.service_ready, result.channels);
    byId("task-list").setAttribute("aria-busy", "false");
    byId("list-updated").textContent = `上次刷新 ${clockTime(new Date())}`;
    const revision = JSON.stringify(tasks.map((task) => [task, age(task.updated_at)]));
    if (revision !== listRevision && !byId("task-list").contains(document.activeElement) &&
        !byId("attention").contains(document.activeElement)) {
      listRevision = revision;
      renderAttention();
      renderList();
    }
    message(byId("page-error"));
    if (selected && !detailBusy) {
      const latest = tasks.find((task) => task.id === selected);
      if (latest && (currentTask?.version !== latest.version || currentTask.question_sent !== latest.question_sent ||
        currentTask.result_outbox_status !== latest.result_outbox_status)) await loadDetail();
    }
  } catch (error) {
    renderConnection(false);
    byId("task-list").setAttribute("aria-busy", "false");
    message(byId("page-error"), `读取任务失败 · ${error.message}`);
  } finally {
    polling = false;
    if (refreshPending) { refreshPending = false; queueMicrotask(refreshList); }
  }
}

function clearImages() {
  for (const entry of images.values()) {
    entry.controller.abort();
    if (entry.url) URL.revokeObjectURL(entry.url);
  }
  images.clear();
}

async function openTask(id, focusAttention = false) {
  const changed = selected !== id || draftMode;
  draftMode = false;
  if (changed) {
    clearImages();
    detailTab = "chat";
    stepsOpen = false;
    composer = null;
    expandedNodes.clear();
    currentTask = null;
  }
  selected = id;
  const task = tasks.find((item) => item.id === id);
  if (focusAttention || task && !matchesFilter(task, filter)) {
    byId("search").value = "";
    selectFilter("all");
  } else if (document.activeElement?.dataset.taskId !== id) {
    renderList();
  } else {
    for (const row of byId("task-list").children) {
      const active = row.dataset.taskId === id;
      row.classList.toggle("is-selected", active);
      if (active) row.setAttribute("aria-current", "true");
      else row.removeAttribute("aria-current");
    }
  }
  if (focusAttention) byId("task-list").querySelector(".is-selected")?.scrollIntoView({block: "nearest"});
  detail.classList.add("is-open");
  if (changed || !currentTask) await loadDetail(focusAttention, true);
  else if (focusAttention) byId("needs-card")?.focus();
}

function closeDetail() {
  detail.classList.remove("is-open");
  byId("task-list").querySelector(".is-selected")?.focus({preventScroll: true});
}

async function loadDetail(focusAttention = false, showLoading = false) {
  const id = selected;
  const serial = ++detailRequest;
  if (showLoading) detail.replaceChildren(button("‹ 返回任务", closeDetail, "text-button detail-nav detail-close"), el("p", "empty", "正在读取任务详情…"));
  try {
    const data = await request(`/v2/tasks/${encodeURIComponent(id)}`);
    if (serial !== detailRequest) return;
    currentTask = data;
    renderDetail(data);

    if (focusAttention) {
      const card = byId("needs-card");
      if (card) {
        card.scrollIntoView({block: "start"});
        card.focus({preventScroll: true});
      }
    }
  } catch (error) {
    if (serial !== detailRequest) return;
    detail.replaceChildren(button("‹ 返回任务", closeDetail, "text-button detail-nav detail-close"), el("p", "error", error.message),
      button("重试", () => loadDetail(focusAttention, true)));
  }
}

async function changeTask(task, operation, body, errorBox, controls) {
  if (detailBusy) return;
  detailBusy++;
  controls.forEach((item) => { item.disabled = true; });
  message(errorBox);
  try {
    await request(`/v2/tasks/${encodeURIComponent(task.id)}/${operation}`, {body});
    if (selected === task.id) await loadDetail();
    await refreshList();
    if (operation === "answer") notice("已提交回答");
  } catch (error) {
    message(errorBox, error.message);
  } finally {
    detailBusy--;
    controls.forEach((item) => { item.disabled = false; });
  }
}

function actionCheck(task, action) {
  const form = el("form", "card");
  const outcome = select({succeeded: "已确认成功", failed: "已确认失败"}, "succeeded");
  const note = el("textarea");
  note.required = true;
  note.maxLength = 2000;
  note.rows = 2;
  const error = el("p", "error");
  error.hidden = true;
  const submit = button("记录核查结果并继续");
  submit.type = "submit";
  form.append(el("h3", null, `请核查外部动作 · ${action.action_type}`),
    el("p", null, action.error_text || "执行中断，请在目标系统确认该动作是否已完成。"),
    fold("查看动作参数", el("pre", null, display(json(action.payload_json, {})))),
    el("label", null, "核查结果", outcome), el("label", null, "核查依据", note), submit, error);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    changeTask(task, "resolve-action", {key: action.idempotency_key, status: outcome.value, note: note.value},
      error, [outcome, note, submit]);
  });
  return form;
}

function select(options, value) {
  const field = el("select");
  for (const [id, label] of Object.entries(options)) {
    const option = el("option", null, label);
    option.value = id;
    field.append(option);
  }
  field.value = value;
  return field;
}

function imageButton(item) {
  const status = el("span", "muted", "正在读取图片…");
  const thumbnail = button("", null, "material-image");
  const label = clean(item.title) || "截图";
  thumbnail.setAttribute("aria-label", `查看原图 · ${label}`);
  thumbnail.hidden = true;
  const img = el("img");
  img.alt = label;
  thumbnail.append(img);
  const group = el("div", null, status, thumbnail);
  let entry = images.get(item.id);
  if (!entry) {
    entry = {controller: new AbortController(), url: null};
    entry.promise = request(`/v2/materials/${encodeURIComponent(item.id)}/raw`, {format: "blob", signal: entry.controller.signal})
      .then((blob) => {
        if (entry.controller.signal.aborted) return "";
        if (!blob.type.startsWith("image/")) throw new Error("图片格式无法预览");
        entry.url = URL.createObjectURL(blob);
        return entry.url;
      });
    images.set(item.id, entry);
  }
  entry.promise.then((url) => {
    if (!url) return;
    img.addEventListener("error", () => {
      thumbnail.hidden = true;
      message(status, "图片文件无法显示");
    });
    img.src = url;
    thumbnail.hidden = false;
    status.hidden = true;
    thumbnail.addEventListener("click", () => {
      showImagePreview(url, label, thumbnail);
    });
  }).catch((error) => {
    if (!entry.controller.signal.aborted) message(status, `图片无法读取 · ${error.message}`);
    if (images.get(item.id) === entry) images.delete(item.id);
  });
  return group;
}

async function download(path, file) {
  const blob = await request(path, {format: "blob"});
  const url = URL.createObjectURL(blob);
  const anchor = el("a");
  anchor.href = url;
  anchor.download = file;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

const emptyFlow = () => el("div", "flow-empty", "主 Agent 开始执行后，这里会显示任务步骤。");
const sequence = (number) => String(number).padStart(2, "0");

function duration(node) {
  const end = node.ended_at || (node.status === "running" ? Date.now() : null);
  if (!end || !node.started_at) return "";
  const seconds = (new Date(end) - Date.parse(node.started_at)) / 1000;
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 10) return `${seconds.toFixed(1)}s`;
  if (seconds < 60) return `${Math.round(seconds)}s`;
  return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
}

function tokenUsage(node) {
  const usage = json(node.usage_json);
  if (!usage) return "未记录";
  const fields = [["输入", usage.input_tokens], ["输出", usage.output_tokens],
    ["缓存读取", usage.cached_input_tokens ?? usage.cache_read_input_tokens],
    ["缓存写入", usage.cache_creation_input_tokens], ["推理", usage.reasoning_output_tokens]];
  const values = fields.filter(([, count]) => Number.isFinite(count));
  if (Number.isFinite(usage.total_tokens)) values.unshift(["总计", usage.total_tokens]);
  return values.length ? values.map(([label, count]) => `${label} ${count.toLocaleString("zh-CN")}`).join(" · ") : display(usage);
}

function originLink(node) {
  if (!node?.session_jump?.can_open_origin) return null;
  return button("打开原会话 ↗", async ({currentTarget}) => {
    currentTarget.disabled = true;
    try {
      if (node.tool === "dsh" && await loadDirectThread(node.tool, node.session_id, true)) return;
      await request("/v2/sessions/open", {body: {node_id: node.id, mode: "origin"}});
    }
    catch (error) { notice(error.message); }
    finally { currentTarget.disabled = false; }
  });
}

function businessOutput(node) {
  const value = clean(node.output_text);
  const data = json(value.replace(/^```(?:json)?\s*|\s*```$/g, ""));
  if (!data || typeof data !== "object") return value;
  const format = (part) => Array.isArray(part) ? part.map((item) => "- " + format(item)).join("\n") :
    part && typeof part === "object" ? Object.entries(part).map(([k, v]) => `**${k}** ${format(v)}`).join("\n") : clean(part);
  const fields = {reply: "", five_questions: "五问判定", baseline: "目标基线", question: "待确认",
    divergences: "关键分歧", adoption_basis: "选型依据", final_plan: "业务方案", result_text: "", summary: ""};
  return [...new Set(Object.entries(fields).filter(([key]) => data[key]).map(([key, label]) =>
    (label ? `### ${label}

` : "") + format(data[key])))].join("\n\n") || value;
}

function nodeCard(node, number, status, title) {
  const tone = statusTone(status);
  const output = businessOutput(node);
  const summary = clean(node.output_summary) || clean(node.progress_text) || clean(node.error_text);
  const toggle = output ? button("", null, "text-button inspector-toggle") : null;
  const inspector = output ? el("div", "node-inspector", markdown(output)) : null;
  const card = el("article", `flow-node-card node-${tone}`,
    el("div", "node-card-heading", el("span", "node-number mono", number), el("h3", null, title),
      node.tool !== "system" ? el("span", "node-tool",
        [owners[node.tool], clean(node.model_confirmed) || clean(node.model_configured)].filter(Boolean).join(" · ")) : null,
      el("div", "node-card-status", el("span", "mono", duration(node)),
        node.status_truth === "inferred" ? el("span", "muted", "（按最近活动推测）") : null,
        el("span", `status-tag status-${tone}`, statuses[status] || ""))),
    summary ? el("p", "node-progress", summary) : null,
    toggle ? el("div", "node-card-footer", toggle) : null, inspector);
  if (toggle) {
    inspector.id = `inspector-${node.id}`;
    toggle.setAttribute("aria-controls", inspector.id);
    const show = (open) => {
      inspector.hidden = !open;
      toggle.textContent = open ? "收起输出 ▴" : "展开输出 ▾";
      toggle.setAttribute("aria-expanded", String(open));
      if (open) expandedNodes.add(node.id);
      else expandedNodes.delete(node.id);
    };
    show(expandedNodes.has(node.id));
    toggle.addEventListener("click", () => show(inspector.hidden));
  }
  return card;
}

function flowStep(content, status, isJoin = false) {
  const tone = statusTone(status);
  const dot = el("span", `flow-dot status-${tone}`, {
    completed: "✓", running: "●", waiting: "!", error: "✕", paused: "·"
  }[tone]);
  dot.setAttribute("aria-hidden", "true");
  return el("li", `flow-step step-${tone}${isJoin ? " flow-join" : ""}`, dot, content);
}

const visibleNodes = (task) => task.nodes.filter((node) =>
  node.tool !== "system" && !["intake", "deliver"].includes(node.node_key));
const phaseNumbers = {analysis: "01", plan_owner: "02A", plan_peer: "02B", decide: "02C", specs: "03"};

function parallelPlans(nodes, render, number, statusOf) {
  const owner = nodes.filter((node) => node.node_key === "plan_owner");
  const peer = nodes.filter((node) => node.node_key === "plan_peer");
  const state = [owner.at(-1), peer.at(-1)].map(statusOf);
  const status = ["running", "waiting_user", "failed", "interrupted", "cancelled"].find((value) => state.includes(value)) ||
    (state.every((value) => value === "succeeded") ? "succeeded" : "queued");
  const column = (items, letter) => el("div", "flow-plan-branch", ...items.map((node, index) =>
    render(node, number + letter + (items.length > 1 ? `.${index + 1}` : ""))));
  return flowStep(el("div", "flow-parallel-group",
    el("div", "flow-parallel-branches", column(owner, "A"), column(peer, "B"))), status);
}

function nodeSection(task) {
  const nodes = visibleNodes(task);
  if (!nodes.length) return emptyFlow();
  const waiting = new Set(task.questions.filter((item) => item.status === "pending").map((item) => item.node_id));
  const statusOf = (node) => waiting.has(node.id) ? "waiting_user" : node.status;
  const byNode = new Map(nodes.map((node) => [node.id, node]));
  const ag = task.owner === "antigravity" && nodes.find((node) => node.tool === "antigravity" && node.role === "owner");
  const parents = new Map();
  for (const node of nodes) {
    const explicit = byNode.get(node.parent_node_id);
    const parent = explicit || (ag && /^(codex|delegate|peer)\./.test(node.node_key || "") ? ag : null);
    // 按节点入库顺序挂载。无效引用和历史孤儿回到主干，所有节点各展示一次。
    if (parent && parent.seq < node.seq) parents.set(node.id, parent.id);
  }
  const children = new Map();
  const roots = [];
  for (const node of nodes) {
    const parent = parents.get(node.id);
    if (!parent) roots.push(node);
    else {
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(node);
    }
  }
  const render = (node, number, evidenceIndex) => {
    const nested = children.get(node.id) || [];
    let delegateCount = 0;
    const title = node === ag ? "Antigravity 主会话" :
      clean(node.title) || "执行步骤";
    const card = nodeCard(node, number, statusOf(node), title);
    if (evidenceIndex && node.title) card.title = node.title;
    return el("div", "flow-node",
      card, nested.length ? el("ol", "flow-children", ...nested.map((child, index) =>
        el("li", null, render(child, `${number}.${index + 1}`,
          node === ag ? ++delegateCount : 0)))) : null);
  };
  const tree = el("ol", "pipeline-flow");
  const isPlan = (node) => ["plan_owner", "plan_peer"].includes(node.node_key);
  let joined = false;
  const adaptive = roots.some((node) => node.node_key === "analysis");
  for (let index = 0; index < roots.length;) {
    const node = roots[index++];
    const number = sequence(tree.childElementCount + 1);
    if (isPlan(node)) {
      const block = [node];
      while (index < roots.length && isPlan(roots[index])) block.push(roots[index++]);
      if (new Set(block.map((item) => item.node_key)).size === 2) {
        tree.append(parallelPlans(block, render, adaptive ? "02" : number, statusOf));
        joined = true;
      } else for (const item of block) {
        tree.append(flowStep(render(item, sequence(tree.childElementCount + 1)), statusOf(item)));
      }
    } else {
      tree.append(flowStep(render(node, (adaptive && phaseNumbers[node.node_key]) || number), statusOf(node), joined && node.node_key === "decide"));
      if (node.node_key === "decide") joined = false;
    }
  }
  return tree;
}

// 直接创建文本节点。材料、方案和日志中的 HTML 不会在 App 中执行。
const isDocPath = (path) => typeof path === "string" &&
  /\.(?:md|markdown)$/i.test(path) && (!/^[a-z][a-z0-9+.-]*:/i.test(path) || path.startsWith("file:///"));

function workspaceDocPath(path, cwd, label, location) {
  return docLink(path, cwd, label, location);
}

function codeFileTarget(value) {
  const target = parseLinkTarget(value);
  const path = target?.cleanPath;
  if (!path?.includes("/") || path.endsWith("/") || /[:*?<>"|=\x60]/.test(path)) return null;
  const fileExtension = /\.(?:md|markdown|xlsx|xls|csv|pdf|docx|pptx|png|jpe?g|webp|svg|txt|json)$/i;
  const relativePath = /^[\p{L}\p{M}\p{N}_.%+ -]+(?:\/[\p{L}\p{M}\p{N}_.%+ -]+)+$/u;
  const hasPath = /^(?:~?\/|\.\.?\/)/.test(path) || (relativePath.test(path) && !/ \/|\/ /.test(path));
  return fileExtension.test(path) || hasPath ? target : null;
}

function parseLinkTarget(rawUrl) {
  let path = rawUrl.trim();
  const titledWeb = path.match(/^(<https?:\/\/[^>]+>|https?:\/\/\S+)\s+(?:"[^"]*"|'[^']*')$/i);
  if (titledWeb) path = titledWeb[1];
  if (path.startsWith("<") && path.endsWith(">")) path = path.slice(1, -1);
  if (/^steep:/i.test(path)) return localConversationLink(path) ? {href:path} : null;
  if (/^https?:\/\//i.test(path)) {
    try { return {href: new URL(path).href}; } catch { return null; }
  }
  if (/^file:\/\/(?:localhost)?\//i.test(path)) {
    path = path.replace(/^file:\/\/(?:localhost)?/i, "");
    try { path = decodeURIComponent(path); } catch { return null; }
  }
  if (!path || /[\0\r\n]/.test(path) || path.startsWith("//")) return null;
  const location = path.match(/#L([1-9]\d*)(?:-L([1-9]\d*))?$/i) ||
    path.match(/:([1-9]\d*)(?:-([1-9]\d*)|:[1-9]\d*)?$/);
  const cleanPath = location ? path.slice(0, location.index) : path;
  const lineStart = location ? Number(location[1]) : null;
  const lineEnd = location?.[2] ? Number(location[2]) : null;
  const local = /^(?:\/|~\/|\.\.?\/)/.test(cleanPath) ||
    (!/[:?#]/.test(cleanPath) && /^(?:[^/\r\n]+\/)+[^/]+$|^[^/]*\.[\w+-]+$|^[\p{L}\d_][\p{L}\d_ .-]*$/u.test(cleanPath));
  if (!local || (lineStart && !Number.isSafeInteger(lineStart)) ||
      (lineEnd && (!Number.isSafeInteger(lineEnd) || lineEnd < lineStart))) return null;
  return {cleanPath, lineStart, lineEnd};
}

function localConversationLink(href) {
  return /^steep:\/\/chat\/(codex|claude_code|antigravity|dsh)\/((?:session-)?[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})$/i.exec(href);
}

function webLink(label, href) {
  const anchor = el("a", "dsh-ext-link", label);
  anchor.href = href;
  const chat = localConversationLink(href);
  if (chat) {
    anchor.addEventListener("click", event => {
      event.preventDefault();
      void loadDirectThread(chat[1].toLowerCase(), chat[2]);
    });
    return anchor;
  }
  anchor.target = "_blank";
  anchor.rel = "noopener noreferrer";
  return anchor;
}

function plainWebLink(rawUrl) {
  // 飞书文档标识后紧跟的中文括注属于正文。其他路径、查询参数和显式 Markdown 目标保留原样。
  const doc = rawUrl.match(/^https?:\/\/(?:[\w-]+\.)*(?:feishu\.cn|larksuite\.com)\/(?:wiki|docx?|docs|sheets|base|slides)\/[\w-]+\/?(?=（)/i);
  if (doc) rawUrl = doc[0];
  const closingBrackets = { ")": "(", "]": "[", "}": "{", "）": "（", "】": "【",
    "》": "《", "」": "「", "』": "『", "”": "“", "’": "‘" };
  const punctuation = /[.,!?;:，。；、：！？…]/u;
  const openBrackets = new Set(Object.values(closingBrackets));
  const openCounts = new Map();
  let boundary = rawUrl.length;
  let offset = 0;
  for (const character of rawUrl) {
    const opening = closingBrackets[character];
    if (opening) {
      const count = openCounts.get(opening) || 0;
      if (!count) { boundary = offset; break; }
      openCounts.set(opening, count - 1);
    } else if (openBrackets.has(character)) {
      openCounts.set(character, (openCounts.get(character) || 0) + 1);
    }
    offset += character.length;
  }
  let end = boundary;
  while (end && punctuation.test(rawUrl[end - 1])) end--;
  if (!end) return null;
  const text = rawUrl.slice(0, end);
  try { return {text, href: new URL(text).href}; }
  catch { return null; }
}

const markdownLinkToken = /\[[^\]\n]+\]\((?:<[^<>\n]+>|(?:[^()\n]|\((?:[^()\n]|\([^()\n]*\))*\))+)\)/;
const webAddressToken = /(?:https?:\/\/|steep:\/\/chat\/)[^\s<>"'`，。；、：！？…]+/iu;

const localPathToken = /(?:(?:file:\/\/\/|~\/|\.\.?\/|\/Users\/|\/Volumes\/|\/private\/|\/tmp\/)[^\r\n<>"'`，。；、]*?|(?<![\p{L}\d_./-])(?:\/|\/?(?:[\p{L}\d_.-]+\/)+)[\p{L}\d_.-]+)\.(?:markdown|md|xlsx|xls|csv|pdf|docx|pptx|png|jpe?g|webp|svg|txt|json)\b/iu;

function documentText(parent, text, cwd, webOnly = false) {
  let offset = 0;
  const pattern = new RegExp(webOnly ? webAddressToken.source : webAddressToken.source + "|" + localPathToken.source, "giu");
  for (let match; (match = pattern.exec(text));) {
    const value = match[0];
    const isWebsite = /^(?:https?|steep):\/\//i.test(value);
    const parsed = isWebsite ? plainWebLink(value) : null;
    const website = parsed && (!/^steep:/i.test(value) || localConversationLink(parsed.href)) ? parsed : null;
    parent.append(text.slice(offset, match.index));
    if (website) {
      parent.append(webLink(website.text, website.href));
      // Resume scanning after the URL so adjacent prose can contain another link.
      offset = pattern.lastIndex = match.index + website.text.length;
      continue;
    }
    parent.append(isWebsite ? value : workspaceDocPath(value, cwd));
    offset = match.index + match[0].length;
  }
  parent.append(text.slice(offset));
}

function inline(parent, text, cwd, interactive = true) {
  const appendText = interactive ? (value) => documentText(parent, value, cwd) : (value) => parent.append(value);
  const codeSpan = /`[^`\n]+`/.source;
  const link = markdownLinkToken.source;
  const plain = /[^*`\n]/.source;
  const atom = `(?:${codeSpan}|${link}|(?!${link})${plain})`;
  const em = String.raw`\*(?:${atom})+\*`;
  const pattern = new RegExp(String.raw`(${codeSpan})|(\*\*(?:${em}|${atom})+\*\*)|(${em})|(${link})`, "g");
  let cursor = 0;
  for (const match of text.matchAll(pattern)) {
    appendText(text.slice(cursor, match.index));
    const [raw, code, strong, emphasis, linkToken] = match;
    if (code) {
      const value = code.slice(1, -1);
      const target = interactive && codeFileTarget(value);
      parent.append(target ? workspaceDocPath(target.cleanPath, cwd, undefined, target) : el("code", null, value));
    } else if (strong || emphasis) {
      const delimiter = strong ? 2 : 1;
      parent.append(inline(el(strong ? "strong" : "em"), raw.slice(delimiter, -delimiter), cwd, interactive));
    } else {
      const [, label, target] = linkToken.match(/^\[([^\]]+)\]\((.*)\)$/);
      const parsed = interactive && parseLinkTarget(target);
      if (parsed?.cleanPath) {
        parent.append(workspaceDocPath(parsed.cleanPath, cwd, label, parsed));
      } else if (parsed?.href) {
        parent.append(webLink(label, parsed.href));
      } else {
        parent.append(clean(label));
      }
    }
    cursor = match.index + raw.length;
  }
  appendText(text.slice(cursor));
  return parent;
}

function streamingMarkdownLine(line) {
  // 跳过代码片段与已闭合的链接，只截断还在输出的链接地址。
  const code = /`[^`]*(?:`|$)/.source;
  const pending = /\[([^\]\n]+)\]\([^\n]*$/.source;
  const tokens = new RegExp([code, markdownLinkToken.source, pending].join("|"), "g");
  for (const match of line.matchAll(tokens)) {
    if (match[1] !== undefined) return line.slice(0, match.index) + match[1];
  }
  return line;
}

function markdown(text, directStyle = false, cwd = workspacePath(currentTask?.workspace), {interactive = true, streaming = false} = {}) {
  const body = el("div", "prose");
  const format = (node, value) => inline(node, value, cwd, interactive);
  const lines = (text || "").replace(/\r\n/g, "\n").split("\n");
  const listMarker = /^(\s*)([-+*]|\d+\.)\s+(.*)$/;
  for (let i = 0; i < lines.length;) {
    let line = lines[i++];
    if (!line.trim()) continue;
    const fence = line.match(/^\s*(`{3,}|~{3,})\s*([^\s`~]*)/);
    if (streaming && !fence && i === lines.length) line = streamingMarkdownLine(line);
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    const item = line.match(listMarker);
    if (fence) {
      const code = [];
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
      const complete = i < lines.length;
      if (complete) i++;
      const value = code.join("\n");
      if (interactive && fence[2].toLowerCase() === "mermaid") {
        body.append(mermaidCard(value, complete));
        continue;
      }
      const pre = el("pre", null, el("code", null, value));
      body.append(!interactive ? pre : directStyle ? el("div", "dsh-code-block",
        el("div", "dsh-code-header", el("span", null, fence[2] || "纯文本"),
          messageCopy(value, "复制代码", "复制")), pre) :
        el("div", "code-block", copyConclusion(value, "复制代码"), pre));
    } else if (heading) {
      body.append(format(el(`h${Math.min(6, heading[1].length + 2)}`), heading[2]));
    } else if (item) {
      const list = el(/\d/.test(item[2]) ? "ol" : "ul");
      list.append(format(el("li"), item[3]));
      while (i < lines.length && listMarker.test(lines[i])) {
        list.append(format(el("li"), lines[i++].match(listMarker)[3]));
      }
      body.append(list);
    } else if (/^\s*>/.test(line)) {
      const quote = [line];
      while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++]);
      const paragraphs = quote.map((entry) => entry.replace(/^\s*>\s?/, "").trim())
        .join("\n").split(/\n{2,}/).filter(Boolean);
      if (paragraphs.length) body.append(el("blockquote", null, ...paragraphs.map((paragraph) =>
        format(el("p"), paragraph.replaceAll("\n", " ")))));
    } else if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      body.append(el("hr"));
    } else if (line.includes("|") && /^\s*\|?\s*:?-{3,}.*\|/.test(lines[i] || "")) {
      const table = el("table");
      const cells = value => value.trim().replace(/^\||\|$/g, "").split("|").map(cell => cell.trim());
      const alignment = cells(lines[i++]).map(marker =>
        marker.endsWith(":") ? (marker.startsWith(":") ? "align-center" : "align-right") : "");
      const row = (value, type) => el("tr", null,
        ...cells(value).map((cell, column) => format(el(type, alignment[column]), cell)));
      table.append(el("thead", null, row(line, "th")));
      const data = el("tbody");
      while (i < lines.length && lines[i].includes("|")) data.append(row(lines[i++], "td"));
      table.append(data);
      body.append(el("div", "prose-table", table));
    } else {
      body.append(format(el("p"), line));
    }
  }
  return body;
}

function copyConclusion(result, label) {
  if (!result) return null;
  return button(label, async () => {
    notice(await writeClipboard(result) ? "已复制结论" : "请选择正文后复制");
  });
}

async function writeClipboard(value) {
  try {
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    const focused = document.activeElement;
    const temp = el("textarea");
    temp.value = value;
    const container = focused?.closest("dialog[open]") || document.body;
    container.append(temp);
    temp.select();
    try { return document.execCommand("copy"); }
    catch { return false; }
    finally { temp.remove(); focused?.focus(); }
  }
}

function messageCopy(value, label, visibleLabel = "", extraClass = "") {
  let reset;
  const control = setControlLabel(button("", async () => {
    if (!await writeClipboard(value)) { notice("请选择正文后复制"); return; }
    paint(true);
    clearTimeout(reset);
    reset = setTimeout(() => paint(false), 1400);
  }, `dsh-copy${visibleLabel ? " dsh-copy-with-label" : ""} ${extraClass}`.trim()), label);
  function paint(copied) {
    control.classList.toggle("copied", copied);
    setControlLabel(control, copied ? "已复制" : label);
    replace(control, icon(copied ? "check" : "copy"), visibleLabel ? (copied ? "已复制" : visibleLabel) : null);
  }
  paint(false);
  return control;
}

function quotedDraftText(draft, text = draft.text) {
  const blocks = (draft.quotes || []).map(item => {
    const quote = typeof item === "string" ? {text: item} : item;
    const location = quote.source?.kind === "document" ? `文件：${quote.source.label}` :
      quote.source?.kind === "session" ? `来源会话：${quote.source.label}` :
      quote.source?.kind === "review" ? `本轮改动：${quote.source.label}` : "";
    const comment = quote.comment ? `批注意见：${quote.comment}` : "";
    return [location, quote.text, comment].filter(Boolean).join("\n").split("\n").map(line => "> " + line).join("\n");
  });
  const body = typeof materialDraftText === "function" ? materialDraftText(draft, text) : text.trim();
  return [...blocks, body].filter(Boolean).join("\n\n");
}

function quotePreview(quote) {
  const summary = el("summary", "quote-preview", el("span", "quote-mark", "❝"), el("span", "quote-excerpt", quote));
  summary.setAttribute("aria-label", "展开或收起引用：" + quote.slice(0, 45));
  return el("details", "quote-details", summary, el("div", "quote-full", quote));
}

function userMessageBody(text, className) {
  const body = el("p", className);
  if (!/(?:https?|steep):\/\//i.test(text)) { body.append(text); return body; }
  // Preserve the user's original formatting, including multiline code and local file references.
  const tokens = new RegExp(/^(?: {0,3})(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}\1[`~]*[ \t]*$|(?![\s\S]))|(`+)[^\n]*?\2/.source
    + "|" + markdownLinkToken.source, "gm");
  let cursor = 0;
  for (const match of text.matchAll(tokens)) {
    documentText(body, text.slice(cursor, match.index), null, true);
    const link = match[0].match(/^\[([^\]]+)\]\((.*)\)$/);
    const target = link && parseLinkTarget(link[2]);
    body.append(target?.href ? webLink(link[1], target.href) : match[0]);
    cursor = match.index + match[0].length;
  }
  documentText(body, text.slice(cursor), null, true);
  return body;
}

function splitMessageQuotes(text) {
  const quotes = [];
  let rest = text;
  while (rest.startsWith("> ")) {
    const end = rest.indexOf("\n\n");
    const block = end < 0 ? rest : rest.slice(0, end);
    const lines = block.split("\n");
    if (!lines.every(line => line.startsWith("> "))) break;
    quotes.push(lines.map(line => line.slice(2)).join("\n"));
    rest = end < 0 ? "" : rest.slice(end + 2);
  }
  return {quotes, rest};
}

function messageBodyWithQuotes(text, className) {
  const {quotes, rest} = splitMessageQuotes(text);
  const rows = quotes.map(quote => el("div", "quote-card", quotePreview(quote)));
  const body = rest ? userMessageBody(rest, className) : null;
  return rows.length ? el("div", "quoted-message", ...rows, body) : body;
}

function composerQuotes(draft, input, changed) {
  const shelf = el("div", "composer-quotes");
  function replaceQuote(index, value) {
    const quotes = (draft.quotes || []).slice();
    if (index == null) quotes.push(value);
    else if (value == null) quotes.splice(index, 1);
    else quotes[index] = value;
    if (quotedDraftText({...draft, quotes}, input.value).length > 25000 && value != null) {
      notice("加入引用后会超过消息长度限制，请缩短选区或草稿");
      return false;
    }
    draft.quotes = quotes;
    render();
    changed();
    return true;
  }
  function render() {
    const quotes = draft.quotes || [];
    replace(shelf, ...quotes.map((item, index) => {
      const quote = typeof item === "string" ? {text: item} : item;
      const source = quote.source;
      const remove = setControlLabel(button(icon("close"), () => {
        if (input.readOnly) return;
        replaceQuote(index, null);
        input.focus();
      }, "quote-remove"), "移除引用");
      const preview = quotePreview(quote.text);
      if (!source && !quote.comment) return el("div", "quote-card", preview, remove);
      const options = el("div", "quote-options");
      if (source?.label) options.append(el("span", "quote-source-label", source.label));
      const note = el("span", "quote-comment", quote.comment || "");
      note.hidden = !quote.comment;
      const edit = setControlLabel(button(icon("edit"), () => editComment(index), "quote-tool"),
        quote.comment ? "编辑批注" : "添加批注");
      const locate = button("查看出处", async () => {
        if (source?.kind === "message" && !await window.directReading?.locateSource(source)) {
          notice("原消息位置已变化，可在引用中查看保留的原文");
        } else if (source?.kind === "document") {
          void documents.locateQuote(source, quote.text);
        } else if (source?.kind === "session") {
          if (source.workspace !== direct.view?.workspace || source.binding !== directDraftBinding(source.workspace)) {
            notice("原工作区当前不可访问，请重新选择来源");
          } else void window.directSessionSources?.jump(source, source.workspace);
        } else if (source?.kind === "review" && !window.turnReview?.locate(direct.view, source)) {
          notice("本轮审阅详情已关闭，可在引文中查看保留的改动和批注");
        }
      }, "quote-tool quote-locate");
      locate.hidden = !source || !["message", "document", "session", "review"].includes(source.kind);
      options.append(note, locate, edit);
      function editComment() {
        if (input.readOnly) return;
        if (options.querySelector(".quote-note-editor")) {
          options.querySelector("input").focus();
          return;
        }
        const field = el("input");
        field.value = quote.comment || "";
        field.maxLength = 1000;
        field.setAttribute("aria-label", "批注意见");
        field.placeholder = "写下对这段原文的意见";
        const editor = el("div", "quote-note-editor", field,
          button("保存批注", save, "quote-tool"), button("取消", cancel, "quote-tool"));
        function cancel() { editor.remove(); edit.focus({preventScroll: true}); }
        function save() {
          if (!input.readOnly && replaceQuote(index, {...quote, comment: field.value.trim()}))
            input.focus({preventScroll: true});
        }
        field.addEventListener("keydown", event => {
          if (event.isComposing || event.keyCode === 229) return;
          if (event.key === "Enter") { event.preventDefault(); save(); }
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); cancel(); }
        });
        options.append(editor);
        field.focus();
      }
      edit.openNote = editComment;
      return el("div", "quote-card quote-card-rich", el("div", "quote-contents", preview, options), remove);
    }));
    shelf.hidden = !quotes.length;
    const prefix = quotedDraftText({quotes}, "");
    input.maxLength = Math.max(0, 25000 - (prefix ? prefix.length + 2 : 0));
  }
  input.addQuote = (raw, {source, comment, edit = false} = {}) => {
    if (input.readOnly || !raw.trim()) return false;
    const quote = raw.replace(/\r\n?/g, "\n");
    if (!replaceQuote(null, source || comment || edit ? {text: quote, source, comment} : quote)) return false;
    if (edit) {
      const editButton = shelf.lastElementChild?.querySelector('button[aria-label="添加批注"]');
      editButton?.openNote();
    }
    return true;
  };
  input.syncQuoteControls = () => {
    for (const quoteButton of shelf.querySelectorAll(".quote-remove, .quote-tool:not(.quote-locate), .quote-note-editor input"))
      quoteButton.disabled = input.readOnly;
  };
  render();
  return {shelf, render};
}

function snapshotSection(task) {
  const snapshot = json(task.config_snapshot_json, {});
  const roles = snapshot.role_configs || {};
  const catalog = snapshot.partner_roles || snapshot.collaboration_matrix?.workspaces?.[snapshot.matrix_workspace]?.partner_roles || {};
  return section("本任务冻结的角色配置", facts(Object.entries(roles).map(([role, item]) =>
    [catalog[role]?.name || roleLabels[role] || role,
      [role !== "owner" && item.agent === "antigravity" ? "Antigravity CLI" : owners[item.agent], item.model, item.effort, item.agent === "codex" ?
      item.fast_mode ? "快速" : "标准" : ""].map(clean).filter(Boolean).join(" · ")])),
    Object.keys(roles).length ? null : el("p", "muted", "此任务创建时没有保存角色配置"));
}

const runningStates = new Set(["material_ready", "material_partial", "dispatched", "running", "interrupted"]);
const managedChat = (task) => !task || (!task.legacy_readonly && ["app", "feishu"].includes(task.entry_type));

function getDraft(key) {
  if (!drafts.has(key)) drafts.set(key, {text: "", files: [], workspace: null, mode: "auto", owner: "auto", requestId: null});
  return drafts.get(key);
}

function stepsBar(task) {
  const running = visibleNodes(task).filter((node) => node.status === "running");
  const route = json(task.routing_json, {});
  const recent = task.events.filter((event) => !event.node_id || running.some((node) => node.id === event.node_id))
    .filter((event) => ["node_started", "node_progress", "material_bundle_updated"].includes(event.event_type)).slice(-15);
  const stage = running.map((node) => {
    const number = phaseNumbers[node.node_key];
    const phase = number ? `阶段 ${Number(number.slice(0, 2))} · ` : "";
    return phase + clean(node.title) + (node.progress_text && node.progress_text !== node.title ? ` · ${clean(node.progress_text)}` : "");
  }).join(" / ");
  const bar = fold(stage ? el("span", null, icon("bolt"), ` ${stage}`) : `等待开始第 ${route.round_no || 1} 轮`, el("ul", "steps-log",
    ...recent.map((event) => el("li", null, el("time", null, clockTime(event.at)), clean(event.summary)))));
  bar.className = "chat-steps";
  bar.open = stepsOpen;
  bar.addEventListener("toggle", () => { if (bar.isConnected) stepsOpen = bar.open; });
  return bar;
}

function userBubble(row, materials) {
  const text = clean(row.text_plain);
  const references = materials.filter((item) => !["image", "file", "text", "own_text"].includes(item.kind) &&
    clean(item.text_content) && clean(item.text_content) !== text);
  const files = materials.filter((item) => ["image", "file"].includes(item.kind));
  if (!text && !references.length && !files.length) return null;
  const fullText = [text, ...references.map((item) => item.text_content)].filter(Boolean).join("\n\n");
  return el("article", "chat-user",
    el("div", "chat-byline", row.account === "app" ? "你" : "你 · 飞书", el("time", null, clockTime(row.sent_at)),
      fullText ? messageCopy(fullText, "复制消息") : null),
    text ? messageBodyWithQuotes(text, "pre-line") : null,
    ...references.map((item) => el("blockquote", "chat-quote",
      clean(item.title) ? el("strong", null, item.title) : null, el("p", "pre-line", item.text_content))),
    files.length ? el("div", "chat-files", ...files.map((item) => item.local_path && item.kind === "image" ? imageButton(item) :
      item.local_path ? button(clean(item.title) || "附件", () =>
        download(`/v2/materials/${encodeURIComponent(item.id)}/raw`, clean(item.title) || "附件").catch((err) => notice(err.message))) :
        el("span", "muted", clean(item.title) || "附件", " · ", clean(item.error_reason) || "未下载"))) : null);
}

function chatBody(task) {
  const entries = [];
  const assigned = new Set();
  for (const row of task.messages) {
    const materials = task.materials.filter((item) => item.message_id === row.message_id);
    materials.forEach((item) => assigned.add(item.id));
    const bubble = userBubble(row, materials);
    if (bubble) entries.push({at: row.sent_at || row.received_at, bubble});
  }
  const unattached = task.materials.filter((item) => !assigned.has(item.id));
  if (unattached.length || (!task.messages.length && clean(task.goal))) {
    const text = clean(task.goal) || unattached.filter((item) => ["text", "own_text"].includes(item.kind))
      .map((item) => clean(item.text_content)).filter(Boolean).join("\n");
    const bubble = userBubble({text_plain: text, sent_at: task.created_at, account: task.entry_type}, unattached);
    if (bubble) entries.push({at: task.created_at, bubble});
  }
  const replies = [...(task.chat_replies || [])];
  for (const node of task.nodes) {
    if (node.status === "cancelled" && node.node_key === "work" && clean(node.output_text) && !replies.some((reply) => reply.node_id === node.id)) {
      replies.push({text: clean(node.output_text), at: node.ended_at, node_id: node.id});
    }
  }
  const oldResult = clean(task.result_text) || clean(task.result_summary);
  if (!replies.length && oldResult) {
    const sent = task.outbox.findLast((item) => item.kind === "result" && item.status === "sent");
    const node = visibleNodes(task).findLast((item) => item.actor === task.owner);
    replies.push({text: oldResult, at: sent?.created_at || task.updated_at, node_id: node?.id,
      outbox_key: sent?.idempotency_key});
  }
  const nodes = new Map(task.nodes.map((node) => [node.id, node]));
  for (const reply of replies) {
    const text = clean(reply.text);
    if (!text) continue;
    const node = nodes.get(reply.node_id);
    const sent = task.outbox.find((item) => item.idempotency_key === reply.outbox_key && item.status === "sent");
    entries.push({at: reply.at, bubble: el("article", "chat-agent",
      el("div", "chat-byline", owners[node?.actor || task.owner] || "Agent", copyConclusion(text, "复制")),
      markdown(text), sent ? el("p", "chat-receipt", `✓ 已回复飞书 ${clockTime(sent.sent_at || sent.delivered_at)}`.trim()) : null)});
  }
  entries.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  const target = el("div", "chat-thread", ...entries.map(({bubble}) => bubble));
  if (task.legacy_readonly) {
    const record = json(task.legacy_body_json, {});
    if (record?.goal && !task.goal) target.append(el("p", "pre-line", clean(record.goal)));
    const prefix = "/api/v2/tasks/" + encodeURIComponent(task.id) + "/archive-evidence/";
    const evidence = (task.archive_evidence || []).filter(item => item.download_url?.startsWith(prefix));
    if (evidence.length) target.append(section("归档附件", ...evidence.map(item =>
      button(clean(item.name) || "附件", () =>
        download(item.download_url.slice(4), clean(item.name) || "附件").catch(error => notice(error.message))))));
    target.append(el("p", "muted", clean(task.status_detail) || "已归档 · 只读"));
    return target;
  }
  const pending = task.questions.findLast((question) => question.status === "pending");
  const checks = task.actions.filter((action) => action.status === "unknown_needs_check");
  if (pending || checks.length || task.needs_user) {
    const error = el("p", "error");
    error.hidden = true;
    const options = json(pending?.options_json, []);
    const controls = Array.isArray(options) ? options.flatMap((option, index) => {
      const label = clean(typeof option === "object" ? option?.label || option?.text || option?.value : option);
      if (!label || !managedChat(task)) return [];
      return [button(label, () => changeTask(task, "answer", {
        question_id: pending.id, version: pending.version, answer_text: label, request_id: crypto.randomUUID()
      }, error, Array.from(actions.children)), index === 0 ? "primary" : "button button-quiet")];
    }) : [];
    const actions = el("div", "buttons", ...controls);
    const gate = el("section", "chat-gate",
      pending?.kind === "solution_gate" ? el("strong", null, "等你确认方案") : null,
      el("p", "pre-line", clean(pending?.prompt_text) || clean(task.needs_user_summary)),
      actions, error, ...checks.map((item) => actionCheck(task, item)));
    gate.id = "needs-card";
    gate.tabIndex = -1;
    target.append(gate);
  }
  if (runningStates.has(task.status) && !task.turn_ended && !task.result_summary) target.append(stepsBar(task));
  if (["failed", "cancelled"].includes(task.status)) target.append(el("p", "chat-run-note", progress(task)));
  if (!target.children.length) target.append(el("div", "chat-empty", el("h3", null, "对话记录"),
    el("p", null, "本轮回复会显示在这里。")));
  return target;
}

function runtimeDrawer(task) {
  const owner = (value) => owners[value] || clean(value);
  const body = byId("runtime-body");
  const details = task.nodes.map((node) => {
    const reads = json(node.read_files_json, []);
    const artifacts = json(node.artifacts_json, []);
    const title = [phaseNumbers[node.node_key] || sequence(node.seq), node.title, owner(node.tool)].map(clean).filter(Boolean).join(" · ");
    return fold(title, el("div", "stack", facts([
      ["配置模型", [node.model_configured, node.effort_configured].map(clean).filter(Boolean).join(" · ") || "跟随客户端"],
      ["运行时确认", [node.model_confirmed, node.effort_confirmed, node.service_tier_confirmed].map(clean).filter(Boolean).join(" · ") || "未确认"],
      ["Session ID", clean(node.session_id)], ["开始", stamp(node.started_at)], ["结束", stamp(node.ended_at)],
      ["退出码", node.exit_code?.toString()], ["Token 用量", tokenUsage(node)],
    ]), reads?.length ? fold(`读取文件（${reads.length}）`, el("ul", "mono read-files",
      ...reads.map((file) => el("li", null, display(file))))) : null,
    artifacts?.length ? fold("产物路径", el("ul", "mono", ...artifacts.filter((item) => item?.path)
      .map((item) => el("li", null, clean(item.path))))) : null,
    el("div", "buttons", originLink(node), node.session_jump?.has_record ? button("查看运行日志", () => openRecord(node)) : null)));
  });
  replace(body, snapshotSection(task),
    section("节点运行记录", el("div", "stack", ...details)),
    task.events.length ? fold("运行事件", el("ul", "steps-log", ...task.events.slice(-60).map((event) =>
      el("li", null, el("time", null, clockTime(event.at)), clean(event.summary))))) : null);
  byId("runtime-dialog").showModal();
}

function createComposer(key) {
  const draft = getDraft(key);
  const input = el("textarea", "chat-input");
  input.rows = 1;
  input.maxLength = 25000;
  input.setAttribute("aria-label", "对话消息");
  input.value = draft.text;
  const quotes = composerQuotes(draft, input, () => { draft.requestId = null; sync(); });
  const fileInput = el("input");
  fileInput.type = "file";
  fileInput.multiple = true;
  fileInput.hidden = true;
  const fileList = el("div", "composer-files");
  const error = el("p", "error");
  error.hidden = true;
  const clip = button(icon("attachment"), () => fileInput.click(), "icon-button");
  clip.title = "添加图片或文件";
  clip.setAttribute("aria-label", clip.title);
  const send = button("发送", null, "primary");
  send.type = "submit";
  const form = el("form", "chat-composer", quotes.shelf, fileList, input, fileInput, error,
    el("div", "composer-actions", clip, el("span", "composer-hint", "Shift + Enter 换行"), send));
  let task = null;
  let running = false;
  let submitting = false;
  let uploading = false;

  function sync() {
    if (input.isConnected && input.offsetHeight) {
      input.style.height = "auto";
      input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
    }
    input.readOnly = submitting;
    send.textContent = running ? "■ 停止" : "发送";
    send.disabled = submitting || (!running && (uploading || (key === "new" && draft.canSubmit === false) ||
      (!draft.text.trim() && !draft.quotes?.length && !draft.files.length)));
    clip.disabled = uploading || submitting;
    input.placeholder = task ? "继续对话…" : "输入你的第一条消息…";
    fileList.replaceChildren(...draft.files.map((item) => {
      const label = clean(item.file.name) || "附件";
      const remove = button("×", () => {
        draft.files = draft.files.filter((entry) => entry !== item);
        if (item.preview) URL.revokeObjectURL(item.preview);
        draft.requestId = null;
        sync();
      }, "icon-button");
      remove.disabled = submitting;
      remove.setAttribute("aria-label", `移除 ${label}`);
      if (item.preview) {
        const image = el("img");
        image.src = item.preview;
        image.alt = label;
        return el("div", "composer-file", image, remove);
      }
      return el("div", "composer-file", el("span", null, label), remove);
    }));
    fileList.hidden = !draft.files.length;
  }

  function addFiles(files) {
    if (submitting || uploading) return;
    message(error);
    for (const file of files) {
      if (draft.files.length >= 12) { message(error, "每轮最多发送 12 个附件"); break; }
      if (!file.size || file.size > 20 * 1024 * 1024) {
        message(error, `${clean(file.name)} 须大于 0 且不超过 20 MB`);
        continue;
      }
      draft.files.push({file, preview: file.type.startsWith("image/") ? URL.createObjectURL(file) : null, id: null});
    }
    draft.requestId = null;
    sync();
  }
  function encode(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error("无法读取所选附件"));
      reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
      reader.readAsDataURL(file);
    });
  }
  input.addEventListener("input", () => { draft.text = input.value; draft.requestId = null; sync(); });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key !== "Enter" || event.shiftKey || running) return;
    event.preventDefault();
    if (!send.disabled) form.requestSubmit(send);
  });
  input.addEventListener("paste", (event) => {
    const files = Array.from(event.clipboardData?.items || []).filter((item) => item.kind === "file" && item.type.startsWith("image/"))
      .map((item) => item.getAsFile()).filter(Boolean);
    if (files.length) { event.preventDefault(); addFiles(files); }
  });
  fileInput.addEventListener("change", () => { addFiles(Array.from(fileInput.files)); fileInput.value = ""; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submitting || send.disabled) return;
    const viewMatches = () => key === "new" ? draftMode : selected === key;
    submitting = true;
    message(error);
    sync();
    try {
      if (running) {
        await request(`/v2/tasks/${encodeURIComponent(key)}/stop`, {body: {
          round_no: json(task.routing_json, {}).round_no || 1
        }});
        if (viewMatches()) await loadDetail();
      } else {
        uploading = true;
        const text = quotedDraftText(draft);
        const files = [...draft.files];
        const requestId = draft.requestId ||= crypto.randomUUID();
        for (const item of files) {
          if (!item.id) item.id = (await request("/v2/attachments", {body: {
            name: item.file.name || "截图.png", data: await encode(item.file)
          }})).id;
        }
        const shared = {attachments: files.map((item) => item.id), owner: draft.owner, request_id: requestId};
        const next = key === "new" ? await request("/v2/tasks", {body: {
          ...shared, goal: text, workspace: draft.workspace, mode: draft.mode, role_configs: draft.roleOverrides?.()
        }}) : await request(`/v2/tasks/${encodeURIComponent(key)}/chat`, {body: {
          ...shared, owner: draft.owner === "auto" ? undefined : draft.owner, text
        }});
        for (const item of draft.files) if (item.preview) URL.revokeObjectURL(item.preview);
        draft.files = []; draft.text = ""; draft.quotes = []; draft.requestId = null; draft.owner = "auto";
        quotes.render();
        input.value = "";
        if (viewMatches()) {
          if (key === "new") {
            await openTask(next.id);
            composer?.input.focus();
          } else await loadDetail();
        }
      }
      refreshList();
    } catch (problem) { message(error, problem.message); }
    finally { submitting = false; uploading = false; sync(); }
  });
  return {key, form, input, update(latest) {
    task = latest;
    running = Boolean(task && runningStates.has(task.status) && !task.result_summary);
    sync();
  }};
}

function rolePicker(catalog, value, {onChange = () => {}, agents = backgroundAgents, followClient = false,
  optionalAgent = false} = {}) {
  const choices = optionalAgent ? {"": "未配置", ...agents} : agents;
  const agent = select(choices, value?.agent || (optionalAgent ? "" : Object.keys(agents)[0]));
  const model = select({}, "");
  const effort = select({}, "");
  let fast = false;
  const priority = toggleSwitch("快速模式", fast, (enabled) => { fast = enabled; onChange("fast_mode"); });
  agent.setAttribute("aria-label", "Agent");
  model.setAttribute("aria-label", "本机模型");
  effort.setAttribute("aria-label", "思考档位");

  function fill(control, entries, preferred) {
    control.replaceChildren(...entries.map(([id, label]) => {
      const option = el("option", null, label);
      option.value = id;
      return option;
    }));
    control.value = entries.some(([id]) => id === preferred) ? preferred : (entries[0]?.[0] || "");
    control.disabled = entries.length === 0 || entries.every(([id]) => !id);
  }

  function setEffort(requested) {
    const local = catalog[agent.value] || {};
    const selected = local.models?.find((item) => item.id === model.value);
    const levels = [...new Set([...(selected?.efforts || []), ...(requested ? [requested] : [])])];
    const fallback = model.value === local.default_model ? local.default_effort : null;
    const wanted = [requested, fallback, selected?.default_effort].find((level) => levels.includes(level));
    fill(effort, [...levels.map((level) => [level, level]), ["", "跟随客户端"]],
      requested === null || (followClient && !requested) ? "" : wanted);
  }

  function setAgent(requested = {}) {
    const local = catalog[agent.value] || {};
    const entries = (local.models || []).map((item) => [item.id, item.label || modelLabel(item) || item.id]);
    if (agent.value && (followClient || (agent.value === "dsh" && !entries.length)) &&
        !entries.some(([id]) => id === "follow_client")) entries.unshift(["follow_client", "跟随客户端"]);
    if (requested.model && !entries.some(([id]) => id === requested.model)) {
      entries.unshift([requested.model, `${modelLabel({id: requested.model}) || requested.model}（当前配置）`]);
    }
    const preferred = requested.model || (followClient ? "follow_client" : local.default_model);
    fill(model, entries.length ? entries : [["", agent.value ? "本机无可用模型" : "—"]], preferred);
    model.title = model.value;
    setEffort(requested.effort);
    const supportsFast = agentSupports(agent.value, "fast_mode", catalog);
    fast = supportsFast && (requested.fast_mode ?? (!followClient && Boolean(local.fast_mode)));
    priority.control.setAttribute("aria-checked", String(fast));
    priority.row.hidden = !supportsFast;
  }

  let loadingAgent = false;
  async function finishCatalog() {
    if (agent.value !== "antigravity" || !catalog.antigravity?.available || loadingAgent) return;
    loadingAgent = true;
    try {
      const fresh = await refreshAgyCatalog();
      if (!fresh || !agent.isConnected || agent.value !== "antigravity") return;
      catalog.antigravity = fresh;
      setAgent({model: model.value, effort: effort.value || null, fast_mode: false});
    } catch (error) { if (agent.isConnected) notice(error.message); }
    finally { loadingAgent = false; }
  }
  agent.addEventListener("change", () => { setAgent(); onChange("agent"); finishCatalog(); });
  model.addEventListener("pointerdown", finishCatalog);
  model.addEventListener("keydown", (event) => {
    if (["Enter", " ", "ArrowDown", "ArrowUp"].includes(event.key)) finishCatalog();
  });
  model.addEventListener("change", () => { model.title = model.value; setEffort(); onChange("model"); });
  effort.addEventListener("change", () => onChange("effort"));
  setAgent(value || {});
  return {
    agent: () => agent.value,
    element: el("div", "role-picker", el("label", null, "Agent", agent),
      el("label", null, "本机模型", model), el("label", null, "思考档位", effort), priority.row),
    value() {
      if (!agent.value && optionalAgent) return null;
      if (!model.value) throw new Error("请在本机配置可用模型");
      return {agent: agent.value, model: model.value, effort: effort.value || null,
        fast_mode: fast};
    }
  };
}

async function openNewChat() {
  selected = null;
  currentTask = null;
  const serial = ++detailRequest;
  draftMode = true;
  const draft = getDraft("new");
  draft.roleOverrides = null;
  clearImages();
  renderList();
  detail.classList.add("is-open");
  const head = el("header", "chat-head", button("‹ 返回任务", closeDetail, "text-button detail-close"),
    el("h2", "detail-title", "新建任务"));
  detail.replaceChildren(head, el("p", "muted", "正在读取工作区模型…"));
  try {
    const settings = await request("/v2/settings?health=0");
    if (serial !== detailRequest || !draftMode) return;
    const workspaces = Object.fromEntries(workspaceEntries().map((item) => [item.id, item.name]));
    if (!Object.keys(workspaces).length) {
      detail.replaceChildren(head, workspaceGuide());
      return;
    }
    const area = select(workspaces, Object.hasOwn(workspaces, draft.workspace) ? draft.workspace : Object.keys(workspaces)[0]);
    area.setAttribute("aria-label", "工作区");
    const available = Object.fromEntries(Object.entries(directAgents).filter(([id]) =>
      settings.models?.[id]?.available === true && agentSupports(id, "background_owner", settings.models)));
    const editors = el("div", "new-task-roles");
    const invalidate = () => { draft.requestId = null; };
    function sync() {
      if (draft.workspace !== area.value) { draft.owner = "auto"; draft.newRoles = null; }
      draft.workspace = area.value;
      draft.mode = "direct";
      if (!Object.hasOwn(available, draft.owner)) draft.owner = "auto";
      draft.canSubmit = Object.keys(available).length > 0;
      const configured = settings.default_owners?.[area.value];
      const inherited = configured ? `使用工作区设置 · ${backgroundAgents[configured] || configured}` : "使用工作区设置";
      const selectedOwner = select({auto: inherited, ...available}, draft.owner);
      selectedOwner.setAttribute("aria-label", "任务主 Agent");
      selectedOwner.disabled = !draft.canSubmit;
      selectedOwner.addEventListener("change", () => {
        draft.owner = selectedOwner.value; draft.newRoles = null; invalidate(); sync();
      });
      draft.roleOverrides = null;
      const controls = [el("label", null, "主 Agent", selectedOwner)];
      if (!draft.canSubmit) controls.push(el("p", "muted", "未检测到可接单的本机 Agent。"));
      if (draft.owner !== "auto") {
        const primary = draft.newRoles?.owner || {agent: draft.owner};
        const picker = rolePicker(settings.models, primary, {
          agents: {[draft.owner]: available[draft.owner]}, followClient: true, onChange: invalidate
        });
        picker.element.children[0].hidden = true;
        controls.push(fold("本次模型设置", picker.element));
        draft.roleOverrides = () => (draft.newRoles = {owner: picker.value()});
      }
      replace(editors, ...controls);
      if (composer?.key === "new") composer.update(null);
    }
    area.addEventListener("change", () => { invalidate(); sync(); });
    sync();
    composer = createComposer("new");
    detail.replaceChildren(head, el("div", "new-task-fields", el("label", null, "工作区", area), editors),
      el("div", "chat-empty"), composer.form);
    composer.update(null);
    composer.input.focus();
  } catch (error) {
    if (serial === detailRequest) detail.replaceChildren(head, el("p", "error", error.message));
  }
}

function renderDetail(task) {
  const origin = task.nodes.findLast((node) => node.actor === task.owner && !node.parent_node_id &&
    node.role !== "independent_plan" && node.session_id);
  const draft = getDraft(task.id);
  const transferable = !task.legacy_readonly && task.transfer_owners.length > 0;
  let agent = ownerBadge(task.owner);
  if (transferable) {
    const choices = Object.fromEntries([task.owner, ...task.transfer_owners].map((owner) => [owner, owners[owner]]));
    agent = select(choices, draft.owner === "auto" ? task.owner : draft.owner);
    agent.setAttribute("aria-label", "选择下一轮主 Agent");
    agent.title = "选择下一轮主 Agent";
    agent.addEventListener("change", () => { draft.owner = agent.value; draft.requestId = null; });
  }
  const head = el("header", "chat-head", button("‹ 返回任务", closeDetail, "text-button detail-close"),
    el("div", "chat-title-row", el("h2", "detail-title", clean(task.title)), el("div", "chat-links",
      origin?.session_id && Object.hasOwn(directAgents, origin.tool) &&
        !["running", "starting", "queued"].includes(origin.status) &&
        (origin.tool !== "dsh" || origin.session_jump?.can_open_origin) ?
        button("打开原会话 ↗", async () => {
          if (await loadDirectThread(origin.tool, origin.session_id, true)) return;
          if (origin.session_jump?.can_open_origin) {
            try { await request("/v2/sessions/open", {body: {node_id: origin.id, mode: "origin"}}); }
            catch (error) { notice(error.message); }
          }
        }) : originLink(origin),
      button("ⓘ 运行信息", () => runtimeDrawer(task)))),
    el("div", "chat-selectors",
      task.entry_type === "feishu" ? el("span", "scope-tag", clean(json(task.routing_json, {}).origin_channel_name) || "飞书单聊") : null,
      el("span", "scope-tag", workspaceName(task.workspace)), agent,
      task.legacy_readonly ? el("span", "status-tag status-paused", "已归档 · 只读") : null));
  const currentBody = detail.querySelector(".detail-tab-body");
  const stickyBottom = !currentBody || currentBody.scrollHeight - currentBody.scrollTop - currentBody.clientHeight < 65;
  const scroll = currentBody?.scrollTop || 0;
  const body = currentBody || el("div", "detail-tab-body");
  body.id = "task-tab-content";
  body.setAttribute("role", "tabpanel");
  const nav = detail.querySelector(".detail-tabs") || el("div", "detail-tabs");
  nav.setAttribute("role", "tablist");
  const labels = {flow: `节点流程 (${visibleNodes(task).length})`, chat: "结论与记录"};
  const changeView = (mode) => {
    detailTab = mode;
    for (const tab of nav.children) {
      const active = tab.dataset.tab === mode;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active) body.setAttribute("aria-labelledby", tab.id);
    }
    body.replaceChildren(mode === "chat" ? chatBody(task) : nodeSection(task));
    if (composer) composer.form.hidden = mode !== "chat";
  };
  const oldNav = nav.children.length;
  if (!oldNav) {
    for (const mode of Object.keys(labels)) {
      const tab = button(labels[mode], null, "detail-tab");
      tab.dataset.tab = mode;
      tab.id = `task-tab-${mode}`;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", body.id);
      nav.append(tab);
    }
  }
  for (const tab of nav.children) {
    tab.textContent = labels[tab.dataset.tab];
    tab.onclick = () => {
      changeView(tab.dataset.tab);
      body.scrollTop = detailTab === "chat" ? body.scrollHeight : 0;
    };
  }
  nav.onkeydown = (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "Home" ? nav.firstElementChild : event.key === "End" ? nav.lastElementChild :
      Array.from(nav.children).find((tab) => tab.dataset.tab !== detailTab);
    next.click();
    next.focus();
  };
  if (!currentBody) {
    detail.replaceChildren(head, el("div", "detail-tab-strip", nav), body);
    if (managedChat(task)) {
      composer = createComposer(task.id);
      detail.append(composer.form);
    }
  } else {
    detail.querySelector(".chat-head").replaceWith(head);
  }
  composer?.update(task);
  changeView(detailTab);
  body.scrollTop = stickyBottom && detailTab === "chat" ? body.scrollHeight : scroll;
}

async function connectEvents() {
  let delay = 700;
  let directCursor = 0;
  while (!renewing) {
    let completed = false;
    try {
      const response = await fetch(`/api/v2/stream?direct_after=${directCursor}&finish_on_done=1`, {
        headers: {Authorization: `Bearer ${token}`}, cache: "no-store", credentials: "omit"
      });
      if (response.status === 401) { await refreshList(); return; }
      if (!response.ok || !response.body) throw new Error("实时事件连接暂不可用");
      delay = 700;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let pending = "";
      try {
        while (true) {
          const {done, value} = await reader.read();
          if (done) break;
          pending += decoder.decode(value, {stream: true}).replace(/\r/g, "");
          let split;
          while ((split = pending.indexOf("\n\n")) >= 0) {
            const item = pending.slice(0, split);
            pending = pending.slice(split + 2);
            const lines = item.split("\n");
            if (lines.includes("event: change")) refreshList();
            if (lines.includes("event: direct") || lines.includes("event: file_updated")) {
              const event = json(lines.find((line) => line.startsWith("data: "))?.slice(6));
              if (event) {
                directCursor = event.cursor;
                if (event.kind === "done") completed = true;
                window.directLibrary?.onEvent(event);
                if (event.kind === "file_updated") documents.refreshActive(event.path);
                else directEvent(event);
              }
            }
          }
        }
      } finally { reader.releaseLock(); }
      if (completed) continue;
    } catch {}
    await new Promise((resolve) => setTimeout(resolve, delay));
    delay = Math.min(15000, delay * 2);
  }
}

function transcriptText(raw) {
  const extract = (value) => typeof value === "string" ? value : Array.isArray(value) ? value.map(extract).filter(Boolean).join("\n") :
    value?.text || value?.message || value?.content ? extract(value.text || value.message || value.content) : "";
  const lines = clean(raw).split("\n").filter(Boolean);
  const parsed = lines.map((line) => {
    const event = json(line);
    if (!event) return line.startsWith("{") ? "" : line;
    const payload = event.payload || event.item || event.message || event;
    const role = payload.role || event.type;
    if (["developer", "system", "session_meta", "turn_context", "tool", "tool_result"].includes(role)) return "";
    const summary = clean(extract(payload));
    return summary && typeof summary === "string" ? `${role ? `${role} · ` : ""}${summary}` : "";
  }).filter(Boolean);
  return parsed.slice(-35).join("\n\n");
}

async function openRecord(node) {
  const dialog = byId("record-dialog");
  const body = byId("record-body");
  body.replaceChildren(el("p", "muted", "正在读取本机执行记录…"));
  dialog.showModal();
  const serial = ++recordRequest;
  try {
    const record = await request(`/v2/sessions/${encodeURIComponent(node.id)}/transcript`);
    if (!dialog.open || serial !== recordRequest) return;
    const eventList = el("ul", null, ...record.events.map((event) =>
      el("li", null, el("span", "muted", `${clockTime(event.at)} · `), event.summary)));
    const text = transcriptText(record.text);
    const revealError = el("p", "error");
    revealError.hidden = true;
    replace(body,
      el("h3", null, node.title),
      record.can_reveal ? button("在 Finder 显示原记录文件", async () => {
        try { await request("/v2/sessions/open", {body: {node_id: node.id, mode: "finder"}}); }
        catch (error) { message(revealError, error.message); }
      }) : el("p", "muted", "本机只有节点上报记录"),
      revealError,
      record.summary ? el("p", "pre-line", record.summary) : null,
      record.events.length ? el("div", "stack", el("h3", null, "最近事件"), eventList) : null,
      text ? el("div", "stack", el("h3", null, "最近对话与日志"), el("pre", null, text)) : null);
  } catch (error) {
    if (dialog.open && serial === recordRequest) body.replaceChildren(el("p", "error", error.message));
  }
}

function toolHealthFacts(health, models) {
  const channels = health.channels.length ? health.channels.map((channel) => [
    `飞书助理 · ${clean(channel.display_name || channel.name) || channel.account || "通讯通道"}`,
    [channel.connected ? "长连接已连接" : channel.status === "idle" ? "尚未连接" :
      channel.status === "configuration_error" ? "请核对通道配置" : "正在建立连接",
    channel.dry_run_outbox ? "模拟发件" : "", channel.last_error].filter(Boolean).join(" · ")
  ]) : [["飞书助理", "未配置长连接"]];
  return facts([
      ["Codex", health.codex.version ? `${health.codex.version} · ${health.codex.login_confirmed ? "已登录" : "CLI 未确认登录"}` : "未找到可运行的 Codex"],
      ["Claude Code", health.claude_code.version ? `${health.claude_code.version} · ${health.claude_code.login_confirmed ? "已登录" :
        health.claude_code.gateway_configured ? "已配置客户端网关" : "CLI 未确认登录"}` : "未找到可运行的 Claude Code"],
      ["DeepSeek Harness", models?.dsh?.available ? "已找到本机 DSH CLI" : "未找到可运行的 DSH"],
      ["Antigravity Hook", health.antigravity.hook_configured ? "已配置上报 Hook" : "未找到完整的上报 Hook"],
      ...channels, ["OneSteep 后台服务", health.launch_agent.running ? "正在运行" :
        health.launch_agent.registered ? "已注册，当前未运行" : "未注册，当前通过本机进程提供服务"],
      ["任务派发", health.dispatching ? "本机可以派发任务" : "本机当前不会派发任务"]
    ]);
}

function renderSettings(data, initialTab = "roles") {
  const root = byId("settings-body");
  const entries = data.workspaces || workspaceState?.workspaces || [];
  const roles = buildRoleLibrary({request, models: data.models || {}});
  const channelSettings = typeof renderFeishuChannels === "function" ?
    renderFeishuChannels({workspaces: entries, manage: openWorkspaceManager}) : el("div");
  const healthHost = el("div", "stack");
  async function loadHealth() {
    healthHost.replaceChildren(el("p", "muted", "正在检查本机工具…"));
    try {
      const health = await request("/v2/health");
      healthHost.replaceChildren(toolHealthFacts(health, data.models));
    } catch (error) {
      healthHost.replaceChildren(el("p", "error", error.message), button("重试", loadHealth));
    }
  }
  if (data.health) healthHost.append(toolHealthFacts(data.health, data.models));
  const storageHost = el("div", "stack");
  const syncHost = el("div", "stack");
  const tabs = [
    ["roles", "角色", "collaboration", roles],
    ["routing", "通讯通道", "routing", channelSettings],
    ["health", "工具与后台服务", "health", section("工具与后台服务", healthHost)],
    ["storage", "存储管理", "usage", section("存储管理", storageHost)],
    ["sync-directory", "同步目录", "folder", section("同步目录", syncHost)]
  ];
  const nav = el("div", "settings-nav");
  nav.setAttribute("role", "tablist");
  nav.setAttribute("aria-label", "设置分类");
  const pane = el("div", "settings-pane");

  function selectTab(selected) {
    for (const [key, {trigger, panel}] of Object.entries(items)) {
      const active = key === selected;
      trigger.setAttribute("aria-selected", String(active));
      trigger.tabIndex = active ? 0 : -1;
      panel.hidden = !active;
    }
    pane.scrollTop = 0;
    if (selected === "routing") channelSettings.open?.();
    if (selected === "health" && !healthHost.children.length) loadHealth();
    if (selected === "storage" && !storageHost.children.length) openStorage(storageHost);
    if (selected === "sync-directory" && !syncHost.children.length) openSyncDirectory(syncHost);
  }

  const items = Object.fromEntries(tabs.map(([key, label, glyph, content], index) => {
    const trigger = button("", () => selectTab(key), "settings-nav-item");
    trigger.id = `settings-tab-${key}`;
    trigger.setAttribute("role", "tab");
    trigger.setAttribute("aria-controls", `settings-panel-${key}`);
    trigger.replaceChildren(icon(glyph), el("span", null, label));
    trigger.addEventListener("keydown", (event) => {
      const last = tabs.length - 1;
      const offsets = {ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1};
      if (!(event.key in offsets) && event.key !== "Home" && event.key !== "End") return;
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? last :
        (index + offsets[event.key] + tabs.length) % tabs.length;
      const [selected] = tabs[next];
      items[selected].trigger.focus();
      selectTab(selected);
    });
    const panel = el("div", "settings-tab-panel", content);
    panel.id = `settings-panel-${key}`;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", trigger.id);
    if (key === "health" || key === "storage") panel.tabIndex = 0;
    if (key === "routing") panel.updateWorkspaces = channelSettings.updateWorkspaces;
    nav.append(trigger);
    pane.append(panel);
    return [key, {trigger, panel}];
  }));
  selectTab(initialTab);
  root.replaceChildren(nav, pane);
}

async function loadSettings(initialTab = "roles") {
  const root = byId("settings-body");
  root.replaceChildren(el("p", "muted", "正在读取设置…"));
  const before = workspaceState;
  try {
    const [models, registry] = await Promise.all([readCatalog(), request("/v2/workspaces").catch(() => null)]);
    const workspaces = (workspaceState !== before && workspaceState ? workspaceState : registry)?.workspaces;
    renderSettings({models, workspaces: workspaces || before?.workspaces || []}, initialTab);
  }
  catch (error) { root.replaceChildren(el("p", "error", error.message), button("重试", () => loadSettings(initialTab))); }
}

function bytes(value) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let amount = Number(value) || 0;
  let index = 0;
  while (amount >= 1024 && index < units.length - 1) { amount /= 1024; index++; }
  return `${amount.toLocaleString("zh-CN", {maximumFractionDigits: 1})} ${units[index]}`;
}

async function openSyncDirectory(host) {
  host.replaceChildren(el("p", "muted", "正在读取同步目录…"));
  try {
    const data = await request("/v2/sync-directory");
    const field = el("input");
    field.placeholder = "/path/to/sync";
    field.value = data.path ?? "";
    const status = el("p");
    status.setAttribute("role", "status");
    const form = el("form", "stack", el("label", null, "同步目录路径", field),
      el("p", "muted", "填写绝对路径。留空后仅使用本机数据。"), status);
    const save = button("保存同步目录", null, "primary");
    save.type = "submit";
    form.append(el("div", "buttons", save));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      save.disabled = true;
      status.textContent = "";
      status.className = "";
      try {
        const result = await request("/v2/sync-directory", {body: {path: field.value.trim() || null}});
        field.value = result.path ?? "";
        status.textContent = "已保存。重启 OneSteep 后台服务后生效。";
      } catch (error) {
        status.className = "error";
        status.textContent = error.message;
      } finally {
        save.disabled = false;
      }
    });
    host.replaceChildren(form);
  } catch (error) {
    host.replaceChildren(el("p", "error", error.message), button("重试", () => openSyncDirectory(host)));
  }
}

async function openStorage(body) {
  body.replaceChildren(el("p", "muted", "正在读取本机存储用量…"));
  try {
    const data = await request("/storage");
    const error = el("p", "error");
    error.hidden = true;
    const confirmation = el("div", "card stack", el("p", null, `清理 ${data.candidates.length} 条过期运行日志？`));
    confirmation.hidden = true;
    const cleanup = button("清理过期本机日志", () => {
      confirmation.hidden = false;
      confirmCleanup.focus();
    });
    const confirmCleanup = button("确认清理", async () => {
      confirmCleanup.disabled = true;
      try { await request("/storage/cleanup", {body: {days: data.days}}); await openStorage(body); }
      catch (problem) { message(error, problem.message); confirmCleanup.disabled = false; }
    });
    confirmation.append(el("div", "buttons", button("取消", () => {
      confirmation.hidden = true;
      cleanup.focus();
    }), confirmCleanup));
    cleanup.disabled = !data.candidates.length;
    body.replaceChildren(facts([["程序与回滚备份", bytes(data.program_bytes)], ["任务记录与运行文件", bytes(data.task_bytes)],
      ["数据库写入日志", bytes(data.database_journal_bytes)], ["其他本机文件", bytes(data.other_bytes)],
      ["可回收日志", `${data.candidates.length} 条 · ${bytes(data.reclaimable_bytes)}`]]),
    el("div", "buttons", button("刷新用量", () => openStorage(body)), cleanup), confirmation, error);
  } catch (error) { body.replaceChildren(el("p", "error", error.message), button("重试", () => openStorage(body))); }
}

const direct = {
  active: true, view: null, popover: null, mention: null, views: new Map(), runs: new Map(), early: new Map(),
  catalog: null, catalogRequest: null, agyCatalogRequest: null, agyRevision: 0, agyCheckedAt: 0,
  threads: [], workspace: "all", threadRequest: null,
  threadRevision: null, agentFilter: "all", viewVersion: 0, submitting: 0, followBottom: true
};

function directDraftBinding(workspace) {
  return workspaceState?.draft_bindings?.[workspace] || workspaceEntry(workspace)?.path;
}

function hasDirectDraftContent(view) {
  return Boolean(view.text.trim() || view.quotes?.length || view.materials?.length ||
    view.paths?.length || view.files?.length || view.pending?.length);
}

const directDrafts = (() => {
  let database;
  let shelf;
  let updates;
  let refreshVersion = 0;
  let didWarn = false;
  const rows = new Map();
  const imageBytes = new WeakMap();

  function summary(row) {
    const excerpt = row.text.trim() || row.materials?.[0]?.text.trim() || row.paths[0]?.name || row.files[0]?.name ||
      (row.pending?.length ? `待发送 ${row.pending.length} 条` : "引用草稿");
    return {id:row.id, workspace:row.workspace, binding:row.binding, threadId:row.threadId, title:row.title,
      updated:row.updated, revision:row.revision, excerpt:excerpt.slice(0, 180)};
  }

  function available(row) {
    const workspace = canonicalWorkspaceID(row.workspace);
    return Boolean(workspaceEntry(workspace) && (!row.binding || row.binding === directDraftBinding(workspace)));
  }

  function existingStore(name) {
    return new Promise(resolve => {
      const open = indexedDB.open(name);
      open.onupgradeneeded = () => open.transaction.abort();
      open.onsuccess = () => {
        open.result.close();
        resolve(name);
      };
      open.onerror = () => resolve(null);
    });
  }

  function store() {
    const current = "steep-direct-drafts";
    const legacy = workspaceState?.legacy_draft_storage;
    return database ||= (async () => {
      const name = legacy ? (await existingStore(current) || await existingStore(legacy) || current) : current;
      return new Promise((resolve, reject) => {
        const open = indexedDB.open(name, 2);
        open.onupgradeneeded = event => {
          if (!event.oldVersion) open.result.createObjectStore("drafts", {keyPath:"id"});
          const index = open.result.createObjectStore("summaries", {keyPath:"id"});
          if (event.oldVersion) {
            const entries = open.transaction.objectStore("drafts").openCursor();
            entries.onsuccess = () => {
              const cursor = entries.result;
              if (!cursor) return;
              index.put(summary(cursor.value));
              cursor.continue();
            };
          }
        };
        open.onsuccess = () => resolve(open.result);
        open.onerror = () => reject(open.error);
      });
    })();
  }

  async function transact(mode, action, name = "drafts") {
    const db = await store();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(mode === "readwrite" ? ["drafts", "summaries"] : name, mode);
      const result = action(tx.objectStore(name), mode === "readwrite" ? tx.objectStore("summaries") : null);
      tx.oncomplete = () => resolve(result.result);
      tx.onabort = () => reject(tx.error);
    });
  }

  function render() {
    if (!shelf) return;
    const entries = [...rows.values()].filter(row => !workspaceState || available(row))
      .sort((a, b) => b.updated - a.updated);
    if (!entries.length) { shelf.remove(); return; }
    if (!shelf.isConnected) byId("thread-list").before(shelf);
    shelf.querySelector(".direct-draft-count").textContent = `草稿 ${entries.length}`;
    replace(shelf.querySelector(".direct-draft-list"), ...entries.map(row => {
      const text = row.excerpt;
      const raw = row.title || text;
      const item = button("", () => void restore(row.id), "thread-row direct-draft-row");
      const detail = row.threadId ? text.slice(0, 120) : workspaceName(canonicalWorkspaceID(row.workspace)) || "新对话";
      item.title = [raw.slice(0, 180), detail].join("\n");
      item.append(el("strong", null, raw.slice(0, 180)), el("small", "direct-draft-detail", detail));
      return item;
    }));
  }

  async function refresh() {
    const version = ++refreshVersion;
    try {
      const saved = await transact("readonly", state => state.getAll(), "summaries");
      if (version !== refreshVersion) return;
      rows.clear();
      for (const row of saved) rows.set(row.id, row);
      render();
    } catch {}
  }

  function content(draft) {
    const files = draft.files.map(item => ({file:item.file, name:item.file.name, type:item.file.type,
      modified:item.file.lastModified, key:item.draftFileKey ||= crypto.randomUUID()}));
    const paths = draft.paths.map(({path, kind, name, projectWorkspace, projectIdentity, workflowWorkspace}) =>
      ({path, kind, name, projectWorkspace, projectIdentity, workflowWorkspace}));
    return {text:draft.text, selection:draft.selection, quotes:draft.quotes || [], materials:draft.materials || [],
      paths, files, collaborationSelections:draft.collaborationSelections || []};
  }

  function draftSignature(draft) {
    return JSON.stringify(draft, (key, value) => {
      if (key === "file" || key === "data") return undefined;
      if (!value || typeof value !== "object" || Array.isArray(value)) return value;
      return Object.fromEntries(Object.keys(value).sort().map(field => [field,value[field]]));
    });
  }

  async function encodeFiles(files) {
    return Promise.all(files.map(async ({file, ...fields}) => {
      if (!imageBytes.has(file)) imageBytes.set(file, file.arrayBuffer());
      return {...fields, data: await imageBytes.get(file)};
    }));
  }

  function persist(view) {
    if (!shelf || !view.workspace) return;
    const value = content(view);
    const pending = (view.pending || []).map(item => ({id:item.id, ...content(item), workspace:item.workspace,
      workspaceBinding:item.workspaceBinding || view.workspaceBinding,
      threadId:item.threadId || view.thread?.id, origin:item.origin, permissionMode:item.permissionMode,
      permissionSelectionVersion:item.permissionSelectionVersion,
      delivery:view.sendingQueueId === item.id ? "in_flight" : item.delivery}));
    const hasContent = hasDirectDraftContent(view);
    if (!hasContent && !view.draftId) return;
    const id = view.draftId ||= crypto.randomUUID();
    const draft = hasContent ? {id, workspace:view.workspace, binding:view.workspaceBinding ?? directDraftBinding(view.workspace),
      threadId:view.thread?.id, title:view.thread?.title, origin:Boolean(view.origin), ...value, pending} : null;
    const signature = draftSignature(draft);
    if (signature === view.draftSignature) return;
    view.draftSignature = signature;
    // 二进制仅由浏览器读取一次，跨窗口以普通字节保存，不依赖临时 Blob 的文件映射。
    async function encodeDraft() {
      if (!draft) return null;
      const {files, pending, ...body} = draft;
      const snapshot = structuredClone(body);
      const pendingSnapshots = pending.map(({files, ...item}) => {
        const copy = structuredClone(item);
        return encodeFiles(files).then(images => ({...copy, files:images}));
      });
      return Promise.all([encodeFiles(files), Promise.all(pendingSnapshots)]).then(([images, staged]) =>
        ({...snapshot, files:images, pending:staged, updated:Date.now()}));
    }
    const stored = Promise.resolve(encodeDraft()).then(value => ({value}), error => ({error}));
    view.draftWrite = (view.draftWrite || Promise.resolve()).then(async () => {
      if (view.draftSignature !== signature) return;
      const {value:record, error} = await stored;
      if (error) throw error;
      const expected = view.draftRevision;
      const key = view.draftId || id;
      const result = await transact("readwrite", (state, index) => {
        const output = {};
        const previous = index.get(key);
        previous.onsuccess = () => {
          const changedElsewhere = expected && previous.result?.revision !== expected;
          if (!record) {
            if (!changedElsewhere) { state.delete(key); index.delete(key); }
            return;
          }
          const next = {...record, id: changedElsewhere ? crypto.randomUUID() : key, revision: crypto.randomUUID()};
          output.result = next;
          state.put(next);
          index.put(summary(next));
        };
        return output;
      });
      if (result) {
        if (view.draftSignature === signature) view.draftSignature = draftSignature({...draft, id:result.id});
        view.draftId = result.id;
        view.draftRevision = result.revision;
      } else { view.draftId = null; view.draftRevision = null; }
      updates?.postMessage("changed");
      void refresh();
    }).catch(problem => {
      if (view.draftSignature === signature) view.draftSignature = undefined;
      console.warn("草稿未写入本机存储", problem?.name || "Error", problem?.message || "");
      if (!didWarn) { didWarn = true; notice("无法保存草稿，关窗前请复制未发送内容"); }
    });
  }

  function restoreContent(draft) {
    const {files, paths, ...value} = draft;
    const restored = structuredClone(value);
    restored.paths = paths.map(item => ({...item,
      projectWorkspace: canonicalWorkspaceID(item.projectWorkspace),
      workflowWorkspace: canonicalWorkspaceID(item.workflowWorkspace), checking: true}));
    restored.files = files.map(item => {
      const file = item.file instanceof File ? item.file : new File([item.data || item.file], item.name,
        {type:item.type || item.file?.type, lastModified:item.modified});
      if (item.data) imageBytes.set(file, Promise.resolve(item.data));
      return {file, draftFileKey: item.key, preview: URL.createObjectURL(file)};
    });
    return restored;
  }

  function apply(view, draft) {
    view.draftId = draft.id;
    view.draftRevision = draft.revision;
    const {id, workspace, binding, threadId, title, origin, updated, revision, pending, ...payload} = draft;
    view.workspaceBinding = binding || directDraftBinding(workspace);
    view.workspaceChosen = true;
    view.draftSignature = draftSignature({id, workspace, binding, threadId, title, origin, ...payload, pending});
    Object.assign(view, restoreContent(payload));
    view.pending = (pending || []).map(item => ({...restoreContent(item), grantScope:view.grantScope, restored:true,
      delivery:["pending", "in_flight"].includes(item.delivery) ? "uncertain" : item.delivery}));
    if (view.pending.length) view.queuePaused = true;
  }

  async function checkPaths(view, draft = view) {
    if (draft === view) void Promise.all(view.pending.map(item => checkPaths(view, item)));
    const paths = draft.paths.filter(item => item.checking);
    if (!paths.length) return;
    let errors;
    try {
      const response = await request("/v2/direct/check-paths", {body: {
        paths: paths.map(directContextPathPayload)
      }, scope: view.grantScope});
      if (!Array.isArray(response?.errors) || response.errors.length !== paths.length) throw Error();
      errors = response.errors;
    } catch { errors = paths.map(() => "无法核对此路径，请重新添加"); }
    await Promise.all(paths.map(async (item, index) => {
      item.unavailable = errors[index];
      if (!item.unavailable && item.kind === "file" && /\.(png|jpe?g|gif|webp|avif)$/i.test(item.name)) {
        try {
          item.preview = (await request(`/v2/files/image?${new URLSearchParams({path: item.path})}`,
            {scope: view.grantScope})).data;
        } catch (error) { item.unavailable = error.message; }
      }
      item.checking = false;
    }));
    view.sync?.();
  }

  async function restore(id) {
    let draft;
    try { draft = await transact("readonly", state => state.get(id)); }
    catch { notice("无法读取草稿，请重新打开窗口后重试"); return; }
    if (!draft) { void refresh(); return; }
    if (!available(draft)) {
      notice("原工作区当前未绑定或目录已更换，无法恢复这条草稿。");
      return;
    }
    draft.workspace = canonicalWorkspaceID(draft.workspace);
    if (direct.view?.draftId === draft.id) {
      document.querySelector(".dsh-composer-input")?.focus();
      return;
    }
    if (draft.threadId) {
      if (!await loadDirectThread(draft.selection.agent, draft.threadId, draft.origin, draft)) return;
    } else {
      const view = emptyDirectView(draft.workspace);
      apply(view, draft);
      rememberDirectWorkspace(view);
      showDirectDraft(view);
      void checkPaths(view);
    }
    document.querySelector(".dsh-composer-input")?.focus();
  }

  function bind() {
    if (typeof indexedDB === "undefined") return;
    const list = byId("thread-list");
    if (!list) return;
    const chevron = icon("chevron");
    chevron.classList.add("direct-session-project-chevron");
    shelf = el("details", "direct-drafts", el("summary", "direct-draft-title", chevron,
      el("span", "direct-draft-count")), el("div", "direct-draft-list"));
    shelf.id = "direct-drafts";
    if (typeof BroadcastChannel !== "undefined") {
      updates = new BroadcastChannel("steep-direct-drafts");
      updates.onmessage = () => void refresh();
    }
    window.addEventListener("focus", () => { if (workspaceState) void refresh(); });
    if (workspaceState) void refresh();
  }

  return {bind, persist, apply, checkPaths, render, refresh};
})();

function bindDirectScroll() {
  const scroll = byId("direct-scroll");
  let previousTop = scroll.scrollTop;
  let previousHeight = scroll.scrollHeight;
  let previousViewport = scroll.clientHeight;
  function snapshot() {
    previousTop = scroll.scrollTop;
    previousHeight = scroll.scrollHeight;
    previousViewport = scroll.clientHeight;
  }
  scroll.addEventListener("wheel", event => {
    if (event.deltaY < 0) direct.followBottom = false;
  }, {passive:true});
  scroll.addEventListener("keydown", event => {
    if (["ArrowUp", "PageUp", "Home"].includes(event.key)) direct.followBottom = false;
  });
  scroll.addEventListener("scroll", () => {
    const nearEnd = scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop < 4;
    const sameGeometry = previousHeight === scroll.scrollHeight && previousViewport === scroll.clientHeight;
    if (!window.directReading?.isFinding()) {
      if (nearEnd) direct.followBottom = true;
      else if (sameGeometry && scroll.scrollTop < previousTop - 1) direct.followBottom = false;
    }
    snapshot();
  }, {passive:true});
  const resize = new ResizeObserver(() => {
    if (direct.active && direct.followBottom && !selectedHistoryText()) {
      scroll.scrollTop = scroll.scrollHeight;
      window.directReading?.updateLatest?.();
    }
    snapshot();
  });
  resize.observe(byId("direct-turns"));
  resize.observe(scroll);
}

function followDirectBottom(view) {
  if (direct.view !== view) return;
  direct.followBottom = true;
  const scroller = byId("direct-scroll");
  const pin = () => {
    if (direct.view !== view || !direct.followBottom) return;
    scroller.scrollTop = scroller.scrollHeight;
    window.directReading?.updateLatest?.();
  };
  pin();
  window.requestAnimationFrame?.(pin);
}

let historyWatch = null;

function stopDirectHistoryWatch() {
  if (!historyWatch) return;
  historyWatch.controller.abort();
  clearTimeout(historyWatch.timer);
  historyWatch = null;
}

function selectedHistoryText() {
  const s = window.getSelection();
  const feed = byId("direct-turns");
  return !s.isCollapsed && (feed.contains(s.anchorNode) || feed.contains(s.focusNode));
}

function applyDirectHistory(view, snapshot, offset) {
  const feed = byId("direct-turns"), scroll = byId("direct-scroll");
  const pinned = direct.followBottom && !window.directReading?.isFinding();
  const old = view.turns;
  const base = view.thread.turns || [];
  const delta = Number.isInteger(offset) && offset >= 0 && offset <= base.length;
  const turns = delta ? [...base.slice(0, offset), ...snapshot.turns] : snapshot.turns;
  // The native baseline and the displayed turns can differ briefly after an App-originated send.
  let keep = delta && base === old ? offset : 0;
  const plain = (key, value) => ["element", "frame", "needsPaint", "questionState"].includes(key) ? undefined : value;
  while (keep < old.length && keep < turns.length &&
      (turns[keep] === old[keep] || JSON.stringify(old[keep], plain) === JSON.stringify(turns[keep], plain))) keep++;
  const top = scroll.getBoundingClientRect().top;
  const anchor = pinned ? -1 : old.findIndex(t => t.element?.getBoundingClientRect().bottom > top);
  const anchorTop = anchor < 0 ? null : old[anchor].element.getBoundingClientRect().top;
  for (let i = 0; i < keep; i++) turns[i] = old[i];
  const newTitle = snapshot.title !== view.thread.title;
  view.thread = {...view.thread, ...snapshot, turns};
  for (let i = keep; i < turns.length; i++) {
    const previous = old[i]?.element;
    const row = directTurnElement(turns[i], view, i);
    if (previous?.querySelector(".dsh-process-row")?.open) row.querySelector(".dsh-process-row").open = true;
    if (previous?.parentNode === feed) previous.replaceWith(row);
    else feed.append(row);
  }
  for (let i = turns.length; i < old.length; i++) old[i].element?.remove();
  view.turns = turns;
  view.contextUsage = snapshot.context_usage ?? null;
  view.contextUsagePartial = snapshot.context_usage_partial ?? null;
  view.syncContext?.();
  if (direct.view === view && view.thread?.agent === "claude_code" &&
      !Number.isSafeInteger(view.contextUsage?.percent)) void requestDirectContextUsage(view);
  if (newTitle) renderDirectHeader(view);
  else if (snapshot.fork_probe) syncForkActions(view);
  if (pinned) scroll.scrollTop = scroll.scrollHeight;
  else if (anchorTop !== null && turns[anchor]?.element)
    scroll.scrollTop += turns[anchor].element.getBoundingClientRect().top - anchorTop;
  window.directLibrary?.historyApplied(view);
}

function syncDirectHistoryWatch() {
  const view = direct.view;
  if (!direct.active || document.hidden || direct.loadingSerial === direct.viewVersion ||
      !view?.thread?.history_revision || view.historyRendering || view.historyReload || view.busy || view.run) {
    stopDirectHistoryWatch();
    return;
  }
  if (historyWatch?.view === view && historyWatch.serial === direct.viewVersion) {
    const watch = historyWatch;
    if (watch.pending && !selectedHistoryText()) {
      const {thread, replace_from} = watch.pending;
      watch.pending = null;
      applyDirectHistory(view, thread, replace_from);
      watch.timer = setTimeout(watch.read, 150);
    }
    return;
  }
  stopDirectHistoryWatch();
  const watch = {view, serial:direct.viewVersion, controller:new AbortController(), backoff:500};
  historyWatch = watch;
  watch.read = async () => {
    const current = () => historyWatch === watch && direct.view === view && direct.active &&
      !document.hidden && !view.busy && !view.run && direct.viewVersion === watch.serial;
    if (!current()) return;
    const {id, agent, history_revision} = view.thread;
    const params = new URLSearchParams({since:history_revision, media:"lazy"});
    if (view.origin) params.set("origin", "1");
    try {
      const response = await request(`/v2/direct/threads/${agent}/${encodeURIComponent(id)}/changes?${params}`,
        {signal:watch.controller.signal, scope:view.grantScope});
      if (!current()) return;
      if (response.busy) {
        watch.timer = setTimeout(watch.read, watch.backoff);
        watch.backoff = Math.min(watch.backoff * 2, 10000);
        return;
      }
      if (response.unavailable) { view.thread.history_revision = null; stopDirectHistoryWatch(); return; }
      if (response.thread) {
        const t = response.thread;
        if (t.agent !== agent || t.id !== id || t.workspace !== view.workspace ||
            !t.history_revision || !Array.isArray(t.turns)) throw Error("原生会话变更回执不匹配");
        if (selectedHistoryText()) { watch.pending = response; return; }
        applyDirectHistory(view, t, response.replace_from);
      }
      watch.backoff = 500;
      watch.timer = setTimeout(watch.read, 150);
    } catch (error) {
      if (!current()) return;
      watch.timer = setTimeout(watch.read, watch.backoff);
      watch.backoff = Math.min(watch.backoff * 2, 10000);
    }
  };
  watch.read();
}

function switchView(name) {
  closeComposerPopover();
  direct.mention?.reset();
  const wasDirect = direct.active;
  direct.active = name === "direct";
  if (!direct.active) stopDirectLoad();
  if (!direct.active) window.directReading?.leave();
  if (!direct.active) window.directLibrary?.closeMenu();
  if (!direct.active) window.directLibrary?.pauseProjects?.();
  if (!direct.active) window.directSubagents?.sync(null);
  for (const key of ["direct", "tasks"]) {
    const toggle = byId(`${key}-view`);
    toggle.classList.toggle("is-active", key === name);
    if (key === name) toggle.setAttribute("aria-current", "page");
    else toggle.removeAttribute("aria-current");
  }
  byId("direct-main").hidden = byId("direct-nav").hidden = !direct.active;
  byId("main").hidden = byId("filters").hidden = direct.active;
  if (direct.active && !wasDirect) renderThreads();
  const listing = direct.active ? refreshThreads() : null;
  syncDirectHistoryWatch();
  return listing;
}

function renderThreads() {
  const term = byId("thread-search").value.trim().toLowerCase();
  const list = byId("thread-list");
  window.directSessionSources?.syncSearch?.();
  if (window.directLibrary) return window.directLibrary.render(direct.threads, term, list);
  const scroll = list.scrollTop;
  const matches = direct.threads.filter((row) =>
    [row.title, row.directory, owners[row.agent], row.model].map(clean).join(" ").toLowerCase().includes(term));
  list.replaceChildren(...matches.map((row) => {
    const item = button("", () => loadDirectThread(row.agent, row.id), "thread-row");
    if (direct.view?.thread?.id === row.id && direct.view.thread.agent === row.agent) item.setAttribute("aria-current", "true");
    item.title = clean(row.title);
    item.append(el("strong", null, row.title), el("span", "thread-meta",
      el("span", "thread-origin", `${owners[row.agent] || row.agent} · ${workspaceEntry(row.workspace)?.name || row.directory || row.workspace}`),
      el("span", null, row.updated_at_ms ? age(new Date(row.updated_at_ms).toISOString()) : "")));
    return item;
  }));
  if (!matches.length) list.append(el("p", "muted threads-empty", direct.threadRevision === null ?
    "正在读取本机会话…" : term ? "没有匹配的会话" : "暂无本机会话"));
  list.scrollTop = scroll;
}

async function refreshThreads(force = false) {
  if (!token || !direct.active) return;
  const workspace = direct.workspace, agent = direct.agentFilter;
  if (!force && direct.threadRequest?.workspace === workspace && direct.threadRequest.agent === agent) return;
  direct.threadRequest?.controller.abort();
  const controller = new AbortController();
  const bindings = workspaceState ? new Map(workspaceEntries().map(row => [row.id, directDraftBinding(row.id)])) : null;
  const pending = {workspace, agent, controller};
  direct.threadRequest = pending;
  const scope = direct.threads.some(row => (workspace === "all" || row.workspace === workspace) &&
    (agent === "all" || row.agent === agent)) ? undefined : crypto.randomUUID();
  const authorized = rows => workspaceState ? rows.filter(row => workspaceEntry(row.workspace) &&
    (!bindings || bindings.get(row.workspace) === directDraftBinding(row.workspace))) : rows;
  let timer;
  async function showProgress() {
    if (direct.threadRequest !== pending || !direct.active) return;
    try {
      const rows = await request("/v2/direct/list-progress", {signal:controller.signal, scope});
      if (direct.threadRequest !== pending || !Array.isArray(rows)) return;
      const available = authorized(rows);
      if (available.length) {
        pending.partial = true;
        direct.threads = available;
        renderThreads();
      }
    } catch { /* 全量请求独立处理失败和重试。 */ }
    if (direct.threadRequest === pending) timer = setTimeout(showProgress, 220);
  }
  if (scope) timer = setTimeout(showProgress, 150);
  try {
    const agentQuery = agent === "all" ? "" : "&agent=" + encodeURIComponent(agent);
    const threads = await request(`/v2/direct/threads?workspace=${encodeURIComponent(workspace)}&limit=60${agentQuery}`, {signal:controller.signal, scope});
    if (direct.threadRequest !== pending) return;
    if (!Array.isArray(threads)) throw new Error("本机会话清单格式无效");
    const available = authorized(threads);
    if (workspace === "all" && agent === "all") {
      const recent = available[0];
      direct.lastRecentWorkspace = recent && {id:recent.workspace, binding:directDraftBinding(recent.workspace)};
    }
    const revision = JSON.stringify([Math.floor(Date.now() / 60000), available]);
    if (!pending.partial && direct.threadRevision === revision && !direct.threadError) return;
    pending.partial = false;
    direct.threadError = null;
    direct.threadRevision = revision;
    direct.threads = available;
    renderThreads();
  } catch (error) {
    if (direct.threadRequest !== pending) return;
    direct.threadRevision = null;
    if (pending.partial) direct.threads = [];
    const label = workspace === "all" ? "无法读取本机会话" : `无法读取 ${workspaceName(workspace)} 的会话`;
    direct.threadError = `${label} · ${error.message}`;
    if (window.directLibrary) renderThreads();
    else byId("thread-list").replaceChildren(el("p", "error", direct.threadError),
      button("重试", () => refreshThreads(true)));
  } finally {
    clearTimeout(timer);
    if (direct.threadRequest === pending) {
      direct.threadRequest = null;
      void window.directLibrary?.refresh();
    }
  }
}

async function requestModels(path) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3500);
  try {
    return await request(path, {signal: controller.signal});
  } catch (error) {
    if (controller.signal.aborted) throw new Error("读取本机模型超时");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function readCatalog(refreshCodex = false) {
  if (!direct.catalogRequest) {
    const revision = direct.agyRevision;
    direct.catalogRequest = requestModels(refreshCodex ? "/v2/models?refresh=codex" : "/v2/models").then((catalog) => {
      // 旧的全量请求可能比独立模型请求晚到，不回退已经更新的列表。
      if (direct.catalog?.antigravity && (revision !== direct.agyRevision || direct.agyCatalogRequest)) {
        catalog = {...catalog, antigravity: direct.catalog.antigravity};
      }
      direct.catalogUpdatedAt = Date.now();
      direct.catalog = catalog;
      direct.view?.sync?.();
      for (const turn of direct.view?.turns || []) turn.element?.paintModel();
      return catalog;
    }).finally(() => { direct.catalogRequest = null; });
    if (!refreshCodex && nativeWindow) {
      direct.catalogRequest.then(recoverCodexCatalog).catch(() => {});
    }
  }
  return direct.catalogRequest;
}

function needsCodexRefresh(entry) {
  return Boolean(entry?.from_config_only || entry?.needs_codex_refresh);
}

async function recoverCodexCatalog(catalog) {
  const view = direct.view;
  const current = view?.thread?.agent || view?.selection?.agent;
  if (!direct.active || current !== "codex") return;
  const entry = catalog.codex?.models?.find(row => row.id === catalog.codex.default_model);
  if (!needsCodexRefresh(entry)) return;
  // 同一窗口启动和聚焦可能同时读取目录。补查共用一个请求，不阻塞首屏或其他 Agent。
  const now = Date.now();
  if (direct.codexRecovery?.model === entry.id && now - direct.codexRecovery.at < 30000) return;
  direct.codexRecovery = {model:entry.id, at:now};
  await readCatalog(true);
  if (direct.view === view && !view.busy && view.selection?.agent === "codex") view.syncCatalog?.();
}

function hasAgyModels(entry) {
  return entry?.models?.some((item) => item.id !== "follow_client");
}

function publishAgyCatalog(entry) {
  const previous = direct.catalog?.antigravity;
  if (previous === entry) return;
  direct.agyRevision++;
  direct.catalog = {...direct.catalog, antigravity: entry};
  const view = direct.view;
  if ((view?.thread?.agent || view?.selection?.agent) !== "antigravity") return;
  if (!view.busy) view.syncCatalog?.();
  if (JSON.stringify(previous?.models) !== JSON.stringify(entry.models)) {
    for (const turn of view.turns || []) turn.element?.paintModel();
  }
}

function refreshAgyCatalog(retry = false) {
  if (direct.agyCatalogRequest) return direct.agyCatalogRequest;
  const initial = direct.catalog?.antigravity;
  if (!initial?.available) return Promise.resolve(initial);
  if (!retry && hasAgyModels(initial) && !initial.loading &&
      Date.now() - direct.agyCheckedAt < 300000) return Promise.resolve(initial);
  const path = "/v2/models?agent=antigravity";
  const start = Date.now();
  if (!hasAgyModels(initial)) publishAgyCatalog({...initial, loading: true, loadError: ""});
  direct.agyCatalogRequest = (async () => {
    try {
      for (let n = 0; n < 20 && Date.now() - start < 10000; n++) {
        const action = n ? "" : retry ? "&refresh=retry" : "&refresh=antigravity";
        const fresh = (await requestModels(path + action)).antigravity;
        if (!fresh) throw new Error("无法读取 Antigravity 模型");
        if (!fresh.loading) {
          if (hasAgyModels(fresh)) direct.agyCheckedAt = Date.now();
          publishAgyCatalog(fresh);
          return fresh;
        }
        if (hasAgyModels(fresh) && !hasAgyModels(direct.catalog.antigravity)) publishAgyCatalog(fresh);
        await new Promise((resolve) => setTimeout(resolve, n < 3 ? 250 : 650));
      }
      throw new Error("读取 Antigravity 模型超时");
    } catch (error) {
      const fallback = {...direct.catalog.antigravity, loading: false, loadError: error.message};
      publishAgyCatalog(fallback);
      return fallback;
    }
  })().finally(() => { direct.agyCatalogRequest = null; });
  return direct.agyCatalogRequest;
}

function hydrateDirectComposer(view) {
  if (direct.catalog?.[view.thread?.agent || view.selection?.agent]) return;
  readCatalog().then(({antigravity}) => {
    if (nativeWindow && antigravity?.available && (!hasAgyModels(antigravity) || antigravity.loading)) {
      void refreshAgyCatalog();
    }
    if (direct.view !== view || view.busy || view.run) return;
    view.syncCatalog?.();
  }).catch((error) => { if (direct.view === view) notice(error.message); });
}

function emptyDirectView(workspace = workspaceState ? preferredWorkspace() : null) {
  return {workspace, workspaceBinding:directDraftBinding(workspace), grantScope:crypto.randomUUID(),
    thread:null, turns:[], files:[], paths:[], text:"", selection:{agent:"codex"}};
}

function openNewDirect(deferCatalog = false) {
  const current = direct.view;
  const workspace = current?.thread?.workspace || current?.workspace;
  if (workspace && workspaceState && (!workspaceEntry(workspace) || current.workspaceBinding !== directDraftBinding(workspace))) {
    notice("当前工作区绑定已变化，请重新选择工作区或从项目中新建。");
    return;
  }
  const view = emptyDirectView(workspace || (current?.workspaceNeedsSelection ? null : undefined));
  if (current?.workspaceNeedsSelection) view.workspaceNeedsSelection = true;
  view.workspaceChosen = Boolean(workspace);
  if (deferCatalog !== true) rememberDirectWorkspace(view);
  return showDirectDraft(view, deferCatalog === true);
}

function openNewDirectInWorkspace(workspace) {
  if (!workspaceState || !workspaceEntry(workspace) || !directDraftBinding(workspace)) {
    notice("此项目的工作区绑定已变化，请重新选择项目。");
    return;
  }
  const view = emptyDirectView(workspace);
  view.workspaceChosen = true;
  rememberDirectWorkspace(view);
  const listing = showDirectDraft(view);
  byId("direct-composer").querySelector?.("textarea")?.focus({preventScroll:true});
  return listing;
}

const conversationTrail = {
  entries: [], cursor: -1, navigation: 0,
  savePosition() {
    const view = direct.view, scroll = byId("direct-scroll");
    if (!view?.thread || !scroll?.clientHeight || !direct.active) return;
    if (scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 6) {
      view.readingPosition = null;
      return;
    }
    const top = scroll.getBoundingClientRect().top;
    const index = view.turns.findIndex(turn => turn.element?.isConnected && turn.element.getBoundingClientRect().bottom > top);
    if (index < 0) return;
    const turn = view.turns[index];
    view.readingPosition = {index, text:turn.text, offset:turn.element.getBoundingClientRect().top - top, scrollTop:scroll.scrollTop};
  },
  visit(view, targetIndex) {
    rememberDirectWorkspace(view);
    const {agent, id} = view.thread;
    if (Number.isInteger(targetIndex) && this.entries[targetIndex]?.id === id && this.entries[targetIndex]?.agent === agent) {
      this.cursor = targetIndex;
      return;
    }
    const current = this.entries[this.cursor];
    if (current?.agent === agent && current.id === id) return;
    this.entries.splice(this.cursor + 1, Infinity, {agent, id, origin: Boolean(view.origin), workspace:view.workspace});
    if (this.entries.length > 100) this.entries.shift();
    this.cursor = this.entries.length - 1;
  },
  async move(delta) {
    const navigation = ++this.navigation;
    const current = this.entries[this.cursor];
    let index = this.cursor + delta;
    if (delta < 0 && current && (current.id !== direct.view?.thread?.id || current.agent !== direct.view?.thread?.agent))
      index = this.cursor;
    while (index >= 0 && index < this.entries.length) {
      const row = this.entries[index];
      if (workspaceEntry(row.workspace) && await loadDirectThread(row.agent, row.id, row.origin, null, index)) return;
      if (navigation !== this.navigation) return;
      index += delta;
    }
  }
};

function showDirectDraft(view, deferCatalog = false) {
  conversationTrail.navigation++;
  conversationTrail.savePosition();
  retainDirectDraft(view);
  stopDirectLoad();
  direct.viewVersion++;
  const listing = switchView("direct");
  direct.view = view;
  stopDirectHistoryWatch();
  renderDirect();
  renderThreads();
  if (!deferCatalog) hydrateDirectComposer(view);
  return listing;
}

function retainDirectDraft(nextView) {
  const previous = direct.view;
  if (!previous || previous === nextView) return;
  directDrafts.persist(previous);
  if (!previous.thread && !previous.busy && !previous.run && !previous.pending?.length) {
    for (const item of previous.files) if (item.preview) URL.revokeObjectURL(item.preview);
  }
}

function openWorkflowDraft(workspace, workflow) {
  if (workspaceState && workspaceEntry(workspace.id)?.path !== workspace.path)
    throw new Error("工作区绑定已更新，请重新选择工作区。");
  const previous = direct.view;
  if (previous?.busy && !previous.thread && !previous.run)
    throw new Error("当前新对话正在发送，请等到发送结束再添加工作流。");
  const draft = previous && !previous.thread && !previous.run && !previous.busy ? previous : null;
  if (draft?.workspace !== workspace.id && (draft?.text || draft?.quotes?.length || draft?.paths?.length || draft?.files?.length))
    throw new Error("其他工作区的新对话还有草稿，请先完成该草稿。");
  const view = draft?.workspace === workspace.id ? draft : emptyDirectView(workspace.id);
  if (view.goalMode) throw new Error("请先退出新对话的目标编辑，再添加工作流。");
  const path = `${workspace.path.replace(/\/$/, "")}/${workflow.path}`;
  const attached = view.paths.find((item) => item.path === path);
  if (attached) attached.workflowWorkspace = workspace.id;
  else {
    if (view.paths.length >= 32) throw new Error("每轮最多添加 32 个本机路径。");
    view.paths.push({kind: "file", path, name: workflow.title, workflowWorkspace: workspace.id});
  }
  const manager = byId("workspaces-dialog");
  if (manager.open) manager.close("use-workflow");
  const settings = byId("settings-dialog");
  if (settings.open) settings.close();
  view.workspaceChosen = true;
  rememberDirectWorkspace(view);
  showDirectDraft(view);
  document.querySelector(".dsh-composer-input")?.focus();
}

function stopDirectLoad() {
  if (!direct.detailRequest) return;
  direct.detailRequest.abort();
  direct.detailRequest = null;
  direct.loadingSerial = null;
  byId("direct-load-status").hidden = true;
}

async function loadDirectThread(agent, id, origin = false, savedDraft = null, targetIndex = null, {localWorkspace, historyTarget} = {}) {
  if (targetIndex == null) conversationTrail.navigation++;
  conversationTrail.savePosition();
  if (!direct.active) switchView("direct");
  else closeComposerPopover();
  const key = `${agent}/${id}`;
  const current = direct.views.get(key);
  if (savedDraft && (current?.run || current?.busy)) {
    notice("这条会话正在运行，请结束后再取回其他草稿");
    return false;
  }
  const binding = current && directDraftBinding(current.workspace);
  const existing = binding && binding === current.workspaceBinding && (!localWorkspace || current.workspace === localWorkspace) &&
    (!savedDraft || current.draftId === savedDraft.id) ? current : null;
  stopDirectLoad();
  const serial = ++direct.viewVersion;
  stopDirectHistoryWatch();
  direct.loadingSerial = serial;
  if (existing) {
    retainDirectDraft(existing);
    direct.view = existing;
    renderDirect(existing.readingPosition, historyTarget);
  }
  const view = existing || emptyDirectView();
  const controller = direct.detailRequest = new AbortController();
  if (!existing) {
    const status = byId("direct-load-status");
    const title = direct.threads.find(row => row.agent === agent && row.id === id)?.title;
    status.textContent = title ? `正在打开 ${title}…` : "正在打开会话…";
    status.hidden = false;
  }
  if (existing?.run || existing?.busy) {
    conversationTrail.visit(existing, targetIndex);
    direct.loadingSerial = null;
    return true;
  }
  const contextRevision = existing?.contextRevision;
  try {
    const query = new URLSearchParams({media:"lazy"});
    if (agentSupports(agent, "fork")) query.set("fork", "deferred");
    if (origin) query.set("origin", "1");
    if (localWorkspace) query.set("local_workspace", localWorkspace);
    const revision = existing && existing.thread.turns === existing.turns ? existing.thread.history_revision : null;
    if (revision) query.set("known_revision", revision);
    const params = query.toString();
    const thread = await request(`/v2/direct/threads/${agent}/${encodeURIComponent(id)}${params ? `?${params}` : ""}`,
      {signal:controller.signal, scope:view.grantScope});
    if (serial !== direct.viewVersion || controller.signal.aborted) return false;
    if (thread?.id !== id || thread.agent !== agent ||
        (existing && (existing.workspace !== thread.workspace || binding !== directDraftBinding(existing.workspace))) ||
        (localWorkspace && localWorkspace !== thread.workspace))
      throw Error("会话回执与打开目标不一致");
    if (existing?.run || existing?.busy || existing?.contextRevision !== contextRevision) return true;
    if (thread.unchanged === true) {
      if (!revision || thread.history_revision !== revision || !existing) throw Error("会话缓存版本不一致");
      view.origin = origin || view.origin;
      conversationTrail.visit(view, targetIndex);
      renderThreads();
      hydrateDirectComposer(view);
      return true;
    }
    if (!Array.isArray(thread.turns)) throw Error("会话正文格式无效");
    if (revision && thread.history_revision === revision) {
      const titleChanged = view.thread.title !== thread.title;
      view.thread = {...thread, turns:view.turns};
      view.mediaSnapshot = thread;
      view.contextUsage = thread.context_usage ?? null;
      view.contextUsagePartial = thread.context_usage_partial ?? null;
      view.syncContext?.();
      view.origin = origin || view.origin;
      if (titleChanged) renderDirectHeader(view);
      conversationTrail.visit(view, targetIndex);
      renderThreads();
      hydrateDirectComposer(view);
      return true;
    }
    if (existing && await waitForDirectHistory(existing)) {
      if (serial !== direct.viewVersion || controller.signal.aborted) return false;
      if (existing.run || existing.busy || existing.contextRevision !== contextRevision) return true;
      view.origin = origin || view.origin;
      applyDirectHistory(view, thread);
      conversationTrail.visit(view, targetIndex);
      renderThreads();
      hydrateDirectComposer(view);
      return true;
    }
    if (serial !== direct.viewVersion || controller.signal.aborted) return false;
    view.thread = thread;
    view.contextUsage = thread.context_usage ?? null;
    view.contextUsagePartial = thread.context_usage_partial ?? null;
    view.workspace = thread.workspace;
    view.workspaceBinding = directDraftBinding(view.workspace);
    view.origin = origin || view.origin;
    view.turns = thread.turns || [];
    if (!existing) view.selection = {agent, model: thread.model_choice ?? thread.model, effort: thread.effort};
    if (savedDraft && !existing) directDrafts.apply(view, savedDraft);
    direct.views.set(key, view);
    retainDirectDraft(view);
    direct.view = view;
    conversationTrail.visit(view, targetIndex);
    renderDirect(view.readingPosition, historyTarget);
    window.directLibrary?.historyApplied(view);
    renderThreads();
    hydrateDirectComposer(view);
    if (savedDraft && !existing) void directDrafts.checkPaths(view);
    return true;
  } catch (error) {
    if (serial === direct.viewVersion && !controller.signal.aborted) {
      if (origin) switchView("tasks");
      notice(error.message);
    }
    return false;
  } finally {
    if (direct.loadingSerial === serial) {
      direct.loadingSerial = null;
      if (direct.detailRequest === controller) direct.detailRequest = null;
      byId("direct-load-status").hidden = true;
      syncDirectHistoryWatch();
    }
  }
}

const directMediaRequests = new Map();
const directMediaQueue = [];
let directMediaActive = 0;
let directMediaObserver;

function requestDirectMedia(url, scope) {
  const key = `${scope}/${url}`;
  if (directMediaRequests.has(key)) return directMediaRequests.get(key);
  const promise = new Promise((resolve, reject) => directMediaQueue.push({url, scope, key, resolve, reject}));
  directMediaRequests.set(key, promise);
  pumpDirectMedia();
  return promise;
}

function pumpDirectMedia() {
  while (directMediaActive < 3 && directMediaQueue.length) {
    const item = directMediaQueue.shift();
    directMediaActive++;
    void request(item.url, {scope:item.scope}).then(item.resolve, item.reject).finally(() => {
      directMediaActive--;
      directMediaRequests.delete(item.key);
      pumpDirectMedia();
    });
  }
}

async function renewDirectMedia(view, turn, imageIndex) {
  const thread = view.thread;
  const binding = directDraftBinding(view.workspace);
  const row = view.turns.indexOf(turn);
  const valid = () => direct.view === view && binding && binding === directDraftBinding(view.workspace) &&
    view.workspaceBinding === binding && view.thread?.id === thread?.id &&
    view.thread?.history_revision === thread?.history_revision && view.turns[row] === turn;
  if (row < 0 || !valid() || !thread?.history_revision) throw Error("会话已变化，请重新打开后查看原图");
  const params = new URLSearchParams({media:"lazy", local_workspace:view.workspace});
  if (view.origin) params.set("origin", "1");
  const fresh = await request(`/v2/direct/threads/${thread.agent}/${encodeURIComponent(thread.id)}?${params}`,
    {scope:view.grantScope});
  if (!valid() || fresh.id !== thread.id || fresh.agent !== thread.agent || fresh.workspace !== view.workspace ||
      fresh.history_revision !== thread.history_revision)
    throw Error("会话已变化，请重新打开后查看原图");
  const next = fresh.turns?.[row]?.images?.[imageIndex];
  if (typeof next !== "string") throw Error("原图已移除");
  view.mediaSnapshot = fresh;
  return next;
}

let imagePreviewOpener = null;

function showImagePreview(url, label = "对话图片", opener = null) {
  if (!url) return;
  const preview = byId("image-preview");
  preview.src = url;
  preview.alt = label;
  const dialog = byId("image-dialog");
  if (!dialog.open) {
    imagePreviewOpener = opener;
    dialog.showModal();
  }
}

function bindImagePreview() {
  const dialog = byId("image-dialog");
  const zoom = byId("image-zoom");
  const preview = byId("image-preview");
  const scroller = preview.closest(".image-dialog-scroll");
  function setActualSize(actual) {
    dialog.classList.toggle("is-actual-size", actual);
    zoom.setAttribute("aria-pressed", String(actual));
    zoom.title = actual ? "适应窗口" : "原尺寸查看";
    zoom.setAttribute("aria-label", zoom.title);
    scroller.scrollTop = scroller.scrollLeft = 0;
  }
  zoom.addEventListener("click", () => setActualSize(!dialog.classList.contains("is-actual-size")));
  dialog.addEventListener("click", event => {
    if (event.target !== dialog) return;
    const {left, right, top, bottom} = dialog.getBoundingClientRect();
    if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom)
      dialog.close();
  });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    preview.removeAttribute("src");
    setActualSize(false);
    if (imagePreviewOpener?.isConnected) imagePreviewOpener.focus({preventScroll: true});
    if (document.activeElement === byId("direct-scroll")) document.activeElement.blur();
    imagePreviewOpener = null;
  });
}

function directImage(url, path, scope, view, turn, imageIndex, label = "对话图片") {
  const image = el("img");
  image.alt = label;
  const lazy = /^\/v2\/direct\/media\/[^/?#]+$/.test(url);
  let pending, ready = !lazy;
  const control = button("", async () => {
    if (lazy && !ready && !await load(true)) return;
    if (!control.isConnected || (view && direct.view !== view)) return;
    showImagePreview(image.src, label, control);
  }, "material-image");
  control.append(image);
  control.setAttribute("aria-label", "查看原图");
  const state = lazy ? el("span", "direct-media-state", "读取图片…") : null;
  if (lazy) {
    control.classList.add("direct-media-placeholder");
    image.hidden = true;
    control.append(state);
    if (typeof IntersectionObserver === "function") {
      directMediaObserver ||= new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          directMediaObserver.unobserve(entry.target);
          void entry.target.loadDirectMedia();
        }
      }, {root:byId("direct-scroll"), rootMargin:"220px"});
      control.loadDirectMedia = load;
      directMediaObserver.observe(control);
    }
  } else image.src = url;

  function load(retry = false) {
    if (ready) return Promise.resolve(true);
    if (pending) return retry ? pending.then(loaded => loaded || load(true)) : pending;
    state.textContent = "读取图片…";
    const mapped = view?.mediaSnapshot?.history_revision && view.mediaSnapshot.history_revision === view.thread?.history_revision ?
      view.mediaSnapshot.turns?.[view.turns.indexOf(turn)]?.images?.[imageIndex] : null;
    const fetchImage = reference => /^data:image\//i.test(reference) ? Promise.resolve({data:reference}) :
      requestDirectMedia(reference, scope);
    pending = fetchImage(mapped || url).catch(async error => {
      if (!retry || error.status !== 409 || !error.message.startsWith("图片引用已失效") || !view || !turn) throw error;
      return fetchImage(await renewDirectMedia(view, turn, imageIndex));
    }).then(async data => {
      if (!/^data:image\/[a-z0-9.+-]+;base64,/i.test(data?.data)) throw Error("图片数据不可用");
      image.src = data.data;
      if (image.decode) await image.decode();
      const scroll = byId("direct-scroll");
      const before = control.getBoundingClientRect();
      const aboveViewport = before.bottom <= scroll.getBoundingClientRect().top;
      image.hidden = false;
      state.hidden = true;
      control.classList.remove("direct-media-placeholder");
      setControlLabel(control, "查看原图");
      if (view === direct.view && control.isConnected) {
        if (direct.followBottom && !window.directReading?.isFinding()) scroll.scrollTop = scroll.scrollHeight;
        else if (aboveViewport && before.height) scroll.scrollTop += control.getBoundingClientRect().height - before.height;
      }
      ready = true;
      return true;
    }).catch(() => {
      state.textContent = "图片读取失败，点此重试";
      setControlLabel(control, "重新读取图片");
      return false;
    }).finally(() => { pending = null; });
    return pending;
  }
  return bindFileReference(control, {path, scope});
}

function directAttachmentLabel({path, name, kind}, scope) {
  if (kind !== "dir" && isDocPath(path)) return docLink(path, null, name, {scope});
  const chip = el("span", "dsh-context-name", icon(kind === "dir" ? "folder" : "document"), name);
  if (!path) {
    chip.title = name + " · 历史附件，仅显示名称";
    return chip;
  }
  const open = kind === "file" ? () => documents.open(path, null, {scope}) : null;
  return bindFileReference(chip, {path, scope, open});
}

function formatTurnDuration(ms) {
  if (ms < 60_000) return (ms / 1000).toFixed(1) + "s";
  const seconds = Math.round(ms / 1000);
  return Math.floor(seconds / 60) + "m " + seconds % 60 + "s";
}

let forkCapability = null, forkCapabilityRequest = null;

function syncForkActions(view) {
  const thread = view.thread;
  const supported = directViewSupports(view, "fork");
  const show = supported && (thread?.fork_available ?? (thread?.fork_probe && forkCapability));
  byId("direct-turns").classList.toggle("can-fork-turn", Boolean(show));
  if (!supported || !thread?.fork_probe || forkCapability !== null || forkCapabilityRequest) return;
  // CLI 能力在后台确认，当前窗先展示已读取的问答。实际分支请求仍会在原生端复核。
  forkCapabilityRequest = request("/v2/direct/fork-capability").then(value => {
    forkCapability = value.supported === true;
    if (direct.active && direct.view) syncForkActions(direct.view);
  }).catch(() => {}).finally(() => { forkCapabilityRequest = null; });
}

function directMessageTimeline(turn) {
  return turn.timeline || (turn.supplements || []).map((_, index) => ({kind:"supplement", index}));
}

function directTurn(turn, view) {
  let fork = null;
  if (directViewSupports(view, "fork") && (view.thread?.fork_available || view.thread?.fork_probe) &&
      turn.native_turn_id && turn.native_turn_completed) {
    fork = setControlLabel(button(icon("branch"), async () => {
      if (turn.forkBusy) return;
      const thread = view.thread, key = turn.forkRequest ||= crypto.randomUUID();
      turn.forkBusy = fork.disabled = true;
      try {
        const result = await request("/v2/direct/fork", {scope:view.grantScope,body:{
          agent:thread.agent, thread_id:thread.id, turn_id:turn.native_turn_id, origin:Boolean(view.origin), request_id:key
        }});
        if (result.source !== thread.id || result.through !== turn.native_turn_id) throw Error("分支回执与所选轮次不符");
        if (direct.view === view) await loadDirectThread(result.agent,result.id);
        await refreshThreads(true);
      } catch (error) { notice(error.message); }
      finally { turn.forkBusy = fork.disabled = false; }
    }, "dsh-copy direct-fork-button"), "从这一轮建立分支");
  }
  const process = el("details", "dsh-process-row");
  const label = el("span");
  const stepsList = el("ul", "dsh-steps");
  process.append(el("summary", null, label, icon("chevron")), stepsList);
  const reply = el("div", "direct-reply");
  const footer = el("div", "dsh-msg-footer");
  const modelBadge = el("span", "dsh-model-badge");
  const updated = el("div", "dsh-updated-docs");
  const error = el("p", "error");
  const retryBar = el("div", "direct-retry-bar");
  retryBar.hidden = true;
  const questions = el("div", "direct-question-list");
  questions.hidden = true;
  const source = view.thread?.agent || view.selection?.agent;
  const sender = directAgents[source] ? el("span", "dsh-agent-name", icon(source), directAgents[source]) : null;
  const byline = el("div", "dsh-reply-heading", sender, process);
  const response = el("article", "direct-agent", byline, reply, questions, updated, footer, error, retryBar);
  const paths = turn.paths || [];
  const supplementImages = new Set((turn.timeline || []).flatMap(entry => entry.kind === "supplement" ? entry.images || [] : []));
  const imageAt = index => directImage(turn.images[index], null, view.grantScope, view, turn, index);
  const imageButtons = [...(turn.images || []).flatMap((_, index) => supplementImages.has(index) ? [] : [imageAt(index)]),
    ...paths.filter((item) => item.preview).map(({preview, path}) => directImage(preview, path, view.grantScope, view))];
  const pathLabels = paths.filter((item) => !item.preview).map((item) => directAttachmentLabel(item, view.grantScope));
  const user = el("article", "dsh-user-row",
    imageButtons.length ? el("div", "dsh-user-images", ...imageButtons) : null,
    pathLabels.length ? el("div", "dsh-user-paths", ...pathLabels) : null,
    turn.text ? messageBodyWithQuotes(turn.text, "dsh-user-bubble pre-line") : null,
    turn.text ? messageCopy(turn.text, "复制消息", "", "user-message-copy") : null);
  const supplements = el("div", "direct-supplements");
  const subagents = directViewSupports(view, "subagents") ? window.directSubagents?.turnControl(view, turn) : null;
  const article = el("div", "direct-turn", user, supplements, subagents, response);
  let mountedQuestions;
  article.showQuestions = () => {
    if (turn.questionState && !mountedQuestions && window.directQuestions)
      mountedQuestions = window.directQuestions.create(questions, () => view.grantScope, turn.questionState);
  };
  article.showQuestions();
  let renderedReply, renderedStreaming;
  const messages = [];

  function paintMessages() {
    const timeline = directMessageTimeline(turn);
    for (const [position, entry] of timeline.entries()) {
      if (entry.kind === "progress") {
        if (!messages[position]) {
          const row = el("article", "direct-agent direct-progress");
          row.dataset.progressIndex = position;
          row.setAttribute("aria-label", "过程回复");
          supplements.append(row);
          messages[position] = {row};
        }
        const message = messages[position];
        if (message.text !== entry.text || message.streaming !== Boolean(turn.running)) {
          message.text = entry.text;
          message.streaming = Boolean(turn.running);
          replace(message.row, markdown(entry.text, true, view.thread?.cwd || workspacePath(view.workspace),
            {streaming: message.streaming}));
        }
      } else if (entry.kind === "supplement" && !messages[position]) {
        const text = turn.supplements?.[entry.index];
        const pictures = (entry.images || []).filter(index => turn.images?.[index]).map(imageAt);
        const mark = el("span", "supplement-mark", icon("inserted"));
        mark.setAttribute("role", "img");
        setControlLabel(mark, "已插入本轮");
        const content = el("div", "direct-supplement-content",
          pictures.length ? el("div", "dsh-user-images", ...pictures) : null,
          text ? messageBodyWithQuotes(text, "dsh-user-bubble pre-line") : null);
        const row = el("article", "dsh-user-row direct-supplement-row", mark, content);
        row.dataset.supplementIndex = entry.index;
        supplements.append(row);
        messages[position] = {row};
      }
    }
    supplements.hidden = !supplements.childElementCount;
  }

  function paintSteps() {
    if (!process.open) return;
    replace(stepsList, ...(turn.steps || []).map((step) =>
      el("li", null, el("strong", null, step.label), clean(step.detail))));
  }

  article.paintModel = () => {
    const id = turn.model;
    const agent = view.thread?.agent || view.selection?.agent;
    const effort = turn.effort === "persistent" ? (agent === "codex" ? "持续" : null) : turn.effort;
    replace(modelBadge, [id && replyModelName(id, agent), effort].filter(Boolean).join(" · "));
    modelBadge.title = id || "";
    modelBadge.hidden = !modelBadge.textContent;
  };

  article.paint = () => {
    paintMessages();
    subagents?.update?.();
    const steps = turn.steps || [];
    const active = steps.findLast((step) => step.running);
    const duration = Number.isFinite(turn.duration_ms) ? formatTurnDuration(turn.duration_ms) : "";
    label.textContent = turn.running ? (active ? `正在${active.label}…` : "正在回复…") :
      duration ? `用时 ${duration}` : `已执行 ${steps.length} 步操作`;
    process.classList.toggle("in-progress", Boolean(turn.running));
    process.hidden = !turn.running && !steps.length && !duration;
    byline.hidden = process.hidden && (!sender || !turn.reply);
    paintSteps();
    if (renderedReply !== turn.reply || renderedStreaming !== Boolean(turn.running)) {
      renderedReply = turn.reply;
      renderedStreaming = Boolean(turn.running);
      replace(reply, turn.reply ? markdown(turn.reply, true, view.thread?.cwd || workspacePath(view.workspace),
        {streaming: renderedStreaming}) : null);
    }
    const written = [...new Set(steps.filter((step) => !step.running).flatMap((step) => step.writes || []).filter(isDocPath))];
    updated.hidden = turn.running || !written.length;
    if (!updated.hidden) replace(updated, "已更新", ...written.map((path) =>
      workspaceDocPath(path, view.thread?.cwd || workspacePath(view.workspace))));
    response.toggleAttribute("data-has-reply", Boolean(turn.reply));
    article.paintModel();
    const usage = turn.usage?.total_tokens;
    const formatted = usage >= 1000 ? `${(usage / 1000).toFixed(1)}K` : String(usage);
    const time = duration ? "" : clockTime(turn.created_at);
    const review = directViewSupports(view, "turn_review") ? window.turnReview?.buttonFor(view, turn) : null;
    footer.hidden = (turn.running || !turn.reply) && !turn.cancelled && !review;
    replace(footer, turn.reply && !turn.running ? messageCopy(turn.reply, "复制回复") : null, fork, review,
      modelBadge,
      Number.isFinite(usage) ? el("span", "dsh-usage", icon("usage"), `用量 ${formatted} tok`) : null,
      time ? el("span", null, time) : null, turn.cancelled ? el("span", null, "已停止") : null);
    message(error, turn.error);
    const canRetry = Boolean(turn.error && !turn.running && !turn.reply && turn.retryDraft);
    retryBar.hidden = !canRetry;
    if (canRetry) {
      const busy = Boolean(view.run || view.busy);
      const retryBtn = button("重试", () => { void retryDirectTurn(view, turn); }, "direct-retry-primary");
      const restoreBtn = button("放回输入框", () => restoreDirectTurnToComposer(view, turn), "text-button");
      retryBtn.disabled = restoreBtn.disabled = busy;
      replace(retryBar, el("span", "direct-retry-hint", "此消息未送达 Agent"), retryBtn, restoreBtn);
    } else {
      replace(retryBar);
    }
  };
  process.addEventListener("toggle", paintSteps);
  article.paint();
  return article;
}

function renderDirectHeader(view) {
  syncForkActions(view);
  const thread = view.thread;
  const head = byId("direct-head");
  const empty = !thread && !view.turns.length;
  const needsWorkspace = empty && workspaceState && !workspaceState.workspaces.length;
  byId("direct-main").dataset.empty = String(empty);
  head.hidden = byId("direct-scroll").hidden = empty;
  byId("direct-hero").hidden = !empty;
  byId("direct-composer").hidden = Boolean(needsWorkspace && !hasDirectDraftContent(view));
  const reading = window.directReading?.controls(view) || [];
  const aside = window.directAside?.header(view);
  const subagents = directViewSupports(view, "subagents") ? window.directSubagents?.header(view) : null;
  const review = directViewSupports(view, "turn_review") ? window.turnReview?.buttonFor(view) : null;
  const setup = byId("workspace-first-run");
  byId("direct-welcome").hidden = Boolean(needsWorkspace);
  setup.hidden = !needsWorkspace;
  if (needsWorkspace && !setup.children.length) setup.append(workspaceGuide());
  if (empty) { replace(head); return; }
  let controls = null;
  if (thread?.id && directViewSupports(view, "open_origin")) {
    const client = thread.agent === "antigravity" ? (thread.native_cli ? "Antigravity CLI" : "Antigravity IDE") :
      directAgents[thread.agent];
    controls = button(el("span", null, `在 ${client} 中打开`, icon("external")), async () => {
      controls.disabled = true;
      try {
        await request("/v2/direct/open-origin", {body: {
          agent: thread.agent, thread_id: thread.id, origin: Boolean(view.origin)
        }});
      } catch (error) { notice(error.message); }
      finally { controls.disabled = false; }
    }, "dsh-ghost-trigger dsh-head-action");
    controls.title = `在 ${client} 中打开原会话 · ${thread.cwd || ""}`;
    controls.setAttribute("aria-label", `在 ${client} 中打开原会话`);
  }
  const localName = thread && window.directLibrary?.preference(thread).alias;
  const title = clean(localName || thread?.title || view.turns[0]?.text) || "图片对话";
  const heading = el("h1", null, title);
  heading.title = title;
  const parent = thread?.forked_from ? setControlLabel(button("分支", () =>
    loadDirectThread(thread.agent, thread.forked_from, true), "text-button fork-origin"), "分支 · 查看来源会话") : null;
  const name = workspaceName(view.workspace);
  const workspace = el("span", "dsh-workspace-tag", el("span", "dsh-truncate", name));
  workspace.title = name;
  workspace.hidden = !name;
  replace(head, el("div", "direct-heading", heading, parent, workspace),
    el("div", "direct-head-controls", controls, subagents, review, ...reading, aside));
}

function directTurnElement(turn, view, index) {
  const row = turn.element || (turn.element = directTurn(turn, view));
  row.dataset.turnIndex = String(index);
  if (turn.needsPaint) {
    turn.needsPaint = false;
    row.paint();
  }
  return row;
}

let directMount;

function finishDirectMount(job, complete) {
  clearTimeout(job.timer);
  if (directMount === job) directMount = null;
  job.view.historyRendering = false;
  job.resolve(complete);
  if (complete && direct.view === job.view) syncDirectHistoryWatch();
}

async function waitForDirectHistory(view, index = null) {
  if (direct.view !== view) return false;
  if (index != null && view.turns[index]?.element?.isConnected) return true;
  if (directMount?.view === view && !await directMount.done) return false;
  return direct.view === view && (index == null || Boolean(view.turns[index]?.element?.isConnected));
}

function renderDirect(position = null, historyTarget = null) {
  const view = direct.view;
  if (!view) return;
  renderDirectHeader(view);
  const feed = byId("direct-turns");
  const scroller = byId("direct-scroll");
  const findTop = window.directReading?.isFinding() ? scroller.scrollTop : null;
  if (directMount) finishDirectMount(directMount, false);
  const turns = view.turns;
  const size = turns.length;
  const target = Number.isInteger(historyTarget) && historyTarget >= 0 && historyTarget < size ? historyTarget : null;
  const savedIndex = position && turns[position.index]?.text === position.text ? position.index : null;
  const index = target ?? savedIndex ?? size - 1;
  const staged = size > 160;
  const firstCount = staged ? 32 : size;
  let start = staged ? Math.max(0, Math.min(size - firstCount, index - 14)) : 0;
  let end = start + firstCount;
  function rows(from, through) {
    const fragment = document.createDocumentFragment();
    for (let offset = from; offset < through; offset++) fragment.append(directTurnElement(turns[offset], view, offset));
    return fragment;
  }
  feed.replaceChildren(rows(start, end));
  window.directSubagents?.updateClock();
  renderDirectComposer(view);
  if (findTop != null) {
    direct.followBottom = false;
    scroller.scrollTop = findTop;
  } else if (position || target != null) {
    const turn = turns[index];
    direct.followBottom = false;
    const offset = target != null ? 16 : position.offset;
    scroller.scrollTop = (target != null || savedIndex != null) && turn.element ?
      scroller.scrollTop + turn.element.getBoundingClientRect().top - scroller.getBoundingClientRect().top - offset :
      position.scrollTop;
  } else followDirectBottom(view);
  if (staged) {
    const job = directMount = {view};
    job.done = new Promise(resolve => { job.resolve = resolve; });
    view.historyRendering = true;
    function addBatch() {
      if (directMount !== job || direct.view !== view) return finishDirectMount(job, false);
      const pinned = direct.followBottom && !window.directReading?.isFinding();
      const previous = start > 0 && !pinned ? feed.firstElementChild : null;
      const top = previous?.getBoundingClientRect().top;
      if (start > 0) {
        const next = Math.max(0, start - 60);
        feed.prepend(rows(next, start));
        start = next;
      } else {
        const next = Math.min(size, end + 60);
        feed.append(rows(end, next));
        end = next;
      }
      if (pinned) scroller.scrollTop = scroller.scrollHeight;
      else if (previous) scroller.scrollTop += previous.getBoundingClientRect().top - top;
      if (start === 0 && end === size) {
        window.directSubagents?.updateClock();
        finishDirectMount(job, true);
      }
      else job.timer = setTimeout(addBatch, 0);
    }
    job.timer = setTimeout(addBatch, 0);
  }
}

function encodeImage(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("无法读取图片"));
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.readAsDataURL(file);
  });
}

function modelLabel(model) {
  if (model?.id === "follow_client") return model.label && model.label !== "follow_client" ? model.label : "跟随 DSH";
  const label = model?.label || model?.id || "";
  const gpt = label.match(/^gpt-([\d.]+)-(sol|luna)$/i);
  if (gpt) {
    const [, version, variant] = gpt;
    return `GPT-${version}-${variant[0].toUpperCase() + variant.slice(1).toLowerCase()}`;
  }
  const deepseek = label.match(/^(?:[^/]+\/)?deepseek-v(\d+)-(pro|flash)(\[1m\])?$/i);
  if (!deepseek) return label;
  const [, version, variant, context] = deepseek;
  return `DeepSeek V${version} ${variant[0].toUpperCase() + variant.slice(1)}${context ? " · 1M" : ""}`;
}

function replyModelName(id, agent) {
  const base = value => (value || "").split("/").at(-1).replace(/\[1m\]$/i, "");
  const models = direct.catalog?.[agent]?.models || [];
  const entry = models.find(item => item.id === id) || models.find(item => base(item.id) === base(id));
  return entry ? modelLabel(entry).split(" · ", 1)[0] : base(id);
}

function shortModelName(label, id) {
  const name = label || (id || "").replace(/^[^/]+\//, "").replace(/\[1m\]$/, "");
  return name.replace(/^Claude Code · (?=.+)/, "").split(" · ", 1)[0].replace(/^Claude /, "");
}

function composerPopover(className, trigger) {
  const panel = el("div", `dsh-popover ${className}`);
  const host = el("div", "dsh-popover-host", trigger, panel);
  panel.id = `direct-${className}`;
  panel.hidden = true;
  trigger.setAttribute("aria-controls", panel.id);
  trigger.setAttribute("aria-expanded", "false");
  trigger.addEventListener("click", () => {
    const opening = panel.hidden;
    closeComposerPopover();
    if (!opening) return;
    panel.style.setProperty("--panel-height", `${Math.max(100, trigger.getBoundingClientRect().top - 20)}px`);
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    direct.popover = {host, trigger, panel};
  });
  return {host, trigger, panel};
}

function closeComposerPopover(restoreFocus = false) {
  const current = direct.popover;
  if (!current) return;
  current.panel.hidden = true;
  current.trigger.setAttribute("aria-expanded", "false");
  direct.popover = null;
  if (restoreFocus && current.trigger.isConnected) current.trigger.focus();
}

function composerWorkspace(view, onScopeChange = () => {}) {
  const title = el("span", "dsh-truncate", workspaceName(view.workspace));
  if (view.thread) {
    const locked = el("span", "dsh-workspace-locked", icon("folder"), title);
    locked.title = workspacePath(view.workspace) || workspaceName(view.workspace);
    return {host: locked};
  }
  const trigger = setControlLabel(button("", null, "dsh-ghost-trigger"), "选择工作区");
  trigger.append(icon("folder"), title, icon("chevron"));
  const area = composerPopover("workspace-popover", trigger);
  function paint() {
    title.textContent = workspaceName(view.workspace) || "选择工作区";
    trigger.title = workspacePath(view.workspace) || "选择工作区";
    const entries = workspaceState || view.workspace ? workspaceEntries() : [];
    replace(area.panel, ...entries.map(({id, name, path}) => {
      const picked = id === view.workspace;
      const option = button(name, () => {
        const changed = view.workspace !== id || view.workspaceNeedsSelection;
        view.workspace = id;
        view.workspaceBinding = directDraftBinding(id);
        view.workspaceChosen = true;
        if (view.workspaceNeedsSelection) view.sendError = "";
        view.workspaceNeedsSelection = false;
        rememberDirectWorkspace(view);
        closeComposerPopover(true);
        paint();
        view.sync?.();
        if (changed) onScopeChange();
      }, "dsh-option");
      if (path) option.title = path;
      option.setAttribute("aria-pressed", String(picked));
      if (picked) option.append(icon("check"));
      return option;
    }));
  }
  paint();
  return {...area, paint};
}

const permissionLabels = {
  default: "默认权限", follow_native: "跟随 Codex", read_only: "仅可查看",
  workspace_write: "工作区内修改", full_access: "完全权限", ask_approval: "询问批准", auto_review: "帮我批准", granular: "细分审批",
  custom_profile: "Codex 自定义权限"
};

const nativeDirectWindow = () => Boolean(window.webkit?.messageHandlers?.steepMentionGrant?.postMessage);
const directDefaultPermission = (agent, native = nativeDirectWindow()) =>
  agent === "codex" && native ? "follow_native" : undefined;

const directPermissionRequiresWindow = (agent, mode) =>
  mode === "full_access" || (agent === "codex" && mode === "follow_native") ||
  (agent === "claude_code" && mode === "workspace_write");

const directPopoverNote = () => el("p", "dsh-popover-note", "下次发送生效，插入本轮沿用当前设置");

function syncPendingDirectChange(trigger, title, pending) {
  trigger.classList.toggle("dsh-pending-change", pending);
  trigger.title = title + (pending ? "（下次发送生效）" : "");
}

function composerPermission(view) {
  const trigger = button("", null, "dsh-ghost-trigger dsh-permission-trigger");
  const menu = composerPopover("permission-popover", trigger);
  const note = directPopoverNote();
  menu.host.classList.add("dsh-permission-host");
  trigger.addEventListener("click", () => {
    if (menu.panel.hidden) return;
    const card = trigger.closest(".dsh-composer-settings").getBoundingClientRect();
    const anchor = trigger.getBoundingClientRect();
    menu.panel.style.maxWidth = `${card.width - 16}px`;
    const left = Math.min(anchor.left, card.right - menu.panel.offsetWidth - 8);
    menu.panel.style.left = `${Math.max(card.left + 8, left) - anchor.left}px`;
  });
  let previous;
  function sync() {
    trigger.disabled = Boolean(view.busy);
    note.hidden = !view.run;
    const agent = view.thread?.agent || view.selection?.agent || "codex";
    const savedMode = view.thread?.sandbox_mode;
    const savedApproval = view.thread?.approval_policy;
    const hasNativeWindow = nativeDirectWindow();
    const modes = agent === "codex" ? [...(hasNativeWindow ? ["follow_native"] : []),
      "read_only", "workspace_write", "full_access"] :
      agent === "antigravity" ? ["default", "full_access"] :
      ["default", "read_only", "workspace_write", "full_access"];
    const disabled = (mode) => {
      if (mode === "default") return agent === "dsh" && savedMode === "danger-full-access" ?
        "原会话使用完全权限，需要明确选择" : "";
      if (directPermissionRequiresWindow(agent, mode) && !hasNativeWindow) return "此权限可在本机 Mac App 中选择";
      if (agent === "dsh" && savedMode !== undefined) {
        const nativeMode = mode === "full_access" ? "danger-full-access" : mode.replaceAll("_", "-");
        if ((savedMode && savedMode !== nativeMode) ||
            (mode === "full_access" && (savedMode !== nativeMode || savedApproval !== "never"))) return "请以此权限新建对话";
      }
      return "";
    };
    let mode = view.permissionMode || "default";
    if (mode !== "default" && (!modes.includes(mode) || disabled(mode))) {
      view.permissionMode = undefined;
      mode = "default";
    }
    const displayMode = (value) => value === "default" && agent === "codex" ? "workspace_write" : value;
    const selected = displayMode(view.permissionMode || directDefaultPermission(agent, hasNativeWindow) || mode);
    const nativeMode = direct.catalog?.codex?.native_permission_mode;
    const shown = selected === "follow_native" && nativeMode && nativeMode !== "default" ? nativeMode : selected;
    const title = disabled(selected) ? "选择权限" : permissionLabels[shown];
    const active = direct.runs.get(view.run)?.turn;
    const label = `权限模式：${title}`;
    trigger.setAttribute("aria-label", label);
    syncPendingDirectChange(trigger, label, Boolean(active && selected !== displayMode(active.permission_mode ?? "default")));
    const signature = JSON.stringify([agent, savedMode, savedApproval, hasNativeWindow, selected, shown, Boolean(view.thread)]);
    if (signature === previous) return;
    previous = signature;
    trigger.classList.toggle("dsh-full-access", shown === "full_access");
    replace(trigger, icon("shield"), el("span", "dsh-permission-label", title), icon("chevron"));
    const details = {
      follow_native: "采用本机 Codex 当前权限设置",
      default: agent === "antigravity" ? "需要确认的工具请求会被取消" : "沿用本机对话的默认设置",
      read_only: "可以读取文件，禁止文件修改",
      workspace_write: "可修改会话目录和已添加的目录",
      full_access: agent === "dsh" ? "跳过审批，原生会话保留此权限" : "按系统权限执行，跳过审批"
    };
    replace(menu.panel, note, ...modes.map((choice) => {
      const reason = disabled(choice);
      const row = button(el("span", "dsh-permission-option-label", permissionLabels[choice],
        el("small", null, reason || details[choice])), () => {
        view.permissionMode = choice === "default" || choice === "follow_native" ? undefined : choice;
        view.collaborationRequest = null;
        closeComposerPopover(true);
        sync();
      }, "dsh-option dsh-permission-option");
      row.disabled = Boolean(reason);
      row.title = reason || details[choice];
      row.setAttribute("aria-pressed", String(choice === selected && !reason));
      if (choice === selected && !reason) row.append(icon("check"));
      return row;
    }));
  }
  return {...menu, sync};
}

function selectedCodexModel(selection) {
  if (selection?.agent === "codex")
    return direct.catalog?.codex?.models?.find(model => model.id === selection.model);
}

function supportsPersistent(selection) {
  return selectedCodexModel(selection)?.supports_persistent === true;
}

// 普通档位保留在草稿中，发送和比较活动轮次时才转换成 Codex 原生参数。
function directEffort(selection) {
  return selection?.agent === "codex" && selection.persistent ? "persistent" : selection?.effort;
}

function composerModel(view, onScopeChange = () => {}) {
  const trigger = setControlLabel(button("", null, "dsh-model-trigger"), "选择 Agent 和模型");
  const picker = composerPopover("model-popover", trigger);
  const note = directPopoverNote();
  const effortTrigger = setControlLabel(button("", null, "dsh-effort-trigger"), "选择思考强度");
  const effortPicker = composerPopover("effort-popover", effortTrigger);
  let fastSyncSeq = 0;
  let fastSyncPending = 0;
  async function setFastMode(enabled) {
    if (selection.agent !== "codex" || !agentSupports(selection.agent, "fast_mode")) return;
    const previous = selection.fast_mode;
    const seq = ++fastSyncSeq;
    fastSyncPending += 1;
    update({...selection, fast_mode: enabled});
    if (direct.catalog?.codex) {
      direct.catalog.codex.fast_mode = enabled;
      direct.catalog.codex.service_tier = enabled ? "priority" : null;
    }
    try {
      const result = await request("/v2/direct/codex-fast-mode", {method: "POST", body: {fast_mode: enabled}});
      if (seq !== fastSyncSeq) return;
      const confirmed = Boolean(result?.fast_mode);
      if (direct.catalog?.codex) {
        direct.catalog.codex.fast_mode = confirmed;
        direct.catalog.codex.service_tier = result?.service_tier ?? (confirmed ? "priority" : null);
      }
      if (selection.agent === "codex" && selection.fast_mode !== confirmed) {
        update({...selection, fast_mode: confirmed});
      }
    } catch (error) {
      if (seq !== fastSyncSeq) return;
      if (direct.catalog?.codex) {
        direct.catalog.codex.fast_mode = previous;
        direct.catalog.codex.service_tier = previous ? "priority" : null;
      }
      if (selection.agent === "codex") update({...selection, fast_mode: previous});
      notice(error.message || "无法同步 Codex 快速模式");
    } finally {
      fastSyncPending = Math.max(0, fastSyncPending - 1);
    }
  }
  const fastTrigger = setControlLabel(button(icon("bolt"), () => {
    void setFastMode(!selection.fast_mode);
  }, "dsh-fast-trigger"), "快速模式");
  const persistentTrigger = setControlLabel(button(icon("infinity"), () => {
    setPersistent(!selection.persistent);
  }, "dsh-persistent-trigger"), "持续模式");
  const persistentMode = toggleSwitch("持续模式", false, enabled => {
    setPersistent(enabled);
    persistentMode.control.focus({preventScroll: true});
  });
  const persistentHint = el("p", "dsh-persistent-hint");
  const persistentSettings = el("div", "dsh-persistent-settings", persistentMode.row, persistentHint);
  const group = el("div", "dsh-model-group", picker.host, effortPicker.host, fastTrigger);
  const fastMode = toggleSwitch("快速模式", false, (fast_mode) => {
    void setFastMode(fast_mode);
    fastMode.control.focus({preventScroll: true});
  });
  let selection = {...view.selection, agent: view.thread?.agent || view.selection?.agent || "codex"};
  let missingModel, selectedModelName;
  let persistentVisible = false;
  const refreshing = new Set();

  function setPersistent(enabled) {
    if (view.busy || view.goalMode || (!supportsPersistent(selection) && (enabled || !selection.persistent))) return false;
    update({...selection, persistent: enabled});
    view.sync?.();
    return true;
  }

  function sync() {
    trigger.disabled = Boolean(view.busy);
    fastMode.control.disabled = fastTrigger.disabled = Boolean(view.busy || selection.fast_mode === undefined);
    fastTrigger.hidden = !agentSupports(selection.agent, "fast_mode");
    fastTrigger.setAttribute("aria-pressed", String(Boolean(selection.fast_mode)));
    fastMode.control.setAttribute("aria-checked", String(Boolean(selection.fast_mode)));
    effortTrigger.disabled = Boolean(view.busy || !effortPicker.panel.childElementCount);
    note.hidden = !view.run;
    const turn = direct.runs.get(view.run)?.turn;
    const active = turn?.launchSelection ?? turn;
    const enabled = Boolean(selection.persistent);
    persistentTrigger.hidden = !enabled && !supportsPersistent(selection);
    persistentTrigger.disabled = persistentMode.control.disabled = Boolean(view.busy || view.goalMode);
    persistentTrigger.setAttribute("aria-pressed", String(enabled));
    persistentMode.control.setAttribute("aria-checked", String(enabled));
    const modeChanged = Boolean(active && (active.effort === "persistent") !== enabled);
    syncPendingDirectChange(persistentTrigger, enabled ? "关闭持续模式，恢复普通思考强度" :
      "开启持续模式，适合多步任务，可能消耗更多额度", modeChanged);
    syncPendingDirectChange(trigger, selectedModelName, Boolean(active && (selection.model ?? null) !== (active.model ?? null)));
    syncPendingDirectChange(effortTrigger, enabled ? "持续模式已开启，思考强度固定" : "选择思考强度",
      Boolean(active && (directEffort(selection) ?? null) !== (active.effort ?? null)));
  }

  function option(label, className, selected, action, disabled = false) {
    const row = button(label, action, className);
    row.setAttribute("aria-pressed", String(selected));
    row.disabled = disabled;
    if (selected && !className.split(/\s+/).includes("dsh-segment")) row.append(icon("check"));
    return row;
  }

  function update(requested) {
    const agent = requested.agent;
    const local = direct.catalog?.[agent] || {};
    const models = local.models?.length ? local.models :
      local.available && !local.loading ? [{id: "follow_client", label: "跟随客户端", efforts: []}] : [];
    const base = requested.model?.replace(/\[1m\]$/, "");
    const model = requested.model ? models.find((item) => item.id === requested.model) ||
      (agent === "claude_code" && models.find((item) => item.id.replace(/\[1m\]$/, "") === base)) :
      models.find((item) => item.id === local.default_model) || models[0];
    const levels = (model?.efforts || []).filter(level => level !== "persistent");
    const persistent = agent === "codex" && (requested.persistent === true || requested.effort === "persistent");
    const fallback = model?.id === local.default_model ? local.default_effort : null;
    const effort = [requested.effort, fallback, model?.default_effort, levels[0]].find((level) => levels.includes(level)) || null;
    const supportsFast = agentSupports(agent, "fast_mode");
    // 首屏先画输入框。目录未到时保留未选择状态，不能把占位的 false 当成用户主动关闭。
    const fast = supportsFast && (requested.fast_mode ?? (direct.catalog?.[agent] ? Boolean(local.fast_mode) : undefined));
    missingModel = Boolean(requested.model && !model);
    selection = {agent, model: model?.id ?? requested.model,
      effort: model ? effort : requested.effort === "persistent" ? null : requested.effort, fast_mode: fast,
      ...(persistent ? {persistent: true} : {})};
    view.selection = selection;

    const modelName = missingModel ? `${modelLabel({id: requested.model})}（当前配置）` :
      modelLabel(model) || (!direct.catalog || local.loading ? "读取模型…" : "无可用模型");
    const agentPrefix = `${directAgents[agent]} · `;
    selectedModelName = modelName.startsWith(agentPrefix) ? modelName : agentPrefix + modelName;
    const displayName = modelLabel(model || {id: requested.model});
    const modelId = selection.model;
    const shortName = shortModelName(displayName === modelId ? "" : displayName, modelId) || modelName;
    replace(trigger, icon(agent), el("span", "dsh-model-name dsh-truncate",
      shortName + (missingModel ? "（当前配置）" : "")), icon("chevron"));
    const effortLabel = (value) => value === "xhigh" ? "XHigh" : value[0].toUpperCase() + value.slice(1);
    const normalEffort = selection.effort ? effortLabel(selection.effort) : "默认";
    const effortName = persistent ? "持续" : normalEffort;
    replace(effortTrigger, el("span", "dsh-effort-name", effortName), icon("chevron"));
    group.title = `${selectedModelName} · ${effortName}`;

    const segments = el("div", "dsh-segments", ...Object.entries(directAgents).map(([id, name]) =>
      option(name, "dsh-segment", id === agent, () => {
        if (id !== agent) {
          update({agent: id});
          onScopeChange();
        }
        refreshModels();
      }, Boolean(view.thread))));
    const modelList = el("div", "dsh-model-list", ...models.map((item) => {
      const row = option(modelLabel(item), "dsh-option", item.id === model?.id, () => {
        if (item.id !== selection.model) {
          update({agent, model: item.id, fast_mode: fast});
          view.sync?.();
        }
        closeComposerPopover(true);
      });
      row.title = item.id;
      return row;
    }));
    if (missingModel) modelList.prepend(el("p", "dsh-model-hint", modelName));
    if (!models.length) modelList.append(el("p", "dsh-model-hint", local.loading ? "正在读取本机模型…" : "本机无可用模型"));
    if (agent === "antigravity" && models.length === 1 && models[0].id === "follow_client") {
      if (local.loading) {
        const loading = el("p", "dsh-model-hint", "正在加载模型… 可先用「跟随客户端」");
        loading.setAttribute("role", "status");
        modelList.append(loading);
      } else {
        const message = local.loadError ? "模型列表暂时不可用，可先用「跟随客户端」" : "未读到模型，请检查 Antigravity 登录和网络";
        modelList.append(el("p", "dsh-model-hint", message),
          button("重试读取模型", () => void refreshModels("antigravity", true), "dsh-option"));
      }
    }
    replace(picker.panel, note, segments, modelList);
    const effortOptions = levels.map((level) => option(effortLabel(level), "dsh-option", level === effort, () => {
      update({...selection, effort: level});
      view.sync?.();
      closeComposerPopover(true);
    }));
    const showPersistent = persistent || supportsPersistent(selection);
    if (persistentVisible !== showPersistent) {
      replace(group, picker.host, effortPicker.host, showPersistent ? persistentTrigger : null, fastTrigger);
      persistentVisible = showPersistent;
    }
    replace(persistentHint, persistent ? (supportsPersistent(selection) ?
      `思考强度已固定，关闭后恢复 ${normalEffort}。` : "当前模型已不支持，请关闭后再发送。") :
      "适合多步任务，可能消耗更多额度。");
    effortPicker.panel.classList.toggle("has-persistent", showPersistent);
    replace(effortPicker.panel, showPersistent ? persistentSettings : null,
      ...(persistent ? [] : effortOptions), supportsFast ? fastMode.row : null);
    sync();
  }

  async function refreshModels(agent = selection.agent, retry = false) {
    const recoverCodex = agent === "codex" && needsCodexRefresh(selectedCodexModel(selection));
    const freshCodex = !recoverCodex && agent === "codex" && direct.catalog?.codex &&
      (!direct.catalogUpdatedAt || Date.now() - direct.catalogUpdatedAt < 30000);
    if (refreshing.has(agent) || freshCodex) return;
    refreshing.add(agent);
    try {
      if (agent === "antigravity") {
        const pending = refreshAgyCatalog(retry);
        if (trigger.isConnected && selection.agent === agent && direct.catalog?.antigravity?.loading) update(selection);
        await pending;
        if (trigger.isConnected && selection.agent === agent) update(selection);
        return;
      }
      for (let attempt = 0; attempt < 30 && trigger.isConnected && selection.agent === agent; attempt++) {
        const catalog = await readCatalog(recoverCodex);
        if (trigger.isConnected && selection.agent === agent) update(selection);
        if (!catalog[agent]?.loading) return;
        await new Promise((resolve) => setTimeout(resolve, 750));
      }
    } catch (error) {
      if (selection.agent === agent) notice(error.message);
    }
    finally { refreshing.delete(agent); }
  }
  async function syncExternalCodexFastMode() {
    if (!trigger.isConnected) {
      window.removeEventListener?.("focus", syncExternalCodexFastMode);
      return;
    }
    // 首次目录交给 hydrateDirectComposer 合并，避免同一请求的 focus 回调覆盖恢复草稿。
    if (!direct.catalog?.codex || selection.agent !== "codex" || !agentSupports(selection.agent, "fast_mode") ||
        view.busy || fastSyncPending > 0) return;
    const seq = fastSyncSeq;
    try {
      const catalog = await readCatalog();
      if (!trigger.isConnected || seq !== fastSyncSeq || fastSyncPending > 0 || selection.agent !== "codex") return;
      const latest = agentSupports(selection.agent, "fast_mode", catalog) && Boolean(catalog?.codex?.fast_mode);
      update({...selection, fast_mode: latest});
    } catch {}
  }
  window.addEventListener?.("focus", syncExternalCodexFastMode);
  effortTrigger.addEventListener("click", () => {
    if (!effortPicker.panel.hidden && needsCodexRefresh(selectedCodexModel(selection))) void refreshModels();
  });
  trigger.addEventListener("click", async () => {
    if (picker.panel.hidden) return;
    if (!direct.catalog) {
      try { await readCatalog(); } catch (error) { notice(error.message); return; }
      if (!trigger.isConnected || picker.panel.hidden) return;
      update(selection);
    }
    void refreshModels("antigravity");
    if (selection.agent !== "antigravity") void refreshModels();
  });
  update(selection);
  return {...picker, group, effortPicker, setPersistent, refresh: () => update(view.selection), sync, value() {
    if (missingModel) throw new Error("原会话模型不在本机目录中，请重新选择模型");
    if (!selection.model) throw new Error("请在本机配置可用模型");
    if (selection.persistent && !supportsPersistent(selection))
      throw new Error("当前模型已不支持持续模式，请关闭持续模式或更换模型");
    return selection;
  }};
}

function directMentionFragment(value, start, end, files = false, fileAt = -1) {
  if (start !== end || !start) return null;
  const at = value.lastIndexOf("@", start - 1);
  if (at < 0 || (at !== fileAt && at > 0 && /[A-Za-z0-9_.%+@/\\-]/.test(value[at - 1]))) return null;
  const query = value.slice(at + 1, start);
  const allowed = files ? /^[\p{L}\p{M}\p{N}_:./ -]{0,120}$/u : /^[\p{L}\p{M}\p{N}_: -]{0,120}$/u;
  if (query.startsWith(" ") || !allowed.test(query)) return null;
  return {at, end: start, query};
}

const mentionSearch = (value) => value.trim().toLowerCase().replace(/ +/g, " ");
const repeatedMentionLabel = (target, targets) =>
  targets.some((item) => item !== target && mentionSearch(item.label) === mentionSearch(target.label));

function directMentionChoices(fragment, targets) {
  const text = mentionSearch(fragment.query);
  const explicit = /^(agent|role):(.*)$/.exec(text);
  const kind = explicit?.[1];
  const query = (explicit ? explicit[2] : text).trim();
  const choices = targets.filter((target) => !kind || target.kind === kind);
  if (fragment.query.endsWith(" ") && choices.some((target) => mentionSearch(kind ? target.id : target.label) === query))
    return [];
  return choices.filter((target) =>
    mentionSearch(target.id).startsWith(query) || mentionSearch(target.label).includes(query));
}

function directMentionReplacement(value, fragment, target, targets) {
  const aliases = targets.flatMap((item) => [item.label, `${item.kind}:${item.id}`]);
  const reference = value.slice(fragment.at + 1);
  const lower = reference.toLowerCase();
  const original = aliases.filter((alias) => lower.startsWith(alias.toLowerCase()) &&
    !/[\p{L}\p{M}\p{N}_-]/u.test(reference[alias.length] || ""))
    .sort((a, b) => b.length - a.length)[0];
  let end = Math.max(fragment.end, fragment.at + 1 + (original?.length || 0));
  if (end === fragment.end) {
    const rest = value.slice(end).match(/^[\p{L}\p{M}\p{N}_:-]+/u)?.[0] || "";
    const prefix = (fragment.query + rest).toLowerCase();
    if (rest && aliases.some((alias) => alias.toLowerCase().startsWith(prefix))) end += rest.length;
  }
  const label = mentionSearch(target.label);
  const useIdentifier = /^(agent|role):/.test(mentionSearch(fragment.query)) ||
    /^(agent|role):/.test(label) || repeatedMentionLabel(target, targets);
  if (value[end] === " ") end++;
  return {start: fragment.at, end,
    text: `@${useIdentifier ? `${target.kind}:${target.id}` : target.label} `};
}

function directCollaborationScope(view) {
  return {workspace: view.thread?.workspace || view.workspace, owner: view.thread?.agent || view.selection?.agent};
}

function mentionRoster(payload) {
  return Array.isArray(payload?.targets) ? payload.targets.filter((item) => item &&
    ["agent", "role"].includes(item.kind) && typeof item.id === "string" &&
    typeof item.label === "string" && item.label.trim()) : [];
}

function moveCollaborationSelections(selections, before, after) {
  if (!selections?.length || before === after) return selections || [];
  let prefix = 0, suffix = 0;
  const shortest = Math.min(before.length, after.length);
  while (prefix < shortest && before[prefix] === after[prefix]) prefix++;
  while (suffix < shortest - prefix && before[before.length - 1 - suffix] === after[after.length - 1 - suffix]) suffix++;
  const shift = after.length - before.length;
  return selections.flatMap((selection) => {
    if (selection.end <= prefix) return [selection];
    if (selection.start >= before.length - suffix)
      return [{...selection, start: selection.start + shift, end: selection.end + shift}];
    return [];
  });
}

function addressableText(value) {
  const blank = (part) => part.replace(/[^\n]/g, " ");
  let fence = null;
  let quoted = false;
  const lines = value.replace(/<(blockquote|pre|code)\b[^>]*>[\s\S]*?(?:<\/\1\s*>|$)/gi, blank)
    .split(/(?<=\n)/g).map((line) => {
      const delimiter = /^ {0,3}(`{3,}|~{3,})([^\n]*)/.exec(line);
      if (fence) {
        if (delimiter && delimiter[1][0] === fence[0] && delimiter[1].length >= fence.length && !delimiter[2].trim())
          fence = null;
        return blank(line);
      }
      if (!line.trim()) { quoted = false; return line; }
      if (/^ {0,3}>/.test(line)) { quoted = true; return blank(line); }
      if (delimiter) { fence = delimiter[1]; quoted = false; return blank(line); }
      if (/^(?: {4}| {0,3}\t)/.test(line) || /^ {0,3}\[[^\]\r\n]+\]:/.test(line) ||
          (quoted && !/^ {0,3}(?:#{1,6}\s|[-+*]\s|\d+[.)]\s)/.test(line))) return blank(line);
      quoted = false;
      return line;
    });
  return lines.join("").replace(/(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)/g, blank)
    .replace(/“[^”\n]*”|‘[^’\n]*’|「[^」\n]*」|『[^』\n]*』|«[^»\n]*»|"[^"\n]*"|(?<![\p{L}\p{N}])'[^'\n]*'(?![\p{L}\p{N}])/gu, blank)
    .replace(/!?\[[^\[\]\r\n]*\](?:\((?:\\.|[^()\n]|\([^()\n]*\))*\)|\[[^\[\]\r\n]*\])/g, blank)
    .replace(/[\p{L}\p{N}_.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/gu, blank);
}

const mentionAddressSeparator = /^[\s、，,]+/;
const addressAssignment = /(?:请|麻烦|拜托|让|由|叫|找|安排|交给|交由|委派给|委托给|用|\b(?:please|ask|have|let|delegate[ \t]+to))[ \t]*(?=@)/giu;
const cancelledAddress = /^(?:(?:先|暂时|现在|这轮|本轮)\s*)?(?:请\s*)?(?:不要|不用|无需|不必|不需要|别|勿|禁止)\s*(?:(?:启动|运行|调用|叫)(?:\s*(?:本轮|这次|此任务|本次协作|协作|(?:这个\s*)?(?:Bot|搭档)|它))?\s*$|参与|接手|回复|响应|委派|派单|(?:做|执行|处理)(?:这件事|此任务|本轮))/iu;
const cancelledAddressEnglish = /^(?:please\s+)?(?:do not|don['’]t|never)\s+(?:start|run|invoke|reply|delegate)(?:\s+(?:this|at all|now))?\s*$/iu;
const exampleAddress = /^(?:这段|此处|以下|下文|这)?(?:是|只是|仅是|仅为|用作)?(?:一个|个)?\s*(?:示例|举例|例如|比如|例子|举个例子|假如|假设|演示|用法|语法|引用|for example\b|such as\b|suppose\b|e\.g\.)/iu;

function addressAllowedAt(visible, at) {
  if (visible[at] !== "@" || /[A-Za-z0-9_./\\%+@-]/.test(visible[at - 1] || "")) return false;
  const sentences = visible.slice(0, at).split(/[。；;！？!?\n]|(?<!e\.g)(?<!i\.e)\.(?=\s|$)/iu);
  const sentence = sentences.at(-1).trim();
  const clauses = sentence.split(/[，,]/u);
  const clause = clauses.at(-1).trim();
  const previous = clauses.at(-2)?.trim() || "";
  const heading = sentences.at(-2)?.trim() || "";
  const denied = /(?:不要|不用|无需|不必|不需要|不允许|不可以|不能|不想|不是|请勿|禁止|不再|暂不)\s*(?:(?:再|先|去|主动|尝试|帮我|替我)\s*)*(?:(?:把|将).{0,30}(?:交给|交由|委派给|委托给)\s*|(?:让|请|叫|喊|使用|用|找|派|调用|启动|运行|安排|交给|交由|委派给?|委托给?)\s*)?$/u.test(clause) ||
    /(?:^|[ \t：:]|现在|暂时|先)(?:请)?(?:别|勿)\s*(?:(?:把|将).{0,30}(?:交给|交由|委派给|委托给)\s*|(?:让|叫|找|使用|用|调用|启动|交给|交由|委派给?|委托给?)\s*)?$/u.test(clause) ||
    /\b(?:do not|don['’]t|never|no need to|not asking)\s*(?:(?:ask|use|call|run|have|let|delegate to)\s*)?$/iu.test(clause);
  const discussion = /要不要|是否|可不可以|能否|如何|怎么|(?:查|寻)找|(?:考虑|讨论)(?:让|请|用|交给)|\b(?:consider|wonder whether|talk about)\b/iu.test(clause);
  return !denied && !discussion && !cancelledAddress.test(previous) && !cancelledAddressEnglish.test(previous) &&
    !exampleAddress.test(sentence) && !exampleAddress.test(clause) &&
    !(/[:：]$/.test(heading) && exampleAddress.test(heading));
}

function prepareDirectAddressing(text, selections, scope) {
  if (!text.includes("@")) return null;
  const visible = addressableText(text);
  const start = /^(?:[ \t\r\n]*)(?:(?:请|麻烦|让)[ \t]*)?(?=@)/u.exec(text)?.[0].length;
  const manual = new Set();
  function addManual(at) {
    const raw = visible.slice(at);
    const path = !/^@(agent|role):/i.test(raw) && /^@[^\s，,、]+[./\\][^\s，,、]*/u.test(raw);
    if (!path && addressAllowedAt(visible, at)) manual.add(at);
  }
  if (start != null) addManual(start);
  for (const assignment of visible.matchAll(addressAssignment)) {
    addManual(assignment.index + assignment[0].length);
  }
  const scopeKey = JSON.stringify(scope);
  const picked = (selections || []).filter((entry) => entry.scope === scopeKey &&
    visible.slice(entry.start, entry.end) === entry.token && addressAllowedAt(visible, entry.start));
  return manual.size || picked.length ? {visible, manual, picked} : null;
}

function directAddressAt(text, at, targets) {
  const raw = text.slice(at + 1);
  const explicit = /^(agent|role):([A-Za-z0-9_-]*)/i.exec(raw);
  const boundary = (end) => !/[A-Za-z0-9_/\\%+@-]/.test(raw[end] || "") &&
    !/^\.[A-Za-z0-9_.-]/.test(raw.slice(end, end + 2));
  if (explicit) {
    if (!boundary(explicit[0].length)) return {end: at + 1 + (raw.match(/^[^\s、，,]+/)?.[0].length || explicit[0].length),
      options: []};
    return {end: at + 1 + explicit[0].length, options: targets.filter((target) =>
      target.kind === explicit[1].toLowerCase() && target.id === explicit[2].toLowerCase())};
  }
  const matching = targets.filter((target) =>
    raw.slice(0, target.label.length).toLowerCase() === target.label.toLowerCase() && boundary(target.label.length));
  if (!matching.length) return null;
  const longest = Math.max(...matching.map((target) => target.label.length));
  return {end: at + 1 + longest, options: matching.filter((target) => target.label.length === longest)};
}

function explicitTaskText(text, end, targets) {
  let next = text.slice(end).replace(/^[\s、，,:：。;；]+/u, "");
  while (next.startsWith("@")) {
    const address = directAddressAt(next, 0, targets);
    if (!address) break;
    next = next.slice(address.end).replace(/^[\s、，,:：。;；]+/u, "");
  }
  const clause = next.split(/[。；;！？!?，,\r\n]/u, 1)[0].trim();
  return !cancelledAddress.test(clause) && !cancelledAddressEnglish.test(clause) &&
    !exampleAddress.test(clause) && !clause.startsWith("@") && /[\p{L}\p{N}]/u.test(clause);
}

function resolveDirectAddressing(prepared, targets) {
  if (!prepared) return [];
  const {visible, manual, picked} = prepared;
  const found = new Map();
  function remember(at, address, requested) {
    if (!explicitTaskText(visible, address?.end ?? requested.end, targets)) return;
    const token = visible.slice(at, address?.end ?? requested.end);
    if (address?.options.length > 1) throw new Error(`Bot「${token}」重名，请从候选选择或使用显式标识。`);
    const target = address?.options[0];
    if (!target || (requested && (target.id !== requested.id || target.kind !== requested.kind))) {
      throw new Error(`Bot「${token}」已变化或不存在，请重新选择。`);
    }
    if (!target.available) throw new Error(`Bot「${target.label}」当前不可用。`);
    const key = `${target.kind}:${target.id}`;
    if (!found.has(key)) found.set(key, {at, target});
  }
  const visited = new Set();
  for (const start of manual) {
    let at = start;
    while (at !== null && !visited.has(at)) {
      visited.add(at);
      const address = directAddressAt(visible, at, targets);
      if (!address) break;
      remember(at, address, null);
      const separator = mentionAddressSeparator.exec(visible.slice(address.end));
      const next = address.end + (separator?.[0].length || 0);
      at = separator && visible[next] === "@" ? next : null;
    }
  }
  for (const selection of picked) remember(selection.start, directAddressAt(visible, selection.start, targets), selection);
  return [...found.values()].sort((a, b) => a.at - b.at).map(({target}) => target);
}

async function submitDirectPayload(view, body, original) {
  const scope = view.grantScope;
  const collaborating = Boolean(body.collaboration_targets?.length);
  const permission = directPermissionRequiresWindow(body.agent, body.permission_mode);
  if (!collaborating) view.collaborationRequest = null;
  if (!collaborating && !permission) {
    return request("/v2/direct/send", {body, scope});
  }
  const bridge = window.webkit?.messageHandlers?.steepMentionGrant;
  if (!bridge?.postMessage) throw new Error(permission ? "请在本机 OneSteep 中使用此权限。" :
    "请在本机 OneSteep 中点名 Bot 发起协作。");
  let payload = body;
  if (collaborating) {
    const fingerprint = JSON.stringify([scope, original, body]);
    if (view.collaborationRequest?.fingerprint !== fingerprint)
      view.collaborationRequest = {id: crypto.randomUUID(), fingerprint};
    payload = {...body, collaboration_request_id: view.collaborationRequest.id};
  }
  const encodedBody = JSON.stringify(payload);
  let grant;
  try { grant = await bridge.postMessage({scope, body: encodedBody}); }
  catch (problem) { throw new Error(`无法授权本次发送 · ${problem.message || problem}`); }
  if (typeof grant !== "string" || !grant.trim()) throw new Error("本机窗口未返回发送凭据，请重试。");
  return request("/v2/direct/send", {body: payload, encodedBody, scope, mentionGrant: grant});
}

function directReplayEvents(run, replay, early) {
  const events = new Map();
  for (const event of [...(Array.isArray(replay) ? replay : []), ...(early || [])]) {
    if (event?.run_id === run && Number.isInteger(event.cursor)) events.set(event.cursor, event);
  }
  return [...events.values()].sort((a, b) => a.cursor - b.cursor);
}

function directMentionPicker(input, view, onChoice = () => {}, onRoster = () => {}, onFile = null) {
  const panel = el("div", "dsh-popover dsh-mention-popover");
  const list = el("ul", "dsh-mention-list");
  const status = el("p", "dsh-model-hint");
  panel.append(status, list);
  panel.hidden = true;
  list.id = "direct-mention-targets";
  list.setAttribute("role", "list");
  list.setAttribute("aria-label", "Bot 和项目文件");
  status.setAttribute("role", "status");
  input.setAttribute("aria-controls", list.id);
  input.setAttribute("aria-autocomplete", "list");
  let composing = false;
  let dismissed = "";
  let key = "";
  let loading = null;
  let fileRequest = null;
  let fileKey = "";
  let fileOptions = [];
  let catalog = null;
  let options = [];
  let active = -1;
  let painted = null;
  let blurTimer = null;
  let fileAt = -1;
  const popup = {input, panel, reset};

  function scope() {
    return directCollaborationScope(view);
  }

  function availableHere() {
    const {workspace, owner} = scope();
    return input.isConnected && !composing && direct.active && direct.view === view &&
      workspace && owner && !view.busy && (!view.run || onFile) && !direct.popover;
  }

  function signature() {
    return JSON.stringify([scope(), input.value, input.selectionStart, input.selectionEnd]);
  }

  function hide() {
    panel.hidden = true;
    if (direct.mention === popup) direct.mention = null;
    input.removeAttribute("aria-activedescendant");
    painted = null;
    options = [];
    active = -1;
  }

  function show() {
    panel.hidden = false;
    direct.mention = popup;
  }

  function cancelBlur() {
    clearTimeout(blurTimer);
    blurTimer = null;
  }

  function reset() {
    cancelBlur();
    hide();
    loading?.abort();
    loading = null;
    catalog = null;
    key = "";
    fileRequest?.abort();
    fileRequest = null;
    fileKey = "";
    fileOptions = [];
    fileAt = -1;
    message(status);
  }

  function mark(index, scroll = false) {
    active = index;
    for (const [position, row] of Array.from(list.children).entries()) {
      const control = row.querySelector("button");
      const selected = position === index;
      control.setAttribute("aria-current", String(selected));
      control.setAttribute("aria-pressed", String(selected));
      replace(control, ...row.mentionContents, selected ? row.mentionCheck : null);
    }
    const row = list.children[index];
    if (row) {
      input.setAttribute("aria-activedescendant", row.querySelector("button").id);
      if (scroll) row.scrollIntoView({block: "nearest"});
    } else input.removeAttribute("aria-activedescendant");
  }

  function choose(target, stamp = painted) {
    if (!stamp || stamp !== painted || panel.hidden || !target?.available || !availableHere() ||
        input.value !== stamp.value || JSON.stringify(scope()) !== stamp.scope) return;
    const focused = document.activeElement;
    if (focused === input) {
      if (input.selectionStart !== stamp.fragment.end || input.selectionEnd !== stamp.fragment.end) return;
    } else if (!panel.contains(focused) && blurTimer === null) return;
    const file = target.kind === "file";
    if (file && !onFile(target)) return;
    const {text, start, end} = file ? {text:"", start:stamp.fragment.at, end:stamp.fragment.end} :
      directMentionReplacement(input.value, stamp.fragment, target, catalog);
    if (input.value.length - end + start + text.length > input.maxLength) return;
    input.setRangeText(text, start, end, "end");
    dismissed = signature();
    reset();
    input.focus({preventScroll: true});
    input.setSelectionRange(start + text.length, start + text.length);
    dismissed = signature();
    input.dispatchEvent(new Event("input", {bubbles: true}));
    if (!file) onChoice({scope: stamp.scope, start, end: start + text.length - 1,
      token: text.slice(0, -1), kind: target.kind, id: target.id});
  }

  function paint(fragment) {
    message(status);
    const previous = options[active];
    const fileOnly = fileAt === fragment.at;
    options = [...(view.run || fileOnly ? [] : directMentionChoices(fragment, catalog || [])), ...fileOptions];
    if (!options.length && (loading || fileRequest)) {
      replace(list);
      message(status, fileRequest ? "正在查找项目文件…" : "正在读取 Bot…");
      show();
      return;
    }
    if (!options.length && !fileOnly) { hide(); return; }
    if (!options.length) message(status, fragment.query ? "未找到匹配的项目文件" : "输入文件名查找项目文件");
    const stamp = {fragment, value: input.value, scope: JSON.stringify(scope())};
    painted = stamp;
    replace(list, ...options.map((target, index) => {
      const option = button("", () => choose(target, stamp), "dsh-mention-option");
      option.id = `direct-mention-option-${index}`;
      option.setAttribute("data-kind", target.kind);
      option.tabIndex = -1;
      option.disabled = !target.available;
      option.addEventListener("mousedown", (event) => event.preventDefault());
      const kind = target.kind === "file" ? target.relative : botLabel;
      const identifier = target.kind !== "file" && repeatedMentionLabel(target, catalog) ? ` · @${target.kind}:${target.id}` : "";
      const avatar = target.kind === "role" ?
        workspaceRoleAvatar({name: target.label, avatar: target.avatar}, "mention-role-avatar") :
        target.kind === "file" ? icon("document") : null;
      const label = el("span", "dsh-mention-label", avatar, el("span", "dsh-truncate", target.label));
      option.append(label,
        el("small", "dsh-mention-kind", kind + identifier + (target.available ? "" : " · 不可用")));
      option.title = target.relative || target.purpose || target.label;
      const check = icon("check");
      check.classList.add("dsh-mention-check");
      const row = el("li", null, option);
      row.mentionContents = Array.from(option.children);
      row.mentionCheck = check;
      return row;
    }));
    show();
    const preserved = options.findIndex(target => target.kind === previous?.kind && target.id === previous.id);
    mark(preserved >= 0 ? preserved : options.findIndex((target) => target.available));
  }

  function searchFiles(fragment) {
    if (!onFile) return;
    const q = fragment.query.trim();
    if (!q || /^(agent|role):/i.test(q)) {
      fileRequest?.abort();
      fileRequest = null;
      fileKey = "";
      fileOptions = [];
      return;
    }
    const params = new URLSearchParams({...scope(), q});
    if (view.thread?.id) params.set("thread_id", view.thread.id);
    if (view.origin) params.set("origin", "1");
    if (fileKey === params.toString()) return;
    fileRequest?.abort();
    fileKey = params.toString();
    fileOptions = [];
    const controller = fileRequest = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const {files} = await request(`/v2/direct/project-files?${params}`, {signal: controller.signal});
        if (fileRequest === controller) fileOptions = (Array.isArray(files) ? files : []).map(item =>
          ({...item, kind: "file", available: true, id: item.path, label: item.name}));
      } catch {} finally {
        if (fileRequest === controller) { fileRequest = null; update(); }
      }
    }, 100);
    controller.signal.addEventListener("abort", () => clearTimeout(timer), {once: true});
  }

  function update() {
    if (!availableHere()) { reset(); return; }
    if (document.activeElement !== input && painted &&
        (panel.contains(document.activeElement) || blurTimer !== null)) {
      if (input.value !== painted.value || JSON.stringify(scope()) !== painted.scope) reset();
      return;
    }
    const fragment = document.activeElement === input ?
      directMentionFragment(input.value, input.selectionStart, input.selectionEnd, Boolean(onFile), fileAt) : null;
    if (!fragment || dismissed === signature()) { reset(); return; }
    const parameters = new URLSearchParams(scope());
    const fileOnly = fileAt === fragment.at;
    const nextKey = `${parameters}&at=${fragment.at}&fileOnly=${fileOnly}`;
    if (nextKey === key) {
      searchFiles(fragment);
      paint(fragment);
      return;
    }
    reset();
    key = nextKey;
    if (fileOnly) {
      fileAt = fragment.at;
      searchFiles(fragment);
      paint(fragment);
      return;
    }
    const controller = new AbortController();
    loading = controller;
    searchFiles(fragment);
    replace(list);
    message(status, "正在读取 Bot…");
    show();
    request(`/v2/direct/mention-targets?${parameters}`, {signal: controller.signal}).then(({targets}) => {
      if (loading !== controller || !input.isConnected) return;
      loading = null;
      catalog = mentionRoster({targets});
      onRoster({scope: JSON.stringify(scope()), targets: catalog});
      update();
    }).catch(() => {
      if (loading !== controller || !input.isConnected) return;
      loading = null;
      update();
    });
  }

  function onBlur(event) {
    const next = event.relatedTarget;
    if (next === input || (next && panel.contains(next))) return;
    if (next || !painted) { reset(); return; }
    // Accessible activation can blur the textarea before its click arrives, without a related target.
    cancelBlur();
    blurTimer = setTimeout(() => {
      blurTimer = null;
      if (document.activeElement !== input && !panel.contains(document.activeElement)) reset();
    }, 200);
  }

  input.addEventListener("compositionstart", () => { composing = true; reset(); });
  input.addEventListener("compositionend", () => { composing = false; update(); });
  input.addEventListener("focus", () => { cancelBlur(); update(); });
  input.addEventListener("blur", onBlur);
  panel.addEventListener("focusin", cancelBlur);
  panel.addEventListener("focusout", onBlur);
  input.addEventListener("click", update);
  input.addEventListener("select", update);
  input.addEventListener("keyup", (event) => {
    if (!event.isComposing && event.keyCode !== 229 &&
        ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) update();
  });
  return {panel, update, reset, insertFileMention() {
    if (input.value.length >= input.maxLength) return;
    input.focus({preventScroll: true});
    reset();
    dismissed = "";
    fileAt = input.selectionStart;
    input.setRangeText("@", fileAt, fileAt, "end");
    input.dispatchEvent(new Event("input", {bubbles: true}));
  }, onInput(event) {
    // Esc 只收起当前这次输入的候选，编辑后允许再次查找相同的名称。
    if (dismissed && dismissed !== signature()) dismissed = "";
    if (event.inputType === "insertFromPaste") {
      dismissed = signature();
      reset();
    } else if (!event.isComposing) update();
  }, keydown(event) {
    if (panel.hidden || composing || event.isComposing || event.keyCode === 229) return false;
    if (event.key === "Escape") {
      dismissed = signature();
      reset();
    } else if (event.key === "Enter" && !event.shiftKey && active >= 0) choose(options[active]);
    else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      const available = options.flatMap((target, index) => target.available ? [index] : []);
      if (!available.length) return false;
      const step = event.key === "ArrowDown" ? 1 : -1;
      mark(available[(available.indexOf(active) + step + available.length) % available.length], true);
    } else return false;
    event.preventDefault();
    return true;
  }};
}

function materialDraftText(draft, text = draft.text) {
  // Markdown 缩进代码中的斜杠和 @ 必须保留原位置，不能被提升为命令或点名。
  if (!draft.materials?.length || text !== draft.text)
    return /^(?: {4}| {0,3}\t)/.test(text) ? text.trimEnd() : text.trim();
  let result = "";
  let start = 0;
  for (const item of [...draft.materials].sort((a, b) => a.at - b.at)) {
    result += text.slice(start, item.at) + item.text;
    start = item.at;
  }
  return result + text.slice(start);
}

function moveDirectMaterials(materials, before, after) {
  if (!materials?.length || before === after) return;
  let prefix = 0;
  let suffix = 0;
  const shortest = Math.min(before.length, after.length);
  while (prefix < shortest && before[prefix] === after[prefix]) prefix++;
  while (suffix < shortest - prefix && before[before.length - 1 - suffix] === after[after.length - 1 - suffix]) suffix++;
  for (const item of materials) {
    if (item.at <= prefix) continue;
    item.at = item.at >= before.length - suffix ? item.at + after.length - before.length : prefix;
  }
}

function directDraftProblem(draft) {
  if (draft.paths.some(item => item.checking)) return "正在核对草稿中的附件";
  if (draft.paths.some(item => item.unavailable)) return "请移除或重新添加不可用的附件";
  if (quotedDraftText(draft).length > 25000) return "消息超过 25000 字。打开材料缩短内容，或分轮发送。";
  return "";
}

function directContextPathPayload({path, kind, projectWorkspace, projectIdentity}) {
  return projectIdentity ? {path, kind, project_workspace:projectWorkspace, project_identity:projectIdentity} : {path, kind};
}

function captureDirectDraft(view, selection) {
  return {id: crypto.randomUUID(), text: view.text, quotes: [...(view.quotes || [])],
    materials: (view.materials || []).map(item => ({...item})),
    files: [...view.files], paths: [...view.paths], selection: {...selection},
    permissionMode: view.permissionMode || directDefaultPermission(selection.agent), permissionSelectionVersion: 1,
    workspace: view.workspace, workspaceBinding:view.workspaceBinding, threadId:view.thread?.id,
    origin:Boolean(view.origin), grantScope: view.grantScope,
    collaborationSelections: [...(view.collaborationSelections || [])]};
}

function directDraftPermission(view, draft) {
  if (!draft.restored) return draft.permissionMode;
  // 恢复队列不能被当前输入框更宽的权限覆盖。旧版缺少显式授权标记时仍走原生默认值。
  const saved = draft.permissionMode;
  if (saved === "read_only" || view.permissionMode === "read_only") return "read_only";
  if (saved === "full_access") {
    if (view.permissionMode === "workspace_write") return "workspace_write";
    if (draft.selection.agent === "codex" && !draft.permissionSelectionVersion)
      return directDefaultPermission("codex");
  }
  return saved || directDefaultPermission(draft.selection.agent);
}

function clearDirectDraft(view) {
  Object.assign(view, {text: "", quotes: [], materials: [], paths: [], files: [], collaborationSelections: [], collaborationRequest: null});
}

function cloneDirectDraft(draft) {
  return {
    ...draft,
    id: crypto.randomUUID(),
    quotes: [...(draft.quotes || [])],
    materials: (draft.materials || []).map(item => ({...item})),
    files: [...(draft.files || [])],
    paths: [...(draft.paths || [])],
    selection: {...draft.selection},
    collaborationSelections: [...(draft.collaborationSelections || [])],
  };
}

function restoreDirectTurnToComposer(view, turn) {
  if (!turn?.retryDraft || view.run || view.busy) return;
  const source = cloneDirectDraft(turn.retryDraft);
  view.text = view.text ? `${source.text}\n${view.text}` : source.text;
  view.quotes = [...source.quotes, ...(view.quotes || [])];
  view.materials = [...source.materials, ...(view.materials || [])];
  view.files = [...source.files, ...(view.files || [])];
  view.paths = [...source.paths, ...(view.paths || [])];
  view.collaborationSelections = [...source.collaborationSelections, ...(view.collaborationSelections || [])];
  const idx = view.turns.indexOf(turn);
  if (idx >= 0) view.turns.splice(idx, 1);
  if (direct.view === view) {
    renderDirect();
    document.querySelector(".dsh-composer-input")?.focus();
  }
}

async function retryDirectTurn(view, turn) {
  if (!turn?.retryDraft || view.run || view.busy) return;
  const retry = cloneDirectDraft(turn.retryDraft);
  retry.threadId = view.thread?.id ?? retry.threadId;
  if (view.selection?.agent === retry.selection.agent) retry.selection = {...view.selection};
  if (view.permissionMode) retry.permissionMode = view.permissionMode;
  retry.workspaceBinding = directDraftBinding(retry.workspace) || retry.workspaceBinding;
  await sendDirectDraft(view, retry, false, {replaceTurn: turn});
}

async function sendDirectDraft(view, draft, queued = false, {replaceTurn = null} = {}) {
  if (view.run || view.busy || (queued && !view.thread?.id)) return;
  view.sendError = directDraftProblem(draft);
  if (view.sendError) { view.sync?.(); return; }
  view.busy = true;
  if (queued) view.sendingQueueId = draft.id;
  direct.submitting++;
  view.sendError = "";
  view.sync?.();
  try {
    if (draft.selection.persistent && !supportsPersistent(draft.selection))
      throw Error("原模型的持续模式不可用，请取回编辑或重新选择模型");
    if (queued) {
      draft.threadId ??= view.thread.id;
      if (view.thread.id !== draft.threadId || view.thread.agent !== draft.selection.agent)
        throw Error("原会话已变化，排队消息已保留");
    }
    const original = draft.text;
    const text = quotedDraftText(draft);
    const scope = {workspace: draft.workspace, owner: draft.selection.agent};
    const binding = draft.workspaceBinding || (draft.workspace === view.workspace && view.workspaceBinding);
    const checkBinding = () => {
      if (view.workspaceNeedsSelection || (workspaceState && (!workspaceEntry(scope.workspace) ||
          (binding && binding !== directDraftBinding(scope.workspace)))))
        throw Error("工作区绑定已变化，草稿已保留，请重新选择工作区。");
    };
    checkBinding();
    const prepared = prepareDirectAddressing(original, draft.collaborationSelections, scope);
    let addressed = [];
    if (prepared) {
      let roster;
      try { roster = await request(`/v2/direct/mention-targets?${new URLSearchParams(scope)}`); }
      catch (failure) { throw new Error(`无法读取 Bot · ${failure.message}`); }
      if (!Array.isArray(roster?.targets)) throw new Error("收到无效的 Bot 清单，请重试。");
      addressed = resolveDirectAddressing(prepared, mentionRoster(roster));
    }
    const attachments = [], images = [];
    for (const item of draft.files) {
      const data = await encodeImage(item.file);
      images.push(`data:${item.file.type};base64,${data}`);
      if (!item.id) {
        const suffix = item.file.type.split("/")[1];
        const name = /\.(?:png|jpe?g|gif|webp|avif)$/i.test(item.file.name) ? item.file.name : `截图.${suffix}`;
        item.id = (await request("/v2/attachments", {body: {name, data}})).id;
      }
      attachments.push(item.id);
    }
    checkBinding();
    const {persistent, ...settings} = draft.selection;
    if (persistent) settings.effort = directEffort(draft.selection);
    const payload = {...settings, text, attachments,
      ...(queued ? {queued_request_id: draft.id} : {}),
      workspace: scope.workspace, thread_id: draft.threadId, origin: draft.origin,
      workspace_binding: workspaceState?.draft_bindings?.[scope.workspace] && binding || undefined,
      permission_mode: directDraftPermission(view, draft),
      collaboration_targets: addressed.length ? addressed.map(({kind, id}) => ({kind, id})) : undefined,
      context_paths: draft.paths.map(directContextPathPayload)};
    const sources = window.directSessionSources?.sources(draft);
    if (sources?.length) payload.context_quotes = sources;
    if (!queued && draft.materials?.length) {
      const signature = JSON.stringify(payload);
      if (view.materialSend?.signature !== signature) view.materialSend = {signature, id:crypto.randomUUID()};
      payload.queued_request_id = view.materialSend.id;
    }
    const result = await submitDirectPayload(queued ? draft : view, payload, original);
    if (!result?.run_id) throw new Error("未收到本轮对话回执，请重试。");
    view.materialSend = null;
    view.collaborationRequest = null;
    view.run = result.run_id;
    for (const [index, item] of draft.files.entries()) {
      if (item.preview?.startsWith("blob:")) URL.revokeObjectURL(item.preview);
      item.preview = images[index];
    }
    const turn = {text, promptBody: original, reply: "", images,
      paths: draft.paths, retryDraft: cloneDirectDraft(draft),
      steps: [], running: true, model: payload.model, effort: payload.effort,
      launchSelection: {model: payload.model, effort: payload.effort},
      permission_mode: payload.permission_mode};
    const replaceIndex = replaceTurn ? view.turns.indexOf(replaceTurn) : -1;
    if (replaceIndex >= 0) view.turns.splice(replaceIndex, 1, turn);
    else view.turns.push(turn);
    if (queued) view.pending.splice(view.pending.indexOf(draft), 1);
    else if (!replaceTurn) clearDirectDraft(view);
    view.steerReady = false;
    direct.runs.set(view.run, {view, turn, cursor: -1});
    if (direct.view === view) {
      window.directReading?.closeFind?.();
      renderDirect();
    }
    const buffered = direct.early.get(view.run) || [];
    direct.early.delete(view.run);
    directReplayEvents(view.run, result.replay, buffered).forEach(directEvent);
  } catch (problem) {
    view.sendError = problem.message;
    if (queued) view.queuePaused = true;
  } finally {
    direct.submitting--;
    if (!direct.submitting) direct.early.clear();
    view.busy = false;
    view.sendingQueueId = null;
    view.sync?.();
    drainDirectQueue(view);
  }
}

function drainDirectQueue(view) {
  if (view.pending?.length && !view.pending[0].delivery && !view.queuePaused &&
      !view.run && !view.busy && !view.followupBusy && view.thread?.id)
    void sendDirectDraft(view, view.pending[0], true);
}

function reorderDirectPending(view, sourceId, targetId) {
  if (sourceId === targetId || view.busy || view.followupBusy || view.receiving || view.resumeAfterStop) return false;
  const from = view.pending.findIndex(item => item.id === sourceId);
  const to = view.pending.findIndex(item => item.id === targetId);
  if (from < 0 || to < 0) return false;
  // 正等待原生回执的消息已送出，不能移动或跨越它。
  if (view.pending.slice(Math.min(from, to), Math.max(from, to) + 1).some(item => item.delivery)) return false;
  const [item] = view.pending.splice(from, 1);
  view.pending.splice(to, 0, item);
  return true;
}

function previousDirectPrompt(view) {
  for (let i = view.turns.length - 1; i >= 0; i--) {
    const turn = view.turns[i];
    const supplement = turn.supplements?.at(-1);
    const text = supplement ? splitMessageQuotes(supplement).rest :
      (turn.promptBody ?? splitMessageQuotes(turn.text || "").rest);
    if (typeof text === "string" && text.trim()) return text;
  }
  return "";
}

function resolveDirectSteer(view, turn, item, state) {
  const index = view.pending.indexOf(item);
  if (index < 0) return; // A native notification can precede the HTTP receipt.
  if (state === "accepted") {
    view.pending.splice(index, 1);
    (turn.timeline ||= directMessageTimeline(turn)).push({kind:"supplement", index:turn.supplements?.length || 0});
    (turn.supplements ||= []).push(quotedDraftText(item));
    if (direct.view === view) window.directReading?.closeFind?.();
    paintDirectTurn(view, turn);
    followDirectBottom(view);
  } else if (state === "pending" || state === "unconfirmed") {
    if (item.delivery === "in_flight") item.delivery = "pending";
  } else {
    item.delivery = state === "rejected" ? "rejected" : "uncertain";
    view.queuePaused = true;
    view.sendError = state === "rejected" ? "客户端未接受这条补充，可取回编辑或在下一轮发送" :
      "客户端未确认是否已接收这条补充，请核对原会话";
  }
  view.sync?.();
}

function renderDirectComposer(view) {
  closeComposerPopover();
  direct.mention?.reset();
  view.pending ||= [];
  const input = el("textarea", "dsh-composer-input");
  input.rows = 1;
  input.value = view.text;
  input.maxLength = 25000;
  const quotes = composerQuotes(view, input, () => { view.collaborationRequest = null; sync(); });
  input.setAttribute("aria-label", "对话消息");
  const files = el("div", "dsh-attachment-rail");
  const materials = el("div", "direct-text-materials");
  const materialStatus = el("p", "direct-material-status");
  materialStatus.setAttribute("role", "status");
  let materialsSignature;
  let materialOffsetsKnown = false;
  const send = button("", null, "dsh-send-btn");
  send.type = "submit";
  const mentions = directMentionPicker(input, view, (selection) => {
    view.collaborationSelections = [...(view.collaborationSelections || []), selection];
    sync();
  }, (directory) => {
    view.collaborationDirectory = directory;
    window.directSubagents?.refreshRows();
    sync();
  }, (file) => {
    const existing = view.paths.find(item => item.path === file.path);
    if (existing && !existing.unavailable) return true;
    if (!existing && view.paths.length >= 32) { notice("每轮最多添加 32 个本机路径"); return false; }
    void view.receivePaths({items:[{path:file.path, kind:"file", name:file.name,
      projectWorkspace:view.workspace, projectIdentity:file.identity}]});
    return true;
  });
  function forgetCollaborationScope() {
    view.workspaceBinding = directDraftBinding(view.workspace);
    const retained = view.paths.filter(({workflowWorkspace, projectWorkspace}) =>
      (!workflowWorkspace || workflowWorkspace === view.workspace) && (!projectWorkspace || projectWorkspace === view.workspace));
    if (retained.length !== view.paths.length) {
      view.paths = retained;
      notice("切换工作区后，已移除原工作区的附件。");
    }
    view.collaborationSelections = [];
    view.collaborationDirectory = null;
    view.collaborationRequest = null;
    view.permissionMode = undefined;
    goal.scopeChanged();
    mentions.update();
    sync();
  }
  const area = composerWorkspace(view, forgetCollaborationScope);
  const picker = composerModel(view, forgetCollaborationScope);
  const permissions = composerPermission(view);
  const context = createDirectContextIndicator(view.thread?.agent === "claude_code" ?
    () => requestDirectContextUsage(view, true) : null);
  view.syncContext = () => context.sync(view.contextUsage, view.turns.some((turn) =>
    turn.reply || turn.timeline?.some((entry) => entry.kind === "progress" && entry.text)));
  const imageInput = el("input", "dsh-image-input");
  imageInput.type = "file";
  imageInput.accept = "image/*";
  imageInput.multiple = imageInput.hidden = true;
  imageInput.addEventListener("change", () => {
    if (direct.view === view) view.addFiles(Array.from(imageInput.files));
    imageInput.value = "";
  });
  const add = composerPopover("composer-add-popover", setControlLabel(
    button(icon("plus"), null, "dsh-plus-btn"), "添加选材"));
  const addImage = button("添加图片", () => {
    closeComposerPopover(true);
    imageInput.click();
  }, "dsh-option");
  const addFile = button("引用本机文件", () => {
    closeComposerPopover();
    mentions.insertFileMention();
  }, "dsh-option");
  const addSource = button("从其他会话选材", () => {
    closeComposerPopover(true);
    window.directSessionSources?.show("quote", view);
  }, "dsh-option");
  add.panel.append(addImage, addFile, addSource);
  const actions = el("div", "dsh-composer-bar", el("div", "dsh-composer-left", add.host, imageInput),
    el("div", "dsh-composer-right", picker.group, context.host, send));
  const settings = el("div", "dsh-composer-settings", area.host, permissions.host);
  const error = el("p", "error");
  error.hidden = true;
  const goal = composerNativeGoal(view, input, error, sync, picker);
  const dropHint = el("div", "dsh-drop-hint", "释放以添加文件夹、文档或图片到对话");
  const queueList = el("div", "direct-followup-list");
  queueList.setAttribute("aria-label", "当前窗口的待发送消息");
  let draggedPending = null;
  queueList.addEventListener("dragstart", event => {
    const row = event.target.closest("[data-pending-id]");
    if (!row?.draggable || event.target.closest("button")) { event.preventDefault(); return; }
    draggedPending = row.dataset.pendingId;
    event.dataTransfer.setData("application/x-steep-queue-item", draggedPending);
    event.dataTransfer.effectAllowed = "move";
  });
  queueList.addEventListener("dragend", () => {
    draggedPending = null;
    queueList.querySelector(".queue-drop-target")?.classList.remove("queue-drop-target");
  });
  queueList.addEventListener("dragover", event => {
    const row = event.target.closest("[data-pending-id]");
    if (!draggedPending || !row?.draggable) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    queueList.querySelector(".queue-drop-target")?.classList.remove("queue-drop-target");
    if (row.dataset.pendingId !== draggedPending) row.classList.add("queue-drop-target");
  });
  queueList.addEventListener("drop", event => {
    if (!draggedPending) return;
    event.preventDefault();
    const target = event.target.closest("[data-pending-id]")?.dataset.pendingId;
    if (target && reorderDirectPending(view, draggedPending, target)) sync();
    draggedPending = null;
    queueList.querySelector(".queue-drop-target")?.classList.remove("queue-drop-target");
  });
  queueList.addEventListener("keydown", event => {
    const row = event.target.closest("[data-pending-id]");
    if (event.target !== row || !row?.draggable || !["ArrowUp","ArrowDown"].includes(event.key)) return;
    const id = row.dataset.pendingId, index = view.pending.findIndex(item => item.id === id);
    const other = view.pending[index + (event.key === "ArrowUp" ? -1 : 1)];
    event.preventDefault();
    if (other && reorderDirectPending(view, id, other.id)) {
      sync();
      [...queueList.children].find(child => child.dataset.pendingId === id)?.focus();
    }
  });
  function followupButton(glyph, label, action, style = "") {
    const control = button(icon(glyph), action, style ? "followup-control " + style : "followup-control");
    control.setAttribute("aria-label", label);
    control.dataset.hint = label;
    return control;
  }
  const enqueue = followupButton("queue", "排队发送", () => stageDraft());
  enqueue.dataset.hint = "排队发送 · Enter";
  enqueue.setAttribute("aria-keyshortcuts", "Enter");
  const advance = followupButton("send", "插入本轮", () => advanceMessage(null, "steer"), "followup-insert");
  advance.dataset.hint = "插入本轮 · ⌘ / Ctrl + Enter";
  advance.setAttribute("aria-keyshortcuts", "Meta+Enter Control+Enter");
  const interrupt = followupButton("stopSend", "停止后发送", () => advanceMessage(null, "interrupt"));
  interrupt.dataset.hint = "停止当前回复，在同一会话发送";
  const draftActions = el("div", "direct-followup-actions", enqueue, advance, interrupt);
  const hint = el("div", "followup-hint");
  hint.hidden = true;
  const entry = el("div", "direct-compose-line", goal.host, draftActions);
  const form = el("form", "dsh-composer-card", queueList, goal.summary, quotes.shelf, files, materials, entry,
    materialStatus, error, actions, dropHint, mentions.panel, hint);
  byId("direct-composer").replaceChildren(form, settings);

  function showHint(event) {
    const target = event.target.closest("[data-hint]");
    hint.hidden = !target;
    if (!target) return;
    hint.textContent = target.dataset.hint;
    const box = form.getBoundingClientRect(), anchor = target.getBoundingClientRect();
    const left = anchor.left - box.left + (anchor.width - hint.offsetWidth) / 2;
    hint.style.left = Math.max(4, Math.min(left, box.width - hint.offsetWidth - 4)) + "px";
    hint.style.top = (anchor.top - box.top - 5) + "px";
  }
  form.addEventListener("pointerover", showHint);
  form.addEventListener("focusin", showHint);
  for (const event of ["pointerleave", "focusout", "click"])
    form.addEventListener(event, () => { hint.hidden = true; });

  function stageDraft() {
    if (!view.run || view.busy || view.followupBusy || view.receiving) return null;
    if (directDraftProblem(view)) return null;
    if (goal.submit()) return null;
    // The active client already owns this turn, even while the local model list is refreshing.
    const draft = captureDirectDraft(view, view.selection);
    if (!quotedDraftText(draft) && !draft.files.length && !draft.paths.length) return null;
    if (!view.pending.length) view.queuePaused = false;
    view.pending.push(draft);
    clearDirectDraft(view);
    input.value = "";
    view.sendError = "";
    message(error);
    renderDirectComposer(view);
    byId("direct-composer").querySelector("textarea")?.focus();
    return draft;
  }

  function canInsert(draft) {
    return view.steerReady && !goal.isCommand?.(draft.text) && !draft.files.length && !draft.paths.length &&
      !draft.materials?.length &&
      !window.directSessionSources?.sources(draft).length &&
      !prepareDirectAddressing(draft.text, draft.collaborationSelections, directCollaborationScope(view));
  }

  async function advanceMessage(pending, mode, expectedRun = view.run) {
    if (view.busy || view.followupBusy || view.receiving) return;
    if (pending && (!view.pending.includes(pending) || ["pending","in_flight","uncertain"].includes(pending.delivery))) return;
    if (mode === "send") {
      if (!view.run && pending && view.thread?.id) {
        view.queuePaused = Boolean(pending.restored);
        await sendDirectDraft(view, pending, true);
      }
      return;
    }
    const run = view.run, thread = view.thread;
    const active = direct.runs.get(run);
    if (!thread?.id || !active || active.view !== view || run !== expectedRun) return;
    if (mode === "steer" && !canInsert(pending || view)) {
      message(error, "暂不能插入本轮，按 Enter 可排队发送");
      return;
    }
    const item = pending || stageDraft();
    if (!item) return;
    view.followupBusy = true;
    view.sendError = "";
    view.sync?.();
    try {
      if (mode === "steer") {
        const text = quotedDraftText(item);
        if (item.steerRun !== run || item.delivery === "rejected") item.steerId = crypto.randomUUID();
        item.delivery = "in_flight";
        item.steerRun = run;
        const result = await request("/v2/direct/steer", {scope:view.grantScope, body:{
          run_id: run, thread_id: thread.id, request_id: item.steerId, text
        }});
        if (result?.run_id !== run || result.thread_id !== thread.id || result.request_id !== item.steerId)
          throw Error("未收到对应原轮的插入回执，请核对会话");
        const state = result.accepted ? "accepted" : result.pending && view.run === run ? "pending" :
          result.rejected ? "rejected" : "uncertain";
        resolveDirectSteer(view, active.turn, item, state);
      } else {
        // Only this explicit action may interrupt work and start a new turn.
        view.pending.splice(view.pending.indexOf(item), 1);
        view.pending.unshift(item);
        view.queuePaused = false;
        view.resumeAfterStop = run;
        await request("/v2/direct/stop", {body:{run_id:run}, scope:view.grantScope});
      }
    } catch (problem) {
      if (view.pending.includes(item) && (mode !== "steer" || item.delivery === "in_flight")) {
        view.queuePaused = true;
        view.resumeAfterStop = null;
        if (mode === "steer") item.delivery = problem.status >= 400 && problem.status < 500 ? "rejected" : "uncertain";
        view.sendError = problem.message;
      }
    } finally {
      view.followupBusy = false;
      view.sync?.();
      drainDirectQueue(view);
    }
  }

  function sync() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
    input.readOnly = Boolean(view.busy || view.followupBusy);
    input.syncQuoteControls();
    const running = Boolean(view.run);
    const problem = directDraftProblem(view);
    const hasDraft = Boolean(view.text.trim() || view.files.length || view.paths.length || view.quotes?.length || view.materials?.length);
    const blocked = Boolean(view.busy || view.followupBusy || view.receiving);
    draftActions.hidden = !running || !hasDraft;
    enqueue.disabled = blocked || Boolean(problem);
    advance.disabled = interrupt.disabled = blocked || Boolean(problem) || !view.thread?.id;
    advance.hidden = !canInsert(view);
    interrupt.hidden = !advance.hidden;
    queueList.hidden = !view.pending.length;
    replace(queueList, ...view.pending.map(item => {
      const title = quotedDraftText(item) || item.files[0]?.file.name || item.paths[0]?.name;
      const preview = el("span", "followup-preview", title);
      if (item.selection?.agent === "codex" && item.selection.persistent)
        preview.prepend(el("span", "followup-persistent", icon("infinity"), "持续"));
      preview.title = title;
      const run = view.run;
      const mode = !run ? "send" : canInsert(item) ? "steer" : "interrupt";
      const act = followupButton(mode === "interrupt" ? "stopSend" : "send",
        {send:"发送", steer:"插入本轮", interrupt:"停止后发送"}[mode],
        () => advanceMessage(item, mode, run), mode === "interrupt" ? "" : "followup-insert");
      const pendingReceipt = ["pending","in_flight"].includes(item.delivery);
      act.disabled = blocked || !view.thread?.id || pendingReceipt || item.delivery === "uncertain" || Boolean(directDraftProblem(item));
      const edit = followupButton("edit", "编辑排队消息", () => {
        view.pending.splice(view.pending.indexOf(item), 1);
        Object.assign(view, {text:item.text, files:item.files, paths:item.paths, quotes:item.quotes, materials:item.materials,
          selection:{...item.selection}, permissionMode:directDraftPermission(view, item),
          collaborationSelections:item.collaborationSelections, sendError:""});
        renderDirectComposer(view);
        byId("direct-composer").querySelector("textarea")?.focus();
      });
      edit.disabled = blocked || hasDraft || pendingReceipt;
      edit.dataset.hint = hasDraft ? "先处理输入框中的草稿，再取回编辑" : "取回输入框编辑";
      const remove = followupButton("trash", "移除排队消息", () => {
        view.pending.splice(view.pending.indexOf(item), 1);
        for (const file of item.files) URL.revokeObjectURL(file.preview);
        if (!view.pending.length) { view.queuePaused = false; view.sendError = ""; message(error); }
        sync();
      }, "followup-remove");
      remove.disabled = blocked || pendingReceipt;
      const status = pendingReceipt ? "待客户端确认" : item.delivery === "uncertain" ? "待核实" :
        view.queuePaused ? "待发送" : "排队中";
      const state = el("span", "followup-state", icon(item.delivery === "uncertain" ? "alert" :
        pendingReceipt || view.queuePaused ? "clock" : "queuedMessage"));
      state.setAttribute("role", "img");
      state.setAttribute("aria-label", status);
      state.dataset.hint = status;
      const row = el("div", "direct-followup-row", state, preview, edit, remove, act);
      row.dataset.pendingId = item.id;
      if (view.pending.length > 1 && !blocked && !item.delivery && !view.resumeAfterStop) {
        row.draggable = true;
        row.tabIndex = 0;
        row.setAttribute("aria-label", title + "，上下方向键调整顺序");
        row.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown");
        row.title = "拖动或聚焦后按 ↑ ↓ 调整发送顺序";
      }
      return row;
    }));
    if (view.sendError) message(error, view.sendError);
    view.syncContext();
    if (direct.view === view) syncDirectHistoryWatch();
    if (send.dataset.running !== String(running)) {
      send.dataset.running = String(running);
      replace(send, icon(running ? "stop" : "send"));
    }
    const scope = directCollaborationScope(view);
    let label = running ? "停止本轮" : "发送";
    if (!running && !view.busy && view.collaborationDirectory?.scope === JSON.stringify(scope)) {
      try {
        if (resolveDirectAddressing(prepareDirectAddressing(view.text, view.collaborationSelections, scope),
          view.collaborationDirectory.targets).length) label = "发送并协作";
      } catch { /* 提交时重新核验，显示实际失败原因。 */ }
    }
    setControlLabel(send, view.goalMode && !running ? "保存目标" : label);
    send.disabled = Boolean(view.busy || view.followupBusy || (!running && (!view.workspace || view.workspaceNeedsSelection ||
      view.receiving || problem ||
      (!view.text.trim() && !view.quotes?.length && !view.materials?.length && !view.files.length && !view.paths.some(({workflowWorkspace}) => !workflowWorkspace)))));
    picker.sync();
    permissions.sync();
    goal.paint();
    if (!view.goalMode) input.placeholder = running ? (view.steerReady ? (view.pending.length && !hasDraft ?
      "⌘ / Ctrl + Enter 将排队消息插入本轮" : "Enter 排队，⌘ / Ctrl + Enter 插入本轮") :
      "补充消息，Enter 排队发送") : view.paths.some(({workflowWorkspace}) => workflowWorkspace) ?
      "输入要按工作流处理的任务" : "发消息开始对话，Enter 发送，Shift + Enter 换行";
    if (area.trigger) area.trigger.disabled = Boolean(view.busy || running || !area.panel.children.length);
    add.trigger.disabled = addImage.disabled = blocked;
    addFile.disabled = Boolean(blocked || !view.workspace || view.goalMode || goal.isGoal?.(view.text));
    addSource.disabled = Boolean(blocked || !view.workspace || !window.directSessionSources);
    files.replaceChildren(...[...view.files, ...view.paths].map((item) => {
      const remove = setControlLabel(button(icon("close"), () => {
        view.files = view.files.filter((file) => file !== item);
        view.paths = view.paths.filter((path) => path !== item);
        if (item.file) URL.revokeObjectURL(item.preview);
        sync();
        input.focus();
      }, item.preview ? "dsh-attachment-remove" : "dsh-context-remove"), "移除附件");
      remove.disabled = Boolean(view.busy);
      if (item.preview) {
        const label = item.file?.name || item.name || "截图";
        const preview = directImage(item.preview, item.path, view.grantScope, view, null, null, label);
        const tile = el("div", "dsh-attachment-preview", preview, remove);
        tile.title = item.path || label;
        return tile;
      }
      if (item.checking || item.unavailable) {
        const reason = item.checking ? "正在核对" : item.unavailable;
        const attachment = el("div", "dsh-context-path is-unavailable", el("span", "dsh-context-name", item.name), remove);
        attachment.title = reason;
        attachment.setAttribute("aria-label", `${item.name} · ${reason}`);
        return attachment;
      }
      const chip = directAttachmentLabel(item, view.grantScope);
      const attachment = el("div", "dsh-context-path", chip, remove);
      attachment.title = item.path;
      return attachment;
    }));
    files.hidden = !view.files.length && !view.paths.length;
    message(materialStatus, problem);
    renderMaterials();
    directDrafts.persist(view);
  }

  function renderMaterials() {
    const items = view.materials || [];
    const signature = JSON.stringify(items.map(({id, text}) => [id, text]));
    if (signature === materialsSignature) return;
    materialsSignature = signature;
    const openIds = new Set([...materials.querySelectorAll("details[open]")].map(row => row.dataset.materialId));
    materials.hidden = !items.length;
    replace(materials, ...items.map(item => {
      const summary = el("summary", "direct-text-material-preview", icon("document"),
        el("span", null, item.text.split(/\r\n|\n|\r/, 1)[0].slice(0, 180) || "粘贴的材料"),
        el("small", null, `${item.text.length} 字`));
      const full = el("pre", "direct-text-material-full", item.text);
      const controls = el("div", "direct-text-material-actions");
      const panel = el("details", "direct-text-material", summary, full, controls);
      panel.dataset.materialId = item.id;
      panel.open = openIds.has(item.id);
      const erase = () => {
        view.materials = view.materials.filter(entry => entry !== item);
        view.sendError = "";
      };
      const inline = button("放回正文", () => {
        if (input.readOnly) return;
        const value = item.text.replace(/\r\n?/g, "\n");
        if (input.value.length + value.length > input.maxLength) {
          notice("正文放不下这段材料，请先缩短材料或分轮发送");
          return;
        }
        const itemIndex = view.materials.indexOf(item);
        for (const [index, entry] of view.materials.entries()) {
          if (entry.at > item.at || (entry.at === item.at && index > itemIndex)) entry.at += value.length;
        }
        erase();
        materialOffsetsKnown = true;
        input.setRangeText(value, item.at, item.at, "end");
        input.dispatchEvent(new Event("input", {bubbles:true}));
        materialOffsetsKnown = false;
        input.focus();
      }, "text-button");
      const edit = button("缩短材料", () => {
        if (input.readOnly) return;
        const area = el("textarea", "direct-text-material-edit");
        area.setAttribute("aria-label", "编辑粘贴的材料");
        area.value = item.text;
        area.rows = 5;
        full.replaceWith(area);
        replace(controls, button("保存材料", () => {
          if (input.readOnly) return;
          if (area.value) item.text = area.value;
          else erase();
          materialsSignature = null;
          sync();
        }, "text-button"), button("取消", () => { materialsSignature = null; sync(); }, "text-button"));
        area.focus();
      }, "text-button");
      controls.append(inline, edit, messageCopy(item.text, "复制材料全文", "复制全文"), button("移除", () => {
        if (input.readOnly) return;
        erase();
        sync();
        input.focus();
      }, "text-button"));
      return panel;
    }));
  }

  function addFiles(items) {
    if (view.busy) return;
    message(error);
    for (const file of items) {
      if (!/^image\/(?:png|jpeg|gif|webp|avif)$/.test(file.type) || !file.size || file.size > 20 * 1024 * 1024) {
        message(error, "请选择不超过 20 MB 的图片");
        continue;
      }
      if (view.files.length + view.paths.filter((item) => item.preview).length >= 12) { message(error, "每轮最多 12 张图片"); break; }
      view.files.push({file, preview: URL.createObjectURL(file)});
    }
    sync();
  }

  view.sync = sync;
  view.addFiles = addFiles;
  view.syncCatalog = () => { picker.refresh(); sync(); };
  input.addEventListener("input", (event) => {
    view.sendError = "";
    message(error);
    view.collaborationSelections = moveCollaborationSelections(view.collaborationSelections, view.text, input.value);
    if (!materialOffsetsKnown) moveDirectMaterials(view.materials, view.text, input.value);
    if (view.text !== input.value) view.collaborationRequest = null;
    view.text = input.value;
    sync();
    goal.onInput(event);
    if (!view.goalMode && !goal.isGoal?.(view.text)) mentions.onInput(event);
    else mentions.reset();
  });
  form.addEventListener("dragover", (event) => {
    if (event.dataTransfer.types.includes("Files")) { event.preventDefault(); form.classList.add("is-drop-target"); }
  });
  form.addEventListener("dragleave", (event) => {
    if (!form.contains(event.relatedTarget)) form.classList.remove("is-drop-target");
  });
  form.addEventListener("drop", (event) => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    form.classList.remove("is-drop-target");
    if (!nativeWindow) addFiles(Array.from(event.dataTransfer.files));
  });
  view.receivePaths = async ({items, error: dropError}) => {
    if (view.busy || direct.view !== view || !direct.active) return;
    if (dropError) { message(error, dropError); return; }
    message(error);
    const discoverWorkspace = !view.workspaceChosen && !hasDirectDraftContent(view);
    const isImage = (item) => item.kind === "file" && /\.(?:png|jpe?g|gif|webp|avif)$/i.test(item.name);
    const added = [];
    let imageCount = view.files.length + view.paths.filter(item => !item.unavailable && isImage(item)).length;
    for (const item of items || []) {
      const existing = view.paths.find(path => path.path === item.path);
      if (existing && !existing.unavailable) continue;
      if (existing) view.paths = view.paths.filter(path => path !== existing);
      if (view.paths.length >= 32) { message(error, "每轮最多添加 32 个本机路径"); break; }
      if (isImage(item) && imageCount >= 12) { message(error, "每轮最多 12 张图片"); continue; }
      if (isImage(item)) imageCount++;
      view.paths.push(item);
      added.push(item);
    }
    const images = added.filter(isImage);
    const originalWorkspace = view.workspace;
    const originalBinding = view.workspaceBinding;
    view.receiving = (view.receiving || 0) + images.length;
    view.sync?.();
    await Promise.all(images.map(async (item) => {
      try {
        item.preview = (await request(`/v2/files/image?${new URLSearchParams({path: item.path})}`, {scope: view.grantScope})).data;
      } catch (problem) {
        view.paths = view.paths.filter((path) => path !== item);
        message(error, problem.message);
      } finally { view.receiving--; }
    }));
    if (discoverWorkspace && !view.workspaceChosen && direct.view === view &&
        view.workspace === originalWorkspace && view.workspaceBinding === originalBinding &&
        !view.workspaceNeedsSelection && !view.thread && !view.turns.length && !view.run &&
        !view.text.trim() && !view.quotes?.length && !view.materials?.length) {
      const workspace = [...workspaceEntries()].sort((a, b) => (b.path?.length || 0) - (a.path?.length || 0)).find((area) =>
        area.path && (items || []).some((item) => item.kind === "dir" &&
          (item.path === area.path || item.path.startsWith(area.path + "/"))));
      if (workspace) {
        view.workspaceChosen = true;
        if (view.workspace !== workspace.id) {
          view.workspace = workspace.id;
          view.workspaceBinding = directDraftBinding(workspace.id);
          area.paint?.();
          forgetCollaborationScope();
        }
        rememberDirectWorkspace(view);
      }
    }
    view.sync?.();
    if (form.isConnected) input.focus();
  };
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (goal.keydown(event)) return;
    if (mentions.keydown(event)) return;
    if (event.key === "ArrowUp" && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey &&
        !input.readOnly && !view.goalMode && !input.value && !view.text && !view.quotes?.length &&
        !view.paths.length && !view.files.length && !view.materials?.length) {
      const previous = previousDirectPrompt(view);
      if (previous && previous.length <= input.maxLength) {
        event.preventDefault();
        input.value = previous;
        input.setSelectionRange(previous.length, previous.length);
        input.dispatchEvent(new Event("input", {bubbles:true}));
      }
      return;
    }
    if (event.key !== "Enter" || event.shiftKey) return;
    event.preventDefault();
    if (view.run) {
      if ((event.metaKey || event.ctrlKey) && !view.text.trim() && !view.quotes?.length &&
          !view.files.length && !view.paths.length && !view.materials?.length && view.pending.length) {
        const run = view.run;
        void (async () => {
          for (const item of [...view.pending]) {
            if (view.run !== run || !view.pending.includes(item)) break;
            await advanceMessage(item, "steer", run);
            if (view.pending.includes(item) && item.delivery !== "pending") break;
          }
        })();
      } else if (event.metaKey || event.ctrlKey) void advanceMessage(null, "steer");
      else stageDraft();
      return;
    }
    if (!send.disabled) form.requestSubmit(send);
  });
  input.addEventListener("paste", (event) => {
    const pasted = Array.from(event.clipboardData?.items || [])
      .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
      .map((item) => item.getAsFile()).filter(Boolean);
    const raw = event.clipboardData?.getData?.("text/plain") || "";
    if (pasted.length) { event.preventDefault(); addFiles(pasted); return; }
    if (input.readOnly || !raw) return;
    const start = input.selectionStart, end = input.selectionEnd;
    if (raw.length < 1200 && raw.split(/\r\n|\r|\n/).length < 12 &&
        input.value.length - (end - start) + raw.length <= input.maxLength) return;
    event.preventDefault();
    input.setRangeText("", start, end, "end");
    input.dispatchEvent(new Event("input", {bubbles:true}));
    (view.materials ||= []).push({id:crypto.randomUUID(), at:start, text:raw});
    sync();
  });

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (view.busy || view.followupBusy || send.disabled) return;
    closeComposerPopover();
    mentions.reset();
    if (!view.run && goal.submit()) return;
    if (view.run) {
      view.queuePaused = true;
      view.resumeAfterStop = null;
      view.sync?.();
      try { await request("/v2/direct/stop", {body:{run_id:view.run}, scope:view.grantScope}); }
      catch (problem) { message(error, problem.message); }
    } else {
      try { view.selection = picker.value(); }
      catch (problem) { message(error, problem.message); return; }
      message(error);
      void sendDirectDraft(view, captureDirectDraft(view, view.selection));
    }
  });
  sync();
  if (view.thread?.agent === "claude_code" && view.thread.id && !view.run && !view.busy) {
    queueMicrotask(() => { void requestDirectContextUsage(view); });
  }
}

function paintDirectTurn(view, turn) {
  if (direct.view !== view || !turn.element) {
    turn.needsPaint = true;
    return;
  }
  const scroller = byId("direct-scroll");
  const pinned = direct.followBottom && !window.directReading?.isFinding();
  turn.element.paint();
  turn.needsPaint = false;
  if (pinned) scroller.scrollTop = scroller.scrollHeight;
}

function directEvent(event) {
  if (window.directAside?.event(event)) return;
  if (event.kind === "workspaces_changed") { syncRegisteredWorkspaces(); return; }
  const active = direct.runs.get(event.run_id);
  if (!active) {
    if (direct.submitting) {
      const events = direct.early.get(event.run_id) || [];
      if (events.length < 4096) events.push(event);
      direct.early.set(event.run_id, events);
    }
    return;
  }
  const {view, turn} = active;
  if (Number.isInteger(event.cursor)) {
    if (event.cursor <= active.cursor) return;
    active.cursor = event.cursor;
  }
  if (event.kind === "thread") {
    view.thread ||= {id: event.id, agent: event.agent, cwd: event.cwd, workspace:view.workspace,
      title: event.title || turn.text.slice(0, 70) || (event.title_unconfirmed ? "附件对话" : "图片对话"),
      native_cli: Boolean(event.native_cli)};
    turn.model = event.model;
    turn.effort = event.effort;
    direct.views.set(`${event.agent}/${event.id}`, view);
    if (direct.view === view) {
      conversationTrail.visit(view);
      renderDirectHeader(view);
      renderDirectComposer(view);
      if (event.title_unconfirmed) notice("Codex 未确认会话标题，两边的名称可能暂时不同。");
    }
  } else if (event.kind === "question" || event.kind === "question_resolved") {
    if (window.directQuestions && directViewSupports(view, "questions")) {
      turn.questionState ||= window.directQuestions.store();
      turn.element?.showQuestions?.();
      window.directQuestions.feed(turn.questionState, event, view.grantScope);
    }
    return;
  } else if (event.kind === "steer_ready") {
    view.steerReady = event.enabled === true;
    view.sync?.();
    return;
  } else if (event.kind === "steer_status") {
    const item = view.pending?.find(item => item.steerId === event.request_id && item.steerRun === event.run_id);
    if (item && event.thread_id === view.thread?.id) resolveDirectSteer(view, turn, item, event.state);
    return;
  } else if (event.kind === "context_usage") {
    view.contextUsage = event.context_usage ?? null;
    if (direct.view === view) view.syncContext?.();
    return;
  } else if (event.kind === "subagent_call") {
    const call = event.call;
    if (!call?.id) return;
    const calls = turn.subagent_calls ||= [];
    const old = calls.find(item => item.id === call.id);
    if (old) Object.assign(old, call);
    else calls.push(call);
    window.directSubagents?.activity(view);
    paintDirectTurn(view, turn);
    return;
  } else if (event.kind === "progress") {
    if (!event.item_id || typeof event.text !== "string" || !event.text) return;
    const timeline = turn.timeline ||= directMessageTimeline(turn);
    const previous = timeline.find(entry => entry.kind === "progress" && entry.id === event.item_id);
    if (previous) previous.text = event.text;
    else {
      timeline.push({kind:"progress", id:event.item_id, text:event.text});
      if (direct.view === view) view.syncContext?.();
      paintDirectTurn(view, turn);
      return;
    }
  } else if (event.kind === "delta") {
    const hadReply = Boolean(turn.reply);
    turn.reply += clean(event.text);
    if (!hadReply && turn.reply && direct.view === view) view.syncContext?.();
  } else if (event.kind === "reply") {
    const hadReply = Boolean(turn.reply);
    turn.reply = clean(event.text);
    if (hadReply !== Boolean(turn.reply) && direct.view === view) view.syncContext?.();
  } else if (event.kind === "step") {
    const step = {...event.step, running: event.running};
    const previous = turn.steps.findIndex((item) => item.id && item.id === step.id);
    if (previous < 0) turn.steps.push(step);
    else turn.steps[previous] = step;
  } else if (event.kind === "done") {
    if (turn.questionState) window.directQuestions?.closeState(turn.questionState);
    for (const item of view.pending || []) {
      if (item.steerRun === event.run_id && item.delivery === "pending")
        resolveDirectSteer(view, turn, item, "uncertain");
    }
    view.steerReady = false;
    if ((event.error || event.cancelled) && view.resumeAfterStop !== view.run) view.queuePaused = true;
    if (view.pending?.length && !view.thread?.id) {
      view.queuePaused = true;
      view.sendError = "当前轮没有返回原会话 ID，排队消息可取回编辑";
    }
    view.resumeAfterStop = null;
    view.contextUsage = event.context_usage ?? null;
    const contextRevision = view.contextRevision = (view.contextRevision || 0) + 1;
    turn.running = false;
    turn.duration_ms = event.duration_ms;
    turn.usage = event.usage;
    turn.cancelled = event.cancelled;
    turn.error = clean(event.error);
    if (!event.cancelled && !event.error && turn.reply) view.libraryReplyRun = event.run_id;
    direct.runs.delete(view.run);
    view.run = null;
    const hadReview = Boolean(view.latestReviewRun);
    if (directViewSupports(view, "turn_review")) window.turnReview?.completed(view, turn, event);
    if (direct.view === view && (hadReview || view.latestReviewRun)) renderDirectHeader(view);
    view.historyReload = contextRevision;
    if (turn.frame != null) cancelAnimationFrame(turn.frame);
    turn.frame = null;
    paintDirectTurn(view, turn);
    view.sync?.();
    refreshThreads(true);
    if (typeof documents !== "undefined") documents.refreshActive();
    if (view.thread) {
      const thread = view.thread;
      const params = new URLSearchParams({media:"lazy"});
      if (agentSupports(thread.agent, "fork")) params.set("fork", "deferred");
      if (view.origin) params.set("origin", "1");
      request(`/v2/direct/threads/${thread.agent}/${encodeURIComponent(thread.id)}?${params}`, {scope:view.grantScope}).then((native) => {
        if (view.run || view.busy || view.contextRevision !== contextRevision) return;
        view.thread = native;
        const latest = native.turns?.at(-1);
        if (view.thread.agent === "codex" && latest?.native_turn_completed && latest.native_turn_id &&
            latest.native_turn_id === event.native_turn_id && view.turns.at(-1) === turn) {
          turn.native_turn_id = latest.native_turn_id;
          turn.native_turn_completed = true;
          if (direct.view === view && turn.element?.isConnected) {
            const old = turn.element;
            turn.element = null;
            old.replaceWith(directTurnElement(turn, view, view.turns.length - 1));
          } else turn.element = null;
        }
        view.contextUsage = native.context_usage ?? event.context_usage ?? null;
        view.contextUsagePartial = native.context_usage_partial ?? null;
        view.sync?.();
        if (direct.view === view) {
          renderDirectHeader(view);
          void requestDirectContextUsage(view);
        }
      }).catch(() => {}).finally(() => {
        if (view.historyReload === contextRevision) view.historyReload = null;
        if (direct.view === view) syncDirectHistoryWatch();
      });
    } else view.historyReload = null;
    drainDirectQueue(view);
    return;
  }
  turn.needsPaint = true;
  if (direct.view !== view || !turn.element || turn.frame != null) return;
  turn.frame = requestAnimationFrame(() => {
    turn.frame = null;
    paintDirectTurn(view, turn);
  });
}

function bindDirect() {
  document.addEventListener("keydown", event => {
    if (!direct.active || event.isComposing || event.defaultPrevented || !event.metaKey || !event.altKey ||
        event.shiftKey || event.ctrlKey || !["ArrowLeft", "ArrowRight"].includes(event.key) ||
        document.querySelector("dialog[open]") || event.target.closest?.("textarea, input, [contenteditable=true], .doc-split-pane")) return;
    event.preventDefault();
    void conversationTrail.move(event.key === "ArrowLeft" ? -1 : 1);
  });
  bindDirectScroll();
  directDrafts.bind();
  window.directSessionSources?.bind();
  document.addEventListener("visibilitychange", syncDirectHistoryWatch);
  document.addEventListener("selectionchange", () => { if (historyWatch?.pending) syncDirectHistoryWatch(); });
  byId("direct-view").addEventListener("click", () => switchView("direct"));
  byId("tasks-view").addEventListener("click", () => switchView("tasks"));
  byId("new-direct").addEventListener("click", () => {
    openNewDirect();
    byId("direct-composer").querySelector("textarea")?.focus({preventScroll:true});
  });
  byId("thread-search-compact").addEventListener("click", () => {
    byId("sidebar-toggle").click();
    byId("thread-search").focus();
  });
  byId("workspace-manage").addEventListener("click", openWorkspaceManager);
  byId("thread-search").addEventListener("input", renderThreads);
  document.addEventListener("pointerdown", (event) => {
    const mention = direct.mention;
    if (!mention) return;
    const path = event.composedPath();
    if (!path.includes(mention.input) && !path.includes(mention.panel)) mention.reset();
  }, true);
  document.addEventListener("click", (event) => {
    for (const menu of byId("thread-filters").querySelectorAll("details[open]"))
      if (!event.composedPath().includes(menu)) menu.open = false;
    if (direct.popover && !event.composedPath().includes(direct.popover.host)) closeComposerPopover();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && direct.popover && !event.defaultPrevented && !byId("image-dialog").open) {
      event.preventDefault();
      closeComposerPopover(true);
    }
  });
  window.addEventListener("focus", syncRegisteredWorkspaces);
  window.addEventListener("focus", () => {
    const view = direct.view;
    if (nativeDirectWindow() && (view?.thread?.agent || view?.selection?.agent) === "codex")
      void readCatalog().catch(() => {});
  });
  window.addEventListener("blur", () => direct.mention?.reset());
  window.addEventListener("resize", () => closeComposerPopover());
}

const lastDirectWorkspace = "steep-direct-last-workspace";

function rememberDirectWorkspace(view) {
  const workspace = view?.workspace;
  if (!workspaceState || !workspaceEntry(workspace)) return;
  const binding = directDraftBinding(workspace);
  if (!binding || view.workspaceBinding !== binding) return;
  try { localStorage.setItem(lastDirectWorkspace, JSON.stringify({workspace, binding})); } catch {}
}

function preferredWorkspace() {
  const entries = workspaceState?.workspaces || [];
  try {
    const saved = JSON.parse(localStorage.getItem(lastDirectWorkspace));
    const workspace = canonicalWorkspaceID(saved?.workspace);
    if (saved && entries.some(({id}) => id === workspace) && saved.binding === directDraftBinding(workspace))
      return workspace;
  } catch {}
  const recent = direct.lastRecentWorkspace;
  if (recent && entries.some(({id}) => id === recent.id) && recent.binding === directDraftBinding(recent.id))
    return recent.id;
  return entries[0]?.id || null;
}

function renderWorkspaceFilters() {
  const host = byId("thread-filters");
  const agentName = direct.agentFilter === "all" ? "全部 Agent" : directAgents[direct.agentFilter];
  const agentToggle = el("summary", "agent-filter-trigger direct-session-filter", icon("filter"));
  setControlLabel(agentToggle, "按 Agent 筛选：" + agentName);
  agentToggle.classList.toggle("is-filtered", direct.agentFilter !== "all");
  const options = el("div", "agent-filter-panel");
  const agentMenu = el("details", "agent-filter-menu", agentToggle, options);
  for (const [id, name] of Object.entries({all:"全部 Agent", ...directAgents})) {
    const option = button(name, () => {
      if (id === direct.agentFilter) {
        agentMenu.open = false;
        agentToggle.focus();
        return;
      }
      direct.agentFilter = id;
      direct.threads = [];
      direct.threadRevision = null;
      direct.threadError = null;
      renderThreads();
      renderWorkspaceFilters();
      host.querySelector(".agent-filter-trigger").focus();
      refreshThreads();
    }, "agent-filter-option");
    option.setAttribute("aria-pressed", String(id === direct.agentFilter));
    if (id === direct.agentFilter) option.append(icon("check"));
    options.append(option);
  }
  agentMenu.addEventListener("toggle", () => {
    if (agentMenu.open) options.querySelector('[aria-pressed="true"]')?.focus();
  });
  agentMenu.addEventListener("keydown", event => {
    if (!agentMenu.open) return;
    const choices = [...options.querySelectorAll("button")];
    if (event.key === "Escape") {
      event.preventDefault();
      agentMenu.open = false;
      agentToggle.focus();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      choices[(choices.indexOf(document.activeElement) + step + choices.length) % choices.length].focus();
    }
  });
  agentMenu.addEventListener("focusout", (event) => {
    if (event.relatedTarget && !agentMenu.contains(event.relatedTarget)) agentMenu.open = false;
  });
  replace(host, agentMenu);
}

async function syncRegisteredWorkspaces() {
  if (!token || !workspaceState) return;
  const previous = workspaceState;
  try {
    const fresh = await request("/v2/workspaces");
    if (previous === workspaceState && (JSON.stringify(previous.workspace_id_map) !== JSON.stringify(fresh.workspace_id_map) ||
        JSON.stringify(previous.draft_bindings) !== JSON.stringify(fresh.draft_bindings) ||
        JSON.stringify(previous.workspaces) !== JSON.stringify(fresh.workspaces))) applyWorkspaceState(fresh, true);
  } catch (error) {
    if (byId("workspaces-dialog").open) workspaceFeedback(error.message);
  }
}

function applyWorkspaceState(data, fromPicker = false) {
  if (!Array.isArray(data?.workspaces) || data.workspaces.some((row) => !row ||
    !["id", "name", "path"].every((key) => typeof row[key] === "string"))) {
    throw new Error("收到无效的工作区清单，请重试");
  }
  const priorBindings = workspaceState && new Map(workspaceEntries().map(row => [row.id, directDraftBinding(row.id)]));
  workspaceState = data;
  if (!priorBindings && direct.lastRecentWorkspace?.id) {
    const recent = direct.lastRecentWorkspace.id;
    direct.lastRecentWorkspace.binding = directDraftBinding(recent);
  }
  const choice = data.workspaces.find((row) => row.path === data.selectedPath);
  if (direct.workspace !== "all" && !workspaceEntry(direct.workspace)) direct.workspace = "all";
  renderWorkspaceFilters();
  if (priorBindings) directDrafts.render();
  else void directDrafts.refresh();
  window.directSessionSources?.syncWorkspace();
  direct.threads = direct.threads.filter(row => workspaceEntry(row.workspace) &&
    (!priorBindings || priorBindings.get(row.workspace) === directDraftBinding(row.workspace)));
  if (direct.active) renderThreads();
  if (direct.active && !direct.threadRequest) void window.directLibrary?.refresh();
  const invalidBinding = view => !workspaceEntry(view.workspace) ||
    (view.workspaceBinding && view.workspaceBinding !== directDraftBinding(view.workspace));
  for (const [key, view] of direct.views) {
    if (invalidBinding(view)) direct.views.delete(key);
    else if (!view.workspaceBinding) view.workspaceBinding = directDraftBinding(view.workspace);
  }
  if (direct.view?.workspace && invalidBinding(direct.view)) {
    const view = direct.view;
    directDrafts.persist(view);
    if (!view.thread && hasDirectDraftContent(view)) {
      view.workspaceNeedsSelection = true;
      view.sendError = "工作区绑定已变化，草稿已保留，请重新选择工作区。";
    } else {
      direct.view = emptyDirectView(choice?.id || null);
      direct.view.workspaceNeedsSelection = !choice;
    }
  }
  if (direct.view && !direct.view.thread && !direct.view.run && !direct.view.busy) {
    if (!hasDirectDraftContent(direct.view) && (choice || !direct.view.workspaceNeedsSelection)) {
      const useSelection = choice && !direct.view.workspaceChosen;
      direct.view.workspace = (useSelection && choice.id) || workspaceEntry(direct.view.workspace)?.id || preferredWorkspace();
      direct.view.workspaceBinding = directDraftBinding(direct.view.workspace);
      direct.view.workspaceNeedsSelection = false;
      if (useSelection) {
        direct.view.workspaceChosen = true;
        rememberDirectWorkspace(direct.view);
      }
    }
    if (direct.active) renderDirect();
  }
  if (fromPicker) {
    byId("settings-panel-routing")?.updateWorkspaces?.(data.workspaces);
    if (!direct.active && draftMode) {
      if (choice) getDraft("new").workspace = choice.id;
      openNewChat();
    }
    refreshThreads(true);
  }
  if (byId("workspaces-dialog").open) renderWorkspaceManager();
}

function bindSidebarResize(shell, handle, storage) {
  const minimum = 190, maximum = 420, defaultWidth = 248;
  const key = "runner-sidebar-width";
  let width = defaultWidth;
  let drag;
  function resize(next, persist = false) {
    width = Math.round(Math.max(minimum, Math.min(maximum, next)));
    shell.style.setProperty("--sidebar-expanded-width", width + "px");
    handle.setAttribute("aria-valuenow", String(width));
    if (persist) {
      try { (storage ?? localStorage).setItem(key, String(width)); } catch {}
    }
  }
  handle.setAttribute("aria-valuemin", String(minimum));
  handle.setAttribute("aria-valuemax", String(maximum));
  try { resize(Number.parseFloat((storage ?? localStorage).getItem(key)) || defaultWidth); }
  catch { resize(defaultWidth); }
  handle.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || drag) return;
    handle.setPointerCapture(event.pointerId);
    drag = {id: event.pointerId, start: event.clientX, width};
    shell.classList.add("sidebar-resizing");
  });
  handle.addEventListener("pointermove", (event) => {
    if (drag?.id === event.pointerId) resize(drag.width + event.clientX - drag.start);
  });
  handle.addEventListener("lostpointercapture", (event) => {
    if (drag?.id !== event.pointerId) return;
    drag = null;
    resize(width, true);
    shell.classList.remove("sidebar-resizing");
  });
  handle.addEventListener("dblclick", () => resize(defaultWidth, true));
  handle.addEventListener("keydown", (event) => {
    const next = {ArrowLeft: width - 16, ArrowRight: width + 16, Home: minimum, End: maximum}[event.key];
    if (!Number.isFinite(next)) return;
    event.preventDefault();
    resize(next, true);
  });
}

// WebKit paints the leading above wrapped lines as part of the native selection.
// Use text range bounds for reply highlights and leave the browser selection intact.
function bindReplySelection() {
  let active = null;
  let frame = 0;
  const resize = new ResizeObserver(schedule);
  function schedule() {
    if (!frame) frame = requestAnimationFrame(paint);
  }
  function paint() {
    frame = 0;
    const selection = window.getSelection();
    const range = selection?.rangeCount && !selection.isCollapsed ? selection.getRangeAt(0) : null;
    const common = range?.commonAncestorContainer;
    const element = common?.nodeType === Node.TEXT_NODE ? common.parentElement : common;
    const prose = element?.closest?.(".direct-agent .prose") || null;
    if (active !== prose) {
      if (active) {
        active.style.removeProperty("--reply-selection-fill");
        active.removeAttribute("data-text-selection");
        resize.unobserve(active);
      }
      active = prose;
      if (active) resize.observe(active);
    }
    if (!prose) return;
    const box = prose.getBoundingClientRect();
    const walker = document.createTreeWalker(common, NodeFilter.SHOW_TEXT);
    const fragment = document.createRange();
    const fills = [];
    for (let text = common.nodeType === Node.TEXT_NODE ? common : walker.nextNode(); text; text = walker.nextNode()) {
      if (!range.intersectsNode(text)) continue;
      // Scrollable code and interactive controls keep their own native highlight.
      if (text.parentElement.closest("pre, button, textarea, [contenteditable=true]")) {
        fills.length = 0;
        break;
      }
      fragment.selectNodeContents(text);
      if (text === range.startContainer) fragment.setStart(text, range.startOffset);
      if (text === range.endContainer) fragment.setEnd(text, range.endOffset);
      for (const rect of fragment.getClientRects()) {
        if (rect.width && rect.height) fills.push(
          `linear-gradient(var(--selection),var(--selection)) ${rect.left - box.left}px ${rect.top - box.top}px / ${rect.width}px ${rect.height}px no-repeat`);
      }
    }
    prose.toggleAttribute("data-text-selection", fills.length > 0);
    if (fills.length) prose.style.setProperty("--reply-selection-fill", fills.join(","));
    else prose.style.removeProperty("--reply-selection-fill");
  }
  document.addEventListener("selectionchange", schedule);
}

function bindMessageQuotes() {
  const bodies = ".dsh-user-bubble, .direct-reply .prose, .chat-user > p, .chat-user .quoted-message p, .quoted-message .quote-full, .chat-user .chat-quote, .chat-agent > .prose";
  const action = button("引用文本", () => insert(false), "message-quote");
  const annotate = button("添加批注", () => insert(true), "message-annotate");
  action.hidden = annotate.hidden = true;
  document.body.append(action, annotate);
  let frame = 0;

  function current() {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return null;
    const range = selection.getRangeAt(0);
    const node = range.commonAncestorContainer;
    const body = (node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement)?.closest(bodies);
    const scroll = body?.closest("#direct-scroll, #task-tab-content");
    const input = scroll?.closest("main")?.querySelector(".dsh-composer-input, .chat-composer .chat-input");
    if (!input?.addQuote || input.readOnly || input.disabled || !input.getClientRects().length) return null;
    const text = selection.toString();
    return text.trim() ? {range, scroll, input, text, body} : null;
  }

  function insert(edit) {
    const selected = current();
    if (!selected) { action.hidden = annotate.hidden = true; return; }
    const {input, text, body, range} = selected;
    const source = body.closest("#direct-turns") ? window.directReading?.messageSource(body, range) : null;
    if (!input.addQuote(text, {source, edit: edit && Boolean(source)})) return;
    action.hidden = annotate.hidden = true;
    window.getSelection().removeAllRanges();
    if (!edit || !source) input.focus();
  }

  function position() {
    frame = 0;
    const selected = current();
    if (!selected) { action.hidden = annotate.hidden = true; return; }
    const bounds = selected.scroll.getBoundingClientRect();
    const top = Math.max(bounds.top, 0), bottom = Math.min(bounds.bottom, innerHeight);
    const left = Math.max(bounds.left, 0), right = Math.min(bounds.right, innerWidth);
    const line = Array.from(selected.range.getClientRects()).find(r =>
      r.width && r.height && r.bottom > top && r.top < bottom && r.right > left && r.left < right);
    if (!line) { action.hidden = annotate.hidden = true; return; }
    action.hidden = false;
    annotate.hidden = !direct.view?.thread?.id || !selected.body.closest(".direct-reply") || !window.directReading;
    const {width, height} = action.getBoundingClientRect();
    const buttonsWidth = width + (annotate.hidden ? 0 : annotate.getBoundingClientRect().width + 4);
    const middle = (Math.max(left, line.left) + Math.min(right, line.right)) / 2;
    const x = Math.max(left + 4, Math.min(middle - buttonsWidth / 2, right - buttonsWidth - 4));
    action.style.left = x + "px";
    action.style.top = (line.top - height - 5 >= top ? line.top - height - 5 :
      Math.max(top, Math.min(line.bottom + 5, bottom - height))) + "px";
    annotate.style.left = x + width + 4 + "px";
    annotate.style.top = action.style.top;
  }

  function schedule() {
    if (!frame) frame = setTimeout(position, 16);
  }
  action.addEventListener("mousedown", event => event.preventDefault());
  annotate.addEventListener("mousedown", event => event.preventDefault());
  document.addEventListener("selectionchange", schedule);
  document.addEventListener("scroll", () => {
    if (!action.hidden || window.getSelection()?.type === "Range") schedule();
  }, true);
  window.addEventListener("resize", schedule);
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.defaultPrevented && !action.hidden) {
      window.getSelection().removeAllRanges();
      action.hidden = annotate.hidden = true;
    }
  });
}

function bindAppearance() {
  const root = document.documentElement;
  const native = window.webkit?.messageHandlers?.steepAppearance;

  function persist(key) {
    const theme = root.dataset.theme || "system";
    const style = root.dataset.style || "suci";
    if (native) {
      native.postMessage({theme, style});
    } else {
      try { localStorage.setItem("steep-" + key, key === "theme" ? theme : style); } catch {}
    }
  }

  function bindGroup(id, field, initial, apply) {
    const group = byId(id);
    const options = Array.from(group.querySelectorAll('[role="radio"]'));
    function update(value) {
      for (const option of options) {
        const selected = option.dataset[field] === value;
        option.setAttribute("aria-checked", String(selected));
        option.tabIndex = selected ? 0 : -1;
      }
    }
    function choose(option) {
      update(option.dataset[field]);
      apply(option.dataset[field]);
    }
    update(initial);
    for (const option of options) option.addEventListener("click", () => choose(option));
    group.addEventListener("keydown", event => {
      const current = options.indexOf(event.target);
      if (current < 0 || event.altKey || event.metaKey || event.ctrlKey) return;
      const n = options.length;
      const next = {ArrowLeft: (current + n - 1) % n, ArrowUp: (current + n - 1) % n,
        ArrowRight: (current + 1) % n, ArrowDown: (current + 1) % n, Home: 0, End: n - 1}[event.key];
      if (!Number.isInteger(next)) return;
      event.preventDefault();
      choose(options[next]);
      options[next].focus({preventScroll: true});
    });
  }

  bindGroup("appearance-options", "appearance", root.dataset.theme || "system", theme => {
    if (theme === "system") delete root.dataset.theme;
    else root.dataset.theme = theme;
    document.querySelector('meta[name="color-scheme"]').content = theme === "system" ? "light dark" : theme;
    persist("theme");
  });
  bindGroup("style-options", "style", root.dataset.style || "suci", style => {
    // 各主题阅读列的宽度不同。保持当前可见轮次，不重建草稿和消息节点。
    const scroll = byId("direct-scroll");
    const pinned = direct.followBottom && !window.directReading?.isFinding();
    const top = scroll.getBoundingClientRect().top;
    const anchor = !pinned && direct.active
      ? direct.view?.turns.find(turn => turn.element?.getBoundingClientRect().bottom > top)?.element : null;
    const before = anchor?.getBoundingClientRect().top;
    root.dataset.style = style;
    if (anchor) scroll.scrollTop += anchor.getBoundingClientRect().top - before;
    else if (pinned && direct.active) scroll.scrollTop = scroll.scrollHeight;
    persist("style");
  });
}

async function start() {
  bindAppearance();
  bindReplySelection();
  bindMessageQuotes();
  bindDirect();
  document.querySelectorAll("[data-close]").forEach((control) => {
    control.addEventListener("click", () => {
      const dialog = control.closest("dialog");
      if (dialog.id === "workspaces-dialog") leaveWorkspaceManagerView(() => dialog.close());
      else dialog.close();
    });
  });
  byId("workspaces-dialog").addEventListener("cancel", (event) => {
    const confirmation = byId("workspace-manager-confirmation");
    if (!confirmation.hidden) {
      event.preventDefault();
      confirmation.querySelector("button")?.click();
      return;
    }
    if (!workspaceManagerView?.editor?.hasUnsavedChanges?.() && !workspaceManagerView?.editor?.isBusy?.()) return;
    event.preventDefault();
    leaveWorkspaceManagerView(() => byId("workspaces-dialog").close());
  });
  const toggle = byId("sidebar-toggle");
  const shell = document.querySelector(".app-shell");
  bindSidebarResize(shell, byId("sidebar-resizer"));
  function setCollapsed(collapsed) {
    shell.classList.toggle("sidebar-collapsed", collapsed);
    const label = collapsed ? "展开侧边栏" : "折叠侧边栏";
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
  }
  try { setCollapsed(localStorage.getItem("runner-sidebar-collapsed") === "true"); } catch {}
  toggle.addEventListener("click", () => {
    const collapsed = !shell.classList.contains("sidebar-collapsed");
    setCollapsed(collapsed);
    try { localStorage.setItem("runner-sidebar-collapsed", String(collapsed)); } catch {}
  });
  for (const entry of byId("filters").children) {
    entry.title = entry.children[1].textContent;
    entry.setAttribute("aria-label", entry.title);
  }
  byId("sidebar-settings").addEventListener("click", () => { byId("settings-dialog").showModal(); loadSettings(); });
  byId("sidebar-status")?.addEventListener("click", () => { byId("settings-dialog").showModal(); loadSettings("health"); });
  bindImagePreview();
  byId("search").addEventListener("input", renderList);
  byId("filters").addEventListener("click", (event) => {
    const control = event.target.closest("[data-filter]");
    if (!control) return;
    selectFilter(control.dataset.filter);
  });
  byId("new-button").addEventListener("click", openNewChat);
  try {
    await authenticate();
    byId("new-button").disabled = false;
    const registered = request("/v2/workspaces").then((data) => {
      if (!workspaceState) applyWorkspaceState(data);
    }).catch((error) => workspaceFeedback(`无法读取本机工作区 · ${error.message}`));
    const listing = openNewDirect(true);
    const initial = direct.view;
    void Promise.allSettled([registered, listing]).then(() => {
      if (direct.active && direct.view === initial && !initial.thread && !initial.busy && !initial.run &&
          !initial.workspaceNeedsSelection && !initial.workspaceChosen && !hasDirectDraftContent(initial)) {
        const workspace = preferredWorkspace();
        if (initial.workspace !== workspace) {
          initial.workspace = workspace;
          initial.workspaceBinding = directDraftBinding(workspace);
          renderDirect();
        }
      }
      if (direct.active && direct.view) hydrateDirectComposer(direct.view);
    });
    const entryParams = new URLSearchParams(location.search);
    window.__steepOpenChat = (agent, id) => loadDirectThread(agent, id);
    if (entryParams.get("panel") === "workspaces") openWorkspaceManager();
    connectEvents();
    refreshList();
    setInterval(() => { refreshList(); refreshThreads(); }, 15000);
    if (Object.hasOwn(directAgents, entryParams.get("chatAgent")) && entryParams.get("chatID"))
      await window.__steepOpenChat(entryParams.get("chatAgent"), entryParams.get("chatID"));
  } catch (error) {
    renderConnection(false);
    message(byId("page-error"), error.message);
    byId("direct-turns").replaceChildren(el("p", "error", error.message));
  }
}

window.__steepDragHover = (on) => {
  if (direct.active) document.querySelector(".dsh-composer-card")?.classList.toggle("is-drop-target", on);
};
window.__steepDropScope = () => direct.active && !direct.view?.busy ? direct.view?.grantScope : null;
window.__steepDropPaths = (payload) => {
  if (direct.active && direct.view?.grantScope === payload.scope) direct.view.receivePaths?.(payload);
};
window.__steepWorkspaces = (payload) => {
  try {
    if (payload.error) throw new Error(payload.error);
    applyWorkspaceState(payload, true);
    workspaceFeedback();
  } catch (error) { workspaceFeedback(error.message); }
};
window.__steepManageWorkspaces = openWorkspaceManager;
start();
