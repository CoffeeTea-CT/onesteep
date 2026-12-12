import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const markup = readFileSync(new URL("../ui/index.html", import.meta.url), "utf8");
const collaborationSource = readFileSync(new URL("../ui/workspace-collaboration.js", import.meta.url), "utf8");
const workflowsSource = readFileSync(new URL("../ui/role-workflows.js", import.meta.url), "utf8");
const feishuSource = readFileSync(new URL("../ui/feishu-settings.js", import.meta.url), "utf8");
const asideSource = readFileSync(new URL("../ui/direct-aside.js", import.meta.url), "utf8");
const reviewSource = readFileSync(new URL("../ui/turn-review.js", import.meta.url), "utf8");
const source = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8").replace(/\nstart\(\);\s*$/, "");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.style = {setProperty() {}};
    this.attributes = new Map();
    this.handlers = new Map();
    const classes = new Set();
    this.classList = {
      add: (...values) => values.forEach((value) => classes.add(value)),
      contains: (value) => classes.has(value),
      toggle: (value, enabled) => enabled ? classes.add(value) : classes.delete(value)
    };
  }
  set value(value) { this.selectedValue = String(value); }
  get value() {
    return this.selectedValue ?? (this.tag === "select" ? this.children[0]?.value || "" : "");
  }
  set textContent(text) { this.children = [text]; }
  get textContent() { return this.children.map((child) => child instanceof Element ? child.textContent : child).join(""); }
  append(...children) {
    this.children.push(...children);
    for (const child of children) if (child instanceof Element) child.parent = this;
  }
  prepend(...children) { this.children.unshift(...children); }
  get childElementCount() { return this.children.filter(child => child instanceof Element).length; }
  getBoundingClientRect() { return {top: 500, left: 8, right: 608, width: 600}; }
  contains(node) {
    return this === node || this.children.some((child) => child instanceof Element && child.contains(node));
  }
  replaceChildren(...children) { this.children = []; this.append(...children); this.selectedValue = undefined; }
  setAttribute(key, value) { this.attributes.set(key, value); }
  toggleAttribute(key, enabled) { if (enabled) this.setAttribute(key, ""); else this.removeAttribute(key); }
  removeAttribute(key) { this.attributes.delete(key); }
  getAttribute(key) { return this.attributes.get(key); }
  addEventListener(name, handler) { this.handlers.set(name, [...(this.handlers.get(name) || []), handler]); }
  fire(name) { return this.dispatchEvent({type: name, preventDefault() {}}); }
  dispatchEvent(event) { return this.handlers.get(event.type)?.map(handler => handler(event)).at(-1); }
  click() { return this.fire("click"); }
  focus() {}
  scrollIntoView() {}
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  setRangeText(value, start, end) {
    this.value = this.value.slice(0, start) + value + this.value.slice(end);
    this.selectionStart = this.selectionEnd = start + value.length;
  }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire("close"); }
  querySelectorAll(selector) {
    return this.children.flatMap((child) => child instanceof Element ?
      [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)] : []);
  }
  matches(selector) {
    if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
    if (selector.startsWith("[value=")) return this.value === selector.slice(8, -2);
    const data = /^\[data-([\w-]+)\]$/.exec(selector);
    if (data) return Object.hasOwn(this.dataset, data[1].replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()));
    return this.tag === selector;
  }
  closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

function fixture() {
  const codex = {agent: "codex", model: "gpt-6.2-sol", effort: "medium", fast_mode: true};
  const luna = {...codex, model: "gpt-6-luna", effort: "max"};
  const claude = {agent: "claude_code", model: "test-gateway/deepseek-v4-pro[1m]", effort: "high", fast_mode: false};
  const dsh = {agent: "dsh", model: "follow_client", effort: null, fast_mode: false};
  const workspaces = Object.fromEntries(["pm", "creative", "other"].map((space) => [space, {
    default_owner: claude,
    owners: {
      antigravity: {execution: codex, ...(space === "pm" ? {peer: codex} : {})},
      codex: {execution: luna, ...(space === "pm" ? {peer: claude} : {})},
      claude_code: {execution: luna, ...(space === "pm" ? {peer: codex} : {})},
      dsh: {execution: dsh, ...(space === "pm" ? {peer: codex} : {})}
    }
  }]));
  const record = (role) => ({id: role.model, efforts: role.effort ? [role.effort] : [], default_effort: role.effort});
  return {
    collaboration_matrix: {schema: 1, workspaces}, matrix_revision: "fixture-revision",
    matrix_path: ".agent/profile/collaboration-matrix.json",
    workspaces: [["pm", "Primary-Project"], ["creative", "Creative-Project"], ["other", "Secondary-Project"],
      ["core", "Demo-Workspace"]].map(([id, name]) => ({id, name, path: "/fixture/" + name, legacy: true})),
    routing: {accounts: {work: "pm", personal: "creative"}, cross_account: {allow_auto_route: true},
      workspaces: {core: {default_workflow: ".agent/automation/workflows/default.yaml"}}},
    workflows: Object.fromEntries(Object.keys(workspaces).map((space) => [space, {definition: {}}])),
    default_owners: {pm: "claude_code", core: "codex"}, health: {channels: [], codex: {}, claude_code: {},
      antigravity: {}, launch_agent: {}},
    models: {
      codex: {models: [record(codex), record(luna)], default_model: codex.model, fast_mode: true},
      claude_code: {models: [record(claude)], default_model: claude.model, fast_mode: false},
      dsh: {models: [record(dsh)], default_model: dsh.model, available: true, fast_mode: false}
    }
  };
}

function fixtureLibrary() {
  const settings = {version:1, default_owner:null, default_roles:{}, owners:{},
    partner_roles: {peer:{name:"方案搭档",kind:"peer"}, execution:{name:"执行搭档",kind:"execution"}},
    role_defaults: {peer:{agent:"codex", model:"gpt-6.2-sol", effort:"medium", fast_mode:true}}};
  return {revision:"fixture-revision", settings};
}

function load(includeFeishu = false, native = false) {
  const elements = new Map();
  const make = (tag) => {
    const control = new Element(tag);
    if (includeFeishu) control.focus = () => { context.document.activeElement = control; };
    return control;
  };
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, make("div"));
    return elements.get(id);
  };
  const context = vm.createContext({navigator: {userAgent: native ? "SteepNative" : ""}, window: {}, URL, crypto,
    document: {getElementById: get, createElement: make,
      createElementNS: (_namespace, tag) => make(tag)},
    settings: fixture(), AbortController, setTimeout, clearTimeout, URLSearchParams, initialSettings: fixtureLibrary(), digest: (value) => JSON.parse(JSON.stringify(value))});
  vm.runInContext(collaborationSource, context);
  vm.runInContext(workflowsSource, context);
  if (includeFeishu) vm.runInContext(feishuSource, context);
  vm.runInContext(source, context);
  return {context, get};
}

test("打开角色直接读取模型和角色，切到工具页才检查本机客户端", async () => {
  const {context, get} = load();
  const calls = [];
  const payloads = {"/api/v2/models": {}, "/api/v2/workspaces": {workspaces: []},
    "/api/v2/roles": fixtureLibrary(), "/api/v2/health": fixture().health};
  context.fetch = async (url) => {
    calls.push(url);
    if (!(url in payloads)) throw new Error(url);
    return {ok: true, json: async () => payloads[url]};
  };
  await vm.runInContext("loadSettings()", context);
  assert.deepEqual(calls.sort(), ["/api/v2/models", "/api/v2/roles", "/api/v2/workspaces"]);
  const tab = get("settings-body").querySelector(".settings-nav").children[2];
  tab.click();
  tab.click();
  await new Promise(setImmediate);
  assert.equal(calls.filter((url) => url === "/api/v2/health").length, 1);
  assert.match(get("settings-body").textContent, /DeepSeek Harness/);
});

test("设置弹窗使用五个页签，首次切到存储管理便加载数据", async () => {
  assert.match(markup, /<dialog id="settings-dialog" class="task-dialog settings-modal"/);
  for (const id of ["record-dialog", "runtime-dialog"]) {
    assert.ok(markup.includes(`<dialog id="${id}" class="task-dialog drawer"`));
  }

  const {context, get} = load();
  const calls = [];
  context.fetch = async (url) => {
    calls.push(url);
    return {ok: true, json: async () => url === "/api/v2/roles" ? fixtureLibrary() : {program_bytes: 1024, candidates: []}};
  };
  vm.runInContext("renderSettings(settings)", context);
  const root = get("settings-body");
  const nav = root.querySelector(".settings-nav");
  const panels = root.querySelector(".settings-pane").children;
  assert.equal(nav.getAttribute("role"), "tablist");
  assert.deepEqual(nav.children.map((tab) => tab.textContent),
    ["角色", "通讯通道", "工具与后台服务", "存储管理", "同步目录"]);
  assert.equal(panels.length, 5);
  assert.deepEqual(panels.map((panel) => panel.hidden), [false, true, true, true, true]);
  for (const [index, key] of ["roles", "routing", "health", "storage", "sync-directory"].entries()) {
    const tab = nav.children[index];
    assert.equal(tab.id, `settings-tab-${key}`);
    assert.equal(tab.getAttribute("role"), "tab");
    assert.equal(tab.getAttribute("aria-controls"), panels[index].id);
    assert.equal(panels[index].getAttribute("aria-labelledby"), tab.id);
    assert.equal(panels[index].getAttribute("role"), "tabpanel");
    assert.equal(tab.querySelector("svg").getAttribute("aria-hidden"), "true");
    tab.click();
    assert.deepEqual(nav.children.map((item) => item.getAttribute("aria-selected")),
      nav.children.map((item) => String(item === tab)));
    assert.deepEqual(panels.map((panel) => panel.hidden), panels.map((_, j) => index !== j));
    assert.equal(calls.length, index < 3 ? 1 : index - 1);
  }
  await new Promise(setImmediate);
  assert.match(panels[3].textContent, /程序与回滚备份1 KB/);
  assert.equal(panels[3].querySelector("details"), undefined);
  nav.children[0].click();
  nav.children[3].click();
  assert.deepEqual(calls, ["/api/v2/roles", "/api/storage", "/api/v2/sync-directory"]);
});

test("Antigravity 本轮结束保留在全部任务，等待、续办、子节点与结案状态各自独立", () => {
  const {context, get} = load();
  vm.runInContext(`
    const seed = {owner:"antigravity", entry_type:"antigravity_manual", status:"running", nodes:[], questions:[],
      messages:[], materials:[], chat_replies:[], outbox:[], events:[], actions:[]};
    const main = {id:"owner",seq:1,node_key:"work",role:"owner",tool:"antigravity",status:"idle",title:"DemoProject 核对"};
    const child = {id:"child",seq:2,node_key:"delegate.read",parent_node_id:"owner",tool:"codex",status:"running",title:"核对字段"};
    const stopped = {...seed, id:"stop", title:"DemoProject 验收清单", turn_ended:true, nodes:[main],
      status_detail:"本轮已结束，可继续追问"};
    const restarted = {...seed,id:"again",turn_ended:false,nodes:[{...main,status:"running"}]};
    const childActive = {...seed,id:"child",turn_ended:false,nodes:[main,child]};
    const waiting = {...seed,id:"waiting",title:"确认目录归属",turn_ended:false,status:"waiting_user",needs_user:true,
      needs_user_summary:"请确定使用哪个目录",nodes:[main],questions:[{node_id:"owner",status:"pending"}]};
    const completed = {...seed,id:"done",turn_ended:false,status:"completed",status_label:"已完成",nodes:[{...main,status:"succeeded"}]};
    const delivered = {...seed,id:"delivered",turn_ended:false,status:"delivered",entry_type:"feishu",
      delivery_receipt_json:JSON.stringify({channel:"feishu",message_id:"om_fixture"}),nodes:[{...main,status:"succeeded"}]};
    const cases = [stopped,restarted,childActive,waiting,completed,delivered];
    globalThis.taskCaseResults = digest(cases.map(task => ({
      status:taskStatus(task), filters:["all","active","needs","done"].filter(name=>matchesFilter(task,name)),
      nodeLabels:nodeSection(task).querySelectorAll(".status-tag").map(node=>node.textContent),
      runningBanner:Boolean(chatBody(task).querySelector("details")),
    })));
    tasks = [stopped,restarted,childActive,completed,delivered];
    renderAttention();
  `, context);
  const [stopped, restarted, child, waiting, completed, delivered] = context.taskCaseResults;
  assert.deepEqual(stopped, {status:["本轮已结束","paused"],filters:["all"],nodeLabels:["本轮已结束"],runningBanner:false});
  assert.deepEqual(restarted, {status:["处理中","running"],filters:["all","active"],nodeLabels:["进行中"],runningBanner:true});
  assert.deepEqual(child, {status:["处理中","running"],filters:["all","active"],nodeLabels:["本轮已结束","进行中"],runningBanner:true});
  assert.deepEqual(waiting, {status:["等你决定","waiting"],filters:["all","active","needs"],nodeLabels:["等你决定"],runningBanner:false});
  assert.deepEqual(completed, {status:["已完成","completed"],filters:["all","done"],nodeLabels:["已完成"],runningBanner:false});
  assert.deepEqual(delivered, {status:["结果已送达","completed"],filters:["all","done"],nodeLabels:["已完成"],runningBanner:false});
  assert.match(get("attention-items").textContent, /进行中 2 项/);
});

