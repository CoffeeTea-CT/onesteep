"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const app = readFileSync(path.join(__dirname, "../ui/app.js"), "utf8").replace(/\nstart\(\);\s*$/, "");
const documents = readFileSync(path.join(__dirname, "../ui/documents.js"), "utf8");

function load() {
  const element = (tagName) => ({
    tagName, children: [], dataset: {}, listeners: {}, isConnected: true, classList: {add() {}, remove() {}, toggle() {}},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    prepend(...children) { this.children.unshift(...children); },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute() {},
    getClientRects() { return [1]; },
  });
  const context = vm.createContext({
    navigator: {userAgent: ""}, document: {getElementById() {}, createElement: element,
      createElementNS: (_namespace, tag) => element(tag)},
    window: {}, URL,
  });
  vm.runInContext(app, context);
  return context;
}

test("飞书侧栏区分真实握手、重连和暂停", () => {
  const context = load();
  const nodes = new Map();
  context.document.getElementById = id => {
    if (!nodes.has(id)) nodes.set(id, {});
    return nodes.get(id);
  };
  for (const [channel, expected] of [
    [{status:"backfill"}, "飞书连接中"], [{status:"reconnecting", last_error:"令牌失效"}, "飞书重连中"],
    [{status:"disabled", enabled:false}, "飞书已暂停"], [{status:"ready", connected:true}, "飞书已连"],
  ]) {
    context.channel = channel;
    vm.runInContext("renderConnection(true, [channel])", context);
    assert.equal(nodes.get("connection-label").textContent, "在线 · " + expected);
    if (channel.last_error) assert.match(nodes.get("sidebar-status").title, /令牌失效/);
  }
});

test("DSH hides the direct header action and task nodes still open the same conversation", async () => {
  const context = load();
  const nodes = new Map();
  context.document.getElementById = id => {
    if (!nodes.has(id)) nodes.set(id, context.document.createElement("div"));
    return nodes.get(id);
  };
  const action = agent => vm.runInContext(
    `renderDirectHeader({thread:{id:"fixture", agent:"${agent}"}, turns:[]});`, context);
  action("codex");
  assert.equal(nodes.get("direct-head").children[1].children[0].tagName, "button");
  action("dsh");
  assert.equal(nodes.get("direct-head").children[1].children.length, 0);

  const calls = [];
  context.recordJump = (...args) => calls.push(args);
  const jump = vm.runInContext(`
    loadDirectThread = async (...args) => { recordJump(...args); return true; };
    originLink({tool:"dsh", session_id:"fixture", session_jump:{can_open_origin:true}});
  `, context);
  await jump.listeners.click({currentTarget:jump});
  assert.deepEqual(calls, [["dsh", "fixture", true]]);
});

test("local path links accept spaces, file URI and all supported line suffixes", () => {
  const context = load();
  for (const [raw, cleanPath, lineStart, lineEnd] of [
    ["</Users/test/Library/Mobile Documents/a (demo).ts:315>", "/Users/test/Library/Mobile Documents/a (demo).ts", 315, null],
    ["file:///tmp/A%20B.go:124:12", "/tmp/A B.go", 124, null],
    ["~/hooks/x.tsx:315-330", "~/hooks/x.tsx", 315, 330],
    ["./test.js#L315", "./test.js", 315, null],
    ["../src/main.rs#L315-L330", "../src/main.rs", 315, 330],
    ["src/Makefile", "src/Makefile", null, null],
  ]) {
    context.raw = raw;
    assert.deepEqual(JSON.parse(vm.runInContext("JSON.stringify(parseLinkTarget(raw))", context)),
      {cleanPath, lineStart, lineEnd});
  }
  for (const raw of ["javascript:alert(1)", "file://remote/some.ts", "file:///a%FF", "#L315"]) {
    context.raw = raw;
    assert.equal(vm.runInContext("parseLinkTarget(raw)", context), null);
  }
});

