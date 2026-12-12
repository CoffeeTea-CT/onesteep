window.directSessionSources = (() => {
  let dialog;
  let state;
  let bodySearch;
  const ownersLabel = agent => directAgents[agent] || agent;
  const regions = {user:"提问", reply:"答复", progress:"过程回复", supplement:"补充"};
  const query = fields => new URLSearchParams(Object.entries(fields).filter(([, value]) => value != null));
  const keyOf = ref => JSON.stringify([ref.agent, ref.thread, ref.turn, ref.region, ref.supplement]);
  const title = ref => `第 ${ref.turn + 1} 轮 · ${regions[ref.region] || "消息"}`;
  const selectedContext = view => view.thread?.workspace || view.workspace;

  function setupDialog() {
    const search = el("input", "field-control");
    search.type = "search";
    search.maxLength = 120;
    search.placeholder = "查找会话正文";
    search.setAttribute("aria-label", "会话正文搜索词");
    const submit = button("搜索", null, "primary");
    submit.type = "submit";
    const searchForm = el("form", "direct-source-search-form", search, submit);
    searchForm.addEventListener("submit", event => { event.preventDefault(); void scan(false); });
    const title = el("h2", null, "搜索会话正文");
    title.id = "direct-sources-title";
    const scope = el("p", "direct-source-scope");
    const scopeLabel = el("span", "direct-source-workspace-name");
    const scopeToggle = el("summary", "direct-source-workspace-trigger", icon("folder"), scopeLabel, icon("chevron"));
    const scopeOptions = el("div", "direct-source-workspace-options");
    const workspaces = el("details", "direct-source-workspaces", scopeToggle, scopeOptions);
    workspaces.addEventListener("keydown", event => {
      if (!workspaces.open) return;
      if (event.key === "Escape") {
        event.preventDefault();
        workspaces.open = false;
        scopeToggle.focus();
      }
    });
    workspaces.addEventListener("focusout", event => {
      if (event.relatedTarget && !workspaces.contains(event.relatedTarget)) workspaces.open = false;
    });
    const searchPanel = el("section", "direct-source-results");
    const preview = el("section", "direct-source-preview");
    const warning = el("p", "error");
    warning.setAttribute("role", "status");
    const footer = el("div", "direct-source-footer");
    const add = button("引用到草稿", insert, "primary");
    const count = el("span", "muted");
    footer.append(count, add);
    const close = setControlLabel(button(icon("close"), () => dialog.node.close(), "icon-button"), "关闭");
    const node = el("dialog", "task-dialog direct-sources-dialog",
      el("div", "dialog-heading dialog-head", title, close),
      el("div", "dialog-body direct-source-body", scope, workspaces, searchForm, warning, searchPanel, preview, footer));
    node.setAttribute("aria-labelledby", title.id);
    node.addEventListener("close", () => {
      if (node.open) return;
      state?.controller?.abort();
      const previous = state?.focus;
      state = null;
      if (previous?.isConnected) previous.focus({preventScroll:true});
    });
    document.body.append(node);
    dialog = {node, title, scope, workspaces, scopeLabel, scopeToggle, scopeOptions, search, submit,
      searchForm, searchPanel, preview, warning, footer, add, count};
  }

  function renderWorkspaceScope() {
    const {workspace, mode} = state;
    dialog.scope.hidden = mode === "search";
    dialog.workspaces.hidden = mode !== "search";
    dialog.workspaces.open = false;
    dialog.scope.textContent = `${workspaceName(workspace)} · 搜索本机可读原文`;
    dialog.scopeLabel.textContent = `搜索范围 · ${workspaceName(workspace)}`;
    dialog.scopeToggle.setAttribute("aria-label", `选择正文搜索工作区，当前 ${workspaceName(workspace)}`);
    replace(dialog.scopeOptions, ...workspaceEntries().map(({id, name, path}) => {
      const option = button(name, () => selectWorkspace(id), "direct-source-workspace-option");
      option.title = path || name;
      option.setAttribute("aria-pressed", String(id === workspace));
      if (id === workspace) option.append(icon("check"));
      return option;
    }));
  }

  function selectWorkspace(workspace) {
    if (state?.mode !== "search" || !workspaceEntry(workspace)) return;
    const binding = directDraftBinding(workspace);
    if (state.workspace !== workspace || state.binding !== binding) {
      state.controller?.abort();
      state = {...state, workspace, binding, controller:null, cursor:null, term:null, unreadable:0, results:[]};
      dialog.submit.disabled = false;
      message(dialog.warning);
      showResults();
      if (dialog.search.value.trim()) void scan(false);
    }
    renderWorkspaceScope();
    dialog.scopeToggle.focus({preventScroll:true});
  }

  function show(mode, view) {
    if (!dialog) setupDialog();
    const currentWorkspace = selectedContext(view);
    const workspace = mode === "quote" || workspaceEntry(currentWorkspace) ? currentWorkspace : preferredWorkspace();
    if (!workspaceEntry(workspace)) { notice("请先选择已绑定的工作区"); return; }
    state?.controller?.abort();
    state = {mode, view, workspace, binding:directDraftBinding(workspace), focus:document.activeElement, agent:mode === "quote" ? "all" : direct.agentFilter,
      picks:new Map(), results:[], warning:"", error:""};
    dialog.title.textContent = mode === "quote" ? "从其他会话选材" : "搜索会话正文";
    renderWorkspaceScope();
    dialog.search.value = mode === "search" ? byId("thread-search").value.trim() : "";
    if (!dialog.node.open) dialog.node.showModal();
    showResults();
    syncPicks();
    if (mode === "quote" || dialog.search.value) void scan(false);
    else message(dialog.warning, "输入关键词搜索历史消息。云端原文尚未保存在本机的会话不会参与搜索。");
    dialog.search.focus({preventScroll:true});
  }

  async function begin(current, callback) {
    current.controller?.abort();
    const controller = current.controller = new AbortController();
    dialog.submit.disabled = true;
    message(dialog.warning, "正在读取本机历史…");
    try {
      const result = await callback(controller.signal);
      if (current !== state || controller.signal.aborted) return null;
      message(dialog.warning);
      return result;
    } catch (error) {
      if (current === state && !controller.signal.aborted) message(dialog.warning, error.message);
      return null;
    } finally {
      if (current === state && current.controller === controller) {
        current.controller = null;
        dialog.submit.disabled = false;
      }
    }
  }

  async function scan(append) {
    const current = state;
    if (!current) return;
    const term = append ? current.term : dialog.search.value.trim();
    if (!term && current.mode === "search") {
      message(dialog.warning, "输入关键词搜索历史消息。");
      return;
    }
    const cursor = append ? current.cursor : null;
    const result = await begin(current, signal => request(`/v2/direct/history-search?${query({
      workspace:current.workspace, owner:current.agent, q:term, cursor
    })}`, {signal}));
    if (!result) return;
    current.term = term;
    current.cursor = result.next;
    current.results = [...(append ? current.results : []), ...result.rows];
    current.unreadable = (append ? current.unreadable : 0) + result.unreadable;
    showResults();
    if (current.unreadable) message(dialog.warning, `已跳过 ${current.unreadable} 条当前在本机无法读取原文的会话。`);
  }

  function showResults() {
    const current = state;
    dialog.searchPanel.hidden = dialog.searchForm.hidden = false;
    dialog.preview.hidden = true;
    const rows = current.results.map(row => {
      const caption = el("span", "direct-source-session", el("strong", null, row.title),
        el("small", null, `${ownersLabel(row.agent)} · ${row.at ? stamp(row.at) : stamp(new Date(row.updated_at_ms).toISOString())}`),
        el("small", "direct-source-path", row.cwd));
      const label = row.ref ? el("span", "direct-source-hit", row.before, el("mark", null, row.match), row.after) :
        row.local ? null : el("small", "direct-source-path", "原文暂无本机副本");
      const rowButton = button(el("span", "direct-source-item", caption, label), () => {
        if (current.mode === "search") void jump(row.ref, current.workspace);
        else void openPreview(row, row.ref?.turn || 0, row.ref);
      }, "direct-source-result");
      rowButton.disabled = !row.ref && row.local === false;
      return rowButton;
    });
    if (!rows.length && current.term) rows.push(el("p", "muted", current.cursor ? "这一批没有命中，可继续查找。" : "未找到匹配的本机消息。"));
    if (current.cursor) {
      const more = button(current.term ? "继续查找" : "加载更多会话", () => void scan(true), "text-button");
      rows.push(more);
    }
    replace(dialog.searchPanel, ...rows);
  }

  async function openPreview(row, offset = 0, only = null) {
    const current = state;
    if (!current) return;
    const result = await begin(current, signal => request(`/v2/direct/history-preview?${query({
      workspace:current.workspace, owner:row.agent, thread_id:row.id, offset,
      region:only?.region, supplement:only?.supplement
    })}`, {signal}));
    if (!result) return;
    const session = result.session;
    if (only) {
      const target = result.turns[0]?.messages.find(item => keyOf(item.ref) === keyOf(only));
      if (!target || target.ref.fingerprint !== only.fingerprint ||
          target.ref.prompt_fingerprint !== only.prompt_fingerprint) {
        message(dialog.warning, "来源消息已更新，请重新查找或打开整段会话。");
        return;
      }
    }
    dialog.searchPanel.hidden = dialog.searchForm.hidden = true;
    dialog.preview.hidden = false;
    const source = el("div", "direct-source-preview-heading",
      button("‹ 返回搜索结果", showResults, "text-button"),
      el("strong", null, session.title),
      el("small", "direct-source-path", `${ownersLabel(session.agent)} · ${session.cwd}`));
    const turns = result.turns.map(turn => {
      const messages = turn.messages.map(message => showFragment(result, message, only));
      const useTurn = button("选中整轮", () => {
        const pieces = turn.messages.filter(item => !item.truncated);
        if (pieces.length) for (const item of pieces) addPiece(result, item, 0, item.text.length);
        for (const message of messages) message.updatePicked();
        syncPicks();
      }, "text-button");
      useTurn.hidden = Boolean(only) || !turn.messages.length || turn.messages.some(item => item.truncated);
      return el("section", "direct-source-turn", el("header", null, el("strong", null, `第 ${turn.turn + 1} 轮`),
        useTurn), ...messages);
    });
    const more = result.next == null ? null : button("查看后续轮次",
      () => void openPreview(session, result.next), "text-button");
    const allTurns = only ? button("查看此处附近对话", () => void openPreview(session, offset), "text-button") : null;
    replace(dialog.preview, source, ...turns, allTurns, only ? null : more);
    dialog.preview.scrollTop = 0;
    syncPicks();
  }

  function addPiece(result, message, start, end) {
    if (!state || end <= start || !message.text.slice(start, end).trim()) return;
    if (state.picks.size >= 24 && !state.picks.has(keyOf(message.ref))) {
      notice("每轮最多选择 24 段会话来源");
      return;
    }
    const ref = message.ref;
    const text = message.text.slice(start, end);
    const label = `${result.session.title} · ${ownersLabel(ref.agent)} · ${title(ref)}`;
    const source = {...ref, kind:"session", label, workspace:state.workspace, binding:result.binding,
      start:Array.from(message.text.slice(0, start)).length, end:Array.from(message.text.slice(0, end)).length};
    state.picks.set(keyOf(ref), {text, source});
  }

  function showFragment(result, message, only) {
    const {ref, text} = message;
    const field = el("textarea", "direct-source-fragment");
    field.readOnly = true;
    field.value = text;
    field.rows = Math.min(8, Math.max(2, text.split("\n").length));
    field.setAttribute("aria-label", title(ref));
    const pick = button("", () => {
      if (state.picks.has(keyOf(ref))) state.picks.delete(keyOf(ref));
      else {
        const from = field.selectionStart;
        const to = field.selectionEnd;
        if (to > from) addPiece(result, message, from, to);
        else if (!message.truncated) addPiece(result, message, 0, text.length);
        else { field.focus(); notice("请先在预览里选择要引用的一段"); return; }
      }
      updatePicked();
      syncPicks();
    }, "text-button");
    const full = message.truncated && !only ? button("展开消息", () =>
      void openPreview(result.session, ref.turn, ref), "text-button") : null;
    function updatePicked() {
      const item = state?.picks.get(keyOf(ref));
      pick.textContent = item ? "取消选中" : message.truncated ? "引用选段" : "选择此消息";
      pick.setAttribute("aria-pressed", String(Boolean(item)));
      if (item) pick.title = item.text.slice(0, 180);
      else pick.removeAttribute("title");
    }
    const region = el("div", "direct-source-piece", el("div", "direct-source-piece-actions",
      el("span", null, title(ref)), full, pick), field);
    region.updatePicked = updatePicked;
    updatePicked();
    return region;
  }

  function syncPicks() {
    const current = state;
    dialog.footer.hidden = current.mode !== "quote";
    dialog.add.disabled = !current.picks.size;
    dialog.count.textContent = current.picks.size ? `已选 ${current.picks.size} 段` : "可引用整轮、单条消息或选段";
  }

  function insert() {
    const current = state;
    const input = byId("direct-composer").querySelector(".dsh-composer-input");
    if (!current?.picks.size || current.view !== direct.view || selectedContext(direct.view) !== current.workspace ||
        !input?.addQuote || input.readOnly) {
      message(dialog.warning, "当前会话已变化，请在目标会话重新打开选材。");
      return;
    }
    const picks = [...current.picks.values()];
    const quotes = [...(current.view.quotes || []), ...picks];
    if (quotedDraftText({...current.view, quotes}).length > 25000) {
      message(dialog.warning, "加入这些原文后会超过 25000 字，请减少选段。");
      return;
    }
    for (const item of picks) {
      if (!input.addQuote(item.text, {source:item.source})) return;
    }
    current.focus = input;
    dialog.node.close();
    input.focus({preventScroll:true});
  }

  function messageText(turn, ref) {
    if (ref.region === "progress") return turn?.timeline?.[ref.supplement]?.text?.replace(/\r\n?/g, "\n") || "";
    return (ref.region === "reply" ? turn?.reply : ref.region === "supplement" ?
      turn?.supplements?.[ref.supplement] : turn?.text)?.replace(/\r\n?/g, "\n") || "";
  }

  async function jump(ref, workspace) {
    if (!ref || !workspaceEntry(workspace)) return false;
    const current = state;
    try {
      const result = await request(`/v2/direct/history-preview?${query({workspace, owner:ref.agent, thread_id:ref.thread,
        offset:ref.turn, region:ref.region, supplement:ref.supplement})}`);
      const verified = result.turns[0]?.messages.find(item => keyOf(item.ref) === keyOf(ref));
      if (!verified || verified.ref.fingerprint !== ref.fingerprint || verified.ref.prompt_fingerprint !== ref.prompt_fingerprint)
        throw Error("来源消息已变更，请重新搜索");
      if (current && state !== current) return false;
      if (dialog?.node.open) dialog.node.close();
      if (!await loadDirectThread(ref.agent, ref.thread, false, null, null, {localWorkspace:workspace, historyTarget:ref.turn})) return false;
      const turn = direct.view?.turns[ref.turn];
      const value = messageText(turn, ref);
      const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
      const fingerprint = [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, "0")).join("");
      if (!turn?.element || fingerprint !== ref.fingerprint || direct.view.thread.id !== ref.thread)
        throw Error("原消息位置已变化");
      const node = ref.region === "reply" ? turn.element.querySelector(".direct-reply") :
        ref.region === "progress" ? turn.element.querySelector(`[data-progress-index="${Number(ref.supplement)}"]`) :
        ref.region === "supplement" ? turn.element.querySelector(`[data-supplement-index="${Number(ref.supplement)}"]`) :
        turn.element.querySelector(".dsh-user-row");
      if (!node) throw Error("原消息位置已变化");
      direct.followBottom = false;
      node.classList.add("direct-source-jump");
      node.scrollIntoView({block:"center"});
      setTimeout(() => node.classList.remove("direct-source-jump"), 1500);
      return true;
    } catch (error) {
      if (current && state === current) message(dialog.warning, error.message);
      else notice(error.message);
      return false;
    }
  }

  function bind() {
    const toolbar = byId("direct-nav")?.querySelector(".thread-toolbar");
    if (!toolbar) return;
    const search = byId("thread-search");
    bodySearch = button("搜索会话正文", () => show("search", direct.view || {}), "direct-body-search");
    bodySearch.hidden = true;
    toolbar.after(bodySearch);
    search.addEventListener("keydown", event => {
      if (event.key !== "Enter" || event.isComposing || event.keyCode === 229 || !search.value.trim()) return;
      event.preventDefault();
      show("search", direct.view || {});
    });
  }

  function syncSearch() {
    if (bodySearch) bodySearch.hidden = !byId("thread-search").value.trim();
  }

  function syncWorkspace() {
    if (state && (!workspaceEntry(state.workspace) || state.binding !== directDraftBinding(state.workspace)))
      dialog.node.close();
    else if (state?.mode === "search") renderWorkspaceScope();
  }

  return {bind, syncSearch, show, jump, syncWorkspace,
    sources: draft => (draft.quotes || []).flatMap(item => item.source?.kind === "session" ?
      [{...item.source, text:item.text}] : [])};
})();