test("通讯通道配对、固定工作区和登记后焦点保持", async () => {
  const {context, get} = load(true);
  vm.runInContext(`
    globalThis.feishuCalls = [];
    globalThis.feed = [{id:"team",name:"团队助手",workspace:"pm",managed:true,removable:true,
      app_secret:"should-never-render",bot_name:"工作机器人",connected:true,enabled:true,status:"connected",chat_id:"oc_fixture"},
      {id:"orphan",name:"孤立通道",workspace:"ws-removed",enabled:true,connected:false,status:"workspace_unavailable"},
      {id:"unmapped",name:"无工作区通道",workspace:null,managed:true,enabled:true,status:"workspace_unavailable"}];
    globalThis.startFail = true;
    globalThis.pairStatus = "waiting";
    globalThis.pairCount = 0;
    globalThis.clipboard = [];
    writeClipboard = async (value) => { clipboard.push(value); return true; };
    const timeouts = new Map();
    let nextTimer = 0;
    setTimeout = (run) => { timeouts.set(++nextTimer, run); return nextTimer; };
    clearTimeout = (id) => timeouts.delete(id);
    globalThis.pairTick = async () => {
      const [id, run] = timeouts.entries().next().value;
      timeouts.delete(id);
      await run();
    };
    request = async (path, options) => {
      if (path !== "/v2/feishu/channels") throw new Error("unexpected request " + path);
      const body = options?.body;
      feishuCalls.push(body ? digest(body) : "GET");
      if (body?.action === "pair_start") {
        if (startFail) throw new Error("机器人暂时无法连接");
        return {status:"waiting", pairing_id:"pairing-" + ++pairCount, code:"CT-0123456789ABCDEF",
          expires_at:new Date(Date.now() + 60_000).toISOString(), bot_name:"测试机器人"};
      }
      if (body?.action === "pair_status") return {status:pairStatus};
      if (body?.action === "pair_cancel") return {status:"expired"};
      if (body?.action === "save" && !body.id) feed.push({id:"new",name:body.name,workspace:body.workspace,enabled:true,status:"connected"});
      if (body?.action === "save" && body.id) {
        const row = feed.find(item=>item.id===body.id);
        row.name = body.name;
        if ("workspace" in body) row.workspace = body.workspace;
      }
      if (body?.action === "pause" || body?.action === "resume") {
        const row=feed.find(item=>item.id===body.id);
        Object.assign(row,{enabled:body.action==="resume",connected:body.action==="resume",status:body.action==="pause"?"paused":"connected"});
      }
      if (body?.action === "remove") feed=feed.filter(row=>row.id!==body.id);
      return {channels:digest(feed),available:true};
    };
    renderSettings(settings);
  `, context);
  const root = get("settings-body");
  const tab = root.querySelector(".settings-nav").children[1];
  assert.deepEqual(Array.from(context.feishuCalls), []);
  tab.click();
  await new Promise(setImmediate);
  const panel = root.querySelector(".feishu-channels");
  const dialog = panel.querySelector("dialog");
  const click = (label, host = panel) => host.querySelectorAll("button").find((item) => item.textContent === label).click();
  const row = (id) => panel.querySelectorAll(".feishu-channel-row").find((item)=>item.getAttribute("data-feishu-channel")===id);
  const field = (name) => dialog.querySelectorAll("input").find((item) => item.name === name);
  const submit = () => dialog.querySelector("form").fire("submit");
  const focused = () => context.document.activeElement?.getAttribute("data-feishu-focus");
  const focusReturn = () => context.document.activeElement?.getAttribute("data-feishu-focus-return");
  const mouse = (label) => dialog.querySelectorAll("button").find((item) => item.textContent === label || item.getAttribute("aria-label") === label)
    .dispatchEvent({type:"click",isTrusted:true,pointerType:"mouse",detail:1});
  assert.deepEqual(Array.from(context.feishuCalls), ["GET"]);
  assert.match(panel.querySelector(".feishu-channel-route").textContent, /绑定工作区Primary-Project/);
  assert.match(row("orphan").textContent, /绑定工作区已解绑/);
  assert.match(row("unmapped").textContent, /待绑定工作区/);
  assert.equal(panel.querySelector(".feishu-legacy-routing"), undefined);
  assert.doesNotMatch(panel.textContent, /工作账号|个人账号|本人飞书机器人|should-never-render|单聊|群聊|oc_fixture|已迁移规则|默认工作区/);
  assert.notEqual(root.querySelector(".settings-pane").children[1].tabIndex, 0);
  assert.match(panel.querySelector(".feishu-channel-meta").textContent, /回复位置原对话/);
  click("修改");
  assert.equal(context.document.activeElement, field("name"));
  assert.equal(field("app_secret"), undefined);
  assert.equal(dialog.querySelector("select").value, "pm");
  assert.deepEqual(dialog.querySelector("select").children.filter((item) => !item.disabled).map((item) => item.value),
    ["pm", "creative", "other", "core"]);
  mouse("取消");
  assert.equal(focused(), "edit:team");
  assert.equal(focusReturn(), "pointer");
  panel.dispatchEvent({type:"keydown",isTrusted:true,key:"Tab"});
  assert.equal(focusReturn(), undefined);
  click("修改");
  mouse("关闭");
  assert.equal(focused(), "edit:team");
  assert.equal(focusReturn(), "pointer");
  context.document.activeElement.fire("blur");
  assert.equal(focusReturn(), undefined);
  click("修改");
  dialog.dispatchEvent({type:"cancel",isTrusted:true,preventDefault() {}});
  dialog.close();
  assert.equal(focused(), "edit:team");
  assert.equal(focusReturn(), "keyboard");
  click("修改");
  field("name").value = "团队收件";
  mouse("保存修改");
  await submit();
  assert.deepEqual(context.feishuCalls.at(-1), {action:"save",id:"team",name:"团队收件"});
  assert.equal(focused(), "edit:team");
  assert.equal(focusReturn(), "pointer");
  click("修改");
  dialog.querySelector("select").value = "creative";
  await submit();
  assert.deepEqual(context.feishuCalls.at(-1), {action:"save",id:"team",name:"团队收件",workspace:"creative"});
  assert.equal(focusReturn(), undefined);
  assert.match(panel.querySelector(".feishu-channel-route").textContent, /绑定工作区Creative-Project/);
  click("修改");
  dialog.querySelector("select").value = "";
  await submit();
  assert.match(dialog.querySelector(".form-error").textContent, /请选择一个已登记/);
  assert.equal(context.feishuCalls.at(-1).workspace, "creative");
  click("取消", dialog);
  await click("暂停接单");
  assert.match(row("team").textContent, /已暂停/);
  await click("恢复接单");
  assert.match(row("team").textContent, /已连接/);
  click("新增通道");
  field("name").value = "测试通道";
  field("app_id").value = "cli_demo";
  field("app_secret").value = "synthetic";
  await submit();
  assert.match(dialog.querySelector(".form-error").textContent, /机器人暂时无法连接/);
  assert.equal(field("app_secret").value, "synthetic");
  vm.runInContext("startFail = false", context);
  await submit();
  assert.deepEqual(context.feishuCalls.at(-1), {action:"pair_start",name:"测试通道",
    credentials:{app_id:"cli_demo",app_secret:"synthetic"}});
  assert.equal(field("app_secret"), undefined);
  assert.equal(dialog.querySelectorAll("input").length, 0);
  assert.match(dialog.textContent, /正在等待配对/);
  await click("复制配对码", dialog);
  assert.deepEqual(Array.from(context.clipboard), ["CT-0123456789ABCDEF"]);
  await submit();
  assert.equal(dialog.querySelector("select"), undefined);
  vm.runInContext("pairStatus = 'expired'", context);
  await vm.runInContext("pairTick()", context);
  assert.match(dialog.textContent, /配对码已过期/);
  assert.doesNotMatch(dialog.textContent, /CT-0123456789ABCDEF/);
  await submit();
  await new Promise(setImmediate);
  assert.deepEqual(context.feishuCalls.at(-1), {action:"pair_cancel",pairing_id:"pairing-1"});
  assert.equal(field("app_id").value, "cli_demo");
  assert.equal(field("app_secret").value, "");
  field("app_secret").value = "synthetic";
  await submit();
  vm.runInContext("pairStatus = 'matched'", context);
  await vm.runInContext("pairTick()", context);
  assert.deepEqual(context.feishuCalls.at(-1), {action:"pair_status",pairing_id:"pairing-2"});
  assert.match(dialog.textContent, /已配对/);
  assert.doesNotMatch(dialog.textContent, /CT-0123456789ABCDEF/);
  await submit();
  assert.match(dialog.textContent, /已配对 · 测试机器人/);
  const selector = dialog.querySelector("select");
  selector.value = "pm";
  panel.updateWorkspaces([{id:"ws-new",name:"新登记目录"}]);
  assert.equal(selector.value, "");
  await submit();
  assert.match(dialog.querySelector(".form-error").textContent, /请选择一个已登记/);
  selector.value = "ws-new";
  await submit();
  assert.deepEqual(context.feishuCalls.at(-1), {action:"save",name:"测试通道",workspace:"ws-new",pairing_id:"pairing-2"});
  assert.equal(row("new").getAttribute("aria-pressed"), "true");
  assert.equal(focused(), "add");
  click("移除");
  assert.equal(context.feishuCalls.at(-1).action, "save");
  assert.match(dialog.textContent, /历史任务仍可查看/);
  await submit();
  assert.deepEqual(context.feishuCalls.at(-1), {action:"remove",id:"new"});
  assert.equal(row("new"), undefined);
  assert.equal(focused(), "row:team");
});

test("关闭时撤销延迟返回的飞书配对，刷新时仅发送配对标识", async () => {
  const {context} = load(true);
  vm.runInContext(`
    const listeners = new Map();
    window.addEventListener = (key, callback) => listeners.set(key, callback);
    window.removeEventListener = (key, callback) => { if (listeners.get(key) === callback) listeners.delete(key); };
    globalThis.pageHide = () => listeners.get('pagehide')();
    globalThis.cancelPosts = [];
    globalThis.localPosts = [];
    globalThis.fakePair = (id) => ({pairing_id:id,code:"CT-0123456789ABCDEF",status:"waiting",
      bot_name:"机器人",expires_at:new Date(Date.now() + 60_000).toISOString()});
    globalThis.mode = "hold";
    token = "fixture-token";
    csrf = "fixture-csrf";
    request = async (path, {body} = {}) => {
      if (body) localPosts.push(digest(body));
      if (body?.action === "pair_start") {
        if (mode === "hold") return new Promise((resolve) => { globalThis.releasePair = resolve; });
        return fakePair("active-pair");
      }
      return {channels:[],available:true};
    };
    globalThis.fetch = async (path, options) => { cancelPosts.push({path,...digest(options)}); };
    globalThis.panel = renderFeishuChannels();
    panel.open();
  `, context);
  await new Promise(setImmediate);
  const panel = context.panel;
  const dialog = panel.querySelector("dialog");
  function begin(name) {
    panel.querySelectorAll("button").find((button) => button.textContent === "新增通道").click();
    const fields = Object.fromEntries(dialog.querySelectorAll("input").map((input) => [input.name, input]));
    fields.name.value = name;
    fields.app_id.value = "cli_fixture";
    fields.app_secret.value = "synthetic";
    return dialog.querySelector("form").fire("submit");
  }
  const pending = begin("先关闭");
  await new Promise(setImmediate);
  dialog.querySelectorAll("button").find((button) => button.textContent === "取消").click();
  vm.runInContext("releasePair(fakePair('obsolete-pair'))", context);
  await pending;
  assert.equal(dialog.open, false);
  assert.deepEqual(context.localPosts.at(-1), {action:"pair_cancel",pairing_id:"obsolete-pair"});
  vm.runInContext("mode = 'return'", context);
  await begin("刷新离开");
  assert.match(dialog.textContent, /CT-0123456789ABCDEF/);
  vm.runInContext("pageHide()", context);
  assert.deepEqual(JSON.parse(context.cancelPosts[0].body), {action:"pair_cancel",pairing_id:"active-pair"});
  assert.equal(context.cancelPosts[0].keepalive, true);
  assert.equal(dialog.textContent, "");
});

test("管理入口可移除并重绑旧预设，同时显示会话切换和移除错误", async () => {
  assert.match(markup, /id="workspace-manage"[\s\S]+?>管理<\/button>/);
  const {context, get} = load();
  vm.runInContext(`
    globalThis.records = {
      legacy:true, workspaces:[
        {id:"pm",name:"Primary-Project",path:"/fixture/Primary-Project",legacy:true},
        {id:"creative",name:"Creative-Project",path:"/fixture/Creative-Project",legacy:true},
        {id:"other",name:"Secondary-Project",path:"/fixture/Secondary-Project",legacy:true},
        {id:"core",name:"Demo-Workspace",path:"/fixture",legacy:true}
      ]
    };
    document.title = "OneSteep";
    globalThis.unbindings = [];
    globalThis.fail = true;
    request = async (path, options) => {
      if (path === "/v2/workspaces") return records;
      if (path !== "/v2/workspaces/unbind") throw new Error("无法读取会话");
      unbindings.push(options.body.id);
      if (fail) throw new Error("项目里有进行中的任务");
      return {...records, workspaces:records.workspaces.filter(item => item.id !== options.body.id)};
    };
  `, context);
  await vm.runInContext("window.__steepManageWorkspaces()", context);
  assert.equal(context.document.title, "工作区管理 · OneSteep");
  const list = get("workspace-manager-list");
  const detail = get("workspace-manager-detail");
  let rows = list.querySelectorAll("li");
  assert.equal(rows.length, 4);
  assert.match(rows[3].textContent, /Demo-Workspace/);
  assert.deepEqual(rows[0].querySelectorAll("button").map((item) => item.textContent), ["设置"]);
  rows[0].querySelector("button").click();
  assert.equal(list.hidden, true);
  assert.equal(detail.hidden, false);
  assert.match(detail.textContent, /Primary-Project/);
  assert.deepEqual(detail.querySelectorAll(".workspace-manager-option").map((item) => item.textContent),
    ["默认接单 Agent", "分工规则", "工作流"]);
  const action = (title) => detail.querySelectorAll("button").find((item) => item.textContent === title);
  const remove = action("移除绑定…");
  remove.click();
  assert.equal(context.unbindings.length, 0);
  action("取消").click();
  remove.click();
  await action("确认移除").click();
  assert.deepEqual(Array.from(context.unbindings), ["pm"]);
  assert.match(get("workspace-manager-error").textContent, /无法移除 Primary-Project · 项目里有进行中的任务/);
  vm.runInContext("fail = false; direct.workspace = 'pm';", context);
  await action("确认移除").click();
  rows = list.querySelectorAll("li");
  assert.equal(list.hidden, false);
  assert.equal(rows.length, 3);
  assert.equal(vm.runInContext("direct.workspace", context), "all");
  assert.doesNotMatch(get("thread-filters").textContent, /PM/);
  vm.runInContext("window.__steepWorkspaces({...records, selectedPath:records.workspaces[0].path})", context);
  assert.equal(list.querySelectorAll("li").length, 4);
  assert.equal(vm.runInContext("workspaceState.workspaces.some(row => row.id === 'pm')", context), true);
  assert.equal(get("thread-filters").querySelectorAll(".agent-filter-menu").length, 1);
  assert.equal(get("thread-filters").querySelectorAll(".workspace-filter-menu").length, 0);
  get("workspaces-dialog").close();
  assert.equal(context.document.title, "OneSteep");
  context.AbortController = AbortController;
  await vm.runInContext("token = 'fixture'; direct.workspace = 'pm'; refreshThreads(true)", context);
  assert.match(get("thread-list").textContent, /无法读取 Primary-Project 的会话/);
  assert.equal(get("thread-list").querySelector("button").textContent, "重试");
});

