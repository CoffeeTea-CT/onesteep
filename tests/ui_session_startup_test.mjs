import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8").replace(/\nstart\(\);\s*$/, "");

class Element {
  value = "";
  children = [];
  classList = {add() {}, toggle() {}};
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener() {}
  setAttribute() {}
  removeAttribute() {}
  get textContent() { return this.children.map((child) => child instanceof Element ? child.textContent : child).join(""); }
  set textContent(value) { this.children = [value]; }
}

function fixture(timers = {}) {
  const elements = new Map();
  const requests = [];
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const context = vm.createContext({
    AbortController, URLSearchParams, crypto, setTimeout, clearTimeout, ...timers, window: {}, navigator: {userAgent: ""},
    document: {getElementById: get, createElement: () => new Element()},
    localRequest(url, options) {
      return new Promise((resolve) => requests.push({url, signal: options?.signal, scope: options?.scope, resolve}));
    }
  });
  vm.runInContext(source, context);
  const run = (script) => vm.runInContext(script, context);
  run(`
    token = "fixture";
    request = localRequest;
    renderDirect = () => { globalThis.lastRendered = direct.view.turns.map(turn => turn.reply).join(" "); };
    renderDirectComposer = () => {};
  `);
  return {get, run, requests};
}

const row = {agent: "claude_code", id: "fixture", workspace: "pm", title: "原生会话"};
const flush = () => new Promise(setImmediate);

test("慢索引先显示已读会话，同一请求完成后补齐，其余窗口的迟到进度不覆盖结果", async () => {
  const timers = [];
  const {get, run, requests} = fixture({setTimeout:fn => { timers.push(fn); return timers.length; }, clearTimeout(){}});
  const finished = run("refreshThreads()");
  const progress = timers.shift()();
  assert.equal(requests[1].url, "/v2/direct/list-progress");
  assert.equal(requests[0].scope, requests[1].scope);
  assert.ok(requests[0].scope);
  requests[1].resolve([row]);
  await progress;
  assert.match(get("thread-list").textContent, /原生会话/);
  assert.equal(run("direct.threadRequest.partial"), true);
  const late = timers.shift()();
  requests[0].resolve([{...row,title:"最终会话"}]);
  await finished;
  requests[2].resolve([{...row,title:"迟到预览"}]);
  await late;
  assert.match(get("thread-list").textContent, /最终会话/);
  assert.doesNotMatch(get("thread-list").textContent, /迟到预览/);
});

test("Agent 与目录共同限定最近会话，迟到的其他 Agent 结果不能覆盖列表", async () => {
  const {get, run, requests} = fixture();
  run('direct.workspace = "pm"; direct.agentFilter = "codex"; refreshThreads()');
  run('direct.agentFilter = "claude_code"; refreshThreads(); refreshThreads()');
  assert.equal(requests.length, 2);
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests[1].url, "/v2/direct/threads?workspace=pm&limit=60&agent=claude_code");
  requests[1].resolve([row]);
  await flush();
  requests[0].resolve([{...row, title:"迟到的 Codex 结果"}]);
  await flush();
  assert.match(get("thread-list").textContent, /原生会话/);
  assert.doesNotMatch(get("thread-list").textContent, /迟到/);
});

test("首屏会话和历史先于未返回的模型目录显示", async () => {
  const {get, run, requests} = fixture();
  run("openNewDirect()");
  assert.match(get("thread-list").textContent, /正在读取本机会话/);
  const [list, models] = requests;
  assert.equal(list.url, "/v2/direct/threads?workspace=all&limit=60");
  assert.equal(models.url, "/v2/models");

  list.resolve([row]);
  await flush();
  assert.match(get("thread-list").textContent, /原生会话/);
  const started = run('loadDirectThread("claude_code", "fixture")');
  assert.equal(requests.length, 3);
  assert.equal(requests[2].url, "/v2/direct/threads/claude_code/fixture?media=lazy");
  requests[2].resolve({...row, turns: [{reply: "已经可以阅读历史"}]});
  assert.equal(await started, true);
  assert.equal(run("lastRendered"), "已经可以阅读历史");
  assert.equal(requests.length, 3);
  models.resolve({});
  await flush();
});