test("quoted Chinese file paths keep cwd and native context menus for spreadsheets and documents", () => {
  const context = load();
  const payloads = [];
  context.crypto = {randomUUID: () => "fixture-menu"};
  context.window.webkit = {messageHandlers: {steepFileMenu: {
    postMessage: payload => payloads.push(JSON.parse(JSON.stringify(payload))),
  }}};
  vm.runInContext(documents, context);
  const files = ["governance/中文 台账.xlsx", "输出/旧版.xls", "../导出/进度.csv",
    "~/附件.pdf", "文档/计划.docx", "文档/讲稿.pptx", "./图像.png", "归档/数据.json", "项目 资料/Makefile"];
  context.reply = [
    ...files.map(path => `\`${path}\``),
    "[第 3 行](<中文 进度.csv#L3>)",
    "`v0.3.3` `foo.bar` `x / y` `https://example.test/a.xlsx`",
  ].join("\n\n");
  const nodes = vm.runInContext(`
    direct.view = {grantScope:"fixture-scope"};
    markdown(reply, true, "/workspace/会话").children.flatMap(row => row.children).filter(child => child?.tagName);
  `, context);
  assert.deepEqual(nodes.map(node => node.tagName), [...Array(10).fill("button"), ...Array(4).fill("code")]);
  for (const [index, file] of [...files, "中文 进度.csv"].entries()) {
    const button = nodes[index];
    let prevented = false;
    button.listeners.contextmenu({isTrusted:true, preventDefault() { prevented = true; }});
    assert.equal(prevented, true);
    assert.deepEqual(payloads[index], {requestId:"fixture-menu", path:file, cwd:"/workspace/会话",
      scope:"fixture-scope", lineStart:index === 9 ? 3 : null, lineEnd:null});
    const glyph = index < 3 || index === 9 ? "sheet" : index < 6 ? "document" : "code";
    assert.equal(button.children[0].innerHTML, vm.runInContext(`icons.${glyph}`, context));
  }
});

test("automatic file links require paths and explicit Markdown links can use filenames", () => {
  const context = load();
  vm.runInContext(documents, context);
  context.reply = [
    "`SKILL.md` `README.md` `package.json`",
    "SKILL.md README.md package.json",
    "`outputs/report.xlsx` `file:///tmp/guide.pdf`",
    "outputs/report.xlsx、./notes.md、/abs/path/SKILL.md、~/a.pdf",
    "[技能说明](SKILL.md) [构建](Makefile)",
  ].join("\n\n");
  const rows = vm.runInContext('markdown(reply, true, "/workspace").children', context);
  const elements = row => row.children.filter(child => child?.tagName);
  const paths = row => elements(row).map(child => child.dataset.filePath);
  assert.deepEqual(elements(rows[0]).map(child => [child.tagName, child.children[0]]),
    [["code", "SKILL.md"], ["code", "README.md"], ["code", "package.json"]]);
  assert.equal(rows[1].children.join(""), "SKILL.md README.md package.json");
  assert.deepEqual(paths(rows[2]), ["outputs/report.xlsx", "/tmp/guide.pdf"]);
  assert.deepEqual(paths(rows[3]), ["outputs/report.xlsx", "./notes.md", "/abs/path/SKILL.md", "~/a.pdf"]);
  assert.deepEqual(paths(rows[4]), ["SKILL.md", "Makefile"]);
});

