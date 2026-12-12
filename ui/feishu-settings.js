"use strict";

function renderFeishuChannels({workspaces = [], manage} = {}) {
  const endpoint = "/v2/feishu/channels";
  const host = el("section", "feishu-channels");
  const content = el("div", "feishu-channels-content");
  const dialog = el("dialog", "task-dialog feishu-channel-dialog");
  dialog.setAttribute("aria-label", "编辑通讯通道");
  const error = el("p", "form-error feishu-channels-message");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const live = el("p", "muted feishu-channels-message");
  live.setAttribute("role", "status");
  live.hidden = true;
  const add = channelButton("add", "新增通道", () => openAdd("add"), "primary");
  const refresh = channelButton("refresh", "刷新", () => load(), "text-button feishu-refresh");
  const intro = el("div", "feishu-channels-heading",
    el("div", null, el("h2", null, "通讯通道"), el("p", null, "将飞书消息交给一个工作区，回复回到原对话。")),
    el("div", "feishu-channel-actions", refresh, add));
  host.append(intro, error, live, content, dialog);
  let data = null, selected = null, draft = null, workspaceField = null;
  let reading = false, busy = false, generation = 0, pollTimer;
  let pairingTimer, outerDialog, pairingRequests = Promise.resolve();
  let returnedFocus = null;
  function bound(workspace) { return workspaces.find((item) => item.id === workspace); }

  function activationKind(event) {
    if (!event?.isTrusted) return "";
    return event.pointerType || event.detail > 0 ? "pointer" : "keyboard";
  }

  function clearReturnedFocus(control = returnedFocus) {
    control?.removeAttribute("data-feishu-focus-return");
    if (returnedFocus === control) returnedFocus = null;
  }

  function channelButton(key, label, callback, className) {
    const control = button(label, callback, className);
    control.setAttribute("data-feishu-focus", key);
    return control;
  }

  function restoreFocus(key, kind = "") {
    if (!key || dialog.open || host.isConnected === false || host.closest?.("[hidden]") ||
        host.closest?.("#settings-dialog")?.open === false) return;
    const controls = [...host.querySelectorAll("button")];
    const destination = [key, `row:${selected}`, "empty-add", "add", "refresh"]
      .map((value) => controls.find((control) => !control.disabled && control.getAttribute("data-feishu-focus") === value))
      .find(Boolean) || byId("settings-tab-routing");
    clearReturnedFocus();
    destination?.focus({preventScroll: true});
    if (kind && destination && document.activeElement === destination && host.contains(destination)) {
      returnedFocus = destination;
      destination.setAttribute("data-feishu-focus-return", kind);
      destination.addEventListener("blur", () => clearReturnedFocus(destination), {once: true});
    }
  }

  function replaceContent(...children) {
    const focused = document.activeElement;
    const key = focused && content.contains(focused) ? focused.getAttribute("data-feishu-focus") : null;
    const kind = focused && focused === returnedFocus ? focused.getAttribute("data-feishu-focus-return") : "";
    replace(content, ...children);
    restoreFocus(key, kind);
  }

  function openAdd(key) {
    showDialog({mode: "add", step: 0, name: "", workspace: ""}, key);
  }

  function channelMessage(value) {
    return clean(value).replaceAll("单聊", "对话").replaceAll("群聊", "群组");
  }

  function status(row) {
    if (!bound(row.workspace)) return ["unbound", row.workspace ? "绑定工作区已解绑" : "待绑定工作区"];
    if (row.enabled === false || ["disabled", "paused"].includes(row.status)) return ["inactive", "已暂停"];
    if (row.connected || row.status === "connected") return ["active", "已连接"];
    if (["backfill", "connecting", "reconnecting"].includes(row.status)) return ["pending",
      row.status === "backfill" ? "正在补取消息" : row.status === "reconnecting" ? "正在重连" : "正在连接"];
    if (row.status === "stopping") return ["pending", "正在停止"];
    if (["disconnected", "stopped"].includes(row.status)) return ["error", "连接中断"];
    if (row.status === "configuration_error" || row.last_error) return ["error", "连接异常"];
    return ["inactive", row.status === "waiting" ? "等待本机服务" : "尚未连接"];
  }

  function badge(row) {
    const [tone, label] = status(row);
    return el("span", "feishu-channel-status is-" + tone, el("i"), label);
  }

  function workspaceName(row) {
    return bound(row.workspace)?.name || (row.workspace ? row.workspace_name || "已解绑的目录" : "待绑定工作区");
  }

  function detailFor(row) {
    const [tone] = status(row);
    const hint = tone === "unbound" ? (row.workspace ? "绑定工作区已解绑。重新绑定后可继续接单，历史任务保留原归属。" :
      "为通道绑定工作区后即可接单。") :
      channelMessage(row.last_error || row.material_error || row.outbox_error) ||
      (row.enabled === false ? "已停止接收新消息，历史任务仍可查看。" : "");
    const channelTitle = el("div", null, el("h3", null, row.name),
      el("p", "muted", [row.bot_name, "飞书"].filter(Boolean).join(" · ")));
    const route = el("div", "feishu-channel-route",
      el("div", null, el("small", null, "来源"), el("strong", null, "飞书")),
      el("span", null, "→"), el("div", null, el("small", null, "绑定工作区"), el("strong", null, workspaceName(row))));
    const meta = el("dl", "feishu-channel-meta");
    meta.append(el("div", null, el("dt", null, "回复位置"), el("dd", null, "原对话")));
    const editKey = `edit:${row.id}`, removeKey = `remove:${row.id}`;
    const edit = channelButton(editKey, "修改", () => showDialog({mode: "edit", id: row.id, name: row.name,
      workspace: row.workspace || "", originalWorkspace: row.workspace}, editKey));
    const toggle = channelButton(`toggle:${row.id}`, row.enabled ? "暂停接单" : "恢复接单", () => change({action: row.enabled ? "pause" : "resume", id: row.id},
      row.enabled ? "已暂停接单" : "已恢复接单"));
    const remove = channelButton(removeKey, "移除",
      () => showDialog({mode: "remove", id: row.id, name: row.name}, removeKey), "text-button feishu-remove");
    edit.disabled = toggle.disabled = busy || !data.available;
    if (!row.enabled && tone === "unbound") toggle.disabled = true;
    remove.disabled = busy || !data.available;
    const details = el("section", "feishu-channel-card feishu-channel-detail",
      el("header", null, channelTitle, badge(row)), route, meta,
      hint ? el("p", "feishu-channel-notice is-" + tone, hint) : null,
      el("div", "feishu-channel-detail-actions", edit, toggle, remove));
    details.setAttribute("aria-label", "通道详情");
    return details;
  }

  function paint() {
    add.disabled = busy || data?.available !== true;
    refresh.disabled = busy || reading;
    const rows = Array.isArray(data?.channels) ? data.channels : [];
    const active = rows.find((row) => row.id === selected) || rows[0];
    selected = active?.id ?? null;
    if (!data) {
      replaceContent(error.hidden ? el("p", "muted", "正在读取通讯通道…") : null);
      return;
    }
    const unavailable = data.available === false ? el("p", "feishu-channel-notice",
      channelMessage(data.last_error) || "本机服务当前无法修改通讯通道。已登记的通道仍可查看。") : null;
    if (!active) {
      const emptyAdd = channelButton("empty-add", "新增第一个通道", () => openAdd("empty-add"), "primary");
      emptyAdd.disabled = add.disabled;
      replaceContent(unavailable, el("div", "feishu-channel-card feishu-channel-empty",
        icon("routing"), el("h3", null, "还没有通讯通道"),
        el("p", "muted", "添加飞书机器人，发送一次配对码即可绑定。"), emptyAdd));
      return;
    }
    const list = el("div", "feishu-channel-list");
    for (const row of rows) {
      const key = `row:${row.id}`;
      const item = channelButton(key, "", () => {
        selected = row.id;
        message(live);
        paint();
        restoreFocus(key);
      }, "feishu-channel-row");
      item.setAttribute("data-feishu-channel", row.id);
      item.setAttribute("aria-pressed", String(row.id === selected));
      item.append(el("span", "feishu-channel-icon", icon("routing")),
        el("span", "feishu-channel-row-copy", el("strong", null, row.name),
          el("small", null, workspaceName(row))), badge(row));
      list.append(item);
    }
    replaceContent(unavailable, el("div", "feishu-channel-columns",
      el("section", "feishu-channel-card",
        el("header", null, el("h3", null, "飞书通道"), el("span", "muted", `${rows.length} 个`)), list),
      detailFor(active)));
  }

  function queuePoll(remaining) {
    clearTimeout(pollTimer);
    if (remaining <= 0 || !data?.available || !data.channels?.some((row) => row.enabled &&
        ["backfill", "connecting", "reconnecting", "waiting", "idle"].includes(row.status))) return;
    const version = generation;
    pollTimer = setTimeout(() => {
      if (host.isConnected && version === generation && !dialog.open) load(remaining - 1, true);
    }, 1500);
  }

  async function load(remaining = 7, background = false) {
    if (reading || busy) return;
    const version = ++generation;
    clearTimeout(pollTimer);
    reading = true;
    if (!background) { message(error); message(live); paint(); }
    try {
      const next = await request(endpoint);
      if (generation === version) {
        data = next;
        queuePoll(remaining);
      }
    } catch (problem) {
      if (generation === version && !background) message(error, channelMessage(problem.message));
    } finally {
      reading = false;
      if (generation === version) paint();
    }
  }

  async function change(body, success, formError = error, returnKind = "") {
    if (busy) return;
    let saved = false;
    busy = true;
    ++generation;
    clearTimeout(pollTimer);
    message(formError);
    message(live);
    paint();
    try {
      const next = await request(endpoint, {body});
      data = next;
      if (body.action === "save" && !body.id) {
        const newChannel = next.channels.find((row) => row.name === body.name);
        if (newChannel) selected = newChannel.id;
      }
      if (body.pairing_id && draft?.pairing?.id === body.pairing_id) takePairing(draft);
      message(live, success);
      queuePoll(7);
      saved = true;
      return true;
    } catch (problem) {
      message(formError, channelMessage(problem.message));
      return false;
    }
    finally {
      busy = false;
      paint();
      if (saved && dialog.open) closeDialog(returnKind);
    }
  }

  function setWorkspaceChoices(field, chosen) {
    const active = bound(chosen);
    const prompt = el("option", null, chosen && !active ? "原绑定工作区已解绑，请重新选择" : "请选择工作区");
    prompt.value = "";
    prompt.disabled = true;
    field.replaceChildren(prompt, ...workspaces.map(({id, name}) => {
      const option = el("option", null, name);
      option.value = id;
      return option;
    }));
    field.value = active?.id || "";
  }

  function takePairing(current) {
    clearTimeout(pairingTimer);
    const pairing = current?.pairing;
    if (pairing) {
      current.pairing = null;
      pairing.code = "";
    }
    return pairing?.id;
  }

  function cancelPairing(id, leaving = false) {
    if (!id) return Promise.resolve();
    const body = {action: "pair_cancel", pairing_id: id};
    if (leaving) {
      if (!token || !csrf) return Promise.resolve();
      return fetch(`/api${endpoint}`, {method: "POST", headers: {Authorization: `Bearer ${token}`,
        "Content-Type": "application/json", "X-Runner-CSRF": csrf}, credentials: "omit", keepalive: true,
        body: JSON.stringify(body)}).catch(() => {});
    }
    return request(endpoint, {body}).catch(() => {});
  }

  function abandonPairing(current, leaving = false) {
    const id = takePairing(current);
    if (!id || current.saving) return;
    if (leaving) { cancelPairing(id, true); return; }
    pairingRequests = pairingRequests.then(() => cancelPairing(id));
  }

  function discardDraft(leaving = false) {
    const current = draft;
    draft = workspaceField = null;
    window.removeEventListener?.("pagehide", onPageHide);
    outerDialog?.removeEventListener("close", closeDialog);
    outerDialog = null;
    abandonPairing(current, leaving);
    dialog.replaceChildren();
    if (!leaving) {
      queuePoll(7);
      restoreFocus(current?.launchKey, current?.returnKind);
    }
  }

  function onPageHide() {
    discardDraft(true);
    if (dialog.open) dialog.close();
  }

  function closeDialog(returnKind = "") {
    if (draft) draft.returnKind = typeof returnKind === "string" ? returnKind : "";
    if (dialog.open) dialog.close();
    if (draft) discardDraft();
  }

  function startPairing(current, credentials) {
    const ready = pairingRequests.then(async () => {
      if (draft !== current) return;
      const pairing = await request(endpoint, {body: {action: "pair_start", name: current.name, credentials}});
      if (draft !== current || !dialog.open) { await cancelPairing(pairing.pairing_id); return; }
      if (pairing.status !== "waiting" || !pairing.pairing_id || !pairing.code || !Number.isFinite(Date.parse(pairing.expires_at))) {
        await cancelPairing(pairing.pairing_id);
        throw new Error("未收到有效配对码，请重试。");
      }
      current.pairing = {id: pairing.pairing_id, code: pairing.code, botName: pairing.bot_name,
        expiresAt: pairing.expires_at, state: "waiting"};
      current.step = 1;
      renderDialog();
      queuePairing(current);
    });
    pairingRequests = ready.catch(() => {});
    return ready;
  }

  function queuePairing(current) {
    clearTimeout(pairingTimer);
    const pairing = current.pairing;
    if (!pairing || !["waiting", "matched"].includes(pairing.state)) return;
    const matched = pairing.state === "matched";
    const wait = matched ? Math.max(1000, Date.parse(pairing.expiresAt) - Date.now() + 100) : 1000;
    pairingTimer = setTimeout(() => checkPairing(current, matched), wait);
  }

  async function checkPairing(current, allowMatched = false) {
    const pairing = current.pairing;
    if (draft !== current || !pairing || pairing.checking) return;
    if (!dialog.open || dialog.isConnected === false) { discardDraft(); return; }
    if (pairing.state !== "waiting" && !allowMatched) return;
    pairing.checking = true;
    let state = pairing.state, issue = "";
    try {
      const data = await request(endpoint, {body: {action: "pair_status", pairing_id: pairing.id}});
      if (["waiting", "matched", "expired", "failed"].includes(data.status)) state = data.status;
      if (state === "failed") issue = channelMessage(data.error || data.last_error || data.message);
    } catch {
      if (Date.now() >= Date.parse(pairing.expiresAt)) state = "expired";
      else if (!allowMatched) issue = "暂时无法读取配对状态，正在重试。";
    } finally { pairing.checking = false; }
    if (draft !== current || current.pairing !== pairing) return;
    if (state !== pairing.state || issue !== (pairing.issue || "")) {
      Object.assign(pairing, {state, issue});
      if (state !== "waiting") pairing.code = "";
      if (state === "expired" || state === "failed") current.step = 1;
      renderDialog();
    }
    queuePairing(current);
  }

  function showDialog(next, launchKey) {
    if (busy || !data?.available) return;
    clearTimeout(pollTimer);
    draft = {...next, launchKey};
    outerDialog = host.closest?.("#settings-dialog");
    outerDialog?.addEventListener("close", closeDialog);
    window.addEventListener?.("pagehide", onPageHide);
    const initial = renderDialog();
    dialog.showModal();
    initial.focus({preventScroll: true});
  }

  function renderDialog() {
    const mode = draft.mode;
    const title = mode === "add" ? "新增飞书通道" : mode === "edit" ? "修改通讯通道" : "移除通讯通道";
    dialog.setAttribute("aria-label", title);
    const close = button("", (event) => closeDialog(activationKind(event)), "text-button feishu-channel-close");
    close.append(icon("close"));
    close.setAttribute("aria-label", "关闭");
    const head = el("div", "dialog-head", el("h2", null, title), close);
    const problem = el("p", "form-error");
    problem.setAttribute("role", "alert");
    problem.hidden = true;
    const fields = el("fieldset", "feishu-channel-fields");
    const form = el("form", "dialog-body feishu-channel-form", fields, problem);
    form.noValidate = true;
    workspaceField = null;
    const controls = {};
    let pairCopy = null;
    let stepper = null;
    if (mode === "add") {
      stepper = el("ol", "feishu-channel-steps");
      for (const [index, label] of ["应用凭据", "发送配对码", "绑定工作区"].entries()) {
        const item = el("li", null, el("span", null, String(index + 1)), label);
        if (index === draft.step) item.setAttribute("aria-current", "step");
        stepper.append(item);
      }
    }

    function field(label, key, value = "", placeholder = "", secret = false) {
      const input = el("input", "field-control");
      input.type = secret ? "password" : "text";
      input.name = key;
      input.value = value;
      input.placeholder = placeholder;
      input.autocomplete = secret ? "new-password" : "off";
      input.spellcheck = false;
      input.required = true;
      input.maxLength = key === "name" ? 64 : 256;
      controls[key] = input;
      fields.append(el("label", null, label, input));
    }

    function routeField() {
      workspaceField = el("select", "field-control");
      workspaceField.name = "workspace";
      workspaceField.required = true;
      setWorkspaceChoices(workspaceField, draft.workspace);
      fields.append(el("label", null, "绑定工作区", workspaceField));
      if (!workspaces.length) fields.append(el("p", "muted",
        "先在「管理工作区」绑定目录，再返回配置通道。",
        manage ? button("管理工作区", () => { closeDialog(); manage(); }) : null));
    }

    if (mode === "remove") {
      fields.append(el("p", null, `移除「${draft.name}」后，本机停止接收这个通道的新消息。历史任务仍可查看。`));
    } else if (mode === "edit") {
      field("通道名称", "name", draft.name);
      routeField();
    } else if (draft.step === 0) {
      field("通道名称", "name", draft.name, "例如 团队助手");
      field("App ID", "app_id", draft.appId, "cli_…");
      field("App Secret", "app_secret", "", "仅保存在本机", true);
      fields.append(el("details", "feishu-channel-help", el("summary", null, "如何准备飞书应用"),
        el("p", null, "在飞书开放平台创建并发布企业自建应用，开启机器人。在凭证页复制 App ID 与 App Secret。"),
        el("p", null, "开启聊天信息读取、接收与读取消息、机器人发送消息所需的应用身份权限。事件订阅选择长连接，添加接收消息事件 im.message.receive_v1。")));
    } else if (draft.step === 1) {
      const pairing = draft.pairing;
      const pairStatus = el("p", "feishu-pairing-status");
      pairStatus.setAttribute("role", "status");
      if (pairing.state === "waiting") {
        pairCopy = button("复制配对码", async () => {
          if (draft?.pairing !== pairing || pairing.state !== "waiting") return;
          const copied = await writeClipboard(pairing.code);
          if (draft?.pairing === pairing && pairing.state === "waiting")
            pairCopy.textContent = copied ? "已复制" : "请选择配对码后复制";
        });
        pairStatus.textContent = pairing.issue || "正在等待配对…";
        fields.append(el("p", null, `在飞书里打开${pairing.botName ? `「${pairing.botName}」` : "这个机器人"}的对话，将下面的配对码原样发送一次。`),
          el("div", "feishu-pairing-code", el("code", null, pairing.code), pairCopy),
          el("p", "muted", `配对码有效至 ${clockTime(pairing.expiresAt)}`), pairStatus);
      } else if (pairing.state === "matched") {
        pairStatus.classList.add("feishu-channel-verified");
        pairStatus.textContent = "已配对，可以选择要绑定的工作区。";
        fields.append(pairStatus);
      } else {
        pairStatus.classList.add("feishu-channel-notice", "is-error");
        pairStatus.textContent = pairing.state === "expired" ? "配对码已过期，请重新获取。" :
          pairing.issue || "配对失败，请检查飞书应用配置后重新获取。";
        fields.append(pairStatus);
      }
    } else {
      const botName = draft.pairing?.botName;
      fields.append(el("p", "feishu-channel-verified", botName ? `已配对 · ${botName}` : "已配对"));
      routeField();
    }

    function capture() {
      if (controls.name) draft.name = controls.name.value.trim();
      if (controls.app_id) draft.appId = controls.app_id.value.trim();
      if (workspaceField) draft.workspace = workspaceField.value;
    }

    const backLabel = mode !== "add" || draft.step === 0 ? "取消" : draft.step === 1 ? "取消配对" : "上一步";
    const before = button(backLabel, (event) => {
      if (mode !== "add" || draft.step === 0) { closeDialog(activationKind(event)); return; }
      capture();
      if (draft.step === 1) abandonPairing(draft);
      draft.step--;
      renderDialog();
    });
    const state = draft.pairing?.state;
    const submitLabel = mode === "remove" ? "确认移除" : mode === "edit" ? "保存修改" :
      ["生成配对码", state === "expired" || state === "failed" ? "重新获取" : "下一步", "保存通道"][draft.step];
    let submitKind = "";
    const submit = button(submitLabel, (event) => { submitKind = activationKind(event); },
      mode === "remove" ? "text-button feishu-remove" : "primary");
    submit.type = "submit";
    submit.disabled = mode === "add" && draft.step === 1 && state === "waiting";
    form.append(el("div", "feishu-channel-dialog-actions", before, submit));
    replace(dialog, head, stepper, form);
    const initial = Object.values(controls)[0] || workspaceField || pairCopy || (mode === "remove" ? before : submit);
    if (dialog.open) initial.focus({preventScroll: true});

    function disable(locked) {
      fields.disabled = close.disabled = before.disabled = submit.disabled = locked;
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const returnKind = submitKind;
      submitKind = "";
      if (busy || draft?.starting) return;
      message(problem);
      capture();
      if (mode === "remove") {
        disable(true);
        submit.textContent = "正在移除…";
        try { await change({action: "remove", id: draft.id}, "已移除通道", problem, returnKind); }
        finally { disable(false); submit.textContent = submitLabel; }
        return;
      }
      if (!draft.name) { message(problem, "请输入通道名称。"); return; }
      if (mode === "add" && draft.step === 0) {
        const credentials = {app_id: draft.appId, app_secret: controls.app_secret.value.trim()};
        if (!credentials.app_id || !credentials.app_secret) {
          message(problem, "请填写 App ID 和 App Secret。");
          return;
        }
        const current = draft;
        current.starting = true;
        fields.disabled = submit.disabled = true;
        submit.textContent = "正在生成…";
        try {
          await startPairing(current, credentials);
        } catch (failure) {
          if (draft === current) message(problem, channelMessage(failure.message));
        } finally {
          credentials.app_secret = "";
          if (draft !== current || current.step !== 0) controls.app_secret.value = "";
          current.starting = false;
          fields.disabled = submit.disabled = false;
          submit.textContent = submitLabel;
        }
        return;
      }
      if (mode === "add" && draft.step === 1) {
        if (draft.pairing.state === "waiting") return;
        if (draft.pairing.state === "matched") draft.step = 2;
        else { abandonPairing(draft); draft.step = 0; }
        renderDialog();
        return;
      }
      const target = draft.workspace;
      if (!bound(target)) { message(problem, "请选择一个已登记的工作区。"); return; }
      const payload = {action: "save", name: draft.name};
      if (mode === "edit") {
        payload.id = draft.id;
        if (target !== draft.originalWorkspace) payload.workspace = target;
      } else Object.assign(payload, {workspace: target, pairing_id: draft.pairing.id});
      const current = draft;
      current.saving = true;
      disable(true);
      submit.textContent = "正在保存…";
      try {
        const saved = await change(payload, mode === "edit" ? "已保存通道设置" : "已添加通道", problem, returnKind);
        if (!saved && payload.pairing_id && draft === current) await checkPairing(current, true);
      } finally { current.saving = false; disable(false); submit.textContent = submitLabel; }
    });
    return initial;
  }

  host.addEventListener("keydown", (event) => {
    if (!event.isTrusted) return;
    clearReturnedFocus();
    if (event.key === "Escape" && dialog.open && draft) draft.returnKind = "keyboard";
  }, true);
  dialog.addEventListener("cancel", (event) => {
    if (busy) event.preventDefault();
    else if (event.isTrusted && draft) draft.returnKind = "keyboard";
  });
  dialog.addEventListener("close", () => {
    if (draft && !dialog.open) discardDraft();
  });
  host.updateWorkspaces = (next) => {
    workspaces = next;
    if (workspaceField) setWorkspaceChoices(workspaceField, workspaceField.value);
    paint();
  };
  host.open = load;
  paint();
  return host;
}