test("未绑定工作区也能筛选全局角色、查看执行者和复制调用标识", async () => {
  const {context, get} = load();
  vm.runInContext(`
    settings.workspaces = [];
    globalThis.reads = [];
    request = async (path) => {
      reads.push(path);
      return initialSettings;
    };
    writeClipboard = async (value) => { globalThis.copied = value; return true; };
    renderSettings(settings);
  `, context);
  await new Promise(setImmediate);
  const panel = get("settings-body").querySelector(".workspace-collab");
  assert.deepEqual(Array.from(context.reads), ["/v2/roles"]);
  assert.equal(panel.querySelector("select"), undefined);
  assert.match(panel.textContent, /角色目录.*方案搭档.*执行搭档/);
  assert.doesNotMatch(panel.textContent, /管理工作区|默认接单 Agent|主 Agent 例外|分工规则|工作流设置/);
  await labeled(panel, "button", "复制角色引用 @role:peer").click();
  assert.equal(context.copied, "@role:peer");
  const target = panel.querySelector(".workspace-collab-role-default");
  assert.equal(target.querySelector("strong").textContent, "Codex");
  assert.equal(target.querySelector(".workspace-collab-metadata").textContent, "GPT-6.2-Sol");
  const advanced = panel.querySelector(".workspace-collab-advanced-summary");
  assert.equal(Boolean(advanced.open), false);
  assert.match(advanced.textContent, /思考：中等.*快速模式/);
  const filter = panel.querySelectorAll("input").find((control) => control.type === "search");
  change(filter, "@role:execution", "input");
  assert.deepEqual(panel.querySelectorAll(".workspace-collab-role-item").map((item) => item.getAttribute("data-role-id")), ["execution"]);
});

test("工作区管理的默认接单编辑独立保存并保留角色配置", async () => {
  const {context} = load();
  vm.runInContext(`
    const workspace = settings.workspaces[0];
    globalThis.beforeOwnerEdit = digest(initialSettings.settings);
    request = async (path, options) => {
      if (path === "/v2/workspace-collaboration?workspace=pm") return initialSettings;
      if (path !== "/v2/workspace-collaboration" || !options) throw new Error("夹具请求错误");
      globalThis.ownerWrite = digest(options.body);
      return {...initialSettings, settings: options.body.settings, revision: "after-owner"};
    };
    globalThis.ownerPanel = buildWorkspaceDefaultOwner({workspace, request});
  `, context);
  await new Promise(setImmediate);
  const panel = context.ownerPanel;
  assert.match(panel.textContent, /飞书或任务中心未点名时接单/);
  assert.equal(panel.querySelector(".workspace-collab-role-list"), undefined);
  labeled(panel, "button", "修改默认接单 Agent").click();
  const form = panel.querySelector(".workspace-collab-editor");
  const agent = form.querySelector("select");
  assert.ok(!agent.children.some((option) => option.value === "antigravity"));
  change(agent, "codex");
  assert.equal(panel.hasUnsavedChanges(), true);
  await form.fire("submit");
  assert.equal(context.ownerWrite.revision, "fixture-revision");
  assert.deepEqual(context.ownerWrite.settings.owners, context.beforeOwnerEdit.owners);
  assert.equal(context.ownerWrite.settings.default_owner, "codex");
  assert.equal(panel.hasUnsavedChanges(), false);
});

function assertEditorActions(form, canSave) {
  const actions = form.querySelector(".workspace-collab-save").querySelectorAll("button");
  const save = actions.find((button) => button.textContent === "保存修改");
  const discard = actions.find((button) => button.textContent === "放弃");
  assert.ok(discard);
  assert.equal(Boolean(discard.disabled), false);
  assert.equal(Boolean(save.disabled), !canSave);
}

function labeled(form, tag, label) {
  return form.querySelectorAll(tag).find((control) => control.getAttribute("aria-label") === label);
}

function change(control, value, event = "change") {
  control.value = value;
  control.fire(event);
}

function pickBinding(container, agent, model, effort) {
  const [client, modelField, effortField] = container.querySelector(".role-picker").querySelectorAll("select");
  change(client, agent);
  if (model) change(modelField, model);
  if (effort) change(effortField, effort);
}

test("角色只保存全局默认配置，冲突时保留草稿，用户可重读再保存", async () => {
  const {context, get} = load();
  vm.runInContext(`
    globalThis.loads = 0;
    globalThis.submissions = [];
    request = async (path, options) => {
      if (path !== "/v2/roles") throw new Error("夹具请求错误");
      if (!options) return {...initialSettings, revision:"r" + ++loads};
      submissions.push(digest(options.body));
      if (loads === 1) throw Object.assign(new Error("角色库已更新，请刷新后再保存"), {status:409});
      return {revision:"saved", settings:options.body.settings};
    };
    renderSettings(settings);
  `, context);
  await new Promise(setImmediate);
  const panel = get("settings-body").querySelector(".workspace-collab");
  const configure = () => {
    labeled(panel, "button", "编辑执行搭档").click();
    const form = panel.querySelector(".workspace-collab-editor");
    assertEditorActions(form, false);
    const basic = form.querySelector(".workspace-collab-default-editor");
    assert.equal(basic.querySelector("textarea"), undefined);
    pickBinding(basic, "codex", "gpt-6-luna");
    const advanced = form.querySelector(".workspace-collab-advanced-editor");
    assert.equal(Boolean(advanced.open), false);
    change(labeled(advanced, "select", "思考档位"), "max");
    labeled(advanced, "button", "快速模式").click();
    assertEditorActions(form, true);
    return form;
  };
  let form = configure();
  await form.fire("submit");
  assert.match(form.textContent, /角色库已更新/);
  assert.deepEqual(form.querySelector(".role-picker").querySelectorAll("select").map((control) => control.value),
    ["codex", "gpt-6-luna"]);
  assert.equal(labeled(form.querySelector(".workspace-collab-default-advanced"), "select", "思考档位").value, "max");
  assert.equal(context.loads, 1);
  await form.querySelectorAll("button").find((button) => button.textContent === "放弃并读取最新").click();
  form = configure();
  await form.fire("submit");
  assert.deepEqual(context.digest(context.submissions[1]), {
    revision:"r2",
    settings: {...fixtureLibrary().settings, role_defaults: {
      ...fixtureLibrary().settings.role_defaults,
      execution:{agent:"codex", model:"gpt-6-luna", effort:"max", fast_mode:true},
    }},
  });
  assert.match(panel.textContent, /已保存修改/);
});

test("分工规则先只读浏览，显式保存修改，冲突保留原草稿", async () => {
  const {context} = load();
  vm.runInContext(`
    globalThis.ruleWrites = [];
    globalThis.ruleReads = [];
    globalThis.diskRule = {workspace:"pm",path:".agent/rules/model-collaboration.md",
      exists:true,text:"# 分工规则\\n\\n原文\\n\\n[本机文件](./other.md)\\n\\n<img src='https://example.test/icon.png'>",revision:"a"};
    request = async (path, options) => {
      if (!options) {
        ruleReads.push(path);
        return digest(diskRule);
      }
      ruleWrites.push(digest(options.body));
      if (options.body.revision !== diskRule.revision) throw Object.assign(new Error("文件已更新"), {status:409});
      diskRule = {...diskRule, exists:true, text:options.body.text, revision:"saved"};
      return digest(diskRule);
    };
    globalThis.rulesPanel = buildWorkspaceRoleRules({workspace:settings.workspaces[0],request});
  `, context);
  await new Promise(setImmediate);
  const panel = context.rulesPanel;
  const click = (label) => panel.querySelectorAll("button").find((item) => item.textContent === label).click();
  const source = () => panel.querySelector("textarea");
  const submit = () => panel.querySelector("form").fire("submit");
  assert.deepEqual(Array.from(context.ruleReads), ["/v2/workspaces/role-rules?workspace=pm"]);
  assert.match(panel.textContent, /model-collaboration.md.*分工规则原文/s);
  assert.equal(panel.querySelector("a"), undefined);
  assert.equal(panel.querySelector("img"), undefined);
  assert.equal(source(), undefined);
  click("编辑");
  assert.equal(panel.hasUnsavedChanges(), false);
  change(source(), "删去的草稿", "input");
  assert.equal(panel.hasUnsavedChanges(), true);
  click("取消");
  assert.equal(context.ruleWrites.length, 0);
  click("编辑");
  change(source(), "保留的 Markdown 草稿", "input");
  vm.runInContext('diskRule = {...diskRule,text:"磁盘新版本",revision:"b"}', context);
  await submit();
  assert.match(panel.querySelector(".error").textContent, /磁盘上的分工规则已更新/);
  assert.equal(source().value, "保留的 Markdown 草稿");
  assert.equal(context.ruleReads.length, 1);
  await click("放弃草稿并重新读取");
  assert.match(panel.textContent, /磁盘新版本/);
  click("编辑");
  change(source(), "最后修改", "input");
  await submit();
  assert.deepEqual(context.digest(context.ruleWrites.at(-1)), {workspace:"pm",revision:"b",text:"最后修改"});
  assert.match(panel.textContent, /分工规则已保存.*最后修改/s);
  assert.equal(panel.hasUnsavedChanges(), false);
});

test("新角色生成稳定标识、保存可选默认提示词，恢复内置标识时自动沿用原语义", async () => {
  const {context, get} = load();
  vm.runInContext(`
    initialSettings.settings.partner_roles = {};
    initialSettings.settings.role_defaults = {};
    request = async (path, options) => {
      if (!options) return initialSettings;
      globalThis.submitted = options.body.settings;
      return {settings:submitted, revision:"saved"};
    };
    renderSettings(settings);
  `, context);
  await new Promise(setImmediate);
  const panel = get("settings-body").querySelector(".workspace-collab");
  assert.match(panel.textContent, /还没有角色/);
  panel.querySelectorAll("button").find((button) => button.textContent === "新建角色").click();
  const form = panel.querySelector(".workspace-collab-editor");
  assert.ok(form.querySelector(".workspace-role-avatar-placeholder"));
  change(labeled(form, "input", "角色名称"), "UI 搭档", "input");
  assert.equal(labeled(form, "input", "调用标识").placeholder, "ui");
  assert.doesNotMatch(form.textContent, /协作方式|交付物/);
  change(labeled(form, "textarea", "默认提示词"), "关注交互和界面", "input");
  pickBinding(form.querySelector(".workspace-collab-default-editor"), "antigravity");
  assertEditorActions(form, true);
  await form.fire("submit");
  assert.deepEqual(context.digest(context.submitted.partner_roles), {
    ui:{name:"UI 搭档",kind:"execution",purpose:"关注交互和界面"},
  });
  assert.deepEqual(context.digest(context.submitted.role_defaults), {
    ui:{agent:"antigravity"},
  });
  assert.deepEqual(context.digest(context.submitted.owners), {});
  assert.match(panel.textContent, /UI 搭档/);
  panel.querySelector(".workspace-collab-add-role").click();
  const restored = panel.querySelector(".workspace-collab-editor");
  change(labeled(restored, "input", "角色名称"), "方案搭档", "input");
  change(labeled(restored, "input", "调用标识"), "peer", "input");
  pickBinding(restored.querySelector(".workspace-collab-default-editor"), "codex");
  await restored.fire("submit");
  assert.equal(context.submitted.partner_roles.peer.kind, "peer");
  assert.equal(context.submitted.partner_roles.ui.kind, "execution");
});

test("编辑已有角色可直接新建，继续编辑和放弃并新建按选项保留草稿", async () => {
  const {context, get} = load();
  vm.runInContext("request = async () => initialSettings; renderSettings(settings);", context);
  await new Promise(setImmediate);
  const panel = get("settings-body").querySelector(".workspace-collab");
  const add = () => panel.querySelector(".workspace-collab-add-role");
  const form = () => panel.querySelector(".workspace-collab-editor");
  const action = (text) => form().querySelectorAll("button").find((item) => item.textContent === text);
  const name = () => labeled(form(), "input", "角色名称");
  const openExisting = () => labeled(panel, "button", "编辑方案搭档").click();

  openExisting();
  assert.equal(add().disabled, false);
  add().click();
  assert.equal(name().value, "");
  const blank = form();
  add().click();
  assert.equal(form(), blank, "重复点击应停留在同一张新建表单");
  action("放弃").click();

  openExisting();
  change(name(), "临时名称", "input");
  const original = form();
  add().click();
  const decision = form().querySelector(".workspace-collab-create-decision");
  assert.equal(decision.hidden, false);
  assert.equal(original.querySelector(".workspace-collab-save").hidden, true);
  action("继续编辑").click();
  assert.equal(decision.hidden, true);
  assert.equal(original.querySelector(".workspace-collab-save").hidden, false);
  assert.equal(form(), original);
  assert.equal(name().value, "临时名称");
  add().click();
  action("放弃并新建").click();
  assert.equal(name().value, "");
  assert.ok(labeled(panel, "button", "编辑方案搭档"));
});

