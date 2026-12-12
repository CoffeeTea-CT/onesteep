"use strict";

const workspaceAvatarSize = 96;
const workspaceAvatarLimit = 32 * 1024;
const workspaceAvatarPrefix = "data:image/png;base64,";

function workspaceRoleAvatar(role, className = "", initial) {
  const avatar = role?.avatar;
  const label = ["workspace-role-avatar", className].filter(Boolean).join(" ");
  const placeholder = () => {
    const tile = initial === undefined
      ? el("span", label + " workspace-role-avatar-placeholder", el("span"))
      : el("span", className, initial);
    tile.setAttribute("aria-hidden", "true");
    return tile;
  };
  if (typeof avatar !== "string" || avatar.length > workspaceAvatarPrefix.length + 4 * Math.ceil(workspaceAvatarLimit / 3) ||
      !/^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]*={0,2}$/.test(avatar)) return placeholder();
  const img = el("img", label);
  img.alt = "";
  img.addEventListener("error", () => img.replaceWith(placeholder()), {once: true});
  img.src = avatar;
  return img;
}

let loadedWorkspaceRoles = {};

function workspaceRoleAvatarFor(id, name) {
  return (Object.hasOwn(loadedWorkspaceRoles, id) ? loadedWorkspaceRoles[id]?.avatar : null) ||
    Object.values(loadedWorkspaceRoles).find(role => role.name === name)?.avatar;
}

function rememberWorkspaceRoles(data) {
  loadedWorkspaceRoles = data.settings?.partner_roles || {};
  window.directSubagents?.refreshRows();
  return data;
}

async function encodeWorkspaceRoleAvatar(file) {
  const header = new Uint8Array(await file.slice(0, 32).arrayBuffer());
  const signature = (start, marker) => Array.from(marker).every((character, offset) =>
    header[start + offset] === character.charCodeAt(0));
  let type;
  if (signature(0, "\x89PNG\r\n\x1a\n")) type = "image/png";
  else if (signature(0, "\xff\xd8\xff")) type = "image/jpeg";
  else if (signature(0, "GIF87a") || signature(0, "GIF89a")) type = "image/gif";
  else if (signature(0, "RIFF") && signature(8, "WEBP")) type = "image/webp";
  else if (signature(4, "ftyp") && (signature(8, "avif") || signature(8, "avis"))) type = "image/avif";
  if (!type) throw new Error("请选择 PNG、JPEG、GIF、WebP 或 AVIF 图片。");

  const url = URL.createObjectURL(file.slice(0, undefined, type));
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const side = Math.min(image.naturalWidth, image.naturalHeight);
    if (!side) throw new Error("无法读取这张图片。");
    const x = (image.naturalWidth - side) / 2;
    const y = (image.naturalHeight - side) / 2;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = workspaceAvatarSize;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("无法处理这张图片。");
    ctx.imageSmoothingQuality = "high";
    for (const size of [workspaceAvatarSize, 80, 64]) {
      ctx.clearRect(0, 0, workspaceAvatarSize, workspaceAvatarSize);
      if (size === workspaceAvatarSize) {
        ctx.drawImage(image, x, y, side, side, 0, 0, size, size);
      } else {
        const reduced = document.createElement("canvas");
        reduced.width = reduced.height = size;
        const pixels = reduced.getContext("2d");
        if (!pixels) throw new Error("无法处理这张图片。");
        pixels.imageSmoothingQuality = "high";
        pixels.drawImage(image, x, y, side, side, 0, 0, size, size);
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(reduced, 0, 0, workspaceAvatarSize, workspaceAvatarSize);
      }
      const png = canvas.toDataURL("image/png");
      if (png.startsWith(workspaceAvatarPrefix) && atob(png.slice(workspaceAvatarPrefix.length)).length <= workspaceAvatarLimit) {
        return png;
      }
    }
    throw new Error("头像处理后仍超过 32 KiB，请换一张图片。");
  } finally {
    URL.revokeObjectURL(url);
  }
}

