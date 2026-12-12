"use strict";

function formatSubagentDuration(milliseconds) {
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return "";
  const seconds = Math.floor(milliseconds / 1000);
  const minutes = Math.floor(seconds / 60);
  const pad = value => String(value).padStart(2, "0");
  if (minutes >= 60) return `${Math.floor(minutes / 60)}h ${pad(minutes % 60)}m`;
  if (minutes) return `${minutes}m ${pad(seconds % 60)}s`;
  return `${seconds}s`;
}

window.directSubagents = (() => {
  const labels = {started:"已开始", completed:"已完成", failed:"失败", stopped:"已停止", unknown:"状态未记录"};
  let current, panel, clock;

  function updateClock() {
    clearInterval(clock);
    clock = null;
    if (document.hidden) return;
    const refresh = () => {
      const now = Date.now();
      const durations = byId("direct-main").querySelectorAll(
        ":is(.direct-subagents-inline, .direct-subagents-panel:not([hidden])) .direct-subagents-elapsed[data-start]");
      for (const duration of durations) duration.update(now);
      if (!durations.length) {
        clearInterval(clock);
        clock = null;
      }
      return durations.length;
    };
    if (refresh()) clock = setInterval(refresh, 1000);
  }

  function eligible(view) {
    return Boolean(direct.active && view?.thread?.agent === "codex" && view.thread.id &&
      workspaceEntry(view.workspace) && directDraftBinding(view.workspace));
  }

  function valid(state) {
    return state && current === state && direct.view === state.view && eligible(state.view) &&
      state.view.thread.id === state.parent && directDraftBinding(state.view.workspace) === state.binding;
  }

  function cancel(state) {
    if (!state) return;
    clearTimeout(state.timer);
    state.controller?.abort();
    state.controller = null;
  }

  function readingPosition() {
    const scroll = byId("direct-scroll");
    const top = scroll.getBoundingClientRect().top;
    const anchor = [...byId("direct-turns").children].find(row => row.getBoundingClientRect().bottom > top);
    return {scroll, anchor, offset:anchor ? anchor.getBoundingClientRect().top - top : 0,
      top:scroll.scrollTop, atBottom:scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop < 24};
  }

  function restoreReading(position) {
    const {scroll, anchor, offset, top, atBottom} = position;
    if (atBottom) scroll.scrollTop = scroll.scrollHeight;
    else if (anchor?.isConnected)
      scroll.scrollTop += anchor.getBoundingClientRect().top - scroll.getBoundingClientRect().top - offset;
    else scroll.scrollTop = top;
  }

  function close(restore = false) {
    if (!panel || panel.root.hidden) return;
    const state = current;
    const position = state?.view === direct.view ? readingPosition() : null;
    panel.root.hidden = true;
    for (const control of panel.tabs.querySelectorAll(".direct-subagents-choice")) selectRow(control, false);
    panel.tabKey = null;
    if (position) restoreReading(position);
    cancel(state);
    if (state) {
      updateEntries(state);
      if ([...state.details.values()].some(detail => detail.status === "started")) schedule(state, 1600);
    }
    if (restore && state) {
      const key = state.trigger?.dataset.subagentKey;
      const control = state.trigger?.isConnected ? state.trigger : !key ? state.header :
        [...byId("direct-turns").querySelectorAll("[data-subagent-key]")].find(node => node.dataset.subagentKey === key);
      control?.focus({preventScroll:true});
    }
  }

  function schedule(state, delay = 0) {
    if (!state || !valid(state) || document.hidden) return;
    clearTimeout(state.timer);
    state.timer = setTimeout(() => void read(state), delay);
  }

  function sync(view) {
    if (current?.view === view && valid(current)) return;
    close();
    cancel(current);
    current = null;
    if (!eligible(view) || view !== direct.view) return;
    current = {view, parent:view.thread.id, binding:directDraftBinding(view.workspace), rows:[], details:new Map(), queried:false};
    schedule(current);
  }

  function updateEntries(state) {
    if (state.header) {
      const count = state.rows.length;
      state.header.hidden = !count;
      state.header.querySelector("span").textContent = `子 Agent · ${count}`;
      state.header.setAttribute("aria-label", `查看 ${count} 个子 Agent`);
    }
    for (const control of byId("direct-turns").querySelectorAll(".direct-subagents-inline")) control.update();
    updateClock();
  }

  function resolve(rows, target) {
    if (!target) return null;
    if (target.child_id) return rows.find(row => row.id === target.child_id) || null;
    if (!target.task_name) return null;
    const matches = rows.filter(row => row.task_name === target.task_name);
    return matches.length === 1 ? matches[0] : null;
  }

  function visible() {
    return Boolean(panel && !panel.root.hidden);
  }

  function rowData(state, call, child) {
    const detail = state?.details.get(child?.id);
    const name = child?.name || call?.label || call?.task_name?.split("/").filter(Boolean).at(-1) || "子 Agent";
    const role = detail?.role_id || child?.role_id || call?.role_id || child?.role || call?.role;
    const avatar = viewRoleAvatar(state?.view, role, name);
    return {
      name, avatar,
      status: detail?.status || child?.status || call?.status || "unknown",
      description: detail?.description || child?.description || call?.description || call?.task_description || "",
      start: detail?.started_at ?? child?.started_at ?? call?.started_at,
      end: detail?.ended_at ?? child?.ended_at ?? call?.ended_at,
    };
  }

  function timestamp(value) {
    return typeof value === "number" ? value : value ? Date.parse(value) : NaN;
  }

  function selectRow(control, selected) {
    control.setAttribute("aria-pressed", String(selected));
    if (selected) control.setAttribute("aria-current", "true");
    else control.removeAttribute("aria-current");
  }

  function renderRow(data, action, selected, className) {
    const {name, avatar, status, description, start, end} = data;
    const statusIcon = icon({started:"spinner", completed:"check", failed:"close", stopped:"close"}[status] || "emptyCircle");
    statusIcon.classList.add("direct-subagents-row-status");
    statusIcon.dataset.state = status;
    const initial = Array.from(name.trim())[0] || "";
    const portrait = workspaceRoleAvatar({avatar}, "direct-subagents-avatar", initial);
    portrait.setAttribute("aria-hidden", "true");
    const elapsed = el("span", "direct-subagents-elapsed");
    const began = timestamp(start), finished = timestamp(end);
    if (Number.isFinite(began)) {
      if (status === "started") {
        elapsed.dataset.start = "";
        elapsed.update = now => {
          const value = formatSubagentDuration(now - began);
          if (elapsed.textContent !== value) elapsed.textContent = value;
        };
        elapsed.update(Date.now());
      } else if (Number.isFinite(finished)) elapsed.textContent = formatSubagentDuration(finished - began);
    }
    const arrow = icon("chevron");
    arrow.classList.add("direct-subagents-open-icon");
    const control = button(el("span", "direct-subagents-name", name), action, `direct-subagents-row ${className}`);
    control.prepend(statusIcon, portrait);
    control.append(el("span", "direct-subagents-description", description), elapsed, arrow);
    control.title = description || name;
    control.setAttribute("aria-label", `查看子 Agent ${name} · ${labels[status] || labels.unknown}`);
    selectRow(control, selected);
    return control;
  }

  function viewRoleAvatar(view, id, name) {
    const roles = view?.collaborationDirectory?.targets || [];
    return roles.find(role => role.kind === "role" && (role.id === id || role.label === name))?.avatar ||
      workspaceRoleAvatarFor(id, name);
  }

  function buildPanel() {
    if (panel) return panel;
    const title = el("h2", null, "子 Agent");
    title.tabIndex = -1;
    const refresh = button("刷新", () => {
      if (!current) return;
      cancel(current);
      schedule(current);
    }, "direct-subagents-quiet");
    const dismiss = setControlLabel(button(icon("close"), () => close(true), "direct-reading-button"), "关闭子 Agent 面板");
    const tabs = el("div", "direct-subagents-choices");
    tabs.setAttribute("role", "group");
    tabs.setAttribute("aria-label", "选择子 Agent");
    const log = el("div", "direct-subagents-log");
    log.tabIndex = 0;
    log.setAttribute("aria-label", "子 Agent 的公开记录");
    const root = el("aside", "direct-subagents-panel",
      el("header", "direct-subagents-head", title, el("div", "direct-subagents-actions", refresh, dismiss)), tabs, log);
    root.setAttribute("aria-label", "子 Agent 详情");
    root.hidden = true;
    root.addEventListener("keydown", event => {
      if (event.key === "Escape") {
        event.preventDefault();
        close(true);
      }
    });
    byId("direct-main").append(root);
    panel = {root, title, tabs, log, refresh};
    return panel;
  }

  function select(state, target) {
    if (!valid(state)) return;
    state.target = target;
    state.selection = resolve(state.rows, target)?.id || null;
    state.detail = null;
    state.error = null;
    cancel(state);
    panel.log.scrollTop = 0;
    render(state);
    updateEntries(state);
    schedule(state);
  }

  function open(view, target, trigger) {
    sync(view);
    if (!current || !valid(current)) return;
    window.directAside?.hide();
    const position = readingPosition();
    buildPanel().root.hidden = false;
    restoreReading(position);
    current.trigger = trigger;
    if (!target && current.rows.length === 1) target = {child_id:current.rows[0].id};
    select(current, target);
    panel.title.focus({preventScroll:true});
  }

  function render(state) {
    if (!visible() || !valid(state)) return;
    const calls = new Map();
    for (const turn of state.view.turns) {
      for (const call of turn.subagent_calls || []) {
        const child = resolve(state.rows, call);
        if (child) calls.set(child.id, call);
      }
    }
    const choices = state.rows.map(child => ({id:child.id, data:rowData(state, calls.get(child.id), child)}));
    const tabKey = JSON.stringify([choices, state.selection]);
    if (panel.tabKey !== tabKey) {
      panel.tabKey = tabKey;
      const focused = document.activeElement?.dataset.child;
      const buttons = choices.map(({id, data}) => {
        const item = renderRow(data, () => select(state, {child_id:id}), id === state.selection, "direct-subagents-choice");
        item.dataset.child = id;
        return item;
      });
      replace(panel.tabs, ...buttons);
      panel.tabs.hidden = !buttons.length;
      if (focused) buttons.find(item => item.dataset.child === focused)?.focus({preventScroll:true});
    }
    const detail = state.detail;
    const chosen = state.rows.find(row => row.id === state.selection);
    const newKey = JSON.stringify([state.parent, chosen, detail?.version, state.error, state.target, state.queried]);
    if (panel.logKey === newKey) return;
    panel.logKey = newKey;
    if (!detail || state.error) {
      const message = state.error || (chosen ? "正在读取公开记录…" :
        state.target ? (state.queried ? "本机索引还没有这位子 Agent 的已验证记录。" : "正在核对这个子 Agent 的原生会话…") :
        !state.queried ? "正在读取子 Agent…" :
        state.rows.length ? "选择一位子 Agent，查看它的公开记录。" : "当前没有可查看的子 Agent。");
      replace(panel.log, el("p", state.error ? "error" : "direct-subagents-note", message));
      return;
    }
    const scroll = panel.log.scrollTop;
    const atBottom = panel.log.scrollHeight - panel.log.clientHeight - scroll < 24;
    const name = el("h3", null, chosen?.name || "子 Agent");
    const status = el("span", "direct-subagents-status", labels[detail.status] || labels.unknown);
    status.dataset.state = detail.status;
    const heading = el("div", "direct-subagents-summary", name,
      chosen?.role ? el("span", "direct-subagents-role", chosen.role) : null, status);
    const items = detail.events.map(event => {
      if (event.kind === "tool") return el("li", "direct-subagents-tool", el("span", null, event.text),
        event.status ? el("small", null, labels[event.status] || "") : null);
      const reply = event.kind === "reply";
      return el("li", reply ? "direct-subagents-reply" : "direct-subagents-progress",
        el("h4", null, reply ? "最终答复" : "工作进度"), el("p", null, event.text));
    });
    replace(panel.log, heading, items.length ? el("ol", "direct-subagents-events", ...items) :
      el("p", "direct-subagents-note", "暂无可显示的进展。"));
    panel.log.scrollTop = atBottom && state.painted === state.selection ? panel.log.scrollHeight : scroll;
    state.painted = state.selection;
  }

  async function read(state) {
    if (!valid(state) || document.hidden || state.controller) return;
    const selection = visible() ? state.selection : null;
    const params = new URLSearchParams({parent:state.parent, workspace:state.view.workspace, binding:state.binding});
    if (state.view.origin) params.set("origin", "1");
    if (selection) {
      params.set("child", selection);
      if (state.detail?.version) params.set("version", state.detail.version);
    }
    const controller = new AbortController();
    state.controller = controller;
    try {
      const data = await request(`/v2/direct/subagents?${params}`, {scope:state.view.grantScope, signal:controller.signal});
      if (!valid(state) || state.controller !== controller) return;
      if (data.parent !== state.parent || !Array.isArray(data.children)) throw Error("子 Agent 回执与主会话不一致");
      state.rows = data.children;
      state.queried = true;
      state.error = null;
      if (selection) {
        if (data.child?.id !== selection) throw Error("子 Agent 回执与所选会话不一致");
        if (!data.child.unchanged) {
          state.detail = data.child;
          state.details.set(selection, data.child);
        }
      }
      if (visible() && !state.selection) state.selection = resolve(state.rows, state.target)?.id || null;
      render(state);
      updateEntries(state);
      if (!visible() || state.selection === selection) await readRowStatuses(state, selection, params, controller);
    } catch (error) {
      if (!valid(state) || state.controller !== controller || error.name === "AbortError") return;
      state.error = error.message;
      render(state);
    } finally {
      if (state.controller === controller) {
        state.controller = null;
        if (visible() && valid(state)) {
          state.refreshQueued = false;
          schedule(state, state.selection && state.selection !== selection ? 0 : 1600);
        } else if (state.refreshQueued) {
          state.refreshQueued = false;
          schedule(state, 120);
        } else if ([...state.details.values()].some(detail => detail.status === "started")) {
          schedule(state, 1600);
        }
      }
    }
  }

  async function readRowStatuses(state, selection, params, controller) {
    // The list response only guarantees verified identities. Use the same detail
    // endpoint and version check as the open panel for rows missing status.
    const refreshDetails = state.refreshDetails;
    state.refreshDetails = false;
    let changed = false;
    for (const child of state.rows) {
      if (child.id === selection || child.id === state.selection && visible()) continue;
      const known = state.details.get(child.id);
      if (child.status || !refreshDetails && ["completed", "failed", "stopped"].includes(known?.status)) continue;
      const query = new URLSearchParams(params);
      query.set("child", child.id);
      query.delete("version");
      if (known?.version) query.set("version", known.version);
      try {
        const data = await request(`/v2/direct/subagents?${query}`, {scope:state.view.grantScope, signal:controller.signal});
        if (!valid(state) || state.controller !== controller) return;
        if (data.parent === state.parent && data.child?.id === child.id && !data.child.unchanged) {
          const {events, ...summary} = data.child;
          state.details.set(child.id, summary);
          changed = true;
        }
      } catch {
        if (state.controller !== controller) return;
      }
    }
    if (changed) {
      render(state);
      updateEntries(state);
    }
  }

  function activity(view) {
    if (view !== direct.view) return;
    sync(view);
    if (current?.view !== view) return;
    current.refreshDetails = true;
    if (current.controller) current.refreshQueued = true;
    else schedule(current, 130);
  }

  function header(view) {
    sync(view);
    if (current?.view !== view) return null;
    if (!current.header) {
      const control = button(el("span", null, "子 Agent"), () => open(view, null, control),
        "dsh-ghost-trigger direct-subagents-trigger");
      control.setAttribute("aria-label", "查看子 Agent");
      control.hidden = true;
      current.header = control;
    }
    updateEntries(current);
    return current.header;
  }

  function turnControl(view, turn) {
    const node = el("div", "direct-subagents-inline");
    node.hidden = true;
    let callsKey, renderKey;
    node.update = () => {
      const calls = (turn.subagent_calls || []).filter(call => call.child_id || call.task_name);
      const key = JSON.stringify(calls);
      const state = current?.view === view ? current : null;
      if (key !== callsKey) {
        callsKey = key;
        if (calls.length && state) activity(view);
      }
      const resolved = calls.map(call => {
        const child = resolve(state?.rows || [], call);
        return {call, data:rowData(state, call, child), selected:Boolean(visible() && child && child.id === state?.selection)};
      });
      const nextKey = JSON.stringify(resolved.map(({data, call}) => [data, call]));
      if (nextKey === renderKey) {
        [...node.querySelectorAll("button")].forEach((control, index) =>
          selectRow(control, resolved[index].selected));
        return;
      }
      renderKey = nextKey;
      const focused = document.activeElement?.dataset.subagentKey;
      const running = resolved.filter(({data}) => data.status === "started").length;
      const title = calls.length > 1 ? el("div", "direct-subagents-group-title",
        `${calls.length} 个子 Agent · ${running ? `${running} 运行中` : "已全部结束"}`) : null;
      const controls = resolved.map(({call, data, selected}) => {
        const control = renderRow(data, () => open(view, call, control), selected, "direct-subagents-inline-control");
        control.dataset.subagentKey = call.child_id || call.id || call.task_name;
        return control;
      });
      node.hidden = !calls.length;
      replace(node, title, ...controls);
      if (focused) controls.find(control => control.dataset.subagentKey === focused)?.focus({preventScroll:true});
      if (node.isConnected) updateClock();
    };
    node.update();
    return node;
  }

  document.addEventListener("visibilitychange", () => {
    updateClock();
    if (document.hidden) cancel(current);
    else if (current) schedule(current);
  });
  return {header, turnControl, activity, sync, close, updateClock, refreshRows() {
    if (!valid(current)) return;
    render(current);
    updateEntries(current);
  }};
})();