test("保存并新建等待实际写入，失败留在原草稿，头像处理中暂停切换", async () => {
  const {context, get} = load();
  vm.runInContext(`
    globalThis.writes = [];
    request = (path, options) => !options ? Promise.resolve(initialSettings) : new Promise((resolve, reject) => {
      writes.push(digest(options.body));
      globalThis.finishSave = (problem) => {
        if (problem) { reject(new Error(problem)); return; }
        resolve({settings:options.body.settings, revision:"saved"});
      };
    });
    encodeWorkspaceRoleAvatar = () => new Promise((resolve) => { globalThis.finishAvatar = resolve; });
    renderSettings(settings);
  `, context);
  await new Promise(setImmediate);
  const panel = get("settings-body").querySelector(".workspace-collab");
  const add = () => panel.querySelector(".workspace-collab-add-role");
  labeled(panel, "button", "编辑方案搭档").click();
  const original = panel.querySelector(".workspace-collab-editor");
  const field = labeled(original, "input", "角色名称");
  change(field, "待保存名称", "input");
  const input = original.querySelectorAll("input").find((item) => item.type === "file");
  input.files = [new Blob()];
  const processing = input.fire("change");
  assert.equal(add().disabled, true);
  add().click();
  const decision = original.querySelector(".workspace-collab-create-decision");
  assert.equal(decision.hidden, true);
  context.finishAvatar("data:image/png;base64,iVBORw0KGgoAAAA=");
  await processing;
  assert.equal(add().disabled, false);

  add().click();
  const save = decision.querySelectorAll("button").find((item) => item.textContent === "保存并新建");
  const discard = decision.querySelectorAll("button").find((item) => item.textContent === "放弃并新建");
  const first = save.click();
  assert.equal(add().disabled, true);
  assert.equal(save.disabled, true);
  assert.equal(discard.disabled, true);
  discard.click();
  save.click();
  assert.equal(context.writes.length, 1);
  context.finishSave("隔离写入失败，可重新保存");
  await first;
  assert.equal(panel.querySelector(".workspace-collab-editor"), original);
  assert.equal(field.value, "待保存名称");
  assert.match(original.querySelector(".workspace-collab-error").textContent, /隔离写入失败/);
  assert.equal(decision.hidden, false);
  assert.equal(save.disabled, false);

  const retry = save.click();
  context.finishSave();
  await retry;
  assert.equal(context.writes.length, 2);
  assert.equal(context.writes[1].revision, "fixture-revision");
  assert.equal(labeled(panel.querySelector(".workspace-collab-editor"), "input", "角色名称").value, "");
  assert.ok(labeled(panel, "button", "编辑待保存名称"));
});

test("角色库保存返回引用限制时保留编辑状态", async () => {
  const {context} = load();
  vm.runInContext(`
    request = async (path, options) => {
      if (path !== "/v2/roles") throw new Error("夹具请求错误");
      if (!options) return initialSettings;
      throw Object.assign(new Error("先修改架构评审中的角色引用"), {status:409, data:{references:[{path:"review.md"}]}});
    };
    globalThis.rolePanel = buildRoleLibrary({request, models:settings.models});
  `, context);
  await new Promise(setImmediate);
  const panel = context.rolePanel;
  labeled(panel, "button", "编辑方案搭档").click();
  const form = panel.querySelector(".workspace-collab-editor");
  form.querySelectorAll("button").find((item) => item.textContent === "移除角色").click();
  const confirm = form.querySelector(".workspace-collab-confirm");
  assert.equal(confirm.hidden, false);
  await confirm.querySelectorAll("button").find((item) => item.textContent === "确认移除").click();
  assert.match(form.querySelector(".workspace-collab-error").textContent, /架构评审中的角色引用/);
  assert.equal(panel.querySelector(".workspace-collab-editor"), form);
});

test("所有已绑定目录按工作区规则建单，本轮可覆盖主 Agent 和模型", async () => {
  const {context, get} = load();
  vm.runInContext(`
    workspaceState = settings;
    settings.models.codex.available = true;
    settings.models.claude_code.available = true;
    request = async () => settings;
    renderList = clearImages = () => {};
    createComposer = () => ({form: el("form"), input: el("textarea"), update() {}});
    globalThis.draft = getDraft("new");
    draft.workspace = "pm";
  `, context);
  await vm.runInContext("openNewChat()", context);
  const root = get("detail");
  const area = root.querySelector(".new-task-fields").querySelector("select");
  assert.ok(area.children.some(option => option.value === "core"));
  assert.equal(context.draft.roleOverrides, null);
  assert.doesNotMatch(root.textContent, /双方案|工作流模式/);
  const owner = root.querySelector(".new-task-roles").querySelector("select");
  owner.value = "dsh";
  owner.fire("change");
  assert.equal(context.draft.roleOverrides().owner.agent, "dsh");
  assert.deepEqual(Object.keys(context.draft.roleOverrides()), ["owner"]);
  area.value = "creative";
  area.fire("change");
  assert.equal(context.draft.workspace, "creative");
  assert.equal(context.draft.owner, "auto");
  assert.equal(context.draft.roleOverrides, null);
});

test("直接对话可选 DSH，续接时保留原 Agent", () => {
  const {context} = load();
  vm.runInContext(`
    direct.catalog = settings.models;
    globalThis.view = {selection: {agent: "codex"}};
    globalThis.picker = composerModel(view);
  `, context);
  const dsh = context.picker.panel.querySelectorAll(".dsh-segment").find((button) => button.textContent === "DSH");
  const labels = context.picker.panel.querySelectorAll(".dsh-segment").map((button) => button.textContent);
  assert.ok(labels.includes("Antigravity"));
  assert.ok(!labels.includes("Antigravity CLI"));
  assert.ok(dsh);
  dsh.click();
  assert.equal(context.view.selection.agent, "dsh");
  assert.equal(context.view.selection.model, "follow_client");
  assert.equal(context.picker.trigger.textContent, "跟随 DSH");
  assert.equal(context.picker.trigger.querySelector("svg").innerHTML.includes("M3 15"), true);
  assert.match(context.picker.group.title, /DSH · 跟随 DSH · 默认/);
  assert.equal(context.picker.effortPicker.trigger.disabled, true);
  assert.equal(context.picker.effortPicker.panel.querySelector(".dsh-switch"), undefined);
  vm.runInContext('view.thread = {id: "session-example", agent: "dsh"}; globalThis.picker = composerModel(view);', context);
  const locked = context.picker.panel.querySelectorAll(".dsh-segment");
  assert.equal(locked.length, 4);
  assert.ok(locked.every((button) => button.disabled));
  assert.equal(locked.find((button) => button.textContent === "DSH").getAttribute("aria-pressed"), "true");
});

test("客户端目录的能力声明优先于旧版兜底", () => {
  const {context} = load();
  const run = source => vm.runInContext(source, context);
  run(`
    direct.catalog = settings.models;
    direct.catalog.codex.capabilities = {fast_mode: false};
    globalThis.picker = composerModel({selection: {agent: "codex", fast_mode: true}});
  `);
  assert.equal(context.picker.group.querySelector(".dsh-fast-trigger").hidden, true);
  assert.equal(context.picker.effortPicker.panel.querySelector(".dsh-switch"), undefined);
  assert.equal(context.picker.value().fast_mode, false);
  assert.equal(run('agentSupports("codex", "fork")'), true);
  assert.equal(run('agentSupports("unknown", "aside")'), false);
  assert.equal(run('agentSupports("claude_code", "turn_review", {claude_code:{capabilities:{turn_review:true}}})'), true);
});

test("Claude Code 完成后可选差异行并把批注引用到草稿", () => {
  const {context, get} = load();
  context.document.body = get("body");
  const composer = new Element("textarea");
  const quotes = [];
  composer.addQuote = (text, details) => { quotes.push({text, ...details}); return true; };
  composer.classList.add("dsh-composer-input");
  get("direct-composer").append(composer);
  vm.runInContext(reviewSource, context);
  const row = vm.runInContext(`
    refreshThreads = () => {};
    request = () => new Promise(() => {});
    renderDirectHeader = () => {};
    const turn = {text:"修改文档",reply:"",running:true,steps:[]};
    const view = {thread:{id:"claude",agent:"claude_code"},workspace:"pm",run:"review",text:"",turns:[turn]};
    direct.view = view;
    direct.runs.set(view.run,{view,turn,cursor:-1});
    directEvent({run_id:view.run,cursor:1,kind:"done",review:[{
      path:"notes.md",old_path:"notes.md",new_path:"notes.md",patch:"@@ -1 +1 @@\\n-before\\n+after"
    }]});
    directTurnElement(turn,view,0);
  `, context);
  const trigger = row.querySelector(".turn-review-trigger");
  assert.equal(trigger.textContent, "本轮改动");
  trigger.click();
  const dialog = get("body").querySelector(".turn-review-dialog");
  dialog.querySelector(".turn-review-added").click();
  const note = dialog.querySelector(".turn-review-note");
  note.value = "补一个边界";
  note.fire("input");
  dialog.querySelectorAll("button").find(button => button.textContent === "添加批注").click();
  dialog.querySelectorAll("button").find(button => button.textContent === "引用到草稿").click();
  assert.equal(quotes[0].text, "+after");
  assert.equal(quotes[0].comment, "补一个边界");
  assert.equal(quotes[0].source.label, "notes.md · 新版第 1 行");
});

test("DSH 文件步骤在本轮结束后显示已更新文档条", () => {
  const {context} = load();
  const row = vm.runInContext(`
    workspaceDocPath = path => el("button", "fixture-file", path);
    const turn = {text:"更新文档",reply:"",running:true,steps:[{writes:["/fixture/notes.md"]}]};
    const view = {thread:{agent:"dsh"},workspace:"pm"};
    const row = directTurnElement(turn, view, 0);
    globalThis.finish = () => { turn.running = false; row.paint(); };
    row;
  `, context);
  const updated = row.querySelector(".dsh-updated-docs");
  assert.equal(updated.hidden, true);
  context.finish();
  assert.equal(updated.hidden, false);
  assert.equal(updated.textContent, "已更新/fixture/notes.md");
});

test("Antigravity 临时对话独立收发并显式引用到主草稿", async () => {
  const {context, get} = load();
  context.document.getSelection = () => null;
  const composer = new Element("textarea");
  const quotes = [];
  composer.addQuote = text => { quotes.push(text); return true; };
  composer.classList.add("dsh-composer-input");
  get("direct-composer").append(composer);
  vm.runInContext(asideSource, context);
  const header = vm.runInContext(`
    workspaceState = settings;
    direct.catalog = {antigravity:{capabilities:{aside:true}}};
    globalThis.sent = [];
    request = async (path, options) => { sent.push(digest(options)); return {run_id:"aside-run"}; };
    direct.view = {thread:{id:"main",agent:"antigravity"},workspace:"pm",grantScope:"main-window",
      selection:{agent:"antigravity", model:"follow_client"},run:"main-run"};
    window.directAside.header(direct.view);
  `, context);
  assert.equal(header.getAttribute("aria-label"), "打开临时对话");
  header.click();
  const panel = get("direct-main").querySelector(".direct-aside");
  panel.querySelector(".aside-input").value = "说明服务状态";
  await panel.querySelectorAll("button").find(button => button.textContent === "发送").click();
  assert.equal(context.sent[0].body.agent, "antigravity");
  assert.equal(context.sent[0].body.permission_mode, "read_only");
  assert.equal(context.sent[0].body.aside_parent, "main");
  assert.notEqual(context.sent[0].scope, "main-window");
  vm.runInContext(`
    directEvent({run_id:"aside-run",kind:"thread",id:"side",cursor:1});
    directEvent({run_id:"aside-run",kind:"reply",text:"临时对话答复",cursor:2});
    directEvent({run_id:"aside-run",kind:"done",cursor:3});
  `, context);
  assert.equal(panel.querySelector(".aside-answer").textContent, "临时对话答复");
  assert.equal(quotes.length, 0);
  panel.querySelectorAll("button").find(button => button.textContent === "引用到主对话").click();
  assert.deepEqual(quotes, ["临时对话答复"]);
  assert.equal(vm.runInContext("direct.view.run", context), "main-run");
});

test("原模型不在目录时保留当前配置，提交表单提示重选且不发请求", async () => {
  const {context, get} = load();
  const run = (code) => vm.runInContext(code, context);
  run(`
    direct.catalog = settings.models;
    globalThis.view = emptyDirectView("pm");
    view.thread = {id:"old", agent:"claude_code", model:"retired/model"};
    view.selection = {agent:view.thread.agent, model:view.thread.model_choice ?? view.thread.model};
    view.text = "原草稿";
    globalThis.requests = [];
    request = async (path) => { requests.push(path); return {}; };
    submitDirectPayload = async (_view, payload) => { requests.push(payload); return {run_id:"next"}; };
    requestDirectContextUsage = async () => {};
    queueMicrotask = (callback) => callback();
    createDirectContextIndicator = () => ({host:el("div"), sync() {}});
    globalThis.parseNativeGoal = () => null;
    composerNativeGoal = (_view, input) => ({
      host:input, paint() {}, submit:() => false
    });
    globalThis.picker = composerModel(view);
    renderDirectComposer(view);
  `);
  const form = get("direct-composer").querySelector("form");
  const trigger = form.querySelector(".dsh-model-trigger");
  assert.equal(trigger.textContent, "model（当前配置）");
  assert.match(trigger.title, /retired\/model（当前配置）/);
  assert.match(context.picker.group.title, /Claude Code · retired\/model（当前配置） · 默认/);
  const current = form.querySelector(".dsh-model-list").children[0];
  assert.equal(current.textContent, "retired/model（当前配置）");
  assert.equal(current.tag, "p");
  assert.throws(() => run("picker.value()"), /原会话模型不在本机目录中，请重新选择模型/);
  assert.equal(form.querySelector(".dsh-send-btn").disabled, false);
  await form.fire("submit");
  assert.equal(form.querySelector(".error").textContent, "原会话模型不在本机目录中，请重新选择模型");
  assert.equal(context.requests.length, 0);
  assert.equal(context.view.text, "原草稿");
  form.querySelector(".dsh-model-list").querySelector(".dsh-option").click();
  await form.fire("submit");
  assert.equal(context.requests[0].model, "test-gateway/deepseek-v4-pro[1m]");
});

test("模型短名保留模型系列，去掉来源、Claude 前缀和兜底 ID 的限定", () => {
  const {context} = load();
  const shortName = vm.runInContext("shortModelName", context);
  for (const [label, id, expected] of [
    ["Claude Code · Claude Sonnet 5.5", "sonnet", "Sonnet 5.5"],
    ["Claude Opus 5.5 · Devin", "devin/opus", "Opus 5.5"],
    ["GPT-6.2 Sol · Test gateway", "gpt-6.2-sol", "GPT-6.2 Sol"],
    ["Gemini 4 · Test gateway", "gemini", "Gemini 4"],
    ["DeepSeek V4 Pro · 1M", "provider/deepseek[1m]", "DeepSeek V4 Pro"],
    ["", "devin/swe-2", "swe-2"],
    [null, "devin/swe-2[1m]", "swe-2"]
  ]) assert.equal(shortName(label, id), expected);
});

