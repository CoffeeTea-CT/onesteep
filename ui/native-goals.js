"use strict";

const nativeGoalStatuses = {active: "已设定", paused: "已暂停", blocked: "受阻",
  usageLimited: "用量受限", budgetLimited: "预算耗尽", complete: "已完成"};

function parseNativeGoal(text, mode) {
  if (mode) return {action: mode, objective: text.trim()};
  const match = /^ {0,3}\/(?:goal|目标)(?:\s+([\s\S]*))?$/iu.exec(text);
  if (!match) return null;
  const value = (match[1] || "").trim();
  if (!value) return {action: "show"};
  const control = {pause: "pause", 暂停: "pause", resume: "resume", 继续: "resume", clear: "clear", 清除: "clear"};
  const action = Object.hasOwn(control, value.toLowerCase()) ? control[value.toLowerCase()] : null;
  if (action) return {action};
  const edit = /^(?:edit|编辑)(?:\s+([\s\S]*))?$/iu.exec(value);
  return edit ? {action: "edit", objective: (edit[1] || "").trim()} : {action: "create", objective: value};
}

function directCommand(text, mode, selection) {
  const goal = parseNativeGoal(text, mode);
  if (mode) return goal;
  const match = /^ {0,3}\/(persistent|持续|goal)(?:\r\n|\s|$)/iu.exec(text);
  if (!match) return goal;
  const alias = match[1].toLowerCase() === "goal";
  // 旧目标的显式管理动作以及中文 /目标 始终交给原生目标接口。
  if (alias) {
    if (selection?.agent !== "codex" || !["show", "create"].includes(goal?.action)) return goal;
    const model = selectedCodexModel(selection);
    if (!model || model.from_config_only || (selection.persistent && !supportsPersistent(selection)))
      return {action:"unverified"};
    if (!supportsPersistent(selection)) return goal;
  }
  const body = text.slice(match[0].length);
  const off = !alias && /^(?:off|关闭)$/iu.test(body.trim());
  const switchOnly = !body.trim() || off || (!alias && /^(?:on|开启)$/iu.test(body.trim()));
  return {action: "persistent", enabled: !off, text: switchOnly ? "" : body};
}

