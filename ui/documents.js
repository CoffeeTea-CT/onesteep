"use strict";

// 普通对话首屏无需解析编辑器和 Mermaid 的离线资源。
let editorLoading;
function loadEditor() {
  if (window.RunnerEditor) return Promise.resolve(window.RunnerEditor);
  if (!editorLoading) {
    editorLoading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "vendor-editor.js";
      const fail = () => {
        editorLoading = undefined;
        script.remove();
        reject(new Error("文档编辑器加载失败，请重新打开文档"));
      };
      script.onload = () => window.RunnerEditor ? resolve(window.RunnerEditor) : fail();
      script.onerror = fail;
      document.head.append(script);
    });
  }
  return editorLoading;
}

const documents = (() => {
  const tabs = new Map();
  let active;
  let visible = false;
  let opening = 0;
  let editor;
  let reading = false;
  let ui;
  let pendingSourceLocation;
  const markdownPath = /\.(?:md|markdown)$/i;
  const svgPath = /\.svg$/i;

  function read(path, cwd, scope) {
    return request(`/v2/files/read?${new URLSearchParams({path, ...(cwd ? {cwd} : {})})}`, {scope});
  }

  function splitFrontmatter(text) {
    const match = text.match(/^\uFEFF?---[ \t]*\r?\n[\s\S]*?^---[ \t]*(?:\r?\n|$)/m);
    return match?.index === 0 ? [match[0], text.slice(match[0].length)] : ["", text];
  }

  function init() {
    const shell = document.querySelector(".app-shell");
    const strip = el("div", "doc-tabs-list");
    const collapse = setControlLabel(button(icon("split"), () => show(false),
      "doc-control doc-icon-button"), "收起分栏");
    const bar = el("div", "doc-toolbar");
    const warning = el("div");
    const body = el("div", "doc-body");
    const divider = el("div", "doc-divider");
    divider.tabIndex = 0;
    divider.setAttribute("role", "separator");
    divider.setAttribute("aria-label", "调整文档分栏宽度");
    divider.setAttribute("aria-orientation", "vertical");
    const pane = el("aside", "doc-split-pane", el("div", "doc-tabs", strip, collapse), bar, warning, body);
    pane.setAttribute("aria-label", "文档工作台");
    shell.append(divider, pane);
    ui = {shell, strip, bar, warning, body, pane, divider};
    show(false);
    let drag;
    function resize(width) {
      // CSS 使用实时侧栏宽度来限制文档面板大小。
      shell.style.setProperty("--doc-width", `${Math.max(255, width)}px`);
    }
    divider.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || drag) return;
      divider.setPointerCapture(event.pointerId);
      drag = {id: event.pointerId, x: event.clientX, width: pane.clientWidth};
      divider.classList.add("is-dragging");
    });
    divider.addEventListener("pointermove", (event) => {
      if (drag?.id === event.pointerId) resize(drag.width + drag.x - event.clientX);
    });
    divider.addEventListener("lostpointercapture", () => {
      drag = null;
      divider.classList.remove("is-dragging");
    });
    divider.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      resize(pane.clientWidth + (event.key === "ArrowLeft" ? 24 : -24));
    });
    document.addEventListener("keydown", (event) => {
      if (visible && active && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        if (!event.isComposing) save(active);
      }
      if (event.key === "Escape") {
        const menu = ui.bar.querySelector(".doc-open[open]");
        if (menu) { menu.open = false; menu.querySelector("summary").focus(); }
      }
    });
    document.addEventListener("pointerdown", (event) => {
      const menu = ui.bar.querySelector(".doc-open[open]");
      if (menu && !menu.contains(event.target)) menu.open = false;
    });
    document.addEventListener("selectionchange", scheduleQuoteUpdate);
    body.addEventListener("select", scheduleQuoteUpdate, true);
    body.addEventListener("keyup", scheduleQuoteUpdate);
    body.addEventListener("mouseup", scheduleQuoteUpdate);
    window.addEventListener("focus", () => { if (visible) refresh(active); });
    window.addEventListener("beforeunload", (event) => {
      if ([...tabs.values()].some(dirty)) { event.preventDefault(); event.returnValue = ""; }
    });
    setInterval(() => { if (visible && !document.hidden) refresh(active); }, 2500);
  }

  function show(on) {
    visible = on;
    ui.shell.classList.toggle("has-document", on);
    ui.divider.hidden = ui.pane.hidden = !on;
    if (!on && active && dirty(active) && !active.composing) save(active);
  }

  function dirty(tab) { return tab.content !== tab.saved; }

  let quoteFrame = 0;
  let lastQuote;
  function currentQuote() {
    const selection = quoteSelection();
    if (selection) return selection;
    if (document.activeElement === ui.quote && lastQuote?.tab === active && direct.active && visible &&
        lastQuote.input.isConnected && !lastQuote.input.readOnly) return lastQuote;
    return null;
  }

  function scheduleQuoteUpdate() {
    if (quoteFrame) return;
    quoteFrame = setTimeout(() => {
      quoteFrame = 0;
      lastQuote = currentQuote();
      if (ui.quote) ui.quote.disabled = !lastQuote;
    }, 24);
  }

  function quoteSelection() {
    if (!visible || !active || active.composing || !direct.active) return null;
    const input = byId("direct-composer")?.querySelector(".dsh-composer-input");
    if (!input?.addQuote || input.readOnly || !input.getClientRects().length) return null;
    const source = {kind: "document", path: active.path, label: active.relative_path || active.name};
    let text, location;
    const textarea = ui.body.querySelector(".doc-source");
    if (textarea && document.activeElement === textarea) {
      const from = textarea.selectionStart, to = textarea.selectionEnd;
      text = textarea.value.slice(from, to);
      source.lineStart = textarea.value.slice(0, from).split("\n").length;
      const lastCharacter = to > from && textarea.value[to - 1] === "\n" ? to - 1 : to;
      source.lineEnd = textarea.value.slice(0, lastCharacter).split("\n").length;
      source.mode = "source";
    } else {
      const selection = document.getSelection();
      if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return null;
      const range = selection.getRangeAt(0);
      const code = ui.body.querySelector(".doc-code-view");
      const rich = ui.body.querySelector(".doc-editor [contenteditable]");
      if (code?.contains(range.commonAncestorContainer)) {
        const selected = [];
        for (const row of code.querySelectorAll(".doc-code-line")) {
          const body = row.querySelector("code");
          if (!range.intersectsNode(row)) continue;
          const part = document.createRange();
          part.selectNodeContents(body);
          if (body.contains(range.startContainer)) part.setStart(range.startContainer, range.startOffset);
          if (body.contains(range.endContainer)) part.setEnd(range.endContainer, range.endOffset);
          selected.push({line: Number(row.dataset.line), text: part.toString()});
        }
        if (!selected.length) return null;
        text = selected.map(item => item.text).join("\n");
        source.lineStart = selected[0].line;
        source.lineEnd = selected.at(-1).line;
        source.mode = "code";
      } else if (rich?.contains(range.commonAncestorContainer)) {
        const rows = Array.from(rich.children).map((node, index) => ({node, index}))
          .filter(({node}) => range.intersectsNode(node));
        if (!rows.length) return null;
        text = selection.toString();
        source.blockStart = rows[0].index;
        source.blockEnd = rows.at(-1).index;
        source.mode = "rich";
        location = source.blockStart === source.blockEnd ? `第 ${source.blockStart + 1} 个内容块` :
          `第 ${source.blockStart + 1}–${source.blockEnd + 1} 个内容块`;
      } else return null;
    }
    if (!text?.trim()) return null;
    location ||= source.lineStart === source.lineEnd ? `第 ${source.lineStart} 行` :
      `第 ${source.lineStart}–${source.lineEnd} 行`;
    source.label += ` · ${location}${dirty(active) ? " · 选取时的内容" : ""}`;
    return {input, source, text, tab: active};
  }

  async function locateQuote(source, text) {
    if (!source?.path || !direct.active || !direct.view) return;
    const view = direct.view;
    await open(source.path, null, {scope: view.grantScope});
    if (direct.view !== view || active?.path !== source.path) return;
    if (source.mode === "rich") {
      if (active.source && !active.composing) {
        active.source = false;
        active.sourceFromReference = false;
        selectTab(active, true);
      }
      const rich = ui.body.querySelector(".doc-editor [contenteditable]");
      const from = rich?.children[source.blockStart];
      const to = rich?.children[source.blockEnd];
      if (from && to) {
        const range = document.createRange();
        range.setStartBefore(from);
        range.setEndAfter(to);
        const normalize = value => value.replace(/\s+/g, " ").trim();
        if (normalize(range.cloneContents().textContent).includes(normalize(text)) ||
            normalize(Array.from(rich.children).slice(source.blockStart, source.blockEnd + 1)
              .map(node => node.textContent).join(" ")).includes(normalize(text))) {
          ui.body.querySelector(".doc-quote-target")?.classList.remove("doc-quote-target");
          from.classList.add("doc-quote-target");
          ui.body.scrollTop += from.getBoundingClientRect().top - ui.body.getBoundingClientRect().top - 18;
          return;
        }
      }
    } else {
      const lines = active.content.replace(/\r\n?/g, "\n").split("\n");
      if (lines.slice(source.lineStart - 1, source.lineEnd).join("\n").includes(text.replace(/\n$/, ""))) {
        return open(source.path, null, {scope: view.grantScope, locateSource: source.mode === "source",
          lineStart: source.lineStart, lineEnd: source.lineEnd});
      }
    }
    notice("源文档内容已变化，可在引用中查看选取时的原文");
  }

  function paintStatus(tab) {
    if (tab !== active || !ui.status) return;
    const status = tab.conflict ? "磁盘冲突" : tab.error ||
      (tab.saving ? "保存中…" : dirty(tab) ? "未保存" : "");
    replace(ui.status, status && !tab.conflict && !tab.error ? el("span", "doc-status-dot") : null, status);
    ui.status.hidden = !status;
    ui.status.title = status;
    ui.status.classList.toggle("is-alert", Boolean(tab.conflict || tab.error));
    ui.conflict.hidden = !tab.conflict;
  }

  function edit(tab, content) {
    tab.content = content;
    tab.error = "";
    paintStatus(tab);
    clearTimeout(tab.timer);
    tab.timer = setTimeout(() => save(tab), 800);
  }

  async function save(tab) {
    clearTimeout(tab.timer);
    if (!dirty(tab) || tab.conflict || tab.composing) return;
    if (tab.saving) { tab.saveAgain = true; return; }
    const content = tab.content;
    tab.saving = true;
    paintStatus(tab);
    try {
      const result = await request("/v2/files/write", {body: {path: tab.path, content, expected_sha256: tab.sha256}, scope: tab.scope});
      Object.assign(tab, result, {saved: content, error: ""});
    } catch (error) {
      if (error.status === 409 && error.data?.disk) tab.conflict = error.data.disk;
      else tab.error = error.message;
    } finally {
      tab.saving = false;
      const again = tab.saveAgain;
      tab.saveAgain = false;
      paintStatus(tab);
      if (again && !tab.error) save(tab);
    }
  }

  async function refresh(tab, explicit = false) {
    if (!tab || reading || tab.saving || tab.composing || (!explicit && dirty(tab))) return;
    reading = true;
    try {
      const disk = await read(tab.path, null, tab.scope);
      if (disk.kind === "directory") return;
      if (!tabs.has(tab.path) || tab.saving || tab.sha256 === disk.sha256) return;
      if (dirty(tab) || tab.composing) {
        tab.conflict = disk;
        paintStatus(tab);
        return;
      }
      loadDisk(tab, disk);
    } catch (error) {
      if (explicit) notice(error.message);
    } finally { reading = false; }
  }

  function loadDisk(tab, disk) {
    Object.assign(tab, disk, {saved: disk.content, conflict: null, error: ""});
    if (tab === active) mount(tab, true);
  }

  function resumeSourceLocation(tab) {
    if (pendingSourceLocation?.tab !== tab) return;
    const {resume} = pendingSourceLocation;
    pendingSourceLocation = null;
    setTimeout(resume, 0);
  }

  function revealSourceLines(input, lineStart, lineEnd) {
    const lines = input.value.split("\n");
    const first = Math.min(lineStart, lines.length) - 1;
    const last = Math.max(first, Math.min(lineEnd || lineStart, lines.length) - 1);
    let start = 0;
    for (let index = 0; index < first; index++) start += lines[index].length + 1;
    let end = start + lines[first].length;
    for (let index = first + 1; index <= last; index++) end += lines[index].length + 1;
    input.focus({preventScroll: true});
    input.setSelectionRange(start, input.value[end] === "\n" ? end + 1 : end);

    // A matching textarea measures wrapped lines with the same font, width and padding.
    const ruler = input.cloneNode(false);
    ruler.setAttribute("aria-hidden", "true");
    Object.assign(ruler.style, {position: "fixed", left: "-10000px", top: "0", visibility: "hidden", margin: "0",
      width: `${input.clientWidth}px`, minHeight: "0", height: "0", maxHeight: "0", fieldSizing: "fixed", overflow: "hidden"});
    ui.body.append(ruler);
    const style = getComputedStyle(ruler);
    const padding = parseFloat(style.paddingBottom);
    ruler.value = input.value.slice(0, start);
    const top = ruler.scrollHeight - padding - parseFloat(style.lineHeight);
    ruler.value = input.value.slice(0, end);
    const height = ruler.scrollHeight - padding - top;
    ruler.remove();

    const position = Math.max(0, top - Math.max(0, (Math.min(input.clientHeight, ui.body.clientHeight) - height) / 2));
    input.scrollTop = position;
    const offset = input.getBoundingClientRect().top - ui.body.getBoundingClientRect().top + ui.body.scrollTop;
    ui.body.scrollTo({top: offset + position - input.scrollTop, behavior: "instant"});
  }

  function mount(tab, keepScroll = false, jump = false) {
    const scroll = keepScroll ? ui.body.scrollTop : tab.scroll || 0;
    const left = keepScroll ? ui.body.scrollLeft : 0;
    ui.body.scrollTo({top: ui.body.scrollTop, left: ui.body.scrollLeft, behavior: "instant"});
    editor?.destroy();
    editor = null;
    const markdownFile = markdownPath.test(tab.name);
    let target;
    let source;
    if (tab.source) {
      const input = el("textarea", "doc-source");
      source = input;
      input.value = tab.content;
      input.spellcheck = false;
      input.readOnly = tab.editable === false;
      input.setAttribute("aria-label", "编辑源码");
      input.addEventListener("compositionstart", () => { tab.composing = true; });
      input.addEventListener("compositionend", () => {
        tab.composing = false;
        edit(tab, input.value);
        resumeSourceLocation(tab);
      });
      input.addEventListener("input", () => { if (!tab.composing) edit(tab, input.value); });
      replace(ui.body, input);
    } else if (svgPath.test(tab.name)) {
      const preview = el("div", "doc-svg-view");
      const actions = el("div", "doc-svg-actions");
      const canvas = el("div", "doc-svg-canvas");
      const image = el("img", "doc-svg-image");
      image.alt = tab.name;
      image.loading = "lazy";
      image.decoding = "async";
      image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(tab.content)}`;
      image.addEventListener("error", () => {
        if (image.isConnected) notice("SVG 预览失败，可切换到源码查看文件内容");
      }, {once: true});
      let originalSize = false;
      const sizeToggle = button("按原尺寸查看", () => {
        originalSize = !originalSize;
        preview.classList.toggle("is-full-size", originalSize);
        sizeToggle.textContent = originalSize ? "适配窗口" : "按原尺寸查看";
        sizeToggle.setAttribute("aria-pressed", String(originalSize));
      }, "doc-control doc-svg-size-toggle");
      sizeToggle.setAttribute("aria-pressed", "false");
      actions.append(sizeToggle);
      canvas.append(image);
      preview.append(actions, canvas);
      replace(ui.body, preview);
    } else if (!markdownFile) {
      const {lineStart, lineEnd} = tab;
      const code = el("div", "doc-code-view");
      code.setAttribute("aria-label", "代码预览");
      const lines = tab.content.split(/\r\n|\n|\r/);
      code.style.setProperty("--gutter-digits", String(lines.length).length);
      const rows = document.createDocumentFragment();
      for (const [index, line] of lines.entries()) {
        const number = index + 1;
        const highlighted = lineStart && number >= lineStart && number <= (lineEnd || lineStart);
        const gutter = el("span", "doc-line-number", String(number));
        gutter.setAttribute("aria-hidden", "true");
        const value = el("code");
        value.textContent = line;
        const row = el("div", highlighted ? "doc-code-line is-target-line" : "doc-code-line", gutter, value);
        row.dataset.line = number;
        if (number === lineStart) target = row;
        rows.append(row);
      }
      code.append(rows);
      replace(ui.body, code);
    } else {
      const [metadata, body] = splitFrontmatter(tab.content);
      const host = el("div", "doc-editor");
      const column = el("div", "doc-page");
      if (metadata) column.append(el("details", "doc-meta", el("summary", null, "文档元信息"), el("pre", null, metadata)));
      column.append(host);
      replace(ui.body, column);
      try {
        editor = RunnerEditor.create(host, body, (content) => edit(tab, metadata + content));
        host.addEventListener("compositionstart", () => { tab.composing = true; });
        host.addEventListener("compositionend", () => {
          tab.composing = false;
          if (dirty(tab)) { clearTimeout(tab.timer); tab.timer = setTimeout(() => save(tab), 800); }
          resumeSourceLocation(tab);
        });
        tableTools(host, editor);
      } catch (error) {
        tab.source = true;
        mount(tab);
        notice(error.message);
      }
    }
    ui.body.scrollTo({top: scroll, left, behavior: "instant"});
    if (jump && source && markdownFile) revealSourceLines(source, tab.lineStart, tab.lineEnd);
    if (jump && target) {
      requestAnimationFrame(() => {
        if (target.isConnected) target.scrollIntoView({block: "center", inline: "nearest",
          behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"});
      });
    }
    paintStatus(tab);
  }

  function tableTools(host, api) {
    const tools = el("div", "doc-table-actions");
    tools.hidden = true;
    let cell;
    const commands = {
      "＋ 行": "addRowAfter", "− 行": "deleteRow", "＋ 列": "addColumnAfter", "− 列": "deleteColumn",
    };
    for (const [label, command] of Object.entries(commands)) {
      tools.append(button(label, () => {
        if (!cell?.isConnected) return;
        const position = api.view.posAtDOM(cell.querySelector("p") || cell, 0);
        api.chain().focus(position).setTextSelection(position).command(({commands}) => commands[command]()).run();
      }, "doc-control"));
    }
    host.append(tools);
    const positionTools = () => {
      if (!cell) return;
      const top = cell.closest("table").getBoundingClientRect().top - host.getBoundingClientRect().top;
      tools.style.top = `${Math.max(0, top - 27)}px`;
      tools.hidden = false;
    };
    host.addEventListener("pointerover", (event) => {
      const next = event.target.closest("td, th");
      if (next) { cell = next; positionTools(); }
      else if (!event.target.closest(".doc-table-actions")) tools.hidden = true;
    });
    host.addEventListener("pointerleave", () => { tools.hidden = true; });
    api.on("selectionUpdate", () => {
      const near = api.view.domAtPos(api.state.selection.from).node;
      cell = (near.nodeType === 1 ? near : near.parentElement)?.closest("td, th");
      if (cell) positionTools();
      else tools.hidden = true;
    });
  }

  function paintTabs() {
    replace(ui.strip, ...[...tabs.values()].map((tab) => {
      const select = button(tab.name, () => selectTab(tab), "doc-tab-label");
      select.title = tab.path;
      select.setAttribute("aria-current", tab === active ? "page" : "false");
      const close = button(icon("close"), async () => {
        if (dirty(tab)) {
          await save(tab);
          if (dirty(tab) && !window.confirm("文档还有未保存的内容。关闭并放弃修改？")) return;
        }
        clearTimeout(tab.timer);
        tabs.delete(tab.path);
        if (tab === active) {
          const next = [...tabs.values()].at(-1);
          if (next) selectTab(next);
          else { editor?.destroy(); editor = null; active = null; show(false); }
        }
        paintTabs();
      }, "doc-tab-close");
      setControlLabel(close, `关闭 ${tab.name}`);
      return el("div", `doc-tab${tab === active ? " is-active" : ""}`,
        icon(markdownPath.test(tab.name) ? "document" : "code"), select, close);
    }));
  }

  function selectTab(tab, jump = false) {
    if (tab === active && visible && !jump) return;
    if (active) active.scroll = ui.body.scrollTop;
    active = tab;
    show(true);
    paintTabs();
    const path = tab.relative_path.split("/");
    const directory = path.length > 2 ? `… / ${path.at(-2)}` : path.slice(0, -1).join(" / ");
    const crumbs = el("span", "doc-crumb",
      directory ? el("span", "doc-crumb-dir", directory + " /") : null,
      el("span", "doc-crumb-file", tab.name));
    crumbs.title = tab.relative_path;
    ui.status = el("span", "doc-status");
    ui.status.setAttribute("role", "status");
    const refreshButton = setControlLabel(button(icon("refresh"), () => refresh(tab, true),
      "doc-control doc-icon-button"), "重新加载磁盘内容");
    const source = button(null, () => {
      if (tab.composing) return;
      tab.source = !tab.source;
      tab.sourceFromReference = false;
      paintSource();
      mount(tab, false, !tab.source);
    }, "doc-control doc-source-toggle");
    function paintSource() {
      const label = tab.source ? "预览" : (markdownPath.test(tab.name) || svgPath.test(tab.name)) ? "源码" : "编辑源码";
      replace(source, icon("code"), el("span", null, label));
      setControlLabel(source, label);
      source.setAttribute("aria-pressed", String(tab.source));
    }
    source.hidden = tab.editable === false && !svgPath.test(tab.name);
    paintSource();
    const commands = el("div", "doc-open-menu");
    const menu = el("details", "doc-open",
      el("summary", "doc-control doc-open-trigger", icon("external"), "打开", icon("chevron")), commands);
    for (const [mode, label] of [["finder", "在 Finder 中显示"], ["default", "用默认应用打开"]]) {
      commands.append(button(label, async () => {
        menu.open = false;
        try { await request("/v2/files/open", {body: {path: tab.path, mode}, scope: tab.scope}); }
        catch (error) { notice(error.message); }
      }, "doc-control"));
    }
    ui.conflict = el("div", "doc-conflict", el("span", null, "磁盘文件已更新"),
      button("读取磁盘版本", () => {
        if (window.confirm("读取磁盘版本并放弃当前未保存的修改？")) loadDisk(tab, tab.conflict);
      }, "doc-control"),
      button("保留并覆盖", () => {
        tab.sha256 = tab.conflict.sha256;
        tab.conflict = null;
        save(tab);
      }, "doc-control"));
    const quote = setControlLabel(button(icon("attachment"), () => {
      const selected = currentQuote();
      if (!selected || !selected.input.addQuote(selected.text, {source: selected.source})) return;
      lastQuote = null;
      document.getSelection()?.removeAllRanges();
      selected.input.focus({preventScroll: true});
      scheduleQuoteUpdate();
    }, "doc-control doc-icon-button doc-quote"), "引用到对话");
    quote.disabled = true;
    quote.addEventListener("mousedown", event => event.preventDefault());
    ui.quote = quote;
    replace(ui.bar, el("div", "doc-location", crumbs, ui.status),
      el("div", "doc-actions", quote, refreshButton, source, menu));
    replace(ui.warning, ui.conflict);
    mount(tab, false, jump);
    refresh(tab);
  }

  async function open(path, cwd, {scope, lineStart, lineEnd, locateSource = false} = {}) {
    if (!ui) init();
    const serial = ++opening;
    pendingSourceLocation = null;
    function showTarget(tab) {
      if (serial !== opening) return;
      const markdown = markdownPath.test(tab.name);
      const hasLine = Number.isSafeInteger(lineStart) && lineStart > 0;
      const sourceJump = markdown && locateSource && hasLine;
      const showMarkdownPreview = markdown && !sourceJump && tab.source && (locateSource || tab.sourceFromReference);
      if ((sourceJump || showMarkdownPreview) && active?.composing) {
        pendingSourceLocation = {tab: active, resume: () => showTarget(tab)};
        return;
      }
      const codeJump = hasLine && !markdown && !tab.composing;
      if (sourceJump) {
        const existingSource = tab.source && tab === active && visible ? ui.body.querySelector(".doc-source") : null;
        if (!tab.source) tab.sourceFromReference = true;
        Object.assign(tab, {lineStart, lineEnd, source: true});
        if (existingSource) { revealSourceLines(existingSource, lineStart, lineEnd); return; }
      } else if (codeJump) Object.assign(tab, {lineStart, lineEnd, source: false});
      else if (showMarkdownPreview) Object.assign(tab, {source: false, sourceFromReference: false});
      selectTab(tab, sourceJump || codeJump || showMarkdownPreview);
    }
    if (tabs.has(path)) { showTarget(tabs.get(path)); return; }
    try {
      const disk = await read(path, cwd, scope);
      if (disk.kind === "directory") {
        if (serial === opening) {
          await request("/v2/files/open", {body: {path: disk.path, mode: "directory"}, scope});
        }
        return;
      }
      if (serial === opening && markdownPath.test(disk.name)) await loadEditor();
      if (serial !== opening) return;
      if (!tabs.has(disk.path)) tabs.set(disk.path, {...disk, scope, saved: disk.content, source: false});
      showTarget(tabs.get(disk.path));
    } catch (error) { if (serial === opening) notice(error.message); }
  }

  return {open, locateQuote, refreshActive: (path) => {
    if (visible && (!path || path === active?.path)) refresh(active);
  }};
})();

let fileMenuReference;

function fileReferenceView() {
  return direct.active ? direct.view : selected;
}

window.__steepOpenFileReference = (requestId) => {
  const reference = fileMenuReference;
  if (!reference || requestId !== reference.id) return false;
  fileMenuReference = null;
  if (reference.inDirect !== direct.active || reference.view !== fileReferenceView() ||
      !reference.chip.isConnected || !reference.chip.getClientRects().length || !reference.open) return false;
  reference.open();
  return true;
};

function bindFileReference(chip, {path, cwd, scope, lineStart, lineEnd, open}) {
  if (typeof path !== "string" || !path || /^https?:\/\//i.test(path)) return chip;
  chip.dataset.filePath = path;
  if (cwd) chip.dataset.fileCwd = cwd;
  if (scope) chip.dataset.fileScope = scope;
  if (lineStart != null) chip.dataset.fileLineStart = lineStart;
  if (lineEnd != null) chip.dataset.fileLineEnd = lineEnd;
  chip.addEventListener("contextmenu", (event) => {
    const menu = window.webkit?.messageHandlers?.steepFileMenu;
    if (!event.isTrusted || !menu?.postMessage) return;
    const requestId = crypto.randomUUID();
    fileMenuReference = {id: requestId, chip, open, inDirect: direct.active, view: fileReferenceView()};
    try {
      menu.postMessage({requestId, path, cwd: cwd || null, scope: scope || null,
        lineStart: lineStart ?? null, lineEnd: lineEnd ?? null});
      event.preventDefault();
    } catch { fileMenuReference = null; }
  });
  return chip;
}

function docLink(path, cwd, label, location = {}) {
  const name = path.split("/").at(-1);
  const {lineStart, lineEnd} = location;
  const suffix = !lineStart ? "" : lineEnd && lineEnd !== lineStart ?
    ` (lines ${lineStart}-${lineEnd})` : ` (line ${lineStart})`;
  const display = label?.includes(path) && path.includes("/") ? label.replaceAll(path, name) : label || name;
  const lineLabel = /(?:\blines?\s+\d+|第\s*\d+\s*行|:([1-9]\d*)(?:[-:]\d+)?(?=$|[\s)）])|#L\d+)/i;
  const scope = location.scope ?? (direct.active ? direct.view?.grantScope : undefined);
  const open = () => documents.open(path, cwd, {...location, scope});
  const chip = button(el("span", "dsh-file-name", display + (lineLabel.test(display) ? "" : suffix)),
    open, "dsh-file-ref");
  bindFileReference(chip, {path, cwd, scope, lineStart, lineEnd,
    open: () => documents.open(path, cwd, {...location, scope, locateSource: true})});
  const badge = /\.(?:tsx?|jsx?)$/i.exec(name)?.[0].slice(1, 3).toUpperCase();
  const glyph = /\.(?:zip|7z|rar|tar|tar\.gz|tgz)$/i.test(name) ? "folder" :
    /\.(?:xlsx|xls|csv)$/i.test(name) ? "sheet" :
    /\.(?:md|markdown|docx|pptx|pdf|txt)$/i.test(name) ? "document" : "code";
  chip.prepend(badge ? el("span", `dsh-file-badge is-${badge.toLowerCase()}`, badge) :
    icon(glyph));
  const segments = path.split("/").filter(Boolean);
  chip.title = (segments.length > 3 ? `…/${segments.slice(-3).join("/")}` : path) + suffix;
  return chip;
}

function mermaidCard(source, complete) {
  const code = el("pre", null, el("code", null, source));
  const preview = el("div", "mermaid-preview");
  const fallback = el("pre", null, el("code", null, source));
  const toggle = button("查看源码", () => {
    code.hidden = !code.hidden;
    preview.hidden = !code.hidden;
    toggle.textContent = code.hidden ? "查看源码" : "查看图表";
    toggle.setAttribute("aria-expanded", String(!code.hidden));
  }, "diagram-edit");
  code.hidden = complete;
  preview.hidden = !complete;
  toggle.hidden = !complete;
  toggle.setAttribute("aria-expanded", "false");
  if (complete) {
    loadEditor().then((api) => {
      if (preview.isConnected) return api.diagram(preview, source, fallback);
    }).catch(() => preview.replaceChildren(fallback));
  }
  return el("div", "chat-mermaid", el("div", "diagram-actions", toggle,
    messageCopy(source, "复制 Mermaid 源码", "复制源码")), preview, code);
}