test("输入舱选图与粘贴共用入队和上传，舱外工作区及快速模式进入发送", async () => {
  const {context, get} = load();
  const run = (code) => vm.runInContext(code, context);
  run(`
    workspaceState = settings;
    direct.catalog = settings.models;
    globalThis.parseNativeGoal = () => null;
    globalThis.createDirectContextIndicator = () => ({host:el("div"), sync() {}});
    globalThis.bindFileReference = () => {};
    globalThis.FileReader = class {
      readAsDataURL(file) { this.result = "data:image/png;base64," + file.data; this.onload(); }
    };
    globalThis.revokedImages = [];
    globalThis.URL = class extends URL {
      static createObjectURL() { return "blob:fixture"; }
      static revokeObjectURL(url) { revokedImages.push(url); }
    };
    composerNativeGoal = (_view, input) => ({host:input, paint() {}, submit:() => false, scopeChanged() {}});
    renderDirect = () => {};
    globalThis.uploads = [];
    globalThis.sent = [];
    globalThis.sources = [];
    request = async (path, {body}) => {
      if (path !== "/v2/attachments") throw Error(path);
      uploads.push(body);
      return {id:"file-" + uploads.length};
    };
    submitDirectPayload = async (_view, payload) => {
      sent.push(payload);
      return {run_id:"run-" + sent.length};
    };
    window.directSessionSources = {show:(mode, view) => sources.push({mode, workspace:view.workspace}),
      sources: () => []};
    globalThis.newComposer = () => {
      const view = emptyDirectView("pm");
      view.selection = {agent:"codex", fast_mode:false};
      direct.view = view;
      renderDirectComposer(view);
      return view;
    };
    globalThis.file = {type:"image/png", name:"fixture.png", size:3, data:"AQID"};
    globalThis.view = newComposer();
  `);
  const composer = get("direct-composer");
  const clickOption = (root, name) => root.querySelectorAll("button").find(row => row.textContent === name).click();
  const selectWorkspace = () => {
    const settingsRow = composer.querySelector(".dsh-composer-settings");
    const menu = settingsRow.querySelector(".workspace-popover");
    const workspaceTrigger = settingsRow.querySelector(".dsh-ghost-trigger");
    workspaceTrigger.click();
    assert.equal(menu.hidden, false);
    clickOption(menu, "Secondary-Project");
  };
  const plus = () => composer.querySelector(".dsh-plus-btn");
  const add = () => composer.querySelector(".composer-add-popover");
  selectWorkspace();
  plus().click();
  clickOption(add(), "从其他会话选材");
  assert.deepEqual(JSON.parse(JSON.stringify(context.sources)), [{mode:"quote", workspace:"other"}]);
  const effort = composer.querySelector(".effort-popover");
  composer.querySelector(".dsh-effort-trigger").click();
  const fast = effort.querySelector(".dsh-switch");
  const fastTrigger = composer.querySelector(".dsh-fast-trigger");
  assert.equal(fast.getAttribute("aria-checked"), "false");
  assert.equal(fastTrigger.hidden, false);
  assert.equal(fastTrigger.getAttribute("aria-pressed"), "false");
  fastTrigger.click();
  assert.equal(fast.getAttribute("aria-checked"), "true");
  fast.click();
  assert.equal(fastTrigger.getAttribute("aria-pressed"), "false");
  fast.click();
  assert.equal(fast.getAttribute("aria-checked"), "true");
  assert.equal(fastTrigger.getAttribute("aria-pressed"), "true");
  const picker = composer.querySelector(".dsh-image-input");
  picker.addEventListener("click", () => { picker.files = [context.file]; picker.fire("change"); });
  plus().click();
  clickOption(add(), "添加图片");
  const chosen = {...context.view.files[0]};
  assert.equal(chosen.file, context.file);
  assert.equal(chosen.preview, "blob:fixture");
  await composer.querySelector("form").fire("submit");
  await new Promise(setImmediate);
  assert.equal(context.sent[0].workspace, "other");
  assert.equal(context.sent[0].fast_mode, true);
  assert.equal(context.sent[0].attachments[0], "file-1");
  assert.deepEqual(Array.from(context.view.turns[0].images), ["data:image/png;base64,AQID"]);
  assert.deepEqual(Array.from(context.revokedImages), ["blob:fixture"]);

  run("view = newComposer()");
  selectWorkspace();
  composer.querySelector("textarea").dispatchEvent({type:"paste", preventDefault() {},
    clipboardData:{items:[{kind:"file", type:"image/png", getAsFile:() => context.file}]}});
  assert.deepEqual({...context.view.files[0]}, chosen);
  await composer.querySelector("form").fire("submit");
  await new Promise(setImmediate);
  assert.equal(context.sent[1].attachments[0], "file-2");
  assert.deepEqual(context.uploads[0], context.uploads[1]);
});

test("引用本机文件在词内光标处插入 @，只查询项目文件并保留两侧正文", async () => {
  const {context} = load(true);
  Object.assign(context, {AbortController, Event});
  const run = (code) => vm.runInContext(code, context);
  run(`
    globalThis.calls = [];
    globalThis.picked = [];
    request = async (path) => {
      calls.push(path);
      return {files:[{name:"规则.md", relative:"仓库/规则.md", path:"/fixture/规则.md"}]};
    };
    globalThis.view = {workspace:"pm", selection:{agent:"codex"}};
    direct.view = view;
    direct.active = true;
    globalThis.input = el("textarea");
    input.value = "AB";
    input.maxLength = 25000;
    input.isConnected = true;
    input.setSelectionRange(1, 1);
    globalThis.mentions = directMentionPicker(input, view, undefined, undefined, (file) => {
      picked.push(file.path);
      return true;
    });
    input.addEventListener("input", event => mentions.onInput(event));
    mentions.insertFileMention();
  `);
  assert.equal(context.input.value, "A@B");
  assert.equal(context.input.selectionStart, 2);
  assert.equal(context.mentions.panel.hidden, false);
  assert.match(context.mentions.panel.textContent, /输入文件名/);
  assert.equal(context.calls.length, 0);
  run('input.setRangeText("规则", 2, 2); input.dispatchEvent(new Event("input"))');
  for (let attempt = 0; attempt < 40 && !context.mentions.panel.querySelector("button"); attempt++)
    await new Promise(resolve => setTimeout(resolve, 10));
  assert.deepEqual(Array.from(context.calls), ["/v2/direct/project-files?workspace=pm&owner=codex&q=%E8%A7%84%E5%88%99"]);
  const option = context.mentions.panel.querySelector("button");
  assert.equal(option.getAttribute("data-kind"), "file");
  option.click();
  assert.deepEqual(Array.from(context.picked), ["/fixture/规则.md"]);
  assert.equal(context.input.value, "AB");
  assert.equal(context.mentions.panel.hidden, true);
});

test("运行中权限可打开，有下次生效说明，改回本轮或结束后清除标记", () => {
  const {context} = load();
  const run = (code) => vm.runInContext(code, context);
  run(`
    globalThis.view = {thread:{agent:"claude_code"}, run:"active"};
    direct.runs.set(view.run, {turn:{permission_mode:"default"}});
    globalThis.permissions = composerPermission(view);
    permissions.sync();
    permissions.trigger.closest = () => el("div");
  `);
  const {trigger, panel} = context.permissions;
  const note = panel.querySelector(".dsh-popover-note");
  const choose = (name) => panel.querySelectorAll(".dsh-permission-option").find(row => row.textContent.startsWith(name)).click();
  assert.equal(trigger.disabled, false);
  trigger.click();
  assert.equal(panel.hidden, false);
  assert.equal(note.hidden, false);
  assert.equal(panel.children[0], note);
  assert.equal(note.textContent, "下次发送生效，插入本轮沿用当前设置");
  assert.equal(trigger.classList.contains("dsh-pending-change"), false);
  choose("仅可查看");
  assert.equal(trigger.classList.contains("dsh-pending-change"), true);
  assert.match(trigger.title, /（下次发送生效）$/);
  trigger.click();
  choose("默认权限");
  assert.equal(trigger.classList.contains("dsh-pending-change"), false);
  trigger.click();
  choose("仅可查看");
  run("view.run = null; view.busy = true; permissions.sync()");
  assert.equal(trigger.disabled, true);
  assert.equal(note.hidden, true);
  assert.equal(trigger.classList.contains("dsh-pending-change"), false);
  assert.doesNotMatch(trigger.title, /下次发送生效/);
});

test("Claude 目录匹配兼容 1m，模型与思考档分别标记运行中改动", () => {
  const {context} = load();
  const run = (code) => vm.runInContext(code, context);
  run(`
    direct.catalog = {claude_code:{available:true, default_model:"devin/swe-2", models:[
      {id:"devin/swe-2", label:"SWE", efforts:["medium", "high"]},
      {id:"devin/opus[1m]", label:"Opus", efforts:["medium", "high"]}
    ]}};
    globalThis.view = {selection:{agent:"claude_code", model:"devin/opus", effort:"medium"}, run:"active"};
    direct.runs.set(view.run, {turn:{model:"devin/opus", effort:"medium",
      launchSelection:{model:"devin/opus[1m]", effort:"medium"}}});
    globalThis.picker = composerModel(view);
  `);
  const {trigger, panel, effortPicker} = context.picker;
  const pending = (control) => control.classList.contains("dsh-pending-change");
  assert.equal(context.picker.value().model, "devin/opus[1m]");
  assert.equal(trigger.disabled, false);
  assert.equal(effortPicker.trigger.disabled, false);
  assert.equal(pending(trigger), false);
  assert.equal(panel.children[0].hidden, false);
  assert.match(panel.children[0].textContent, /下次发送生效/);
  effortPicker.panel.querySelectorAll(".dsh-option")[1].click();
  assert.equal(pending(trigger), false);
  assert.equal(pending(effortPicker.trigger), true);
  assert.match(effortPicker.trigger.title, /（下次发送生效）$/);
  panel.querySelector(".dsh-model-list").querySelector(".dsh-option").click();
  assert.equal(pending(trigger), true);
  assert.match(trigger.title, /（下次发送生效）$/);
  run("view.run = null; picker.sync()");
  assert.equal(pending(trigger), false);
  assert.equal(pending(effortPicker.trigger), false);
});

test("@ 候选按作用域惰性读取，中间选择和重名标识只改输入文本", async () => {
  const {context} = load();
  Object.assign(context, {AbortController, Event, URLSearchParams, setTimeout, clearTimeout});
  vm.runInContext(`
    globalThis.calls = [];
    globalThis.targets = [
      {kind:"agent",id:"claude_code",label:"Claude Code",available:true},
      {kind:"agent",id:"claude_beta",label:"Claude Beta",available:false},
      {kind:"role",id:"ui",label:"Claude Code",available:true},
      {kind:"role",id:"peer",label:"方案搭档",available:true},
    ];
    request = async (path) => { calls.push(path); return {targets}; };
    globalThis.view = {workspace:"pm",selection:{agent:"codex",model:"fixture-main"}};
    direct.view = view;
    globalThis.input = el("textarea");
    input.maxLength = 25000;
    input.isConnected = true;
    document.activeElement = input;
    globalThis.mentions = directMentionPicker(input, view);
    input.addEventListener("input", event => mentions.onInput(event));
    globalThis.write = (value, caret = value.length, type = "insertText") => {
      input.value = value;
      input.selectionStart = input.selectionEnd = caret;
      mentions.onInput({inputType:type});
    };
    globalThis.keypress = (key, extra = {}) => {
      const event = {key,...extra,preventDefault(){this.defaultPrevented = true;}};
      return mentions.keydown(event) && event.defaultPrevented;
    };
  `, context);
  const write = (...args) => context.write(...args);
  const wait = () => new Promise(setImmediate);
  const options = () => context.mentions.panel.querySelectorAll("button");
  assert.deepEqual(Array.from(context.calls), []);
  for (const text of ["正常文字", "person@claude.example", "@docs/design.md", "@plain.txt"]) write(text);
  write("粘贴 @Claude Code", undefined, "insertFromPaste");
  await wait();
  assert.deepEqual(Array.from(context.calls), []);
  assert.equal(context.input.value, "粘贴 @Claude Code");

  const source = "先 @Claude Code 再执行";
  write(source, "先 @Clau".length);
  await wait();
  assert.deepEqual(Array.from(context.calls), ["/v2/direct/mention-targets?workspace=pm&owner=codex"]);
  assert.equal(options().length, 3);
  assert.deepEqual(Array.from(options(), row => row.querySelector(".dsh-mention-kind").textContent),
    ["Bot · @agent:claude_code", "Bot · 不可用", "Bot · @role:ui"]);
  assert.equal(options()[1].disabled, true);
  assert.equal(context.keypress("ArrowDown"), true);
  assert.equal(options()[2].getAttribute("aria-current"), "true");
  assert.equal(context.keypress("ArrowUp"), true);
  assert.equal(options()[0].getAttribute("aria-current"), "true");
  assert.equal(context.keypress("Enter"), true);
  assert.equal(context.input.value, "先 @agent:claude_code 再执行");
  assert.equal(context.input.selectionStart, "先 @agent:claude_code ".length);
  assert.equal(context.view.selection.model, "fixture-main");
  assert.equal(context.view.selection.agent, "codex");
  assert.equal(context.mentions.panel.hidden, true);

  write("先 @Claude Code:再执行", "先 @Clau".length);
  await wait();
  assert.equal(context.keypress("Enter"), true);
  assert.equal(context.input.value, "先 @agent:claude_code :再执行");
  write("@Claude Code");
  await wait();
  const role = options().find((row) => row.getAttribute("data-kind") === "role");
  role.click();
  assert.equal(context.input.value, "@role:ui ");
  write("@方案");
  await wait();
  assert.equal(options()[0].querySelector(".dsh-mention-label").textContent, "方案搭档");
  assert.equal(options()[0].querySelector(".dsh-mention-kind").textContent, "Bot");
  assert.equal(context.keypress("Enter", {shiftKey:true}), false);
  assert.equal(context.keypress("Enter"), true);
  assert.equal(context.input.value, "@方案搭档 ");
  write("@方案");
  await wait();
  assert.equal(context.keypress("Escape"), true);
  context.mentions.update();
  assert.equal(context.mentions.panel.hidden, true);
  write("");
  write("@方案");
  await wait();
  assert.equal(context.mentions.panel.hidden, false, "清空并重新输入相同关键词后应再次显示 Bot");
});