test("conversation, path attachment and delayed images open the shared preview and reset zoom", async () => {
  const context = load();
  vm.runInContext(documents, context);
  const nodes = Object.fromEntries(["image-dialog", "image-preview", "image-zoom", "direct-scroll"]
    .map(id => [id, context.document.createElement("div")]));
  const zoomed = new Set();
  const scroller = {scrollTop: 9, scrollLeft: 11};
  const dialog = nodes["image-dialog"];
  const preview = nodes["image-preview"];
  preview.closest = () => scroller;
  preview.removeAttribute = name => delete preview[name];
  dialog.classList = {contains: name => zoomed.has(name), toggle: (name, active) =>
    active ? zoomed.add(name) : zoomed.delete(name)};
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => {
    dialog.open = false;
    context.document.activeElement = nodes["direct-scroll"];
    dialog.listeners.close();
  };
  nodes["direct-scroll"].blur = () => { context.document.activeElement = null; };
  dialog.getBoundingClientRect = nodes["direct-scroll"].getBoundingClientRect =
    () => ({top:20, bottom:100, left:20, right:100});
  context.document.getElementById = id => nodes[id];
  context.document.createElement = new Proxy(context.document.createElement, {
    apply(target, self, args) {
      const node = Reflect.apply(target, self, args);
      return Object.assign(node, {getBoundingClientRect: dialog.getBoundingClientRect,
        focus: () => { context.document.activeElement = node; }});
    },
  });
  context.data = "data:image/png;base64,AQID";
  context.IntersectionObserver = class { observe() {} };
  let attempts = 0;
  context.readMedia = async () => {
    if (++attempts === 1) throw Error("后台首次读取失败");
    return {data: context.data};
  };
  const images = vm.runInContext(`
    bindImagePreview();
    direct.view = {};
    requestDirectMedia = readMedia;
    [directImage(data), directImage(data, "/workspace/中文.png", "scope", direct.view),
      directImage("/v2/direct/media/fixture", null, "scope", direct.view, {})];
  `, context);
  for (const image of images) {
    image.loadDirectMedia?.();
    await image.listeners.click();
    assert.equal(preview.src, context.data);
    assert.equal(dialog.open, true);
    nodes["image-zoom"].listeners.click();
    assert.equal(zoomed.has("is-actual-size"), true);
    dialog.listeners.click({target:dialog, clientX:50, clientY:50});
    assert.equal(dialog.open, true);
    dialog.listeners.click({target:dialog, clientX:1, clientY:1});
    assert.equal(dialog.open, false);
    assert.equal(context.document.activeElement, image);
    assert.equal(preview.src, undefined);
    assert.equal(zoomed.size, 0);
    assert.deepEqual(scroller, {scrollTop:0, scrollLeft:0});
  }
  vm.runInContext("showImagePreview(data)", context);
  dialog.close();
  assert.equal(context.document.activeElement, null);
  assert.equal(attempts, 2);
});

test("bottom following survives composer resize and stops when the reader scrolls up", () => {
  const context = load();
  const scroll = context.document.createElement("div");
  Object.assign(scroll, {scrollHeight:1000, clientHeight:500});
  let top = 100;
  Object.defineProperty(scroll, "scrollTop", {
    get() { return top; },
    set(value) { top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)); },
  });
  context.document.getElementById = id => id === "direct-scroll" ? scroll : {contains: () => false};
  const frames = [];
  let updates = 0;
  let resize;
  context.ResizeObserver = class {
    constructor(callback) { resize = callback; }
    observe() {}
  };
  context.window.getSelection = () => ({isCollapsed: true});
  context.window.requestAnimationFrame = callback => frames.push(callback);
  context.window.directReading = {isFinding: () => false, updateLatest: () => updates++};
  vm.runInContext("direct.view = {}; bindDirectScroll(); direct.followBottom = false; followDirectBottom(direct.view)", context);
  assert.equal(top, 500);
  assert.equal(updates, 1);
  scroll.listeners.scroll();
  scroll.clientHeight = 580;
  scroll.scrollTop = top;
  scroll.listeners.scroll();
  resize();
  frames.shift()();
  assert.equal(top, 420);
  assert.equal(vm.runInContext("direct.followBottom", context), true);
  scroll.listeners.wheel({deltaY:-50});
  scroll.scrollTop = 270;
  scroll.listeners.scroll();
  resize();
  assert.equal(top, 270);
  assert.equal(vm.runInContext("direct.followBottom", context), false);
});

