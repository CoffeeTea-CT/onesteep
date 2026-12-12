"use strict";

function buildWorkspaceRoleRules({workspace, request, confirmDiscard = (leave) => leave()}) {
  const endpoint = "/v2/workspaces/role-rules";
  const host = el("section", "role-workflows stack workspace-role-rules");
  const content = el("div", "stack");
  const error = el("p", "error role-workflow-message");
  error.setAttribute("role", "alert");
  const status = el("p", "muted role-workflow-message");
  status.setAttribute("role", "status");
  error.hidden = status.hidden = true;
  host.append(error, status, content);
  let file = null;
  let dirty = null;
  let saving = false;

  function heading(action = null) {
    return el("header", "role-workflow-header", el("div", "role-workflow-identity",
      el("h3", null, "分工规则"), el("code", "role-workflow-path", file.path)), action);
  }

  function view(focus = false) {
    dirty = null;
    const edit = button(file.exists ? "编辑" : "新建分工规则", editRules, "primary");
    const preview = el("div", "workspace-role-rules-preview",
      file.text ? markdown(file.text, false, workspace.path, {interactive: false}) : null);
    if (file.text) {
      preview.tabIndex = 0;
      preview.setAttribute("role", "region");
      preview.setAttribute("aria-label", "分工规则 Markdown");
    }
    replace(content, heading(edit), file.text ? preview :
      el("p", "muted", file.exists ? "分工规则文件为空。" : "此工作区还没有分工规则文件。"));
    if (focus) edit.focus({preventScroll: true});
  }

  function editRules() {
    message(error);
    message(status);
    const source = el("textarea", "role-workflow-source");
    source.id = "workspace-role-rules-source";
    source.spellcheck = false;
    source.rows = 11;
    source.value = file.text;
    const original = source.value;
    const newline = /\r\n/.test(file.text) && !/[^\r]\n|^\n/.test(file.text) ? "\r\n" : "\n";
    dirty = () => source.value !== original;
    let conflict = false;
    let reading = false;
    const cancel = button("取消", () => confirmDiscard(() => { message(error); message(status); view(true); }));
    const save = button("保存", null, "primary");
    save.type = "submit";
    const reload = button("放弃草稿并重新读取", async () => {
      reading = true;
      sync();
      await load(true);
      reading = false;
      sync();
    });
    const label = el("label", null, "Markdown 正文");
    label.htmlFor = source.id;
    const changes = el("span", "muted workspace-role-rules-changes");
    const form = el("form", "role-workflow-form stack", heading(), label, source,
      el("div", "role-workflow-actions buttons", changes, reload, cancel, save));
    function sync() {
      source.readOnly = cancel.disabled = reload.disabled = saving || reading;
      save.disabled = saving || reading || conflict || !dirty?.();
      reload.hidden = !conflict;
      message(changes, dirty?.() ? "有未保存的更改" : "");
    }
    source.addEventListener("input", sync);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      saving = true;
      sync();
      message(error);
      message(status, "正在保存…");
      try {
        const text = source.value.replace(/\n/g, newline);
        file = await request(endpoint, {body: {workspace: workspace.id, revision: file.revision, text}});
        view(true);
        message(status, "分工规则已保存。");
      } catch (problem) {
        conflict = problem.status === 409;
        message(error, conflict ? "磁盘上的分工规则已更新。草稿还在，请复制需要保留的文字后重新读取。" : problem.message);
        message(status);
      } finally {
        saving = false;
        sync();
      }
    });
    replace(content, form);
    sync();
    source.focus({preventScroll: true});
  }

  async function load(focus = false) {
    message(error);
    message(status, "正在读取分工规则…");
    try {
      file = await request(endpoint + "?" + new URLSearchParams({workspace: workspace.id}));
      view(focus);
    } catch (problem) {
      message(error, problem.message);
      if (!file) replace(content, button("重试", () => load(true)));
    } finally {
      message(status);
    }
  }

  host.hasUnsavedChanges = () => dirty?.() || false;
  host.isBusy = () => saving;
  load();
  return host;
}