test("@ 候选避开输入法、尊重失焦与 Esc，并忽略过期工作区响应", async () => {
  const {context} = load();
  Object.assign(context, {AbortController, Event, URLSearchParams, setTimeout, clearTimeout});
  vm.runInContext(`
    globalThis.requests = [];
    request = (path) => new Promise((resolve) => requests.push({path,resolve}));
    globalThis.view = {workspace:"pm",selection:{agent:"codex"}};
    direct.view = view;
    globalThis.input = el("textarea");
    input.isConnected = true;
    document.activeElement = input;
    globalThis.mentions = directMentionPicker(input, view);
    globalThis.rewrite = (text, event) => {
      input.value = text;
      input.selectionStart = input.selectionEnd = text.length;
      mentions.onInput(event);
    };
    globalThis.sendKey = (event) => mentions.keydown({key:"Enter",preventDefault(){},...event});
  `, context);
  const wait = () => new Promise(setImmediate);
  context.input.fire("compositionstart");
  context.rewrite("@方", {isComposing:true});
  assert.equal(context.requests.length, 0);
  assert.equal(context.sendKey({isComposing:true}), false);
  assert.equal(context.sendKey({keyCode:229}), false);
  context.input.fire("compositionend");
  context.rewrite("@方案", {});
  assert.equal(context.requests.length, 1);
  context.view.workspace = "ws-moved";
  context.view.selection = {agent:"dsh"};
  context.mentions.update();
  assert.match(context.requests[1].path, /workspace=ws-moved&owner=dsh$/);
  context.requests[0].resolve({targets:[{kind:"role",id:"old",label:"旧方案",available:true}]});
  context.requests[1].resolve({targets:[{kind:"role",id:"new",label:"新方案",available:true}]});
  await wait();
  assert.match(context.mentions.panel.textContent, /新方案/);
  assert.doesNotMatch(context.mentions.panel.textContent, /旧方案/);
  assert.equal(context.sendKey({key:"Escape"}), true);
  assert.equal(context.input.value, "@方案");
  assert.equal(context.mentions.panel.hidden, true);
  context.mentions.update();
  assert.equal(context.requests.length, 2);
  context.document.activeElement = null;
  context.input.fire("blur");
  assert.equal(context.mentions.panel.hidden, true);
  context.view.thread = {workspace:"existing-area", agent:"claude_code"};
  context.rewrite("@", {});
  assert.equal(context.requests.length, 2);
  context.document.activeElement = context.input;
  context.input.fire("focus");
  assert.match(context.requests[2].path, /workspace=existing-area&owner=claude_code$/);
  context.document.activeElement = null;
  context.input.fire("blur");
  context.requests[2].resolve({targets:[{kind:"agent",id:"dsh",label:"DSH",available:true}]});
  await wait();
  assert.equal(context.mentions.panel.hidden, true, "失焦后返回的候选不能重新打开弹层");
});

test("@ 候选鼠标和辅助激活跨过失焦，只在当前文本和作用域内插入", async () => {
  const {context} = load();
  Object.assign(context, {AbortController, Event, URLSearchParams, setTimeout, clearTimeout});
  vm.runInContext(`
    globalThis.view = {workspace:"pm",selection:{agent:"codex"}};
    direct.view = view;
    globalThis.input = el("textarea");
    input.isConnected = true;
    input.focus = () => {document.activeElement = input; input.fire("focus");};
    const targets = [{kind:"agent",id:"claude_code",label:"Claude Code",available:true}];
    request = async () => ({targets});
    globalThis.mentions = directMentionPicker(input, view);
    input.addEventListener("input", (event) => mentions.onInput(event));
    globalThis.open = (value, caret = value.length) => {
      input.value = value;
      input.setSelectionRange(caret, caret);
      input.focus();
      mentions.onInput({});
    };
    globalThis.blurTo = (target) => {
      document.activeElement = target;
      input.dispatchEvent({type:"blur",relatedTarget:null});
    };
  `, context);
  const wait = () => new Promise(setImmediate);
  const option = () => context.mentions.panel.querySelector("button");
  context.open("@");
  await wait();
  const mouse = {type:"mousedown",preventDefault(){this.defaultPrevented = true;}};
  option().dispatchEvent(mouse);
  assert.equal(mouse.defaultPrevented, true);
  assert.equal(option().tag, "button");
  assert.equal(option().getAttribute("role"), undefined, "候选应暴露为原生可按的按钮");
  option().click();
  assert.equal(context.input.value, "@Claude Code ");

  context.open("先 @Cla 再整理", "先 @Cla".length);
  await wait();
  const accessible = option();
  context.blurTo(null);
  await wait();
  assert.equal(context.mentions.panel.hidden, false);
  accessible.click();
  assert.equal(context.input.value, "先 @Claude Code 再整理");
  assert.equal(context.input.selectionStart, "先 @Claude Code ".length);
  assert.equal(context.document.activeElement, context.input);

  context.open("@");
  await wait();
  const stale = option();
  context.blurTo(stale);
  context.view.workspace = "other";
  stale.click();
  assert.equal(context.input.value, "@");

  context.open("@Cl");
  await wait();
  const oldText = option();
  context.blurTo(oldText);
  context.input.value = "@Co";
  oldText.click();
  assert.equal(context.input.value, "@Co");

  context.open("@");
  await wait();
  const outside = new Element("button");
  context.document.activeElement = outside;
  context.input.dispatchEvent({type:"blur",relatedTarget:outside});
  assert.equal(context.mentions.panel.hidden, true);
  context.open("@");
  await wait();
  context.blurTo(null);
  await new Promise(resolve => setTimeout(resolve, 230));
  assert.equal(context.mentions.panel.hidden, true);
});

test("直接对话只提交明确寻址，跳过引用、代码、否定、示例和未选择的正文 @", () => {
  const {context} = load();
  vm.runInContext(`
    globalThis.scope = {workspace:"pm",owner:"codex"};
    globalThis.roster = [
      {kind:"agent",id:"claude_code",label:"Claude Code",available:true},
      {kind:"agent",id:"dsh",label:"DSH",available:false},
      {kind:"role",id:"peer",label:"方案搭档",available:true},
      {kind:"role",id:"ui",label:"UI 搭档",available:true},
      {kind:"role",id:"shadow",label:"UI 搭档",available:true},
    ];
    globalThis.addresses = (text, selected = [], current = scope) => digest(resolveDirectAddressing(
      prepareDirectAddressing(text, selected, current), roster).map(({kind,id})=>({kind,id})));
    globalThis.selectionFor = (text, token="@方案搭档") => [{
      scope:JSON.stringify(scope),start:text.indexOf(token),end:text.indexOf(token)+token.length,token,kind:"role",id:"peer"
    }];
    globalThis.shiftSelections = (selected,before,after) => digest(moveCollaborationSelections(selected,before,after));
  `, context);
  const addresses = (text, selected, scope) => context.addresses(text, selected, scope);
  const pair = [{kind:"agent",id:"claude_code"}, {kind:"role",id:"peer"}];
  assert.deepEqual(addresses("请 @Claude Code、@方案搭档 核对方案"), pair);
  assert.deepEqual(addresses("麻烦 @agent:claude_code，@role:peer @Claude Code 核对方案"), pair);
  for (const text of ["@Claude Code 你好", "@Claude Code 不要改文件，只检查清单", "@Claude Code\n核对清单"])
    assert.deepEqual(addresses(text), [pair[0]], text);
  assert.deepEqual(addresses("@方案搭档 继续"), [pair[1]]);
  assert.deepEqual(addresses("让 @role:ui 检查控件"), [{kind:"role",id:"ui"}]);
  assert.throws(() => addresses("请 @UI 搭档 核对"), /重名/);
  assert.throws(() => addresses("@agent:unknown 核对"), /不存在/);
  assert.throws(() => addresses("@agent:claude_code.txt 核对"), /不存在/);
  assert.throws(() => addresses("@DSH 核对"), /当前不可用/);
  for (const invalid of [
    "person@example.com", "@docs/design.md", "@Claude Code.md", "例子：@Claude Code 检查",
    "> @Claude Code 核对", "`@Claude Code` 核对", "    @Claude Code 核对",
    "@Claude Code @方案搭档", "@Claude Code 不要启动协作",
    "@Claude Code 不要调用 Bot", "@Claude Code 不要启动这个 bot", "@Claude Code 不要调用搭档", "@Claude Code 只是示例", "@Claude Code 不要叫它",
    "请不要 @Claude Code 核对",
  ]) assert.deepEqual(addresses(invalid), [], invalid);

  const directed = "先看材料，再让 @方案搭档 核对，再说明 @Claude Code 的用法。";
  assert.deepEqual(addresses(directed), [pair[1]]);
  assert.deepEqual(addresses(directed, context.selectionFor(directed)), [pair[1]]);
  assert.deepEqual(addresses("把这份清单交给 @Claude Code 核对"), [pair[0]]);
  assert.deepEqual(addresses("把这份清单交给 @Claude Code、@方案搭档 核对"), pair);
  assert.deepEqual(addresses("我看到 @Claude Code 的名字"), []);
  for (const invalid of ["先不要让 @方案搭档 核对", "别 @方案搭档 核对", "Please don't ask @方案搭档 to check",
    "先不要把这份清单交给 @方案搭档 核对", "不要交给 @方案搭档 核对", "暂时别交给 @方案搭档 核对",
    "还在讨论是否交给 @方案搭档 核对", "本轮不要启动，再让 @方案搭档 核对", "查找 @方案搭档 的用法",
    "例如：\n先看材料，再让 @方案搭档 核对",
    "举例说 @方案搭档 核对", "这只是一个示例，先让 @方案搭档 核对", "引用「@方案搭档 核对」",
    "这是 [@方案搭档 的链接](https://example.com)",
    "这是 '@方案搭档 核对' 这段话", "```\n让 @方案搭档 核对\n```",
  ]) {
    assert.deepEqual(addresses(invalid), [], invalid);
    assert.deepEqual(addresses(invalid, context.selectionFor(invalid)), [], invalid);
  }
  const separately = "分别让 @方案搭档 核对记录";
  assert.deepEqual(addresses(separately, context.selectionFor(separately)), [pair[1]]);
  const pickedOnly = "先看材料。\n@方案搭档 核对";
  const marks = context.selectionFor(pickedOnly);
  assert.deepEqual(addresses(pickedOnly, marks), [pair[1]]);
  assert.deepEqual(addresses(pickedOnly, marks, {workspace:"other",owner:"codex"}), []);
  const shifted = "这次" + pickedOnly;
  assert.deepEqual(addresses(shifted, context.shiftSelections(marks, pickedOnly, shifted)), [pair[1]]);
  const erased = pickedOnly.replace("@方案搭档 ", "");
  assert.deepEqual(addresses(erased, context.shiftSelections(marks, pickedOnly, erased)), []);
});

test("明确寻址提交使用单次原生 grant，重试保留同请求标识且回放不重复", async () => {
  const {context} = load();
  vm.runInContext(`
    globalThis.serial = 0;
    globalThis.crypto = {randomUUID: () => "fixture-" + ++serial};
    globalThis.view = {grantScope:"window-one"};
    globalThis.body = {agent:"codex",workspace:"pm",model:"fixture-main",text:"请 @方案搭档 核查",
      collaboration_targets:[{kind:"role",id:"peer"}],attachments:[]};
    globalThis.sent = [];
    request = async (path, options) => {
      sent.push(digest({path,...options}));
      if (options.body.collaboration_targets && sent.length === 2) throw new Error("连接中断");
      return {run_id:"run"};
    };
  `, context);
  await vm.runInContext('submitDirectPayload(view, {text:"普通发送"}, "普通发送")', context);
  assert.equal(context.sent[0].mentionGrant, undefined);
  await assert.rejects(vm.runInContext("submitDirectPayload(view, body, body.text)", context), /本机 OneSteep/);
  assert.equal(context.sent.length, 1);
  vm.runInContext(`
    globalThis.grants = [];
    window.webkit = {messageHandlers:{steepMentionGrant:{postMessage: async (payload) => {
      grants.push(digest(payload));
      return "token-" + grants.length;
    }}}};
  `, context);
  const submit = () => vm.runInContext("submitDirectPayload(view, body, body.text)", context);
  await assert.rejects(submit(), /连接中断/);
  await submit();
  assert.equal(context.sent[1].body.collaboration_request_id, context.sent[2].body.collaboration_request_id);
  for (const index of [0, 1]) {
    assert.equal(context.grants[index].body, context.sent[index + 1].encodedBody);
    assert.equal(context.grants[index].scope, context.sent[index + 1].scope);
    assert.equal(context.sent[index + 1].mentionGrant, "token-" + (index + 1));
  }
  vm.runInContext('body.attachments = ["upload-1"]', context);
  await submit();
  assert.notEqual(context.sent[3].body.collaboration_request_id, context.sent[2].body.collaboration_request_id);
  assert.equal(context.sent[3].body.agent, "codex");
  assert.equal(context.sent[3].body.model, "fixture-main");
  const replay = vm.runInContext(`
    const event = (cursor, text, run_id = "run") => ({cursor,run_id,kind:"delta",text});
    const events = directReplayEvents("run",[event(2,"B"),event(1,"A"),event(22,"外部","other")],
      [event(3,"C"),event(2,"B"),event(3,"C")]);
    const turn = {reply:""};
    direct.runs.set("run", {view:{},turn,cursor:-1});
    events.forEach(directEvent);
    directEvent(event(3,"C"));
    directEvent(event(1,"A"));
    turn.reply;
  `, context);
  assert.equal(replay, "ABC");
});

