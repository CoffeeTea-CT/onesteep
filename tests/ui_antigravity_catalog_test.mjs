import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8").replace(/\nstart\(\);\s*$/, "");

class Element {
  children = [];
  classList = {add() {}, toggle() {}};
  isConnected = true;
  value = "";
  handlers = new Map();
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, handler) { this.handlers.set(name, [...(this.handlers.get(name) || []), handler]); }
  fire(name, event = {}) { this.handlers.get(name)?.forEach((handler) => handler(event)); }
  setAttribute() {}
  removeAttribute() {}
  get textContent() { return this.children.map((child) => child instanceof Element ? child.textContent : child).join(""); }
}

function fixture() {
  const requests = [];
  const context = vm.createContext({
    window: {}, navigator: {userAgent: "SteepNative"},
    document: {createElement: () => new Element(), getElementById: () => new Element()},
    AbortController, clearTimeout,
    setTimeout(fn, ms) { return ms === 3500 ? setTimeout(fn, ms) : queueMicrotask(fn); },
    testRequest(url, {signal}) {
      return new Promise((resolve, reject) => {
        requests.push({url, resolve, reject, signal});
        signal.addEventListener("abort", () => reject(new Error("aborted")));
      });
    }
  });
  vm.runInContext(source, context);
  const run = (script) => vm.runInContext(script, context);
  run(`
    request = testRequest;
    icon = () => document.createElement("span");
    composerPopover = (_name, trigger) => ({trigger, panel: document.createElement("div")});
    direct.catalog = {
      antigravity: {available: true, default_model: "follow_client", loading: false,
        models: [{id: "follow_client", label: "跟随客户端", efforts: []}]},
      codex: {available: true, default_model: "gpt-fixture",
        models: [{id: "gpt-fixture", label: "Codex fixture", efforts: ["medium"]}]}
    };
    globalThis.initialCatalog = direct.catalog;
    globalThis.picker = composerModel({selection: {agent: "codex"}});
    globalThis.role = rolePicker(direct.catalog, {agent: "antigravity", model: "follow_client"},
      {agents: {antigravity: "Antigravity"}, followClient: true});
  `);
  return {requests, run, original: run("initialCatalog")};
}

const flush = () => new Promise(setImmediate);
const load = "/v2/models?agent=antigravity&refresh=antigravity";
const poll = "/v2/models?agent=antigravity";
const retry = "/v2/models?agent=antigravity&refresh=retry";
const clickAgent = (run, name) => run(`picker.panel.children.flatMap((row) => row.children)
  .find((child) => child.textContent === "${name}").fire("click")`);

test("Antigravity 首次加载失败后可在同一弹层重试，成功后复用模型列表", async () => {
  const {requests, run, original} = fixture();
  assert.equal(requests.length, 0);
  run('role.element.children[1].children.find((child) => typeof child === "object").fire("focus")');
  assert.equal(requests.length, 0);
  run('picker.trigger.fire("click")');
  assert.deepEqual(requests.map(({url}) => url), [load]);
  requests[0].resolve({...original, antigravity: {...original.antigravity, loading: true}});
  await new Promise(setImmediate);
  run(`
    const segment = picker.panel.children.flatMap((row) => row.children)
      .find((child) => child.textContent === "Antigravity");
    segment.fire("click");
  `);
  run('picker.trigger.fire("click")');
  assert.match(run("picker.panel.textContent"), /跟随客户端.*正在加载模型…/);
  assert.deepEqual(requests.map(({url}) => url), [load, poll]);
  requests[1].resolve(original);
  await new Promise(setImmediate);
  assert.match(run("picker.panel.textContent"), /跟随客户端.*重试读取模型/);
  run(`picker.panel.children.flatMap((row) => row.children)
    .find((child) => child.textContent === "重试读取模型").fire("click");`);
  assert.equal(requests[2].url, retry);
  requests[2].resolve({...original, antigravity: {...original.antigravity, models: [
    ...original.antigravity.models, {id: "gemini-4-neon", label: "Gemini 4 Neon", efforts: ["low", "xhigh"]}
  ]}});
  await new Promise(setImmediate);
  assert.match(run("picker.panel.textContent"), /Gemini 4 Neon/);
  assert.doesNotMatch(run("picker.panel.textContent"), /正在加载模型/);
  run('picker.trigger.fire("click")');
  assert.equal(run("picker.value().model"), "follow_client");
  assert.equal(requests.length, 3);
});