function buildRoleWorkflows({workspace, request, useInConversation}) {
  const endpoint = "/v2/role-workflows";
  const host = el("section", "role-workflows stack");
  const content = el("div", "role-workflow-content stack");
  const error = el("p", "error role-workflow-message");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const status = el("p", "muted role-workflow-message");
  status.setAttribute("role", "status");
  status.hidden = true;
  host.append(error, status, content);
  let state = null;
  let isBusy = false;
  let currentEditor = null;

  const query = (id) => `${endpoint}?${new URLSearchParams(id ? {workspace: workspace.id, id} : {workspace: workspace.id})}`;
  const mutate = (action, fields) => request(endpoint, {body: {action, workspace: workspace.id,
    revision: state.revision, ...fields}});

  function notify(problem = "", note = "") {
    message(error, problem);
    message(status, note);
  }

  async function run(work, initialStatus = "") {
    if (isBusy) return;
    isBusy = true;
    notify("", initialStatus);
    currentEditor?.sync();
    try { await work(); }
    catch (failure) { notify(failure.message); }
    finally {
      isBusy = false;
      currentEditor?.sync();
      currentEditor?.focusOnce();
    }
  }

  function list() {
    currentEditor = null;
    const rows = (state?.workflows || []).map((item) => {
      const read = button("编辑", () => open(item.id));
      read.disabled = Boolean(item.problem);
      const remove = button("移除登记", () => confirmRemoval(item));
      return el("li", "role-workflow-row", el("div", "role-workflow-identity",
        el("strong", null, item.title), el("code", "role-workflow-path", item.path),
        item.problem ? el("span", "error", item.problem) : null,
        item.role_ids?.length ? el("div", "role-workflow-tags", ...item.role_ids.map((id) =>
          el("code", null, `@role:${id}`))) : null), el("div", "buttons", read, remove));
    });
    const refresh = button("刷新", () => refreshList(), "text-button");
    const register = button("登记已有", () => form("register"));
    const create = button("新建流程", () => form("create"), "primary");
    replace(content, el("header", "role-workflow-header",
      el("h3", null, "已登记流程"), el("div", "buttons", refresh, state ? register : null, state ? create : null)),
    state ? (rows.length ? el("ul", "role-workflow-list", ...rows) :
      el("p", "muted role-workflow-empty", "还没有登记流程。可以登记工作区已有的 Markdown，或新建一个流程。")) : null);
    resetScroll();
  }

  function resetScroll() {
    const viewport = host.closest("#workspace-manager-body");
    if (viewport) viewport.scrollTop = 0;
  }

  async function refreshList() {
    return run(async () => { state = await request(query()); list(); notify(); }, "正在读取流程…");
  }

  async function open(id, focus = true) {
    return run(async () => {
      state = await request(query(id));
      form("save", state.document, focus);
      if (focus) resetScroll();
    });
  }

  function confirmRemoval(item) {
    if (isBusy) return;
    notify();
    const confirm = button("移除登记", () => run(async () => {
      state = await mutate("unregister", {id: item.id});
      list();
      notify("", "已移除流程登记。");
    }), "primary");
    replace(content, el("div", "role-workflow-form stack", el("h3", null, `移除「${item.title}」的登记？`),
      el("p", "muted", "设置页和原生 CLI 将停止列出该流程。"),
      el("div", "buttons", button("取消", list), confirm)));
    confirm.focus();
  }

  function form(action, item, focus = true) {
    if (action !== "save" && isBusy) return;
    const editing = action === "save", registering = action === "register";
    const title = el("input");
    title.required = true;
    title.maxLength = 100;
    const key = el("input");
    key.required = true;
    key.pattern = "[a-z][a-z0-9_\\-]{0,31}";
    key.placeholder = "release-check";
    const path = el("input");
    path.required = registering;
    path.maxLength = 2048;
    path.placeholder = registering ? ".agent/workflows/release-check.md" : "release-check.md";
    if (!editing && !registering) key.addEventListener("input", () => {
      path.placeholder = `${key.value.trim() || "release-check"}.md`;
    });
    const editor = el("textarea", "role-workflow-source");
    editor.id = "role-workflow-source";
    editor.spellcheck = false;
    editor.rows = 11;
    editor.placeholder = "## 适用条件\n\n## 步骤\n1. \n\n## 交付物\n";
    editor.value = item?.content || "";
    const original = editor.value;
    const heading = editing ? item.title : registering ? "登记已有流程" : "新建流程";
    const fields = editing ? null : el("div", "role-workflow-fields",
      el("label", null, "流程标题", title), el("label", null, "流程 ID", key),
      el("label", "role-workflow-wide", registering ? "工作区相对路径" : "工作区相对路径（可选）", path));
    const choices = Object.entries(state.roles || {});
    const roleMenu = !registering && choices.length ? el("details", "role-workflow-role-menu",
      el("summary", null, "插入角色"), el("div", "role-workflow-role-options", ...choices.map(([id, role]) =>
        button(`${role.name} · @role:${id}`, () => {
          if (isBusy) return;
          const start = editor.selectionStart, end = editor.selectionEnd;
          const before = start ? editor.value[start - 1] : "";
          const after = editor.value[end] || "";
          const left = /[\p{L}\p{N}_@]/u.test(before) ? " " : "";
          const right = /[\p{L}\p{N}_-]/u.test(after) ? " " : "";
          editor.setRangeText(`${left}@role:${id}${right}`, start, end, "end");
          roleMenu.open = false;
          editor.focus();
          sync();
        }, "text-button")))) : null;
    const reload = editing ? button("放弃草稿并重读", () => open(item.id)) : null;
    if (reload) reload.hidden = true;
    const use = editing && typeof useInConversation === "function" ? button("在对话中使用", () => run(async () => {
      const latest = await request(query(item.id));
      if (latest.revision !== state.revision || latest.document.revision !== item.revision) {
        reload.hidden = false;
        throw new Error("流程已在磁盘更新，请重读后再将它添加到对话。");
      }
      useInConversation(workspace, latest.document);
    })) : null;
    const cancel = button("返回列表", () => { notify(); list(); });
    const submit = button(editing ? "保存流程" : registering ? "登记流程" : "创建流程", null, "primary");
    submit.type = "submit";
    const editorLabel = el("label", null, "Markdown 正文");
    editorLabel.htmlFor = editor.id;
    const view = el("form", "role-workflow-form stack", el("header", "role-workflow-header",
      el("div", "role-workflow-identity", el("h3", null, heading),
        editing ? el("code", "role-workflow-path", item.path) : null), use),
    fields,
    registering ? el("p", "muted", "登记后可从这里编辑原文件。请填写当前工作区内的 Markdown 相对路径。") :
      el("div", "role-workflow-editor stack",
        editing ? null : el("p", "muted", "留空时，以流程 ID 命名并保存到工作区根目录。也可填写已有目录中的路径。"),
        el("div", "role-workflow-editor-bar", editorLabel, roleMenu), editor),
    el("div", "role-workflow-actions buttons", cancel, reload, submit));

    function dirty() {
      return editing ? editor.value !== original : Boolean(title.value || key.value || path.value || editor.value);
    }

    function sync() {
      for (const control of [title, key, path, editor, cancel]) control.disabled = isBusy;
      submit.disabled = isBusy || (editing && !dirty());
      cancel.textContent = dirty() ? "放弃修改" : "返回列表";
      if (use) use.disabled = isBusy || dirty();
      if (reload) reload.disabled = isBusy;
    }

    view.addEventListener("input", sync);
    view.addEventListener("submit", (event) => {
      event.preventDefault();
      run(async () => {
        const entered = editor.value;
        const markdown = entered.trim() ? entered : `# ${title.value.trim()}\n\n${editor.placeholder}`;
        let updated;
        try {
          updated = await mutate(action, editing ? {id: item.id, document_revision: item.revision, content: entered} :
            {id: key.value.trim(), title: title.value.trim(), path: path.value.trim(), ...(registering ? {} : {content: markdown})});
        } catch (failure) {
          if (reload && failure.status === 409) reload.hidden = false;
          throw failure;
        }
        state = updated;
        form("save", updated.document);
        if (!editing) resetScroll();
        notify("", editing ? "流程已保存。" : registering ? "流程已登记。" : "流程已创建。");
      });
    });
    function focusOnce() {
      if (!focus || !host.isConnected || host.closest("[hidden]")) return;
      (editing ? editor : title).focus({preventScroll: true});
      focus = false;
    }

    currentEditor = {id: item?.id, dirty, sync, focusOnce};
    replace(content, view);
    if (!editing) resetScroll();
    sync();
    if (!isBusy) focusOnce();
  }

  host.hasUnsavedChanges = () => currentEditor?.dirty() ?? false;
  host.isBusy = () => isBusy && Boolean(currentEditor);
  host.refresh = () => {
    if (!currentEditor) return refreshList();
    if (currentEditor.id && !currentEditor.dirty()) return open(currentEditor.id, false);
  };
  refreshList().then(() => { if (!state) list(); });
  return host;
}