test("直接对话权限菜单依 Agent 和原会话限制，完全权限绑定本机发送", async () => {
  const {context} = load();
  vm.runInContext(`
    globalThis.fixturePermissionView = {selection:{agent:"codex"},grantScope:"window-one"};
    globalThis.permission = composerPermission(fixturePermissionView);
    permission.sync();
    globalThis.permissionSent = [];
    request = async (path, options) => { permissionSent.push(digest({path,...options})); return {run_id:"run"}; };
  `, context);
  const options = () => context.permission.panel.querySelectorAll(".dsh-permission-option");
  assert.equal(context.permission.trigger.getAttribute("aria-label"), "权限模式：工作区内修改");
  assert.equal(options().length, 3);
  assert.equal(options()[2].disabled, true);
  options()[0].click();
  assert.equal(context.fixturePermissionView.permissionMode, "read_only");
  assert.equal(context.permission.trigger.getAttribute("aria-label"), "权限模式：仅可查看");
  vm.runInContext(`
    fixturePermissionView.thread = {agent:"dsh",sandbox_mode:"workspace-write"};
    permission.sync();
  `, context);
  assert.equal(context.fixturePermissionView.permissionMode, undefined);
  assert.equal(options()[1].disabled, true);
  assert.equal(options()[2].disabled, false);
  assert.equal(options()[3].disabled, true);
  const submit = () => vm.runInContext(`submitDirectPayload(fixturePermissionView,
    {agent:"codex", permission_mode:"full_access", text:"合成测试"}, "合成测试")`, context);
  await assert.rejects(submit(), /本机 OneSteep/);
  assert.equal(context.permissionSent.length, 0);
  vm.runInContext(`
    globalThis.permissionGrants = [];
    window.webkit = {messageHandlers:{steepMentionGrant:{postMessage: async (payload) => {
      permissionGrants.push(digest(payload));
      return "permission-grant";
    }}}};
  `, context);
  vm.runInContext(`
    direct.catalog = {codex:{native_permission_mode:"auto_review"}};
    fixturePermissionView.thread = {agent:"codex", id:"original"};
    permission.sync();
    globalThis.restoredDefault = captureDirectDraft({
      ...fixturePermissionView, text:"合成测试", files:[], paths:[]
    }, {agent:"codex"});
  `, context);
  assert.equal(context.permission.trigger.getAttribute("aria-label"), "权限模式：帮我批准");
  assert.equal(context.restoredDefault.permissionMode, "follow_native");
  assert.equal(context.restoredDefault.threadId, "original");
  await submit();
  assert.equal(context.permissionSent[0].body.collaboration_request_id, undefined);
  assert.equal(context.permissionSent[0].body.permission_mode, "full_access");
  assert.equal(context.permissionSent[0].mentionGrant, "permission-grant");
  assert.equal(context.permissionSent[0].encodedBody, context.permissionGrants[0].body);
  vm.runInContext(`
    fixturePermissionView.thread = {agent:"dsh",sandbox_mode:"danger-full-access",approval_policy:"never"};
    permission.sync();
  `, context);
  assert.equal(context.permission.trigger.getAttribute("aria-label"), "权限模式：选择权限");
  assert.deepEqual(options().map((row) => row.disabled), [true, true, true, false]);
  options()[3].click();
  assert.equal(context.fixturePermissionView.permissionMode, "full_access");
  vm.runInContext(`
    window.webkit = undefined;
    fixturePermissionView.thread = {agent:"claude_code"};
    permission.sync();
  `, context);
  assert.equal(context.fixturePermissionView.permissionMode, undefined);
  assert.deepEqual(options().map((row) => row.disabled), [false, false, true, true]);
});

test("快速结束的回执不等下一帧，仍显示最终文本并复位发送按钮", () => {
  const {context, get} = load();
  const scroller = get("direct-scroll");
  scroller.scrollHeight = 500;
  scroller.scrollTop = 300;
  scroller.clientHeight = 200;
  vm.runInContext(`
    globalThis.paints = [];
    globalThis.cancelledFrames = [];
    globalThis.frames = 0;
    globalThis.controls = [];
    globalThis.requestAnimationFrame = () => ++frames;
    globalThis.cancelAnimationFrame = id => cancelledFrames.push(id);
    refreshThreads = () => {};
    const turn = {reply:"",running:true,element:{paint:()=>paints.push({reply:turn.reply,running:turn.running})}};
    const view = {run:"fixture-run", sync:()=>controls.push(view.run)};
    direct.view = view;
    direct.runs.set(view.run,{view,turn,cursor:-1});
    directEvent({run_id:view.run,cursor:1,kind:"delta",text:"中间文本"});
    directEvent({run_id:view.run,cursor:2,kind:"reply",text:"最终回执"});
    directEvent({run_id:view.run,cursor:3,kind:"done",duration_ms:23});
  `, context);
  assert.equal(context.frames, 1);
  assert.deepEqual(Array.from(context.cancelledFrames), [1]);
  assert.deepEqual(context.digest(context.paints), [{reply:"最终回执",running:false}]);
  assert.deepEqual(Array.from(context.controls), [null]);
});

test("独立 App 仅显示已绑定工作区和可用后台 Agent", async () => {
  const {context, get} = load();
  vm.runInContext(`
    settings.legacy = false;
    settings.collaboration_matrix = null;
    settings.routing = {accounts:{}};
    settings.workflows = {};
    settings.workspaces = undefined;
    settings.models.codex.available = false;
    settings.models.claude_code.available = true;
    workspaceState = {legacy:false, workspaces:[]};
    request = async () => settings;
    renderList = clearImages = () => {};
    createComposer = () => ({key:"new", form:el("form"), input:el("textarea"), update() {}});
  `, context);
  await vm.runInContext("openNewChat()", context);
  assert.equal(get("detail").querySelector(".workspace-guide").querySelectorAll("button").length, 2);
  vm.runInContext(`
    workspaceState.workspaces = [{id:"ws-example",name:"已有项目",path:"/fixture/已有项目",legacy:false}];
    renderSettings(settings);
    globalThis.standaloneDraft = getDraft("new");
  `, context);
  await vm.runInContext("openNewChat()", context);
  const field = get("detail").querySelector(".new-task-fields").querySelector("select");
  assert.equal(field.value, "ws-example");
  const roles = get("detail").querySelector(".new-task-roles").querySelector("select");
  assert.deepEqual(roles.children.map((option) => option.value), ["auto", "claude_code", "dsh"]);
  assert.equal(context.standaloneDraft.mode, "direct");
  assert.equal(context.standaloneDraft.roleOverrides, null);
  assert.equal(get("settings-body").querySelector(".collab-form"), undefined);
  assert.equal(get("settings-body").querySelector(".workspace-collab-toolbar"), undefined);
});

test("App 没有针对单一客户端的状态侧栏或弹窗", () => {
  assert.doesNotMatch(markup, /foreground-(inbox|dialog)|Antigravity 协作/);
  assert.doesNotMatch(source, /foreground-delegation|updateForegroundCount|openForegroundRequests/);
});

test("直接对话子 Agent 行用 SVG 表示状态，按组显示运行计数", () => {
  const {context, get} = load();
  context.document.addEventListener = () => {};
  vm.runInContext(readFileSync(new URL("../ui/direct-subagents.js", import.meta.url), "utf8"), context);
  const groups = vm.runInContext(`(() => {
    const build = statuses => window.directSubagents.turnControl({}, {subagent_calls: statuses.map((status, index) => ({
      task_name: "/root/task" + index, label: "任务" + index, status
    }))});
    return [build(["unknown"]), build(["started","completed"]), build(["failed","stopped"])];
  })()`, context);
  const main = get("direct-main");
  main.append(...groups);
  const title = group => group.querySelector(".direct-subagents-group-title")?.textContent;
  assert.equal(title(groups[0]), undefined);
  assert.equal(title(groups[1]), "2 个子 Agent · 1 运行中");
  assert.equal(title(groups[2]), "2 个子 Agent · 已全部结束");
  const rows = main.querySelectorAll(".direct-subagents-row");
  const statusIcons = rows.map(row => row.querySelector(".direct-subagents-row-status"));
  assert.deepEqual(statusIcons.map(svg => svg.dataset.state), ["unknown", "started", "completed", "failed", "stopped"]);
  assert.ok(statusIcons.every(svg => svg.tag === "svg" && /<(path|circle)/.test(svg.innerHTML)));
  assert.ok(rows.every(row => row.tag === "button" && row.getAttribute("aria-pressed") === "false"));
  assert.doesNotMatch(main.textContent, /\p{Extended_Pictographic}/u);
});

test("回复显示目录模型名，缺少目录时保留去前缀的模型 ID", () => {
  const {context} = load();
  vm.runInContext(`direct.catalog = {codex: {models: [
    {id:"local/claude-opus-5-5", label:"Claude Opus 5.5 · 来源"},
    {id:"gpt-6.2-sol"}
  ]}}`, context);
  assert.equal(vm.runInContext('replyModelName("devin/claude-opus-5-5", "codex")', context), "Claude Opus 5.5");
  assert.equal(vm.runInContext('replyModelName("gpt-6.2-sol", "codex")', context), "GPT-6.2-Sol");
  assert.equal(vm.runInContext('replyModelName("devin/swe-2[1m]", "codex")', context), "swe-2");
});

test("直接对话和面板的子 Agent 选中状态双向同步，关闭面板清除高亮", async () => {
  const {context, get} = load();
  context.document.addEventListener = () => {};
  context.AbortController = AbortController;
  context.setInterval = setInterval;
  context.clearInterval = clearInterval;
  let next;
  context.setTimeout = callback => { next = callback; return callback; };
  context.clearTimeout = timer => { if (timer === next) next = null; };
  vm.runInContext(readFileSync(new URL("../ui/direct-subagents.js", import.meta.url), "utf8"), context);
  const scroll = get("direct-scroll");
  Object.assign(scroll, {scrollHeight:1000, clientHeight:500, scrollTop:250});
  const turnList = get("direct-turns");
  const view = vm.runInContext(`(() => {
    workspaceState = {workspaces:[{id:"pm", path:"/fixture/pm"}]};
    const children = [{id:"alpha", name:"Alpha", status:"started", description:"负责检查原始资料与公开记录。"},
      {id:"beta", name:"Beta", status:"stopped"}];
    request = async () => ({parent:"parent", children});
    const turns = [{subagent_calls:[{child_id:"alpha", label:"Alpha", description:children[0].description}, {child_id:"beta"}]}];
    return direct.view = {thread:{agent:"codex", id:"parent"}, workspace:"pm", turns, text:"未发送的草稿"};
  })()`, context);
  const controller = context.window.directSubagents;
  controller.sync(view);
  turnList.append(controller.turnControl(view, view.turns[0]));
  next();
  await new Promise(setImmediate);

  const selected = control => control.getAttribute("aria-pressed") === "true";
  const current = control => control.getAttribute("aria-current");
  const description = "负责检查原始资料与公开记录。";
  const assertDescription = row => {
    assert.equal(row.querySelector(".direct-subagents-name").textContent, "Alpha");
    assert.deepEqual(row.querySelectorAll(".direct-subagents-description").map(node => node.textContent), [description]);
    assert.equal(row.title, description);
  };
  const rows = () => turnList.querySelectorAll(".direct-subagents-inline-control");
  assert.deepEqual(rows().map(current), [undefined, undefined]);
  assertDescription(rows()[0]);
  rows()[0].click();
  const panel = get("direct-main").querySelector(".direct-subagents-panel");
  const choices = () => panel.querySelectorAll(".direct-subagents-choice");
  assert.equal(panel.hidden, false);
  assert.deepEqual(rows().map(selected), [true, false]);
  assert.deepEqual(choices().map(selected), [true, false]);
  assert.deepEqual(rows().map(current), ["true", undefined]);
  assertDescription(choices()[0]);
  choices()[1].click();
  assert.deepEqual(rows().map(selected), [false, true]);
  assert.deepEqual(choices().map(selected), [false, true]);
  assert.deepEqual(rows().map(current), [undefined, "true"]);
  controller.close();
  assert.equal(panel.hidden, true);
  assert.deepEqual(rows().map(selected), [false, false]);
  assert.deepEqual(rows().map(current), [undefined, undefined]);
  assert.equal(view.text, "未发送的草稿");
  assert.equal(scroll.scrollTop, 250);
});

test("归档记录展示旧目标及同一任务的附件，历史待答问题只读", async () => {
  const {context} = load();
  const view = vm.runInContext(`
    globalThis.downloads = [];
    download = async (path, name) => downloads.push([path, name]);
    chatBody({
      id:"old", legacy_readonly:true, legacy_body_json:'{"goal":"历史目标"}',
      messages:[], materials:[], nodes:[], actions:[], outbox:[],
      questions:[{status:"pending", prompt_text:"旧问题"}],
      archive_evidence:[
        {name:"报告", download_url:"/api/v2/tasks/old/archive-evidence/artifacts/result"},
        {name:"其他任务附件", download_url:"/api/v2/tasks/other/archive-evidence/artifacts/result"}
      ]
    });
  `, context);
  assert.match(view.textContent, /历史目标/);
  assert.match(view.textContent, /已归档/);
  const buttons = view.querySelectorAll("button");
  assert.deepEqual(buttons.map(button => button.textContent), ["报告"]);
  await buttons[0].click();
  assert.deepEqual(context.digest(context.downloads), [["/v2/tasks/old/archive-evidence/artifacts/result", "报告"]]);
});

function persistentPickerFixture(native = false) {
  const {context, get} = load(false, native);
  const run = code => vm.runInContext(code, context);
  Object.assign(context, {Event});
  vm.runInContext(readFileSync(new URL("../ui/native-goals.js", import.meta.url), "utf8"), context);
  run(`
    direct.catalog = settings.models;
    direct.catalog.codex.models.unshift({id:"fixture-capable", label:"原生测试模型",
      supports_persistent:true, efforts:["high","ultra"], default_effort:"high"});
    direct.catalog.codex.default_model = "fixture-capable";
    direct.catalog.codex.default_effort = "ultra";
    direct.catalog.codex.fast_mode = true;
    globalThis.docLink = (path, line, name) => el('span', null, name);
    globalThis.view = emptyDirectView("pm");
    direct.view = view;
    createDirectContextIndicator = () => ({host:el("div"), sync() {}});
    renderDirect = () => {};
    globalThis.calls = [];
    globalThis.posts = [];
    submitDirectPayload = async (_view, body) => {
      posts.push(body);
      return {run_id:"fixture-run-" + posts.length};
    };
    request = async (path, opts = {}) => {
      calls.push([path,opts.body]);
      if (path.startsWith("/v2/direct/goal")) return {supported:true,goal:null};
      if (path.startsWith("/v2/direct/mention-targets")) return {
        targets:[{kind:"agent",id:"claude_code",label:"Claude Code",available:true}]};
      throw new Error("额外调用 "+path);
    };
    renderDirectComposer(view);
  `);
  const container = get('direct-composer');
  const select = s => container.querySelector(s);
  const input = select('.dsh-composer-input');
  input.isConnected = true;
  context.document.activeElement = input;
  function type(text) {
    const input = select('.dsh-composer-input');
    input.value = text;
    input.setSelectionRange(text.length, text.length);
    input.fire("input");
  }
  async function send(text) {
    if (text !== undefined) type(text);
    select("form").fire("submit");
    await new Promise(setImmediate);
  }
  return {context, run, select, input, type, send};
}