test("轮询达到上限时结束加载，可在原弹层重新读取", async () => {
  const {run, requests, original} = fixture();
  run('picker.trigger.fire("click")');
  clickAgent(run, "Antigravity");
  for (let i = 0; i < 20; i++) {
    requests[i].resolve({antigravity: {...original.antigravity, loading: true}});
    await flush();
  }
  assert.equal(requests.length, 20);
  assert.equal(run("direct.agyCatalogRequest"), null);
  assert.doesNotMatch(run("picker.panel.textContent"), /正在加载模型/);
  clickAgent(run, "重试读取模型");
  assert.equal(requests[20].url, retry);
  requests[20].reject(new Error("连接重置"));
  await flush();
  assert.match(run("picker.panel.textContent"), /重试读取模型/);
  assert.equal(run("picker.value().model"), "follow_client");
});

test("客户端启动预取和弹层共享读取，请求超时后可恢复", async () => {
  const {run, requests, original} = fixture();
  run(`
    globalThis.deadlines = [];
    const schedule = setTimeout;
    setTimeout = (fn, ms) => ms === 3500 ? deadlines.push(fn) : schedule(fn, ms);
    direct.catalog = null;
    direct.view = {selection:{agent:"codex"}};
    hydrateDirectComposer(direct.view);
  `);
  requests[0].resolve(original);
  await flush();
  assert.equal(requests[1].url, load);
  run('picker.trigger.fire("click")');
  clickAgent(run, "Antigravity");
  assert.equal(requests.length, 2);
  run("deadlines.at(-1)()");
  await flush();
  assert.equal(requests[1].signal.aborted, true);
  assert.match(run("picker.panel.textContent"), /重试读取模型/);
  assert.equal(run("direct.agyCatalogRequest"), null);
});

test("旧的全量响应不能覆盖新列表，切换 Agent 后迟到的结果不改当前选择", async () => {
  const {run, requests, original} = fixture();
  run("readCatalog()");
  run('picker.trigger.fire("click")');
  clickAgent(run, "Antigravity");
  clickAgent(run, "Codex");
  requests[1].resolve({antigravity: {...original.antigravity, models: [
    ...original.antigravity.models, {id: "gemini-4-neon", label: "Gemini 4 Neon", efforts: []}
  ]}});
  await flush();
  requests[0].resolve(original);
  await flush();
  assert.equal(run("picker.value().agent"), "codex");
  assert.equal(run("picker.value().model"), "gpt-fixture");
  clickAgent(run, "Antigravity");
  assert.match(run("picker.panel.textContent"), /Gemini 4 Neon/);
  assert.equal(requests.length, 2);
});

test("慢刷新期间已有的模型可以直接选择，不重复绘制历史轮次", async () => {
  const {run, requests, original} = fixture();
  const cached = {...original.antigravity, loading:true, models:[...original.antigravity.models,
    {id:"gemini-4-neon",label:"Gemini 4 Neon",efforts:["low","high"],default_effort:"low"}]};
  original.antigravity = cached;
  run(`
    globalThis.badges = 0;
    direct.view = {selection:{agent:"antigravity"}, turns:[{element:{paintModel(){badges++}}}]};
    picker.trigger.fire("click")
  `);
  clickAgent(run, "Antigravity");
  clickAgent(run, "Gemini 4 Neon");
  assert.equal(run("picker.value().model"), "gemini-4-neon");
  for (let i=0; i<3; i++) {
    requests[i].resolve({antigravity:{...cached,loading:i<2}});
    await flush();
  }
  assert.equal(run("picker.value().model"), "gemini-4-neon");
  assert.equal(run("badges"), 0);
});