function buildRoleLibrary({request, models}) {
  const endpoint = "/v2/roles";
  const botClients = {...backgroundAgents, antigravity: "Antigravity CLI"};
  const defaultsByRole = {
    peer: {kind: "peer"},
    execution: {kind: "execution"},
  };
  const newRole = "@new";
  const reservedIds = new Set(["default", "owner", "constructor", "prototype"]);
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const status = el("p", "muted workspace-collab-status");
  status.setAttribute("role", "status");
  status.hidden = true;
  const body = el("div", "workspace-collab-content");
  body.id = "workspace-roles";
  const host = el("div", "workspace-collab", status, body);
  let loaded = null;
  let edit = null;
  let busy = false;
  let activeRole = null;
  let query = "";

  function notify(text = "") {
    message(status, text);
  }

  function roleCatalog() {
    const roles = loaded.settings.partner_roles || {};
    const keys = [...Object.keys(defaultsByRole).filter((key) => Object.hasOwn(roles, key)),
      ...Object.keys(roles).filter((key) => !Object.hasOwn(defaultsByRole, key)).sort()];
    return Object.fromEntries(keys.map((key) => [key, roles[key]]));
  }

  function roleTarget(key) {
    return loaded.settings.role_defaults?.[key] || null;
  }

  function agentOptions(spec) {
    if (!spec?.agent) return [];
    const levels = {low:"低", medium:"中等", high:"高", xhigh:"超高", max:"最高", ultra:"极高"};
    return [spec.effort && `思考：${levels[spec.effort] || spec.effort}`,
      spec.agent === "codex" && typeof spec.fast_mode === "boolean" && (spec.fast_mode ? "快速模式" : "标准模式"),
      spec.agent === "antigravity" && "只读"].filter(Boolean);
  }

  function agentDetails(spec) {
    if (!spec?.agent) return el("span", "muted", "未配置");
    const model = spec.model && spec.model !== "follow_client" ? modelLabel({id: spec.model}) : "跟随客户端";
    return el("div", "workspace-collab-agent", el("strong", null, botClients[spec.agent] || clean(spec.agent)),
      el("div", "workspace-collab-metadata", el("span", "workspace-collab-model", model)));
  }

  function roleReference(key) {
    const value = "@role:" + key;
    const control = button("复制", async () => {
      notify(await writeClipboard(value) ? "已复制角色引用。" : "请选中角色引用后复制。");
    });
    control.setAttribute("aria-label", "复制角色引用 " + value);
    return el("div", "workspace-collab-role-meta", el("code", null, value), control);
  }

  function roleSummary(key, role, change) {
    const target = roleTarget(key);
    const options = agentOptions(target);
    const block = el("div", "workspace-collab-role", el("div", "workspace-collab-row",
      el("div", "workspace-collab-identity", workspaceRoleAvatar(role),
        el("div", "workspace-collab-copy", el("h4", null, role.name), roleReference(key))), change),
      el("div", "workspace-collab-role-default", el("h4", null, "默认执行者"), agentDetails(target)),
      role.purpose ? el("dl", "workspace-collab-summary-brief",
        el("div", null, el("dt", null, "默认提示词"), el("dd", null, role.purpose))) : null,
      options.length ? el("details", "workspace-collab-advanced workspace-collab-advanced-summary",
        el("summary", null, "高级设置"), el("p", "muted", options.join(" · "))) : null);
    block.setAttribute("data-role-id", key);
    return block;
  }

  function createRoleButton() {
    const add = button("新建角色", () => begin(newRole),
      (edit ? "text-button" : "button button-primary") + " workspace-collab-add-role");
    add.disabled = busy || Boolean(edit?.processing);
    return add;
  }

  function syncCreateRoleButtons() {
    for (const control of body.querySelectorAll(".workspace-collab-add-role")) {
      control.disabled = busy || Boolean(edit?.processing);
    }
  }

  function roleNavigation(catalog) {
    const filter = el("input");
    filter.type = "search";
    filter.value = query;
    filter.placeholder = "筛选角色或 @role:id";
    filter.setAttribute("aria-label", "筛选角色");
    const list = el("div", "workspace-collab-role-list");
    function showRoles() {
      const search = query.trim().toLocaleLowerCase();
      const matches = Object.entries(catalog).filter(([id, role]) =>
        !search || [role.name, id, "@role:" + id].some((value) => value.toLocaleLowerCase().includes(search)));
      replace(list, ...matches.map(([id, role]) => {
        const target = roleTarget(id);
        const model = target?.model && target.model !== "follow_client" ? modelLabel({id: target.model}) : "";
        const item = el("button", "workspace-collab-role-item", workspaceRoleAvatar(role),
          el("span", "workspace-collab-role-item-name", el("strong", null, role.name), el("code", null, "@role:" + id)),
          target ? el("span", "workspace-collab-role-item-model", model || botClients[target.agent]) : null);
        item.type = "button";
        item.setAttribute("data-role-id", id);
        item.setAttribute("aria-current", String(activeRole === id));
        item.setAttribute("aria-label", "编辑" + role.name);
        item.addEventListener("click", () => begin(id));
        return item;
      }), !matches.length ? el("p", "muted workspace-collab-empty", search ? "没有匹配的角色。" : "还没有角色。") : null);
    }
    filter.addEventListener("input", () => { query = filter.value; showRoles(); });
    showRoles();
    return el("div", "workspace-collab-role-navigation", el("div", "workspace-collab-row workspace-collab-list-heading",
      el("h3", null, "角色目录"), createRoleButton()), filter, list);
  }

  function render() {
    if (!loaded) return;
    const catalog = roleCatalog();
    if (activeRole !== newRole && !Object.hasOwn(catalog, activeRole)) {
      activeRole = Object.keys(catalog)[0] || null;
    }
    const change = (key, label) => {
      const control = button("编辑", () => begin(key));
      control.setAttribute("aria-label", label);
      control.disabled = Boolean(edit);
      return control;
    };
    const role = catalog[activeRole];
    const detail = el("section", "workspace-collab-role-detail",
      edit ? el("div", "workspace-collab-detail-nav",
        button("返回角色", leaveEditor, "text-button workspace-collab-back"), createRoleButton()) : null,
      edit ? editor() : role ? roleSummary(activeRole, role, change(activeRole, "编辑" + role.name)) :
        el("p", "muted workspace-collab-empty", "新建角色后可在对话和工作流中引用。"));
    replace(body, el("section", "workspace-collab-panel" + (edit ? " is-editing" : ""),
      el("div", "workspace-collab-directory", roleNavigation(catalog)), detail));
  }

  function begin(key) {
    if (busy || edit?.processing) return;
    if (key === edit?.key) {
      if (key === newRole) focusEditor();
      return;
    }
    if (isDirty()) {
      if (key === newRole) edit.showCreateDecision();
      else notify("保存或放弃当前修改后，再切换角色。");
      return;
    }
    openEditor(key);
  }

  function openEditor(key) {
    notify();
    activeRole = key;
    const role = roleCatalog()[key];
    edit = {key, conflict: false, processing: false};
    edit.draft = {
      target: copy(roleTarget(key)), id: key === newRole ? "" : key,
      role: {name: "", kind: "execution", ...copy(role || {})},
      isDefault: Boolean(role && loaded.settings.default_roles?.[role.kind] === key),
    };
    edit.initial = JSON.stringify(edit.draft);
    render();
    const pane = body.closest?.(".settings-pane");
    if (pane) pane.scrollTop = 0;
    focusEditor();
  }

  function focusEditor(preventScroll = true) {
    const form = body.querySelector(".workspace-collab-editor");
    form?.querySelector('[aria-label="角色名称"]')?.focus({preventScroll});
  }

  function leaveEditor() {
    if (busy || !edit) return;
    if (isDirty() || edit.processing) {
      notify("保存或放弃当前修改后，再返回角色列表。");
      return;
    }
    closeEditor();
  }

  function closeEditor() {
    const key = edit.key;
    if (key === newRole) activeRole = null;
    edit = null;
    render();
    const item = body.querySelector(`[data-role-id="${key}"].workspace-collab-role-item`) ||
      body.querySelector(".workspace-collab-add-role");
    item?.focus({preventScroll: true});
  }

  host.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !edit) return;
    event.preventDefault();
    event.stopPropagation();
    if (!edit.hideCreateDecision()) leaveEditor();
  });

  function isDirty() {
    return Boolean(edit && JSON.stringify(edit.draft) !== edit.initial);
  }

  function suggestedRoleId(name) {
    const catalog = roleCatalog();
    const slug = name.normalize("NFKC").toLowerCase().trim().replace(/[^a-z0-9_-]+/g, "-")
      .replace(/^[^a-z]+|[-_]+$/g, "").slice(0, 24);
    const base = slug && !reservedIds.has(slug) && !Object.hasOwn(defaultsByRole, slug) ? slug : "role";
    let id = base;
    for (let n = 2; Object.hasOwn(catalog, id); n++) id = base + "-" + n;
    return id;
  }

  function editedSettings(remove) {
    const {key, draft} = edit;
    const {role, target} = draft;
    const {name} = role;
    const roleId = draft.id || suggestedRoleId(name);
    const catalog = {...roleCatalog()};
    const bindings = {...loaded.settings.role_defaults};
    const defaultRoles = {...loaded.settings.default_roles};
    if (defaultRoles[role.kind] === key) delete defaultRoles[role.kind];
    if (remove) {
      delete catalog[key];
      delete bindings[key];
    } else {
      if (key === newRole && (!/^[a-z][a-z0-9_-]{0,31}$/.test(roleId) || reservedIds.has(roleId))) {
        throw new Error("调用标识须以小写字母开头，可含数字、短横线和下划线，最多 32 位。");
      }
      if (key === newRole && Object.hasOwn(catalog, roleId)) throw new Error("这个调用标识已被使用。");
      if (!name.trim() || name.trim().length > 64) throw new Error("请填写 1 至 64 字的角色名称。");
      if (!target) throw new Error("请选择默认执行客户端。");
      const kind = defaultsByRole[roleId]?.kind || role.kind;
      catalog[roleId] = {...role, name: name.trim(), kind};
      if (!role.purpose?.trim()) delete catalog[roleId].purpose;
      bindings[roleId] = target;
      if (draft.isDefault) defaultRoles[kind] = roleId;
    }
    return {version: 1, partner_roles: catalog, role_defaults: bindings, default_roles: defaultRoles, owners: {}, default_owner: null};
  }

  function editRole(fields, draft, sync, remove) {
    const {role} = draft;
    const creating = edit.key === newRole;
    const textField = (tag, label, value, maxLength, onInput) => {
      const input = el(tag);
      input.setAttribute("aria-label", label);
      input.value = value || "";
      input.maxLength = maxLength;
      if (tag === "textarea") input.rows = 2;
      input.addEventListener("input", () => { onInput(input.value); sync(); });
      return input;
    };
    const id = creating ? textField("input", "调用标识", draft.id, 32, (value) => {
      draft.id = value.trim();
      if (defaultsByRole[draft.id]) {
        role.kind = defaultsByRole[draft.id].kind;
        kind.value = role.kind;
      }
    }) : null;
    if (id) id.placeholder = suggestedRoleId(role.name);
    const name = textField("input", "角色名称", role.name, 64, (value) => {
      role.name = value;
      if (id) id.placeholder = suggestedRoleId(value);
    });
    name.placeholder = "例如资料核对";
    const kind = select({execution: "执行", peer: "方案"}, role.kind);
    kind.disabled = !creating;
    kind.addEventListener("change", () => {
      role.kind = defaultsByRole[draft.id]?.kind || kind.value;
      kind.value = role.kind;
      sync();
    });
    const defaultRole = el("input");
    defaultRole.type = "checkbox";
    defaultRole.checked = draft.isDefault;
    defaultRole.addEventListener("change", () => { draft.isDefault = defaultRole.checked; sync(); });
    const purpose = textField("textarea", "默认提示词", role.purpose, 2000, (value) => { role.purpose = value; });
    const deliverable = textField("textarea", "交付说明", role.deliverable, 2000, (value) => { role.deliverable = value; });
    const hint = el("p", "muted", "可设置角色的默认观察角度。本轮具体任务由消息或工作流决定。");
    hint.id = "workspace-collab-purpose-hint";
    purpose.setAttribute("aria-describedby", hint.id);
    const identity = el("div", "workspace-collab-definition", el("label", null, "角色名称", name),
      creating ? null : roleReference(draft.id));
    fields.append(el("div", "workspace-collab-row workspace-collab-edit-heading",
      el("h4", null, creating ? "新建角色" : "角色详情"), remove),
      el("div", "workspace-collab-edit-identity", avatarEditor(sync), identity));
    const defaultBinding = botBindingEditor(draft.target, (spec) => { draft.target = spec; }, sync);
    fields.append(el("div", "workspace-collab-default-editor", el("h4", null, "默认执行者"),
      defaultBinding.element),
      el("div", "workspace-collab-brief", el("label", null, "默认提示词（可选）", purpose), hint,
        el("label", null, "交付说明（可选）", deliverable)),
      el("label", null, "设为同类默认角色", defaultRole),
      el("details", "workspace-collab-advanced workspace-collab-advanced-editor", el("summary", null, "高级设置"),
        id ? el("label", "workspace-collab-custom-id", "调用标识（留空自动生成）", id) : null,
        creating ? el("label", null, "角色类别", kind) : null, defaultBinding.advanced));
  }

  function avatarEditor(sync) {
    const draft = edit;
    const role = draft.draft.role;
    const preview = el("div", "workspace-collab-avatar-preview", workspaceRoleAvatar(role));
    const file = el("input");
    file.type = "file";
    file.accept = "image/png,image/jpeg,image/gif,image/webp,image/avif";
    file.hidden = true;
    const pick = button("上传头像", () => file.click());
    const remove = button("移除头像", () => {
      ++serial;
      delete role.avatar;
      draft.processing = false;
      refresh();
      message(status);
      sync();
    });
    const status = el("p", "workspace-collab-avatar-status");
    status.setAttribute("role", "status");
    status.hidden = true;
    let serial = 0;
    const row = el("div", "workspace-collab-avatar-editor", preview,
      el("div", "workspace-collab-avatar-actions", el("div", null, pick, remove), status), file);
    function refresh() {
      replace(preview, workspaceRoleAvatar(role));
      pick.textContent = role.avatar ? "更换头像" : "上传头像";
      remove.hidden = !role.avatar && !draft.processing;
    }
    file.addEventListener("change", async () => {
      const image = file.files?.[0];
      file.value = "";
      if (!image) return;
      const selection = ++serial;
      draft.processing = true;
      message(status, "正在处理头像…");
      refresh();
      sync();
      try {
        const avatar = await encodeWorkspaceRoleAvatar(image);
        if (draft !== edit || selection !== serial) return;
        role.avatar = avatar;
        message(status);
      } catch (problem) {
        if (draft !== edit || selection !== serial) return;
        message(status, problem instanceof DOMException ? "无法读取这张图片，请换一个文件。" : problem.message);
      } finally {
        if (draft === edit && selection === serial) {
          draft.processing = false;
          refresh();
          sync();
        }
      }
    });
    refresh();
    return row;
  }

  function botBindingEditor(initial, change, sync) {
    let spec = initial;
    const note = el("p", "muted", "Antigravity CLI 以只读方式受委派。");
    const picker = rolePicker(models, spec, {agents: botClients, followClient: true,
      optionalAgent: true, onChange: update});
    picker.element.querySelector("select").setAttribute("aria-label", "默认执行客户端");
    function update(field) {
      const picked = picker.value();
      if (!picked) spec = null;
      else {
        const previous = spec?.agent === picked.agent ? spec : undefined;
        spec = {...previous, agent: picked.agent};
        if (picked.model !== "follow_client") spec.model = picked.model;
        else if (field === "model") delete spec.model;
        if (picked.effort !== null) spec.effort = picked.effort;
        else if (["effort", "model"].includes(field)) delete spec.effort;
        if (field === "fast_mode") spec.fast_mode = picked.fast_mode;
      }
      change(spec);
      note.hidden = picker.agent() !== "antigravity";
      sync();
    }
    note.hidden = picker.agent() !== "antigravity";
    const [agentField, modelField, ...advancedFields] = Array.from(picker.element.children);
    replace(picker.element, agentField, modelField);
    picker.element.classList.add("workspace-collab-basic-picker");
    const advanced = el("div", "workspace-collab-default-advanced", ...advancedFields);
    return {element: el("div", "workspace-collab-binding", picker.element, note), advanced};
  }

  function editor() {
    const current = edit;
    const {key, draft} = current;
    const fields = el("fieldset", "workspace-collab-fields");
    const error = el("p", "error workspace-collab-error");
    error.setAttribute("role", "alert");
    error.hidden = true;
    const save = button("保存修改", null, "primary");
    save.type = "submit";
    const discard = button("放弃", () => {
      if (busy || current !== edit) return;
      closeEditor();
      notify("已放弃修改。");
    });
    const reload = button("放弃并读取最新", load);
    reload.hidden = true;
    const dirty = el("span", "muted workspace-collab-dirty");
    const footer = el("div", "workspace-collab-save", el("div", "workspace-collab-actions", save, discard), reload, dirty);
    const saveAndCreate = button("保存并新建", () => persist({createNext: true}), "primary");
    const discardAndCreate = button("放弃并新建", () => {
      if (!busy && !current.processing && current === edit) openEditor(newRole);
    });
    const continueEditing = button("继续编辑", () => current.hideCreateDecision());
    const decision = el("div", "workspace-collab-create-decision", el("p", null, "当前编辑有未保存的更改。"),
      el("div", null, saveAndCreate, discardAndCreate, continueEditing));
    decision.setAttribute("role", "group");
    decision.setAttribute("aria-label", "新建角色前处理当前修改");
    decision.hidden = true;
    const form = el("form", "workspace-collab-editor", fields, error, decision);
    let confirming = false;
    const setCreateDecision = (visible) => {
      decision.hidden = !visible;
      footer.hidden = visible || confirming;
    };
    current.showCreateDecision = () => {
      setCreateDecision(true);
      decision.scrollIntoView?.({block: "nearest"});
      continueEditing.focus({preventScroll: true});
    };
    current.hideCreateDecision = () => {
      if (current !== edit || decision.hidden || busy || current.processing) return false;
      setCreateDecision(false);
      focusEditor(false);
      return true;
    };
    const sync = () => {
      const changed = isDirty();
      save.disabled = !changed || !draft.role.name.trim() || !draft.target || current.conflict || current.processing || busy;
      saveAndCreate.disabled = save.disabled;
      discardAndCreate.disabled = continueEditing.disabled = current.processing || busy;
      dirty.textContent = changed ? "有未保存的更改" : "";
      if (!changed) setCreateDecision(false);
      syncCreateRoleButtons();
    };
    let remove;
    if (key !== newRole) {
      const confirmRemoval = button("确认移除", () => persist({remove: true}), "text-button button-danger");
      const confirm = el("div", "workspace-collab-confirm",
        el("div", null, "移除后，工作区规则将无法再调用此角色。"), confirmRemoval,
        button("取消", () => {
          if (busy) return;
          confirming = false;
          confirm.hidden = true;
          footer.hidden = !decision.hidden;
          remove.hidden = false;
          message(error);
          remove.focus();
        }));
      remove = button("移除角色", () => {
        confirming = true;
        confirm.hidden = false;
        footer.hidden = true;
        remove.hidden = true;
        confirm.scrollIntoView?.({block: "nearest"});
        confirmRemoval.focus({preventScroll: true});
      }, "text-button workspace-collab-remove");
      confirm.hidden = true;
      form.append(confirm);
    }
    form.append(footer);
    editRole(fields, draft, sync, remove);
    sync();
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (decision.hidden && !confirming && !save.disabled) return persist();
    });
    async function persist({remove = false, createNext = false} = {}) {
      if (busy || current !== edit || current.conflict || current.processing) return;
      let saved = false;
      busy = true;
      fields.disabled = save.disabled = discard.disabled = true;
      sync();
      message(error);
      try {
        const next = editedSettings(remove);
        const savedRole = remove ? null : current.draft.id || suggestedRoleId(current.draft.role.name);
        loaded = rememberWorkspaceRoles(await request(endpoint, {body: {settings: next, revision: loaded.revision}}));
        activeRole = savedRole;
        if (key === newRole) query = "";
        edit = null;
        saved = true;
      } catch (problem) {
        if (current !== edit) return;
        current.conflict = problem.status === 409 && !problem.data?.references &&
          /已更新|已变动|版本冲突/.test(problem.message || "");
        reload.hidden = !current.conflict;
        message(error, problem.message);
        if (createNext) error.scrollIntoView?.({block: "nearest"});
      } finally {
        busy = false;
        if (current === edit) {
          fields.disabled = discard.disabled = false;
          sync();
        }
      }
      if (saved) {
        if (createNext) openEditor(newRole);
        else render();
        notify(remove ? "已移除角色。" : "已保存修改。");
      }
    }
    return form;
  }

  async function load() {
    loaded = edit = activeRole = null;
    query = "";
    notify();
    replace(body, el("p", "muted", "正在读取角色…"));
    try {
      loaded = rememberWorkspaceRoles(await request(endpoint));
      render();
    } catch (problem) {
      replace(body, el("p", "error", problem.message), button("重试", load));
    }
  }

  load();
  return host;
}