test("持续开关独立于快速模式、角色档位及权限，关闭后还原此前强度", () => {
  const {run, select, context} = persistentPickerFixture();
  const button = select('.dsh-persistent-trigger');
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(button.hidden, false);
  select('.effort-popover').querySelectorAll('.dsh-option').find(n=>n.textContent==='High').click();
  run('view.permissionMode="read_only"');
  button.click();
  assert.equal(context.view.selection.persistent, true);
  assert.equal(context.view.selection.effort, "high");
  assert.equal(context.view.selection.fast_mode, true);
  assert.equal(context.view.permissionMode, "read_only");
  assert.equal(select('.effort-popover').querySelectorAll('.dsh-option').length, 0);
  assert.equal(select('.dsh-effort-trigger').textContent, "持续");
  assert.equal(run("directEffort(view.selection)"), "persistent");
  assert.equal(run("direct.catalog.codex.models[0].efforts.includes('persistent')"), false);
  select('.dsh-persistent-settings').querySelector('.dsh-switch').click();
  assert.equal(run("directEffort(view.selection)"), "high");
  assert.equal(select('.dsh-effort-trigger').textContent, "High");
  assert.equal(context.view.selection.fast_mode, true);
  assert.equal(context.view.permissionMode, "read_only");
});

test("持续命令移除前缀后准确发送一次，保留引用、文件、粘贴材料和明确点名", async () => {
  const {context, run, type, send} = persistentPickerFixture();
  const text = "/goal @Claude Code 核对清单";
  type(text);
  run(`
    view.quotes = ["引用中的 /persistent 和 @不派工"];
    view.paths = [{name:"清单.md",path:"/fixture/清单.md",kind:"file"}];
    view.materials = [{id:"a",at:view.text.length,text:"（附件摘要）"}];
    view.permissionMode = "read_only";
    view.collaborationSelections = [{kind:"agent",id:"claude_code",start:6,end:18,
      text:"@Claude Code",scope:JSON.stringify(directCollaborationScope(view))}];
  `);
  await send();
  assert.equal(context.posts.length, 1);
  const body = context.posts[0];
  assert.equal(body.effort, 'persistent');
  assert.equal(Object.hasOwn(body,'persistent'), false);
  assert.equal(body.text, '> 引用中的 /persistent 和 @不派工\n\n@Claude Code 核对清单（附件摘要）');
  assert.equal(body.permission_mode, 'read_only');
  assert.equal(body.context_paths[0].path, '/fixture/清单.md');
  assert.equal(body.collaboration_targets[0].id, 'claude_code');
  assert.equal(context.calls.filter(([path])=>path.startsWith('/v2/direct/goal')).length, 0);
});

test("持续和旧目标命令只走各自入口，DSH 及不支持的 Codex 模型保持原路径", async () => {
  const {context, run, send, input} = persistentPickerFixture();
  for (const command of ['/persistent', '/persistent off', '/持续', '/持续 关闭', '/goal']) {
    await send(command);
    assert.equal(input.value, "");
  }
  assert.equal(context.posts.length, 0);
  assert.equal(context.calls.length, 0);
  assert.equal(context.view.selection.persistent, true);
  for (const [text,expected] of [['/goal clear','clear'],['/目标 暂停','pause'],['/goal resume','resume'],
       ['/目标 编辑 原目标','edit'],['/目标 旧目标','create']]) {
    await send(text);
    assert.equal(context.calls.at(-1)[1].action, expected);
  }
  assert.equal(context.posts.length, 0);
  for (const agent of ['dsh','codex']) {
    run('view.selection={agent:"'+agent+'", model:direct.catalog["'+agent+'"].models.at(-1).id}; view.syncCatalog()');
    await send('/goal 保存旧目标');
    assert.equal(context.calls.at(-1)[1].action, 'create');
    assert.equal(context.calls.at(-1)[1].agent, agent);
    await send('/persistent 保留未发送正文');
    assert.equal(input.value,'/persistent 保留未发送正文');
    assert.equal(context.posts.length, 0);
  }
});

test("普通引文与相近命令不启用持续，原生续聊关闭时显式发送普通强度", async () => {
  const {context, run, select, send} = persistentPickerFixture();
  for (const text of ["> /goal 引文", "`/persistent`", "/persistentx test", "说明 /持续", "/goalkeeper test"]) {
    assert.equal(run("directCommand("+JSON.stringify(text)+",null,view.selection)"),null);
  }
  run(`view.thread={id:"original",agent:"codex"}; view.selection={agent:"codex", model:"fixture-capable", effort:"persistent"};
      renderDirectComposer(view)`);
  assert.equal(select('.dsh-persistent-trigger').getAttribute('aria-pressed'),'true');
  select('.dsh-persistent-trigger').click();
  await send("继续原会话");
  assert.equal(context.posts[0].thread_id, 'original');
  assert.equal(context.posts[0].effort, 'ultra');
});

test("草稿恢复时能力已丢失，禁止静默降档并允许关闭持续后继续", async () => {
  const {run, context, select, send, input} = persistentPickerFixture();
  select('.dsh-persistent-trigger').click();
  run('delete direct.catalog.codex.models[0].supports_persistent; view.syncCatalog()');
  await send('恢复的草稿');
  assert.equal(context.posts.length,0);
  assert.equal(input.value,'恢复的草稿');
  assert.match(select('.error').textContent,/不支持持续模式/);
  select('.dsh-persistent-trigger').click();
  await send();
  assert.equal(context.posts[0].effort,'ultra');
});

test("只有支持的 Codex 模型挂载持续图标、菜单开关和斜杠选项", () => {
  const {run,select,type,context} = persistentPickerFixture();
  run(`
    direct.catalog.antigravity = {available:true,default_model:"fixture-agy",models:[{id:"fixture-agy",efforts:["high"]}]};
    for (const agent of ["claude_code", "antigravity", "dsh"]) {
      for (const row of direct.catalog[agent].models) {
        row.supports_persistent = true;
        row.efforts.push("persistent");
      }
    }
  `);
  type("/p");
  assert.ok(select(".dsh-goal-command-popover").textContent.includes("持续模式"));
  type("");
  select(".dsh-persistent-trigger").click();
  for (const agent of ["Claude Code","Antigravity","DSH"]) {
    const row = select(".dsh-segments").children.find(n=>n.textContent===agent);
    row.click();
    assert.equal(context.view.selection.persistent, undefined);
    assert.equal(select(".dsh-persistent-trigger"), undefined);
    assert.equal(select(".dsh-persistent-settings"), undefined);
    assert.doesNotMatch(select(".effort-popover").textContent,/持续|persistent/i);
    type("/p");
    assert.equal(select(".dsh-goal-command-popover").hidden,true);
    assert.doesNotMatch(select(".dsh-goal-command-popover").textContent,/持续模式/);
    type("");
  }
  select(".dsh-segments").children.find(n=>n.textContent==="Codex").click();
  assert.equal(select(".dsh-persistent-trigger").getAttribute("aria-pressed"),"false");
  select(".dsh-model-list").children.at(-1).click();
  assert.equal(select(".dsh-persistent-trigger"),undefined);
});

test("未加载目录、旧草稿能力失效或只有配置默认值时，/goal 不误写旧目标", async () => {
  for (const prepare of [
    'direct.catalog=null',
    'view.selection.model="unknown"; view.syncCatalog()',
    'view.selection.persistent=true; delete direct.catalog.codex.models[0].supports_persistent; view.syncCatalog()',
    'direct.catalog.codex.models[0].from_config_only=true; delete direct.catalog.codex.models[0].supports_persistent'
  ]) {
    const {run,input,context,send,select} = persistentPickerFixture();
    run(prepare);
    await send("/goal 原文保留");
    assert.equal(input.value, "/goal 原文保留");
    assert.equal(context.posts.length, 0);
    assert.equal(context.calls.length, 0);
    assert.match(select(".error").textContent, /草稿已保留/);
  }
});

test("缩进代码保留前导空格，不启动持续或意外点名", async () => {
  for (const [text,effort,expected] of [
    ["    /persistent 例子", "ultra", "    /persistent 例子"],
    ["\t/goal 例子", "ultra", "\t/goal 例子"],
    ["/goal\n    @Claude Code 示例", "persistent", "    @Claude Code 示例"],
    ["/persistent\n    @Claude Code 示例", "persistent", "    @Claude Code 示例"],
    ["/持续     @Claude Code 示例", "persistent", "    @Claude Code 示例"]
  ]) {
    const {context,send} = persistentPickerFixture();
    await send(text);
    assert.equal(context.posts[0].effort,effort);
    assert.equal(context.posts[0].text,expected);
    assert.equal(context.posts[0].collaboration_targets,undefined);
  }
});

test("队列取回编辑还原持续选择，重开后不能用输入框完全权限覆盖只读消息", async () => {
  const {run,context,select} = persistentPickerFixture();
  run(`
    view.thread={agent:"codex",id:"queue-test"};
    view.permissionMode="read_only";
    view.text="继续验收";
    view.selection.persistent=true;
    globalThis.queued=captureDirectDraft(view,view.selection);
    queued.restored=true;
    clearDirectDraft(view);
    view.pending=[queued];
    view.selection.persistent=false;
    view.permissionMode="full_access";
    renderDirectComposer(view);
  `);
  select(".direct-followup-row").querySelectorAll("button").find(n=>n.getAttribute("aria-label")==="编辑排队消息").click();
  assert.equal(context.view.selection.persistent,true);
  assert.equal(context.view.permissionMode,"read_only");
  assert.equal(select('.dsh-composer-input').value,'继续验收');
  await run(`
    view.pending = [queued];
    view.permissionMode="full_access";
    sendDirectDraft(view,queued,true)
  `);
  assert.equal(context.posts[0].permission_mode,"read_only");
  assert.equal(context.posts[0].effort,"persistent");
  assert.equal(run('directDraftPermission(view,{...queued,permissionMode:"full_access",permissionSelectionVersion:undefined})'),undefined);
});

test("首次渲染早于模型目录时，切换持续模式及切回 Codex 不改变原快速设置", () => {
  for (const fast of [false,true]) {
    const {context,run} = persistentPickerFixture();
    run(`
      const actual = direct.catalog;
      actual.codex.fast_mode = ${fast};
      direct.catalog = null;
      globalThis.cold = emptyDirectView("pm");
      globalThis.coldPicker = composerModel(cold);
      direct.catalog = actual;
      coldPicker.refresh();
    `);
    const picker=context.coldPicker;
    assert.equal(picker.value().fast_mode, fast);
    picker.setPersistent(true);
    assert.equal(picker.value().fast_mode, fast);
    const change = label=>picker.panel.querySelectorAll(".dsh-segment").find(n=>n.textContent===label).click();
    change("DSH");
    change("Codex");
    assert.equal(picker.value().fast_mode, fast);
    assert.equal(picker.value().persistent, undefined);
    assert.equal(context.posts.length,0);
  }
});

test("首屏目录加载与窗口聚焦重叠时，保留草稿中明确关闭的快速模式", async () => {
  const {run,context}=persistentPickerFixture();
  run(`
    globalThis.actualCatalog = direct.catalog;
    direct.catalog = null;
    globalThis.focusCallback = null;
    window.addEventListener = (kind, listener) => { if (kind==="focus") focusCallback=listener; };
    globalThis.loadCount = 0;
    request = () => {
      loadCount++;
      return new Promise(resolve => { globalThis.resolveModels = resolve; });
    };
    globalThis.restored = emptyDirectView("pm");
    restored.selection = {agent:"codex", model:"fixture-capable", fast_mode:false, persistent:true};
    direct.view = restored;
    globalThis.restoredPicker = composerModel(restored);
    restoredPicker.trigger.isConnected = true;
    restored.syncCatalog = restoredPicker.refresh;
    hydrateDirectComposer(restored);
    globalThis.focused = focusCallback();
    resolveModels(actualCatalog);
  `);
  await context.focused;
  await new Promise(setImmediate);
  assert.equal(context.loadCount,1);
  assert.equal(context.restoredPicker.value().fast_mode,false);
  assert.equal(context.restoredPicker.value().persistent,true);
});

test("桌面端首次取得不完整的 Codex 目录时自动补查一次，迟到回执不重选其他 Agent", async () => {
  for (const switched of [true, false]) {
    const {context,run}=persistentPickerFixture(true);
    run(`
      const available=direct.catalog;
      const partial=JSON.parse(JSON.stringify(available));
      partial.codex.models = [{id:"fixture-capable",efforts:["ultra"],from_config_only:true}];
      globalThis.catalogPaths=[];
      request=async path=>{
        catalogPaths.push(path);
        if(path==="/v2/models")return partial;
        return new Promise(resolve=>{globalThis.completeCatalog = () => resolve(available);});
      };
      view.selection={agent:"codex"};
      direct.catalog=null;
      globalThis.applied=0;
      view.syncCatalog=()=>applied++;
      hydrateDirectComposer(view);
      hydrateDirectComposer(view);
    `);
    await new Promise(setImmediate);
    assert.deepEqual([...context.catalogPaths], ["/v2/models","/v2/models?refresh=codex"]);
    const before=context.applied;
    if (switched) run('view.selection={agent:"dsh",model:"follow_client"}');
    context.completeCatalog();
    await new Promise(setImmediate);
    assert.equal(context.applied,before + (switched ? 0 : 1));
    assert.equal(context.view.selection.agent,switched ? "dsh" : "codex");
    assert.equal(run('direct.catalog.codex.models[0].supports_persistent'),true);
    assert.equal(context.posts.length,0);
  }
});