test("会话刷新按工作区合并请求，旧回执无法覆盖新列表", async () => {
  const {get, run, requests} = fixture();
  run("refreshThreads(); refreshThreads()");
  assert.equal(requests.length, 1);
  run('direct.workspace = "pm"; refreshThreads()');
  assert.equal(requests.length, 2);
  assert.equal(requests[0].signal.aborted, true);
  requests[1].resolve([row]);
  await flush();
  requests[0].resolve([{...row, title: "已经切出的响应"}]);
  await flush();
  assert.match(get("thread-list").textContent, /原生会话/);
  assert.doesNotMatch(get("thread-list").textContent, /已经切出的响应/);

  run("refreshThreads(); refreshThreads(true)");
  assert.equal(requests.length, 4);
  assert.equal(requests[2].signal.aborted, true);
  requests[3].resolve([{...row, title: "本轮新增会话"}]);
  await flush();
  assert.match(get("thread-list").textContent, /本轮新增会话/);
});

test("连续打开会话撤回旧请求且拒绝迟到结果，每次原图引用绑定对应作用域", async () => {
  const {get, run, requests} = fixture();
  run('direct.catalog = {codex:{},claude_code:{}}');
  const previous = run('loadDirectThread("claude_code", "fixture")');
  assert.match(get("direct-load-status").textContent, /正在打开/);
  const latest = run('loadDirectThread("codex", "new")');
  assert.equal(requests[0].signal.aborted, true);
  assert.ok(requests[0].scope && requests[1].scope && requests[0].scope !== requests[1].scope);
  requests[1].resolve({agent:"codex",id:"new",workspace:"pm",turns:[{reply:"正在阅读的新对话"}]});
  assert.equal(await latest, true);
  assert.equal(get("direct-load-status").hidden, true);
  assert.equal(run("lastRendered"), "正在阅读的新对话");
  requests[0].resolve({...row, turns:[{reply:"迟到的旧对话"}]});
  assert.equal(await previous, false);
  assert.equal(run("lastRendered"), "正在阅读的新对话");
  assert.equal(requests.length, 2);
});

test("回切使用当前绑定和已展示的原生版本，轻量回执沿用历史及草稿", async () => {
  const {run, requests} = fixture();
  run(`
    direct.catalog = {claude_code:{}};
    document.hidden = true;
    workspaceState = {workspaces:[{id:"pm",name:"验证目录",path:"/fixture"}],draft_bindings:{pm:"1:1"}};
  `);
  const first = run('loadDirectThread("claude_code", "fixture")');
  const revision = "a".repeat(64);
  requests[0].resolve({...row, turns:[{reply:"同一版本的正文"}], history_revision:revision});
  assert.equal(await first, true);
  run('direct.view.text = "保留草稿"; globalThis.original = direct.view.turns');
  const reopen = run('loadDirectThread("claude_code", "fixture")');
  assert.match(requests[1].url, new RegExp(`known_revision=${revision}`));
  assert.equal(requests[0].scope, requests[1].scope);
  requests[1].resolve({...row, unchanged:true, history_revision:revision});
  assert.equal(await reopen, true);
  assert.equal(run('direct.view.text'), "保留草稿");
  assert.equal(run('direct.view.turns === original'), true);
  assert.equal(requests.length, 2);
});

test("续取图片引用要求相同会话版本、目录身份和窗口作用域", async () => {
  const {run, requests} = fixture();
  run(`
    workspaceState = {workspaces:[{id:"pm",name:"验证目录",path:"/fixture"}],draft_bindings:{pm:"1:1"}};
    const imageView = emptyDirectView("pm");
    const imageTurn = {images:["/v2/direct/media/expired"]};
    imageView.thread = {id:"fixture",agent:"codex",history_revision:"old"};
    imageView.turns = [imageTurn];
    direct.view = imageView;
  `);
  const first = run('renewDirectMedia(imageView, imageTurn, 0)');
  assert.equal(requests[0].scope, run('imageView.grantScope'));
  assert.doesNotMatch(requests[0].url, /known_revision/);
  requests[0].resolve({id:"fixture",agent:"codex",workspace:"pm",history_revision:"old",
    turns:[{images:["/v2/direct/media/current"]}]});
  assert.equal(await first, "/v2/direct/media/current");
  const late = run('renewDirectMedia(imageView, imageTurn, 0)');
  run('workspaceState.draft_bindings.pm = "2:1"');
  requests[1].resolve({id:"fixture",agent:"codex",workspace:"pm",history_revision:"old",
    turns:[{images:["/v2/direct/media/wrong-window"]}]});
  await assert.rejects(late, /会话已变化/);
});