test("改名后旧 steep 会话链接仍用原 Agent 和 ID 打开，保留无效链接为文本", () => {
  const context = load();
  const opened = [];
  context.opened = opened;
  const id = "11111111-1111-4111-8111-111111111111";
  context.url = "steep://chat/codex/" + id;
  vm.runInContext(`
    loadDirectThread = (agent, id) => opened.push([agent, id]);
    const rendered = userMessageBody("参考 " + url, "message");
    rendered.children.find(node => node.tagName === "a").listeners.click({preventDefault() {}});
  `, context);
  assert.deepEqual(JSON.parse(JSON.stringify(opened)), [["codex",id]]);
  assert.equal(vm.runInContext('parseLinkTarget(url + "?cmd=run")',context), null);
});

test("流式回复先显示文件名，地址到齐后再打开行号链接", () => {
  const context = load();
  vm.runInContext(documents, context);
  const render = (source, streaming = true) => {
    context.source = source;
    context.streaming = streaming;
    return vm.runInContext('markdown(source, true, "/workspace", {streaming}).children[0].children', context);
  };
  const prefix = "查看 [样式](<";
  for (const target of ["", "/workspace/应用", "/workspace/应用 (副本)/ui/style.css:938>"]) {
    const row = render(prefix + target);
    assert.equal(row.filter(value => typeof value === "string").join(""), "查看 样式");
    assert.equal(row.some(value => value?.tagName === "button"), false);
  }
  const link = render(prefix + "/workspace/应用 (副本)/ui/style.css:938>)").find(value => value?.tagName === "button");
  assert.equal(link.dataset.filePath, "/workspace/应用 (副本)/ui/style.css");
  assert.equal(link.dataset.fileLineStart, 938);
  const rest = render("[已有](ui/app.js) · [下一处](<ui/style.css:9");
  assert.equal(rest.filter(value => value?.tagName === "button").length, 1);
  assert.equal(rest.filter(value => typeof value === "string").join(""), " · 下一处");
  const stopped = render("查看 [样式](未完成", false);
  assert.equal(stopped.filter(value => typeof value === "string").join(""), "查看 [样式](未完成");
  const protectedCode = render("代码 `[样式](例子`").find(value => value?.tagName === "code");
  assert.equal(protectedCode.children[0], "[样式](例子");
});

test("inline formatting renders code and links recursively and groups quoted paragraphs", () => {
  const context = load();
  context.reply = [
    "**调拨单 `TF261127000155` [前端](</tmp/A (demo).ts:315>)**",
    "*`x*y` [参考](https://example.com/help)*",
    "> 第一段",
    "> ",
    "> 第二段",
  ].join("\n");
  const prose = vm.runInContext(`
    function docLink(path, cwd, label, {lineStart}) {
      return {tagName: "file", path, label, lineStart};
    }
    function currentChildren(node) {
      return node.children.filter((child) => child !== "");
    }
    currentChildren(markdown(reply, true, "workspace"));
  `, context);
  const [strong] = prose[0].children.filter(Boolean);
  assert.equal(strong.tagName, "strong");
  assert.equal(strong.children.find((child) => child?.tagName === "code").children[0], "TF261127000155");
  assert.equal(strong.children.find((child) => child?.tagName === "file").lineStart, 315);
  const [em] = prose[1].children.filter(Boolean);
  assert.equal(em.tagName, "em");
  const anchor = em.children.find((child) => child?.tagName === "a");
  assert.equal(anchor.href, "https://example.com/help");
  assert.equal(anchor.target, "_blank");
  assert.equal(anchor.rel, "noopener noreferrer");
  assert.equal(prose[2].tagName, "blockquote");
  assert.equal(prose[2].children.length, 2);
  assert.ok(prose[2].children.every((child) => child.tagName === "p"));
  assert.equal(vm.runInContext("formatTurnDuration(191978) + ' | ' + formatTurnDuration(12400)", context),
    "3m 12s | 12.4s");
});

test("历史附件只显示名字，不能从日志建立本地打开动作", () => {
  const context = load();
  for (const kind of ["file", "dir"]) {
    context.kind = kind;
    const chip = vm.runInContext('directAttachmentLabel({kind, name:"历史附件.md"}, "fixture")', context);
    assert.equal(chip.tagName, "span");
    assert.equal(chip.children.at(-1), "历史附件.md");
    assert.match(chip.title, /仅显示名称/);
    assert.equal(chip.dataset.filePath, undefined);
    assert.deepEqual(Object.keys(chip.listeners), []);
  }
});