function buildWorkspaceDefaultOwner({workspace, request}) {
  const root = el("div", "workspace-default-owner");
  const panel = el("section", "workspace-collab-owner-panel");
  const error = el("p", "error");
  error.setAttribute("role", "alert");
  error.hidden = true;
  root.append(panel, error);
  const endpoint = "/v2/workspace-collaboration";
  let loaded = null;
  let dirty = null;
  let busy = false;
  const title = () => el("h3", null, "默认接单 Agent");

  function show(focus = false) {
    dirty = null;
    const owner = loaded.settings.default_owner;
    const name = backgroundAgents[owner] || "按本轮选择";
    const change = setControlLabel(button("修改", editOwner), "修改默认接单 Agent");
    replace(panel, el("div", "workspace-collab-row",
      el("div", "workspace-collab-copy", title(), el("strong", null, name),
        el("p", "muted", "飞书或任务中心未点名时接单。")), change));
    if (focus) change.focus({preventScroll: true});
  }

  function editOwner() {
    message(error);
    const original = loaded.settings.default_owner;
    let next = original;
    const chooser = select({"": "按本轮选择", ...backgroundAgents}, original || "");
    chooser.addEventListener("change", () => { next = chooser.value || null; sync(); });
    const control = el("label", null, "主 Agent", chooser);
    dirty = () => JSON.stringify(next) !== JSON.stringify(original);
    const fields = el("fieldset", "workspace-collab-fields", title(), control);
    const cancel = button("放弃", () => { message(error); show(true); });
    const save = button("保存修改", null, "primary");
    save.type = "submit";
    const reload = button("放弃并读取最新", load);
    reload.hidden = true;
    const form = el("form", "workspace-collab-editor stack", fields,
      el("div", "workspace-collab-save", el("div", "workspace-collab-actions", save, cancel), reload));
    function sync() {
      fields.disabled = cancel.disabled = busy;
      save.disabled = busy || !dirty?.() || !reload.hidden;
    }
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      busy = true;
      sync();
      message(error);
      const settings = {...loaded.settings, default_owner: next};
      const common = {workspace: workspace.id, revision: loaded.revision};
      try {
        loaded = await request(endpoint, {body: {...common, settings}});
        show(true);
      } catch (problem) {
        reload.hidden = !(problem.status === 409 || /已更新|已变动|版本冲突/.test(problem.message));
        message(error, problem.message);
      } finally {
        busy = false;
        sync();
      }
    });
    replace(panel, form);
    sync();
    chooser.focus({preventScroll: true});
  }

  async function load() {
    dirty = null;
    message(error);
    replace(panel, el("p", "muted", "正在读取默认接单 Agent…"));
    try {
      loaded = await request(endpoint + "?" + new URLSearchParams({workspace: workspace.id}));
      show();
    } catch (problem) {
      message(error, problem.message);
      replace(panel, button("重试", load));
    }
  }

  root.hasUnsavedChanges = () => dirty?.() || false;
  root.isBusy = () => busy;
  load();
  return root;
}