function composerNativeGoal(view, input, error, changed, picker) {
  const panel = el("div", "dsh-popover dsh-goal-command-popover");
  const summary = el("div", "dsh-goal-summary");
  const modeChip = el("div", "dsh-goal-chip");
  const host = el("div", "dsh-goal-entry", modeChip, input, panel);
  const route = "/v2/direct/goal";
  const shortcut = el("kbd", null, "/goal");
  const menuItem = button(el("span", "dsh-goal-command-line", goalIcon(),
    el("span", "dsh-goal-command-text", el("strong", null, "目标"), el("small", null, "设置或查看长期任务目标")),
    shortcut), select, "dsh-goal-command-option");
  const persistentItem = button(el("span", "dsh-goal-command-line", icon("infinity"),
    el("span", "dsh-goal-command-text", el("strong", null, "持续模式"), el("small", null, "持续推进多步任务")),
    el("kbd", null, "/persistent")), () => applyPersistent({enabled: true, text: ""}), "dsh-goal-command-option");
  persistentItem.id = "direct-persistent-option";
  menuItem.id = "direct-native-goal-option";
  for (const item of [persistentItem, menuItem]) {
    item.setAttribute("role", "option");
    item.addEventListener("pointerdown", event => event.preventDefault());
  }
  panel.hidden = modeChip.hidden = summary.hidden = true;
  panel.id = "direct-native-goal-commands";
  panel.setAttribute("role", "listbox");
  panel.setAttribute("aria-label", "对话命令");
  input.setAttribute("aria-controls", `${input.getAttribute("aria-controls") || ""} ${panel.id}`.trim());
  let dismissed = "";
  let painting = "";
  let composing = false;
  let menuSelected = null;
  let options = [];

  function command(text) { return directCommand(text, view.goalMode, view.selection); }

  function applyPersistent(action) {
    if (!picker.setPersistent(action.enabled)) {
      message(error, "当前模型不支持持续模式，请选择支持该模式的 Codex 模型。草稿已保留。");
      return true;
    }
    closeMenu();
    // 复用普通编辑的材料锚点和点名范围更新，避免把命令前缀交给模型。
    input.value = action.text;
    input.dispatchEvent(new Event("input", {bubbles: true}));
    if (!action.text) input.focus({preventScroll: true});
    return !action.text;
  }

  function goalIcon() {
    const mark = el("span", "dsh-goal-icon");
    mark.setAttribute("aria-hidden", "true");
    return mark;
  }

  function context() {
    return {agent: view.thread?.agent || view.selection?.agent, workspace: view.workspace,
      thread_id: view.thread?.id, origin: Boolean(view.origin)};
  }

  function stateKey() { return JSON.stringify(context()); }

  function state() { return view.goalState?.key === stateKey() ? view.goalState.data : null; }

  async function refresh(force = false) {
    const payload = context();
    const key = stateKey();
    if (!payload.workspace || !agentSupports(payload.agent, "goals")) return {supported: false};
    if (!force && state()) return state();
    if (view.goalRequest?.key === key) return view.goalRequest.promise;
    const query = new URLSearchParams({agent: payload.agent, workspace: payload.workspace});
    if (payload.thread_id) query.set("thread_id", payload.thread_id);
    if (payload.origin) query.set("origin", "1");
    const record = {key};
    view.goalRequest = record;
    record.promise = request(`${route}?${query}`).then((data) => {
      if (view.goalRequest === record && key === stateKey()) {
        view.goalState = {key, data};
        view.sync?.();
      }
      return data;
    }).finally(() => { if (view.goalRequest === record) view.goalRequest = null; });
    return record.promise;
  }

  function closeMenu() {
    panel.hidden = true;
    menuSelected = null;
    if (options.length) panel.replaceChildren();
    options = [];
    if ([menuItem.id, persistentItem.id].includes(input.getAttribute("aria-activedescendant")))
      input.removeAttribute("aria-activedescendant");
  }

  function matches(...commands) {
    const value = input.value.toLowerCase();
    return Boolean(value) && commands.some(name => name.startsWith(value));
  }

  function wantsGoal() {
    return matches("/目标") || (matches("/goal") && command("/goal")?.action === "show");
  }

  function prepareMenu() {
    paintMenu();
    if (!view.run && !view.goalMode && wantsGoal()) refresh().then(paintMenu).catch(() => {});
  }

  function paintMenu() {
    if (!input.isConnected || document.activeElement !== input || composing || !direct.active ||
        direct.view !== view || view.busy || view.goalMode || direct.popover || dismissed === input.value) {
      closeMenu();
      return;
    }
    const supported = supportsPersistent(view.selection);
    persistentItem.hidden = !supported || !matches("/persistent", "/持续", "/goal");
    menuItem.hidden = Boolean(view.run || !wantsGoal() || !state()?.supported);
    shortcut.textContent = supported ? "/目标" : "/goal";
    options = [persistentItem, menuItem].filter(item => !item.hidden);
    if (!options.length) { closeMenu(); return; }
    if (panel.firstElementChild !== options[0] || panel.childElementCount !== options.length)
      panel.replaceChildren(...options);
    if (!options.includes(menuSelected)) menuSelected = null;
    const active = menuSelected || options[0];
    for (const item of options) {
      item.setAttribute("aria-selected", String(item === active));
      item.setAttribute("aria-pressed", String(item === active));
    }
    panel.hidden = false;
    input.setAttribute("aria-activedescendant", active.id);
  }

  function setMode(mode, text) {
    view.goalMode = mode;
    view.text = input.value = text;
    view.collaborationSelections = [];
    view.collaborationRequest = null;
    closeMenu();
    input.focus({preventScroll: true});
    input.setSelectionRange(text.length, text.length);
    changed();
  }

  function select() {
    if (panel.hidden || !state()?.supported) return;
    const goal = state().goal;
    if (state().can_change === false || (goal && goal.status !== "complete")) {
      void perform({action: "show"}, true);
    } else setMode("create", "");
  }

  function scopeChanged() {
    closeMenu();
    if (view.goalMode) {
      view.text = input.value = `/目标 ${view.goalMode === "edit" ? "编辑 " : ""}${view.text}`;
      view.goalMode = null;
    }
    dismissed = "";
  }

  function paint() {
    paintMenu();
    const goal = state()?.goal;
    const allowed = state()?.can_change !== false;
    const signature = JSON.stringify([goal, allowed, view.goalShown === stateKey(), view.goalMode, view.busy, view.run]);
    if (signature === painting) return;
    painting = signature;
    modeChip.hidden = !view.goalMode;
    input.placeholder = view.goalMode ? "写下长期任务要达成的结果" : "发消息开始对话，Enter 发送，Shift + Enter 换行";
    input.setAttribute("aria-label", view.goalMode ? "目标正文" : "对话消息");
    if (view.goalMode) {
      const cancel = setControlLabel(button(icon("close"), () => {
        view.goalMode = null;
        input.focus({preventScroll: true});
        changed();
      }, "dsh-context-remove"), "取消编辑目标");
      cancel.disabled = Boolean(view.busy);
      replace(modeChip, goalIcon(), view.goalMode === "edit" ? "编辑目标" : "目标", cancel);
    }
    const showEmpty = !goal && view.goalShown === stateKey();
    summary.hidden = !goal && !showEmpty;
    if (!goal) {
      if (showEmpty) replace(summary, goalIcon(), el("span", "dsh-goal-objective", "当前会话还没有目标"));
      return;
    }
    const title = el("span", "dsh-goal-objective", goal.objective);
    title.title = goal.objective;
    const tools = el("div", "dsh-goal-actions");
    const disabled = Boolean(view.busy || view.run);
    const edit = button("编辑", () => {
      if (view.text.trim()) { message(error, "请先保留当前草稿，再编辑目标"); return; }
      setMode("edit", goal.objective);
    }, "text-button");
    const action = goal.status === "active" ? "pause" : "resume";
    const toggle = button(action === "pause" ? "暂停" : "继续", () => perform({action}, false), "text-button");
    const clear = button("清除", () => perform({action: "clear"}, false), "text-button");
    for (const item of [edit, toggle, clear]) item.disabled = disabled;
    if (allowed) tools.replaceChildren(...(goal.status === "complete" ? [clear] : [edit, toggle, clear]));
    const status = el("span", "dsh-goal-status", nativeGoalStatuses[goal.status] || goal.status);
    if (goal.status === "active") status.title = "目标已保存在本机会话。发送消息后由本机 Agent 处理。";
    replace(summary, goalIcon(), status, title, tools);
  }

  async function perform(command, fromInput) {
    if (view.busy || view.run) return;
    message(error);
    if (fromInput && (view.quotes?.length || view.materials?.length || view.files.length || view.paths.length)) {
      message(error, "目标命令不接收引用或附件。请先移除这些材料，当前草稿已保留。");
      return;
    }
    if (command.objective !== undefined && !command.objective) {
      message(error, "请填写目标正文");
      return;
    }
    const payload = context();
    let failure = "";
    view.busy = true;
    changed();
    try {
      const supported = await refresh(command.action === "show");
      if (!supported?.supported) throw new Error(`${directAgents[payload.agent]} 当前未开放原生目标。`);
      const response = command.action === "show" ? supported : await request(route, {body: {...payload, ...command,
        permission_mode: view.permissionMode}});
      if (response.thread) {
        view.thread = response.thread;
        view.turns = response.thread.turns || view.turns;
        view.contextUsage = response.thread.context_usage ?? null;
        direct.views.set(`${response.thread.agent}/${response.thread.id}`, view);
      }
      if (response.error) throw new Error(response.error);
      if (response.supported !== true || !Object.hasOwn(response, "goal")) throw new Error("未收到原生目标回执。");
      view.goalState = {key: stateKey(), data: response};
      view.goalShown = command.action === "show" ? stateKey() : null;
      if (fromInput) {
        view.goalMode = null;
        view.text = input.value = "";
        view.collaborationSelections = [];
        view.collaborationRequest = null;
      }
    } catch (problem) { failure = problem.message; }
    finally {
      view.busy = false;
      if (direct.view === view && view.thread && !payload.thread_id) {
        renderDirect();
        renderThreads();
        refreshThreads(true);
        const composer = document.getElementById("direct-composer");
        if (failure) message(composer.querySelector(".error"), failure);
        if (fromInput) composer.querySelector(".dsh-composer-input")?.focus({preventScroll: true});
      } else {
        if (failure) message(error, failure);
        view.sync?.();
        if (fromInput && input.isConnected) input.focus({preventScroll: true});
      }
    }
  }

  input.addEventListener("blur", closeMenu);
  input.addEventListener("compositionstart", () => { composing = true; closeMenu(); });
  input.addEventListener("compositionend", () => {
    composing = false;
    prepareMenu();
  });
  return {host, summary, paint, scopeChanged,
    isCommand: text => Boolean(command(text)),
    isGoal: text => {
      const action = command(text);
      return Boolean(action && action.action !== "persistent");
    },
    onInput(event) {
      dismissed = "";
      menuSelected = null;
      if (!event.isComposing) prepareMenu();
    }, keydown(event) {
      if (panel.hidden || !["Enter", "Escape", "ArrowDown", "ArrowUp"].includes(event.key) || event.shiftKey) return false;
      if (event.key === "Enter" && !menuSelected && command(input.value)) return false;
      event.preventDefault();
      if (event.key === "Enter") (menuSelected || options[0]).click();
      if (event.key === "Escape") { dismissed = input.value; closeMenu(); }
      if (event.key === "ArrowUp" || event.key === "ArrowDown") {
        const offset = event.key === "ArrowUp" ? -1 : 1;
        menuSelected = options[(options.indexOf(menuSelected || options[0]) + offset + options.length) % options.length];
        paintMenu();
      }
      return true;
    }, submit() {
      const action = command(view.text);
      if (!action) return false;
      if (action.action === "unverified") {
        message(error, "尚未确认当前模型的持续能力，草稿已保留。请刷新模型，或用 /目标 管理已有目标。");
        return true;
      }
      if (action.action === "persistent") return applyPersistent(action);
      if (view.run) { message(error, "请等本轮结束后操作目标"); return true; }
      void perform(action, true);
      return true;
    }};
}