test("user messages link web addresses and preserve typed code and local paths", () => {
  const context = load();
  context.message = [
    "（https://example.test/a）和(https://example.test/b)。",
    '[说明](https://example.test/wiki/Foo_(bar) "参考")',
    "`https://example.test/example` [文件](docs/local.md)",
    "~~~text", "https://example.test/fenced", "~~~",
  ].join("\n");
  const anchors = vm.runInContext('userMessageBody(message, "pre-line").children', context)
    .filter(child => child?.tagName === "a");
  assert.deepEqual(Array.from(anchors, anchor => anchor.href), [
    "https://example.test/a", "https://example.test/b", "https://example.test/wiki/Foo_(bar)",
  ]);
});

test("飞书文档后的中文括注保留在正文，其他网址与明确指定的目标不截断", () => {
  const context = load();
  const wiki = "https://demo.feishu.cn/wiki/AbC123";
  const doc = "https://demo.larksuite.com/docx/XYZ456";
  context.message = "对照" + wiki + "（参考附件），见" + doc + "（补充说明）。";
  for (const expression of ['userMessageBody(message, "pre-line")', 'markdown(message, true, "/workspace").children[0]']) {
    const nodes = vm.runInContext(expression, context).children;
    const anchors = nodes.filter(node => node?.tagName === "a");
    assert.deepEqual(Array.from(anchors, node => node.href), [wiki, doc]);
    assert.equal(Array.from(nodes, node => typeof node === "string" ? node : node.children.join("")).join(""), context.message);
  }
  for (const raw of ["https://example.test/wiki/ABC（原文）", wiki + "?name=文件（副本）", wiki + "/章节（下）",
                     "https://demo.feishu.cn.example.test/wiki/ABC（原文）", wiki + "(part)"]) {
    context.raw = raw;
    assert.equal(vm.runInContext("plainWebLink(raw).href", context), new URL(raw).href);
  }
  context.markdownLink = "[原文](" + wiki + "（原文）)";
  const explicit = vm.runInContext('userMessageBody(markdownLink, "pre-line").children', context).find(node => node?.tagName === "a");
  assert.equal(explicit.href, new URL(wiki + "（原文）").href);
});

test("message web links preserve punctuation, code and local document targets", () => {
  const context = load();
  vm.runInContext(documents, context);
  context.reply = [
    "全角括号（https://example.test/inside）后文。",
    "半角括号 (https://example.test/path(foo))，尾句。",
    "裸链接 https://example.test/search?q=one&lang=zh.；继续。",
    "Markdown [网页](https://example.test/guide?q=one&lang=zh)，继续。",
    "尖括号 Markdown [带括号](<https://example.test/path(a)>).",
    "代码 `https://example.test/inline`。",
    "~~~text\nhttps://example.test/fenced\n~~~",
    "本地 [说明](docs/readme.md#L12)",
  ].join("\n");
  const rows = vm.runInContext(`
    direct.view = {grantScope:"fixture-scope"};
    markdown(reply, true, "/workspace").children;
  `, context);
  const find = (node, tagName, result = []) => {
    if (node?.tagName === tagName) result.push(node);
    for (const child of node?.children || []) find(child, tagName, result);
    return result;
  };
  const text = node => (node?.children || []).map(child => typeof child === "string" ? child : text(child)).join("");
  const links = rows.flatMap(row => find(row, "a"));
  assert.deepEqual(links.map(anchor => ({text:text(anchor), href:anchor.href, target:anchor.target, rel:anchor.rel})), [
    {text:"https://example.test/inside", href:"https://example.test/inside", target:"_blank", rel:"noopener noreferrer"},
    {text:"https://example.test/path(foo)", href:"https://example.test/path(foo)", target:"_blank", rel:"noopener noreferrer"},
    {text:"https://example.test/search?q=one&lang=zh", href:"https://example.test/search?q=one&lang=zh", target:"_blank", rel:"noopener noreferrer"},
    {text:"网页", href:"https://example.test/guide?q=one&lang=zh", target:"_blank", rel:"noopener noreferrer"},
    {text:"带括号", href:"https://example.test/path(a)", target:"_blank", rel:"noopener noreferrer"},
  ]);
  assert.equal(find(rows[5], "code").length, 1);
  assert.equal(find(rows[6], "a").length, 0);
  assert.equal(find(rows[6], "code")[0].children[0], "https://example.test/fenced");
  const local = find(rows[7], "button")[0];
  assert.equal(local.dataset.filePath, "docs/readme.md");
  assert.equal(local.dataset.fileCwd, "/workspace");
  assert.equal(local.dataset.fileScope, "fixture-scope");
  assert.equal(local.dataset.fileLineStart, 12);
});

