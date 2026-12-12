"use strict";

window.directLibrary = (() => {
  const prefPrefix = "steep-session-pref:";
  const seenPrefix = "steep-session-seen:";
  const activity = new Map();
  let retained = [];
  let archived = false;
  let ui, menuRow, menuAnchor, refreshTimer, markTimer, refreshVersion = 0, fetchLibrary;
  let menuScrollPositions;
  let focusRestore;
  let digestCache;
  let previousList;
  let previousRefresh;
  let titleUpdates;
  const projectOrderKey = "steep-project-order";
  const projectFoldPrefix = "steep-project-fold:";
  const projectPageSize = 5;
  const projectPages = new Map();
  const projectFolds = new Map();
  let projectOrder, projectQuery, draggedProject, dropProject;
  let visibleProjectPages = new Set();

  function key(row) { return row.agent + "/" + row.id; }
  function relativeTime(timestamp, now) {
    if (!Number.isFinite(timestamp) || timestamp <= 0) return "";
    const minutes = Math.max(0, Math.floor((now - timestamp) / 60000));
    if (minutes < 1) return "刚刚";
    if (minutes < 60) return `${minutes} 分钟`;
    if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时`;
    const date = new Date(timestamp), today = new Date(now);
    const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
    if (date >= yesterday) return "昨天";
    if (minutes < 10080) return `${Math.floor(minutes / 1440)} 天`;
    const monthDay = `${date.getMonth() + 1}/${date.getDate()}`;
    return date.getFullYear() === today.getFullYear() ? monthDay : `${date.getFullYear()}/${monthDay}`;
  }

  function binding(row) { return directDraftBinding(row.workspace); }

  function read(name) {
    try { return JSON.parse(localStorage.getItem(name)); }
    catch { return null; }
  }

  function preference(row) {
    const value = read(prefPrefix + key(row));
    if (!value?.binding || value.binding !== binding(row)) return {};
    if (value.alias && value.nativeRenameFrom && row.title && row.title !== value.nativeRenameFrom) {
      delete value.nativeRenameFrom;
      delete value.alias;
      try { storePreference(row, value); } catch {}
    }
    return value;
  }

  function state(row) {
    const live = activity.get(key(row));
    if (live?.binding !== binding(row)) return {};
    const seen = read(seenPrefix + key(row));
    const unread = Boolean(live?.completion_id &&
      (seen?.binding !== live.binding || seen.completion !== live.completion_id));
    return {...live, unread};
  }

  function relevant(row) {
    return Boolean(binding(row)) && (direct.workspace === "all" || row.workspace === direct.workspace) &&
      (direct.agentFilter === "all" || row.agent === direct.agentFilter);
  }

  function storedKeys() {
    const keys = [];
    try {
      for (let index = 0; index < localStorage.length; index++) {
        const name = localStorage.key(index);
        if (!name?.startsWith(prefPrefix)) continue;
        const pref = read(name);
        if (!pref?.binding || pref.binding !== binding(pref) || (direct.workspace !== "all" && pref.workspace !== direct.workspace)) continue;
        const id = name.slice(prefPrefix.length);
        if (direct.agentFilter === "all" || id.startsWith(direct.agentFilter + "/")) keys.push(id);
      }
    } catch {}
    return keys;
  }

  function storePreference(row, value) {
    const name = prefPrefix + key(row);
    if (value.alias || value.pinned || value.archived) localStorage.setItem(name, JSON.stringify(value));
    else localStorage.removeItem(name);
  }

  function updatePreference(row, patch) {
    const identity = binding(row);
    if (!identity) { notice("工作区绑定已变化，请重新打开会话"); return; }
    const value = {...preference(row), ...patch, workspace: row.workspace, binding: identity};
    try {
      storePreference(row, value);
    } catch {
      notice("无法保存会话的本机设置");
      return;
    }
    if (!retained.some(item => key(item) === key(row)) && (value.pinned || value.archived || value.alias)) retained.push({...row, binding: identity});
    closeMenu(true);
    renderThreads();
    if (direct.view?.thread && key(direct.view.thread) === key(row)) renderDirectHeader(direct.view);
    void refresh();
  }

  function allRows(rows = direct.threads) {
    const list = new Map();
    for (const row of retained) if (row.binding === binding(row)) list.set(key(row), row);
    for (const row of rows) if (relevant(row)) list.set(key(row), row);
    for (const page of projectPages.values()) {
      if (page.binding !== directDraftBinding(page.workspace) || page.agent !== direct.agentFilter) continue;
      for (const row of page.rows.values()) {
        const known = list.get(key(row));
        if (!known || (known.updated_at_ms || 0) < (row.updated_at_ms || 0)) list.set(key(row), row);
      }
    }
    return [...list.values()].filter(relevant);
  }

  function candidates() {
    return allRows().map(row => ({row, status:state(row)}))
      .filter(({status}) => status.waiting || status.unread)
      .sort((a, b) => Number(Boolean(b.status.waiting)) - Number(Boolean(a.status.waiting)) ||
        (b.status.completed_at_ms || 0) - (a.status.completed_at_ms || 0)).map(({row}) => row);
  }

  function jumpAttention() {
    const rows = candidates();
    if (!rows.length) return false;
    const openKey = direct.view?.thread && key(direct.view.thread);
    const next = rows[(rows.findIndex(row => key(row) === openKey) + 1) % rows.length];
    void loadDirectThread(next.agent, next.id).then(opened => {
      if (!opened || !state(next).waiting || !direct.view?.thread || key(direct.view.thread) !== key(next)) return;
      if (!window.directQuestions?.focusPending() && !direct.view.run) notice("请回到发起这一轮的窗口回答");
    });
    return true;
  }

  function emptyMenuControl(label, action, iconName) {
    const control = button(el("span", null, iconName ? icon(iconName) : null, label), action, "direct-session-menu-item");
    control.setAttribute("role", "menuitem");
    return control;
  }

  function closeMenu(restore = false) {
    if (!ui?.menu || ui.menu.hidden) return;
    focusRestore = restore && menuRow ? key(menuRow) : null;
    ui.menu.hidden = true;
    replace(ui.menu);
    if (restore && menuAnchor?.isConnected) menuAnchor.focus({preventScroll: true});
    menuRow = menuAnchor = null;
    menuScrollPositions = null;
  }

  function positionMenu() {
    if (ui.menu.hidden) return;
    if (!menuAnchor?.isConnected || !menuAnchor.getClientRects().length) { closeMenu(); return; }
    const anchor = menuAnchor.getBoundingClientRect();
    const scrollers = [menuAnchor.closest("[data-session-scroll]"), byId("thread-list")].filter(Boolean);
    if (scrollers.some(scroller => {
      const box = scroller.getBoundingClientRect();
      return anchor.bottom <= box.top || anchor.top >= box.bottom || anchor.right <= box.left || anchor.left >= box.right;
    })) { closeMenu(); return; }
    // 重绘会恢复滚动位置并重新定位菜单。稍后派送的 scroll 事件仍属于恢复动作。
    menuScrollPositions = new Map(scrollers.map(scroller => [scroller, [scroller.scrollTop, scroller.scrollLeft]]));
    const padding = 7;
    const x = anchor.right + ui.menu.offsetWidth + padding < innerWidth ? anchor.right + 5 : anchor.right - ui.menu.offsetWidth;
    ui.menu.style.left = Math.max(padding, Math.min(x, innerWidth - ui.menu.offsetWidth - padding)) + "px";
    ui.menu.style.top = Math.max(padding, Math.min(anchor.top, innerHeight - ui.menu.offsetHeight - padding)) + "px";
  }

  function syncViewTitle(row, updateHeader = false) {
    const view = direct.views.get(key(row));
    if (!view?.thread || view.workspace !== row.workspace || view.workspaceBinding !== binding(row) ||
        (!updateHeader && view.thread.title === row.title)) return;
    view.thread.title = row.title;
    if (view === direct.view) renderDirectHeader(view);
  }

  function applyRename(receipt) {
    if (!receipt?.binding || binding(receipt) !== receipt.binding) return;
    const pref = preference(receipt);
    if (pref.alias) {
      delete pref.alias;
      try { storePreference(receipt, pref); }
      catch { notice("原会话已改名，清除旧的本地别名失败"); }
    }
    const rowKey = key(receipt);
    for (const row of [...direct.threads, ...retained, ...Array.from(projectPages.values(), page => page.rows.get(rowKey)).filter(Boolean)]) {
      if (key(row) === rowKey && row.workspace === receipt.workspace) row.title = receipt.title;
    }
    for (const page of visibleProjectPages) {
      if (page.workspace !== receipt.workspace || (page.agent !== "all" && page.agent !== receipt.agent)) continue;
      cancelProjectPage(page);
      void readProjectPage(page, true);
    }
    syncViewTitle(receipt, true);
    renderThreads();
    // 让已经在途的旧列表失效，重新读取原生排序与保留的较早会话。
    void refreshThreads(true);
    void refresh(true);
  }

  function showRename(row) {
    const identity = binding(row);
    const expected = row.title;
    const client = row.agent === "antigravity" ? (row.native_cli ? "Antigravity CLI" : "Antigravity IDE") : directAgents[row.agent];
    if (!agentSupports(row.agent, "rename")) {
      if (row.agent !== "antigravity") return;
      const hint = row.native_cli ? "请在原会话使用 /rename 修改标题。" : "请在原会话的菜单中选择重命名。";
      const open = button("打开原会话", async () => {
        open.disabled = true;
        try {
          await request("/v2/direct/open-origin", {body:{agent:row.agent, thread_id:row.id}});
          const pref = preference(row);
          if (pref.alias && binding(row) === identity) storePreference(row, {...pref, nativeRenameFrom:expected});
          if (open.isConnected) closeMenu(true);
        } catch (failure) { notice(failure.message); }
        finally { open.disabled = false; }
      }, "direct-session-menu-item");
      const back = button("返回", () => showMenu(row, menuAnchor), "direct-session-menu-item");
      ui.menu.setAttribute("role", "dialog");
      ui.menu.setAttribute("aria-label", "在原会话重命名");
      replace(ui.menu, el("div", "direct-session-rename",
        el("p", "direct-rename-hint", `${client} 当前仅提供交互式改名。${hint}`),
        el("div", "direct-session-rename-buttons", back, open)));
      positionMenu();
      open.focus({preventScroll:true});
      return;
    }
    const control = el("input", "direct-session-name");
    control.value = preference(row).alias || expected;
    control.maxLength = 120;
    control.setAttribute("aria-label", "会话标题");
    const hint = el("p", "direct-rename-hint", `同时更新 OneSteep 和 ${client} 的会话标题。` +
      (row.agent === "dsh" ? "DSH 最多接受 80 个 UTF-8 字节。" : ""));
    const error = el("p", "direct-rename-error");
    error.setAttribute("role", "alert");
    error.hidden = true;
    async function save() {
      const title = control.value.trim();
      if (control.readOnly || !title) return;
      control.readOnly = saveButton.disabled = true;
      saveButton.textContent = "正在保存…";
      error.hidden = true;
      try {
        const receipt = await request("/v2/direct/rename", {body:{
          agent:row.agent, thread_id:row.id, workspace:row.workspace, binding:identity, expected_title:expected, title
        }});
        if (receipt?.id !== row.id || receipt.agent !== row.agent || receipt.workspace !== row.workspace ||
            receipt.binding !== identity || receipt.title !== title) throw Error("收到的标题与原会话不一致，请重新读取");
        if (control.isConnected) closeMenu(true);
        applyRename(receipt);
        titleUpdates?.postMessage(receipt);
      } catch (failure) {
        if (control.isConnected) {
          error.textContent = failure.message;
          error.hidden = false;
          positionMenu();
          control.focus({preventScroll:true});
        } else notice(failure.message);
        void refreshThreads(true);
        void refresh(true);
      } finally {
        control.readOnly = false;
        saveButton.disabled = !control.value.trim();
        saveButton.textContent = "保存";
      }
    }
    const saveButton = button("保存", save, "direct-session-menu-item");
    saveButton.disabled = !control.value.trim();
    control.addEventListener("input", () => { saveButton.disabled = !control.value.trim(); error.hidden = true; });
    const cancel = button("取消", () => showMenu(row, menuAnchor), "direct-session-menu-item");
    const form = el("div", "direct-session-rename", control, hint, error,
      el("div", "direct-session-rename-buttons", cancel, saveButton));
    control.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        save();
      }
    });
    ui.menu.setAttribute("role", "dialog");
    ui.menu.setAttribute("aria-label", "重命名会话");
    replace(ui.menu, form);
    positionMenu();
    control.focus({preventScroll: true});
    control.select();
  }

  function conversationMarkdown(title, turns) {
    const heading = String(title || "会话").replace(/[\r\n]+/g, " ");
    const chunks = [`# ${heading}`];
    for (const turn of turns) {
      if (turn.text) chunks.push("## 用户\n\n" + turn.text);
      const timeline = turn.timeline || (turn.supplements || []).map((_, index) => ({kind:"supplement", index}));
      for (const entry of timeline) {
        if (entry.kind === "progress" && entry.text) chunks.push("### 过程回复\n\n" + entry.text);
        if (entry.kind === "supplement" && turn.supplements?.[entry.index])
          chunks.push("### 运行中补充\n\n" + turn.supplements[entry.index]);
      }
      if (turn.reply && !turn.running) chunks.push("## Agent\n\n" + turn.reply);
    }
    return chunks.join("\n\n") + "\n";
  }

  async function copyMarkdown(row) {
    closeMenu(true);
    try {
      if (!relevant(row)) throw Error("此会话的工作区绑定已变化");
      const identity = binding(row);
      const content = Promise.resolve(direct.view?.thread && key(direct.view.thread) === key(row) ? direct.view :
        request(`/v2/direct/threads/${row.agent}/${encodeURIComponent(row.id)}`)).then(detail => {
        if (!relevant(row) || binding(row) !== identity || !Array.isArray(detail?.turns))
          throw Error("无法读取当前会话");
        return conversationMarkdown(preference(row).alias || row.title, detail.turns);
      });
      let copied = false;
      if (window.ClipboardItem && navigator.clipboard?.write) {
        try {
          await navigator.clipboard.write([new ClipboardItem({"text/plain": content.then(value => new Blob([value], {type:"text/plain"}))})]);
          copied = true;
        } catch {}
      }
      if (!copied && !await writeClipboard(await content)) throw Error("无法写入剪贴板");
      notice("已复制会话 Markdown");
    } catch (error) { notice(error.message); }
  }

  function showMenu(row, anchor) {
    if (!anchor) return;
    row = allRows().find(item => key(item) === key(row) && item.workspace === row.workspace) || row;
    if (!ui.menu.hidden && menuAnchor === anchor && !ui.menu.querySelector(".direct-session-rename")) {
      closeMenu(true);
      return;
    }
    menuRow = row;
    menuAnchor = anchor;
    focusRestore = null;
    ui.menu.hidden = false;
    ui.menu.setAttribute("role", "menu");
    ui.menu.setAttribute("aria-label", "会话操作");
    const pref = preference(row);
    const pin = emptyMenuControl(pref.pinned ? "取消置顶" : "置顶", () =>
      updatePreference(row, {pinned: !pref.pinned}), "pin");
    pin.disabled = Boolean(pref.archived);
    const canRename = agentSupports(row.agent, "rename");
    const rename = canRename || row.agent === "antigravity" ?
      emptyMenuControl(canRename ? "重命名会话" : "在原会话重命名", () => showRename(row), "edit") : null;
    const archive = emptyMenuControl(pref.archived ? "从归档恢复" : "归档", () => {
      if (state(row).running && !pref.archived) { notice("请等当前对话运行结束后再归档"); return; }
      updatePreference(row, {archived: !pref.archived, pinned: false});
    }, "folder");
    archive.disabled = Boolean(!pref.archived && state(row).running);
    const copyLink = emptyMenuControl("复制本机会话链接", async () => {
      closeMenu(true);
      if (!relevant(row)) { notice("此会话的工作区绑定已变化"); return; }
      const link = `steep://chat/${encodeURIComponent(row.agent)}/${encodeURIComponent(row.id)}`;
      notice(await writeClipboard(link) ? "已复制本机会话链接" : "无法写入剪贴板");
    }, "copy");
    replace(ui.menu, pin, rename, archive, copyLink, emptyMenuControl("复制为 Markdown", () => copyMarkdown(row), "document"));
    positionMenu();
    ui.menu.querySelector("button:not([disabled])")?.focus({preventScroll: true});
  }

  function sessionSection(id, label, ...entries) {
    const heading = el("h3", "direct-session-section-title", label);
    heading.id = "direct-session-" + id;
    const body = el("div", "direct-session-section-body", ...entries);
    body.dataset.sessionScroll = id;
    const section = el("section", `direct-session-section direct-session-section-${id}`, heading, body);
    section.setAttribute("aria-labelledby", heading.id);
    return section;
  }

  function projectKey(workspace) {
    return JSON.stringify([workspace, directDraftBinding(workspace)]);
  }

  function orderedProjects() {
    const projects = new Map((workspaceState?.workspaces || []).filter(row => directDraftBinding(row.id))
      .map(row => [projectKey(row.id), row.id]));
    const saved = projectOrder || read(projectOrderKey);
    const order = Array.isArray(saved) ? saved.filter(item => projects.has(item)) : [];
    return [...new Set([...order, ...projects.keys()])].map(identity => projects.get(identity));
  }

  function moveProject(source, target, after) {
    if (source === target) return;
    const projects = orderedProjects().map(projectKey);
    const order = projects.filter(identity => identity !== source);
    const index = order.indexOf(target);
    if (index < 0 || !projects.includes(source)) return;
    order.splice(index + Number(after), 0, source);
    projectOrder = order;
    try { localStorage.setItem(projectOrderKey, JSON.stringify(order)); } catch {}
    renderThreads();
  }

  function markDrop(project, side) {
    if (dropProject) delete dropProject.dataset.dropEdge;
    dropProject = project;
    if (dropProject) dropProject.dataset.dropEdge = side;
  }

  function projectPage(workspace) {
    const agent = direct.agentFilter;
    const binding = directDraftBinding(workspace);
    const identity = JSON.stringify([workspace, binding, agent]);
    if (!projectPages.has(identity)) projectPages.set(identity, {
      workspace, agent, binding, limit:projectPageSize, rows:new Map(), next:null, loadedAt:0
    });
    return projectPages.get(identity);
  }

  function projectOpen(workspace, activeWorkspace) {
    const key = projectKey(workspace);
    const folded = projectFolds.has(key) ? projectFolds.get(key) : read(projectFoldPrefix + key);
    return typeof folded === "boolean" ? !folded : activeWorkspace === workspace;
  }

  function countProjectRows(rows) {
    return [...rows.values()].filter(row => {
      const pref = preference(row);
      return !pref.archived && !pref.pinned;
    }).length;
  }

  function cancelProjectPage(page) {
    page.controller?.abort();
    page.controller = null;
  }

  function pauseProjects() {
    for (const page of visibleProjectPages) cancelProjectPage(page);
    visibleProjectPages.clear();
  }

  async function readProjectPage(page, restart = false) {
    if (!direct.active || !token || !visibleProjectPages.has(page) || page.controller ||
        direct.agentFilter !== page.agent || directDraftBinding(page.workspace) !== page.binding) return;
    const controller = page.controller = new AbortController();
    page.error = null;
    queueMicrotask(renderThreads);
    const current = () => page.controller === controller && direct.active &&
      visibleProjectPages.has(page) && direct.agentFilter === page.agent &&
      directDraftBinding(page.workspace) === page.binding;
    const rows = restart ? new Map() : new Map(page.rows);
    let cursor = restart ? null : page.next;
    try {
      do {
        const params = new URLSearchParams({workspace:page.workspace, binding:page.binding, agent:page.agent});
        if (cursor) params.set("cursor", cursor);
        const result = await request("/v2/direct/project-threads?" + params, {signal:controller.signal});
        if (!current()) return;
        if (result?.workspace !== page.workspace || result.binding !== page.binding || result.agent !== page.agent ||
            !Array.isArray(result.threads) || (result.next !== null &&
            (typeof result.next !== "string" || !result.next || result.next === cursor)))
          throw Error("项目会话清单格式无效");
        for (const row of result.threads) if (row.workspace === page.workspace && relevant(row)) rows.set(key(row), row);
        cursor = result.next;
      } while (cursor && countProjectRows(rows) < page.limit + projectPageSize);
      page.rows = rows;
      page.next = cursor;
      page.loadedAt = Date.now();
    } catch (error) {
      if (current()) page.error = error.message || "无法读取项目会话";
    } finally {
      if (page.controller === controller) {
        page.controller = null;
        renderThreads();
      }
    }
  }

  function syncProjectPages(projects, refresh = false) {
    if (projects) {
      for (const page of visibleProjectPages) if (!projects.has(page)) cancelProjectPage(page);
      visibleProjectPages = projects;
      for (const [identity, page] of projectPages) {
        if (page.binding === directDraftBinding(page.workspace)) continue;
        cancelProjectPage(page);
        projectPages.delete(identity);
      }
    }
    if (!direct.active || !token) return;
    for (const page of visibleProjectPages) {
      if (page.error || page.controller) continue;
      const shouldRefresh = refresh && Date.now() - page.loadedAt >= 15_000;
      if (!page.loadedAt || shouldRefresh || (page.next && countProjectRows(page.rows) < page.limit + projectPageSize))
        void readProjectPage(page, !page.loadedAt || shouldRefresh);
    }
  }

  function workspaceProject(workspace, matches, sessionEntry, activeWorkspace, term, controls) {
    const name = workspaceName(workspace);
    const identity = projectKey(workspace);
    const page = projectPage(workspace);
    const chevron = icon("chevron");
    chevron.classList.add("direct-session-project-chevron");
    const title = el("summary", "direct-session-project-title direct-project-item", chevron,
      el("span", "direct-project-name", name));
    title.dataset.workspace = workspace;
    title.dataset.projectKey = identity;
    title.classList.toggle("is-active", workspace === activeWorkspace);
    title.draggable = true;
    title.tabIndex = 0;
    const open = term ? !projectQuery.closed.has(identity) : projectOpen(workspace, activeWorkspace);
    const count = term ? matches.length : page.limit;
    const sessions = open ? matches.slice(0, count).map(match => sessionEntry(match, true)) : [];
    let more;
    if (open && !term) {
      if (page.error) {
        more = button("重试读取会话", () => void readProjectPage(page, true), "direct-project-more");
        more.title = page.error;
      } else if (matches.length > count || page.next) {
        const additional = page.next ? projectPageSize : Math.min(projectPageSize, matches.length - count);
        more = button(`显示更多（${additional}）`, () => {
          page.limit += projectPageSize;
          renderThreads();
        }, "direct-project-more");
      }
      if (!sessions.length) sessions.push(el("p", "muted direct-project-note",
        page.loadedAt ? "暂无可显示的会话" : page.error ? "读取项目会话失败" : "正在读取会话…"));
    }
    const project = el("details", "direct-session-project", title, ...sessions, more);
    project.dataset.workspace = workspace;
    project.dataset.projectKey = identity;
    project.open = open;
    const path = workspacePath(workspace);
    title.title = (open ? "收起 " : "展开 ") + name + (path && path !== name ? "\n" + path : "");
    title.addEventListener("click", event => {
      event.preventDefault();
      if (event.target.closest("button")) return;
      title.focus({preventScroll: true});
      if (term) {
        if (open) projectQuery.closed.add(identity);
        else projectQuery.closed.delete(identity);
      } else {
        projectFolds.set(identity, open);
        try { localStorage.setItem(projectFoldPrefix + identity, JSON.stringify(open)); } catch {}
        if (open) page.limit = projectPageSize;
      }
      renderThreads();
    });
    const create = setControlLabel(button(icon("plus"), () => {
      if (projectKey(workspace) !== identity) { notice("工作区已更换，请重新选择项目"); return; }
      openNewDirectInWorkspace(workspace);
    },
      "direct-project-action direct-project-new"), `在 ${name} 中新对话`);
    const handle = setControlLabel(button("", null, "direct-project-action direct-project-drag"), `调整 ${name} 的顺序`);
    handle.title += " · 拖动或使用 ↑ ↓";
    handle.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown");
    handle.addEventListener("keydown", event => {
      if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
      const down = event.key === "ArrowDown";
      const order = [...previousList.projectControls.keys()];
      const target = order[order.indexOf(identity) + (down ? 1 : -1)];
      if (!target) return;
      event.preventDefault();
      moveProject(identity, target, down);
      controlsForProject(identity)?.querySelector(".direct-project-drag")?.scrollIntoView({block:"nearest"});
    });
    title.append(handle, create);
    let pressedAction = false;
    title.addEventListener("pointerdown", event => {
      pressedAction = Boolean(event.target.closest("button"));
    });
    title.addEventListener("dragstart", event => {
      if (pressedAction) { event.preventDefault(); return; }
      event.dataTransfer.setData("application/x-steep-project", identity);
      event.dataTransfer.effectAllowed = "move";
      draggedProject = identity;
      title.dataset.dragging = "true";
    });
    title.addEventListener("dragend", () => {
      draggedProject = null;
      delete title.dataset.dragging;
      markDrop(null);
      renderThreads();
    });
    const after = event => {
      const box = title.getBoundingClientRect();
      return event.clientY >= box.top + box.height / 2;
    };
    title.addEventListener("dragover", event => {
      if (!draggedProject) return;
      if (draggedProject === identity) { markDrop(null); return; }
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      markDrop(title, after(event) ? "after" : "before");
    });
    title.addEventListener("dragleave", event => {
      if (!title.contains(event.relatedTarget) && dropProject === title) markDrop(null);
    });
    title.addEventListener("drop", event => {
      if (!draggedProject || event.dataTransfer.getData("application/x-steep-project") !== draggedProject) return;
      event.preventDefault();
      const source = draggedProject;
      draggedProject = null;
      markDrop(null);
      moveProject(source, identity, after(event));
      controlsForProject(source)?.querySelector(".direct-project-drag")?.focus({preventScroll:true});
    });
    controls.set(identity, project);
    return project;
  }

  function controlsForProject(identity) {
    return previousList?.projectControls.get(identity);
  }

  function render(rows, term, list) {
    bind();
    if (draggedProject && previousList) return;
    const oldTop = list.scrollTop;
    const all = allRows(rows).map(row => ({row, pref:preference(row), status:state(row)}));
    for (const {row} of all) syncViewTitle(row);
    const count = all.filter(({pref}) => pref.archived).length;
    if (archived && !count) archived = false;
    const waiting = all.filter(({status}) => status.waiting || status.unread).length;
    ui.archive.hidden = !count;
    setControlLabel(ui.archive, archived ? "返回最近会话" : `已归档 · ${count}`);
    ui.archive.setAttribute("aria-pressed", String(archived));
    if (waiting) {
      setControlLabel(ui.attention, `跳到下一个需处理会话（${waiting}）`);
      if (!ui.attention.isConnected) ui.archive.before(ui.attention);
    } else {
      ui.attention.remove();
    }
    const current = direct.view?.thread;
    const currentKey = current ? key(current) : null;
    const matches = all
      .filter(({row, pref}) => Boolean(pref.archived) === archived &&
        [pref.alias, row.title, row.directory, owners[row.agent], row.model].map(clean).join(" ").toLowerCase().includes(term))
      .sort((a, b) => (b.row.updated_at_ms || 0) - (a.row.updated_at_ms || 0));
    const partial = Boolean(direct.threadRequest?.partial);
    if (projectQuery?.term !== term) projectQuery = {term, closed:new Set()};
    const workspaces = orderedProjects();
    const currentWorkspace = direct.view?.workspace;
    const recentProject = all.reduce((newest, {row}) => row.updated_at_ms > (newest?.updated_at_ms || 0) ? row : newest, null);
    const activeWorkspace = [currentWorkspace, recentProject?.workspace, workspaces[0]]
      .find(workspace => workspaces.includes(workspace));
    const openPages = new Set();
    const projectState = workspaces.map(workspace => {
      const open = projectOpen(workspace, activeWorkspace);
      const page = projectPage(workspace);
      if (open && !term && !archived) openPages.add(page);
      return [workspace, projectKey(workspace), workspaceName(workspace), open, page.limit, page.next,
        Boolean(page.loadedAt), Boolean(page.controller), page.error];
    });
    queueMicrotask(() => {
      if (previousList?.openPages === openPages) syncProjectPages(openPages);
    });
    const now = Date.now();
    const signature = JSON.stringify([Math.floor(now / 60000), archived, partial, direct.workspace, activeWorkspace,
      direct.agentFilter, term, [...projectQuery.closed], projectState, direct.threadError,
      matches.length ? false : direct.threadRevision === null, matches.map(({row,pref,status}) =>
        [key(row), row.workspace, binding(row), workspaceName(row.workspace), row.directory, row.title, row.updated_at_ms, pref.alias, pref.pinned,
          Boolean(status.waiting), Boolean(status.running || currentKey === key(row) && direct.view.run), status.unread])]);
    if (previousList?.signature === signature && list.firstElementChild === previousList.first) {
      previousList.openPages = openPages;
      if (previousList.selected !== currentKey) {
        list.querySelector('.thread-row[aria-current="true"]')?.removeAttribute("aria-current");
        previousList.buttons.get(currentKey)?.setAttribute("aria-current", "true");
        previousList.selected = currentKey;
      }
      focusRestore = null;
      return;
    }
    const selectedButtons = new Map();
    const projectControls = new Map();
    function sessionEntry({row, pref, status}, grouped = false) {
      const buttonLabel = pref.alias || row.title;
      const label = clean(buttonLabel);
      const item = button("", () => loadDirectThread(row.agent, row.id), "thread-row");
      const rowKey = key(row);
      selectedButtons.set(rowKey, item);
      if (currentKey === rowKey) item.setAttribute("aria-current", "true");
      const running = status.running || currentKey === rowKey && direct.view.run;
      const identified = status.waiting ? "等你回答" : running ? "运行中" : status.unread ? "有新回复" : "";
      const badge = identified ? el("span", `direct-session-badge ${status.waiting ? "waiting" :
        running ? "running" : "unread"}`, el("span", "direct-session-status-label", identified)) : null;
      const owner = owners[row.agent] || row.agent;
      const origin = grouped ? owner : `${owner} · ${workspaceName(row.workspace) || row.directory}`;
      item.title = [label, origin, identified].filter(Boolean).join("\n");
      item.append(...[el("strong", null, label), badge,
        el("span", "direct-session-time", relativeTime(row.updated_at_ms, now))].filter(Boolean));
      const more = setControlLabel(button(icon("ellipsis"), () => showMenu(row, more), "direct-session-more"), "会话操作");
      more.setAttribute("aria-haspopup", "menu");
      more.dataset.libraryKey = key(row);
      const wrapper = el("div", "direct-session-row", item, more);
      if (pref.pinned) {
        wrapper.dataset.pinned = "true";
        item.setAttribute("aria-label", ["已置顶", label, identified].filter(Boolean).join("，"));
      }
      wrapper.addEventListener("contextmenu", event => {
        event.preventDefault();
        showMenu(row, more);
      });
      return wrapper;
    }
    const loading = partial ? el("p", "muted threads-empty", "正在补齐其余会话…") : null;
    const entries = [];
    if (archived) entries.push(...matches.map(match => sessionEntry(match)));
    else {
      const pins = [];
      const byWorkspace = new Map();
      for (const match of matches) {
        if (match.pref.pinned) pins.push(sessionEntry(match));
        else {
          const workspace = match.row.workspace;
          if (!byWorkspace.has(workspace)) byWorkspace.set(workspace, []);
          byWorkspace.get(workspace).push(match);
        }
      }
      if (pins.length) entries.push(sessionSection("pinned", "置顶", ...pins));
      const groups = workspaces.filter(workspace => !term || byWorkspace.has(workspace)).map(workspace =>
        workspaceProject(workspace, byWorkspace.get(workspace) || [], sessionEntry, activeWorkspace, term, projectControls));
      if (!groups.length) groups.push(el("p", "muted threads-empty",
        term && !pins.length ? "没有匹配的会话" : term ? "没有匹配的项目会话" : "暂无绑定项目"));
      const retry = direct.threadError ? button("重试读取最近会话", () => refreshThreads(true), "direct-project-more") : null;
      if (retry) retry.title = direct.threadError;
      entries.push(sessionSection("projects", "项目", ...groups, retry, loading));
    }
    if (!entries.length) entries.push(el("p", "muted threads-empty", direct.threadRevision === null ?
      "正在读取本机会话…" : term ? "没有匹配的会话" : archived ? "暂无已归档会话" : "暂无本机会话"));
    else if (loading && !loading.parentElement) entries.push(loading);
    const wasOpen = menuRow && key(menuRow);
    const focusedKey = document.activeElement?.closest(".direct-session-row")
      ?.querySelector(".direct-session-more")?.dataset.libraryKey;
    const focusedMore = document.activeElement?.classList.contains("direct-session-more");
    const activeElement = document.activeElement;
    const focusedProject = activeElement?.closest(".direct-session-project")?.dataset.projectKey;
    const focusedProjectControl = [".direct-project-new", ".direct-project-drag", ".direct-project-more"]
      .find(selector => activeElement?.matches(selector)) || ".direct-session-project-title";
    const scrollPositions = new Map([...list.querySelectorAll("[data-session-scroll]")]
      .map(scroller => [scroller.dataset.sessionScroll, scroller.scrollTop]));
    const projectHeading = entries.find(node => node.classList.contains("direct-session-section-projects"))?.firstElementChild;
    if (projectHeading) {
      const heading = el("div", "direct-project-heading");
      projectHeading.replaceWith(heading);
      heading.append(projectHeading);
      if (ui.manage) heading.append(ui.manage);
    } else if (ui.manage) {
      byId("workspace-manage-mount")?.append(ui.manage);
    }
    replace(list, ...entries);
    for (const scroller of list.querySelectorAll("[data-session-scroll]")) {
      scroller.scrollTop = scrollPositions.get(scroller.dataset.sessionScroll) || 0;
    }
    previousList = {signature, selected:currentKey, buttons:selectedButtons, projectControls, openPages, first:list.firstElementChild};
    list.scrollTop = oldTop;
    const buttons = [...list.querySelectorAll(".direct-session-more")];
    const visibleSessionControl = control => {
      const closedProject = control?.closest(".direct-session-project:not([open])");
      return closedProject ? controlsForProject(closedProject.dataset.projectKey)?.querySelector(".direct-session-project-title") : control;
    };
    if (wasOpen) {
      menuAnchor = buttons.find(button => button.dataset.libraryKey === wasOpen);
      if (!menuAnchor) closeMenu();
      else positionMenu();
    } else if (focusedKey) {
      const more = buttons.find(button => button.dataset.libraryKey === focusedKey);
      const control = visibleSessionControl(focusedMore ? more : more?.parentElement.querySelector(".thread-row"));
      control?.focus({preventScroll: true});
    } else if (focusedProject) {
      const focusedItem = controlsForProject(focusedProject);
      (focusedItem?.querySelector(focusedProjectControl) || focusedItem?.querySelector(".direct-session-project-title"))
        ?.focus({preventScroll:true});
    } else if (activeElement === ui.manage && projectHeading) {
      ui.manage.focus({preventScroll:true});
    }
    if (focusRestore) {
      const control = visibleSessionControl(buttons.find(button => button.dataset.libraryKey === focusRestore));
      control?.scrollIntoView({block: "nearest"});
      control?.focus({preventScroll: true});
      focusRestore = null;
    }
  }

  async function refresh(force = false) {
    if (!ui || !direct.active || !token || !workspaceState) return;
    syncProjectPages(null, true);
    const workspace = direct.workspace, agent = direct.agentFilter;
    const keys = storedKeys().sort();
    const signature = JSON.stringify([workspace, agent, workspaceState.draft_bindings || workspaceState.workspaces, keys]);
    if (fetchLibrary?.signature === signature) {
      fetchLibrary.queued ||= force;
      return fetchLibrary.done;
    }
    if (!force && previousRefresh?.signature === signature && Date.now() - previousRefresh.timestamp < 4000) return;
    const serial = ++refreshVersion;
    fetchLibrary?.controller.abort();
    const controller = new AbortController();
    const current = fetchLibrary = {controller, signature, queued:false};
    current.done = new Promise(resolve => { current.resolve = resolve; });
    const size = 120;
    const options = Array.from({length: Math.max(1, Math.ceil(keys.length / size))}, (_, chunk) => {
      const params = new URLSearchParams({workspace, agent});
      for (const row of keys.slice(chunk * size, (chunk + 1) * size)) params.append("keep", row);
      return request("/v2/direct/library?" + params, {signal:controller.signal});
    });
    try {
      const result = await Promise.all(options);
      if (serial !== refreshVersion || workspace !== direct.workspace || agent !== direct.agentFilter) return;
      const entries = new Map();
      for (const value of result) {
        if (!Array.isArray(value?.retained) || !Array.isArray(value?.activity)) throw Error("会话状态格式无效");
        for (const row of value.retained) if (relevant(row) && row.binding === binding(row)) entries.set(key(row), row);
      }
      const next = new Map();
      for (const row of result[0].activity) if (relevant(row) && row.binding === binding(row)) next.set(key(row), row);
      const previous = JSON.stringify([retained, [...activity]]);
      retained = [...entries.values()];
      activity.clear();
      for (const [id, row] of next) activity.set(id, row);
      previousRefresh = {signature, timestamp:Date.now()};
      if (JSON.stringify([retained, [...activity]]) !== previous) renderThreads();
      scheduleSeen();
    } catch {
      // 主列表继续显示原生摘要，实时状态取回成功后自动更新。
    } finally {
      current.resolve();
      if (fetchLibrary === current) {
        fetchLibrary = null;
        if (current.queued) void refresh(true);
      }
    }
  }

  async function replyDigest(text) {
    const suffix = Array.from(text.replace(/\s+/gu, " ").trim()).slice(-120).join("");
    if (digestCache?.suffix === suffix) return digestCache.digest;
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(suffix))),
      digit => digit.toString(16).padStart(2, "0")).join("");
    digestCache = {suffix, digest};
    return digest;
  }

  function canSee(view) {
    const scroller = byId("direct-scroll");
    return direct.active && direct.view === view && !document.hidden && document.hasFocus() && !scroller.hidden &&
      scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 35;
  }

  async function markSeen() {
    const view = direct.view, row = view?.thread;
    if (!row || !canSee(view)) return;
    const current = state(row);
    if (!current.unread) return;
    if (view.libraryReplyRun !== current.completion_id) {
      if ((view.libraryHistoryReadAt || 0) < current.completed_at_ms || !crypto.subtle) return;
      const last = view.turns.at(-1);
      if (!last?.reply || last.running || await replyDigest(last.reply) !== current.reply_hint) return;
      if (!canSee(view) || state(row).completion_id !== current.completion_id) return;
    }
    try {
      localStorage.setItem(seenPrefix + key(row), JSON.stringify({binding: current.binding, completion: current.completion_id}));
      renderThreads();
    } catch {}
  }

  function scheduleSeen() {
    clearTimeout(markTimer);
    markTimer = setTimeout(() => void markSeen(), 80);
  }

  function historyApplied(view) {
    view.libraryHistoryReadAt = Date.now();
    scheduleSeen();
  }

  function onEvent(event) {
    if (!["thread", "done", "question", "question_resolved", "user_question", "user_question_resolved"].includes(event.kind)) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => void refresh(true), 110);
  }

  function bind() {
    if (ui) return;
    const archive = button(icon("document"), () => { archived = !archived; renderThreads(); }, "direct-session-filter");
    const attention = setControlLabel(button(icon("alert"), jumpAttention, "direct-session-filter"), "跳到下一个需处理会话");
    attention.setAttribute("aria-keyshortcuts", "Meta+Alt+A");
    archive.hidden = true;
    archive.classList.add("direct-session-archive");
    const menu = el("div", "direct-session-menu");
    menu.hidden = true;
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "会话操作");
    byId("new-direct").before(archive);
    document.body.append(menu);
    ui = {archive, attention, menu, manage:byId("workspace-manage")};
    if (typeof BroadcastChannel !== "undefined") {
      titleUpdates = new BroadcastChannel("steep-native-session-titles");
      titleUpdates.onmessage = event => applyRename(event.data);
    }
    window.addEventListener("storage", event => {
      if (event.key?.startsWith(prefPrefix)) {
        renderThreads();
        if (direct.view?.thread && event.key === prefPrefix + key(direct.view.thread)) renderDirectHeader(direct.view);
        void refresh();
      } else if (event.key === projectOrderKey) {
        projectOrder = null;
        renderThreads();
      } else if (event.key?.startsWith(projectFoldPrefix)) {
        const identity = event.key.slice(projectFoldPrefix.length);
        projectFolds.delete(identity);
        const workspace = orderedProjects().find(workspace => projectKey(workspace) === identity);
        if (workspace && event.newValue === "true") {
          for (const page of projectPages.values()) {
            if (page.workspace === workspace) page.limit = projectPageSize;
          }
        }
        renderThreads();
      } else if (event.key?.startsWith(seenPrefix)) renderThreads();
    });
    window.addEventListener("focus", () => { scheduleSeen(); void refresh(); });
    window.addEventListener("resize", positionMenu);
    byId("thread-list").addEventListener("scroll", event => {
      const expected = menuScrollPositions?.get(event.target);
      if (expected && (Math.abs(event.target.scrollTop - expected[0]) > .5 ||
          Math.abs(event.target.scrollLeft - expected[1]) > .5)) closeMenu();
    }, {capture: true, passive: true});
    byId("direct-scroll").addEventListener("scroll", scheduleSeen, {passive: true});
    document.addEventListener("visibilitychange", scheduleSeen);
    document.addEventListener("pointerdown", event => {
      if (!menu.hidden && !event.composedPath().includes(menu) && !event.composedPath().includes(menuAnchor)) closeMenu();
    });
    document.addEventListener("keydown", event => {
      if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || !direct.active ||
          document.querySelector("dialog[open]")) return;
      if (event.metaKey && event.altKey && (event.code === "KeyA" || event.key.toLowerCase() === "a") && jumpAttention())
        event.preventDefault();
      if (menu.hidden) return;
      if (event.key === "Escape") { event.preventDefault(); closeMenu(true); }
      else if (["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key) && !menu.querySelector("input")) {
        const actions = [...menu.querySelectorAll('button[role="menuitem"]:not([disabled])')];
        const index = actions.indexOf(document.activeElement);
        const next = event.key === "Home" ? 0 : event.key === "End" ? actions.length - 1 :
          (index + actions.length + (event.key === "ArrowDown" ? 1 : -1)) % actions.length;
        actions[next]?.focus({preventScroll: true});
        event.preventDefault();
      }
    });
  }

  return {render, refresh, pauseProjects, historyApplied, onEvent, closeMenu, preference, conversationMarkdown};
})();