test("file links keep source paths, scope and line ranges for the native context menu", () => {
  const context = load();
  vm.runInContext(documents, context);
  context.reply = [
    "[源文件](<src/Foo (example).ts#L12-L19>)",
    "[根目录文档](governance/architecture.md)",
    "[外部参考](https://example.com/tmp/ref.md)",
    "https://example.com/tmp/bare.md",
  ].join("\n\n");
  const [relative, root, web] = vm.runInContext(`
    direct.view = {grantScope:"fixture-scope"};
    globalThis.opened = [];
    documents.open = (...fields) => opened.push(fields);
    markdown(reply, true, "/workspace").children.flatMap(row => row.children).filter(child => child?.tagName);
  `, context);
  assert.deepEqual(relative.dataset, {filePath:"src/Foo (example).ts", fileCwd:"/workspace", fileScope:"fixture-scope",
    fileLineStart:12, fileLineEnd:19});
  assert.deepEqual(root.dataset, {filePath:"governance/architecture.md", fileCwd:"/workspace", fileScope:"fixture-scope"});
  assert.equal(web.tagName, "a");
  assert.equal(web.listeners.contextmenu, undefined);
  assert.equal(vm.runInContext('markdown("https://example.com/tmp/bare.md").children[0].children.some(child => child?.tagName === "button")', context), false);

  const payloads = [];
  let prevented = 0;
  let sequence = 0;
  context.crypto = {randomUUID: () => `file-menu-${++sequence}`};
  const event = (trusted) => ({isTrusted:trusted, preventDefault() { prevented++; }});
  relative.listeners.contextmenu(event(true));
  context.window.webkit = {messageHandlers:{steepFileMenu:{postMessage: (payload) => payloads.push(payload)}}};
  relative.listeners.contextmenu(event(false));
  assert.equal(prevented, 0);
  assert.deepEqual(payloads, []);
  relative.listeners.contextmenu(event(true));
  root.listeners.contextmenu(event(true));
  assert.equal(prevented, 2);
  const data = (value) => JSON.parse(JSON.stringify(value));
  assert.deepEqual(data(payloads), [
    {requestId:"file-menu-1", path:"src/Foo (example).ts", cwd:"/workspace", scope:"fixture-scope", lineStart:12, lineEnd:19},
    {requestId:"file-menu-2", path:"governance/architecture.md", cwd:"/workspace", scope:"fixture-scope", lineStart:null, lineEnd:null},
  ]);
  assert.equal(context.window.__steepOpenFileReference("file-menu-1"), false);
  vm.runInContext("direct.view = {grantScope:'other'}", context);
  assert.equal(context.window.__steepOpenFileReference("file-menu-2"), false);
  relative.listeners.contextmenu(event(true));
  relative.isConnected = false;
  assert.equal(context.window.__steepOpenFileReference("file-menu-3"), false);
  relative.isConnected = true;
  assert.equal(context.opened.length, 0);
  relative.listeners.click();
  relative.listeners.contextmenu(event(true));
  assert.equal(context.window.__steepOpenFileReference("file-menu-4"), true);
  assert.equal(context.window.__steepOpenFileReference("file-menu-4"), false);
  const opened = ["src/Foo (example).ts", "/workspace",
    {cleanPath:"src/Foo (example).ts", lineStart:12, lineEnd:19, scope:"fixture-scope"}];
  assert.deepEqual(data(context.opened), [opened, [...opened.slice(0, 2), {...opened[2], locateSource:true}]]);
});

test("path-backed attachments share the file menu and retain their original click behavior", () => {
  const context = load();
  vm.runInContext(documents, context);
  let count = 0;
  context.crypto = {randomUUID: () => `attachment-${++count}`};
  const requests = [];
  context.window.webkit = {messageHandlers:{steepFileMenu:{postMessage: (payload) => requests.push(payload)}}};
  const [directory, archive, source, image, clipboard] = vm.runInContext(`
    globalThis.openedAttachment = null;
    documents.open = (...args) => openedAttachment = args;
    const scope = "fixture-scope";
    [directAttachmentLabel({path:"/repo/exports",name:"exports",kind:"dir"},scope),
      directAttachmentLabel({path:"/repo/exports.zip",name:"exports.zip",kind:"file"},scope),
      directAttachmentLabel({path:"/repo/main.ts",name:"main.ts",kind:"file"},scope),
      directImage("data:image/png;base64,AAAA","/repo/screenshot.png",scope),
      directImage("data:image/png;base64,AAAA")];
  `, context);
  for (const label of [directory, archive, source]) {
    assert.equal(label.tagName, "span");
    assert.equal(label.listeners.click, undefined);
  }
  assert.equal(typeof image.listeners.click, "function");
  assert.equal(typeof clipboard.listeners.click, "function");
  assert.equal(clipboard.listeners.contextmenu, undefined);
  for (const node of [directory, archive, image, source]) {
    let prevented = false;
    node.listeners.contextmenu({isTrusted:true, preventDefault() { prevented = true; }});
    assert.equal(prevented, true);
    assert.equal(requests.at(-1).path, node.dataset.filePath);
    assert.equal(requests.at(-1).scope, "fixture-scope");
  }
  assert.deepEqual(requests.map(({path}) => path), ["/repo/exports", "/repo/exports.zip", "/repo/screenshot.png", "/repo/main.ts"]);
  assert.equal(context.window.__steepOpenFileReference(requests.at(-1).requestId), true);
  assert.deepEqual(JSON.parse(JSON.stringify(context.openedAttachment)), ["/repo/main.ts", null, {scope:"fixture-scope"}]);
});

test("sidebar resize clamps, persists on release, restores and resets", () => {
  const context = load();
  const values = new Map([["runner-sidebar-width", "275"]]);
  const classes = new Set();
  const vars = new Map();
  const events = {};
  const attrs = new Map();
  Object.assign(context, {
    storage: {getItem: values.get.bind(values), setItem: values.set.bind(values)},
    shell: {style: {setProperty: vars.set.bind(vars)}, classList: classes},
    handle: {
      setPointerCapture: (id) => assert.equal(id, 1),
      setAttribute: attrs.set.bind(attrs),
      addEventListener: (event, handler) => { events[event] = handler; },
    },
  });
  classes.remove = classes.delete;
  const bind = () => vm.runInContext("bindSidebarResize(shell, handle, storage)", context);
  bind();
  assert.equal(vars.get("--sidebar-expanded-width"), "275px");
  events.pointerdown({button: 0, pointerId: 1, clientX: 275});
  events.pointermove({pointerId: 1, clientX: 500});
  assert.equal(vars.get("--sidebar-expanded-width"), "420px");
  assert.equal(values.get("runner-sidebar-width"), "275");
  events.lostpointercapture({pointerId: 1});
  assert.equal(values.get("runner-sidebar-width"), "420");
  bind();
  assert.equal(attrs.get("aria-valuenow"), "420");
  events.dblclick();
  assert.equal(vars.get("--sidebar-expanded-width"), "248px");
  assert.equal(values.get("runner-sidebar-width"), "248");
  events.keydown({key: "Home", preventDefault() {}});
  assert.equal(values.get("runner-sidebar-width"), "190");
});
