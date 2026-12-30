import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const contextSource = readFileSync(new URL("../ui/direct-context.js", import.meta.url), "utf8");
const appSource = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8").replace(/\nstart\(\);\s*$/, "");

class Element {
  attributes = {};
  children = [];
  dataset = {};
  listeners = {};
  variables = {};
  style = {setProperty: (name, value) => { this.variables[name] = value; }};
  append(...children) { this.children.push(...children); }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
}

function fixture(withApp = false) {
  const context = vm.createContext({
    AbortController, crypto, URLSearchParams, window: {}, navigator: {userAgent: ""},
    document: {getElementById: () => new Element(), createElement: () => new Element()}
  });
  vm.runInContext(contextSource, context);
  if (withApp) vm.runInContext(appSource, context);
  return (script) => vm.runInContext(script, context);
}

test("当前占用、接近用尽、已确认的零与未知使用独立状态", () => {
  const run = fixture();
  const indicator = run("createDirectContextIndicator()");
  const {host, sync} = indicator;
  const value = host.children[1];
  sync({used_tokens: 12_000, limit_tokens: 200_000, percent: 6}, true);
  assert.equal(value.textContent, "");
  assert.equal(value.hidden, true);
  assert.equal(host.variables["--context-used"], "6%");
  assert.match(host.attributes["aria-label"], /上下文已用 6% · 12,000 \/ 200,000 tokens/);
  sync({used_tokens: 180_000, limit_tokens: 200_000, percent: 90}, true);
  assert.equal(host.dataset.state, "near");
  sync({used_tokens: 0, limit_tokens: 200_000, percent: 0}, true);
  assert.equal(host.dataset.state, "known");
  assert.match(host.attributes["aria-label"], /上下文已用 0%/);
  assert.equal(value.hidden, true);
  sync({used_tokens: 209_000, total_tokens: 250_000}, true);
  assert.equal(host.dataset.state, "unknown");
  assert.equal(value.textContent, "");
  assert.equal(host.hidden, true);
  assert.equal(host.attributes["aria-label"], "上下文占比暂不可用");
});

test("部分输入计量保留最近请求语义，已知占比支持手动刷新", () => {
  const run = fixture();
  run("let refreshes = 0");
  const indicator = run("createDirectContextIndicator(() => refreshes++)");
  const {host, sync} = indicator;
  sync({used_tokens: 46_638, limit_tokens: null, percent: null, source: "last_input"}, true);
  assert.equal(host.dataset.state, "partial");
  assert.equal(host.hidden, true);
  assert.equal(host.children[1].hidden, true);
  assert.equal(host.attributes["aria-label"], "最近一次模型请求输入 46,638 tokens，窗口容量未提供");
  sync({used_tokens: 0, limit_tokens: null, percent: null, source: "last_input"}, true);
  assert.match(host.attributes["aria-label"], /最近一次模型请求输入 0 tokens/);
  sync({used_tokens: 46_638, limit_tokens: 100_000, percent: 47}, true);
  assert.equal(host.hidden, false);
  host.listeners.click();
  let prevented = false;
  host.listeners.keydown({key: "Enter", preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(run("refreshes"), 2);
});

test("Claude maxTokens 只按客户端预算口径展示", () => {
  const run = fixture();
  const indicator = run("createDirectContextIndicator()");
  indicator.sync({used_tokens: 46_831, limit_tokens: 262_000, percent: 18, source: "claude_client_budget"}, true);
  assert.equal(indicator.host.dataset.state, "known");
  assert.match(indicator.host.attributes["aria-label"], /Claude 客户端预算已用 18% · 46,831 \/ 262,000 tokens/);
});

test("无回复、unknown、50% 和 75% 分别更新环的可见性、数字和状态", () => {
  const {host, sync} = fixture()("createDirectContextIndicator()");
  const known = {used_tokens: 50, limit_tokens: 100, percent: 50};
  const value = host.children[1];
  for (const [usage, hasReply, hidden, state, number] of [
    [known, false, true, "unknown", ""],
    [null, true, true, "unknown", ""],
    [known, true, false, "known", ""],
    [{...known, used_tokens: 75, percent: 75}, true, false, "near", "75%"]
  ]) {
    sync(usage, hasReply);
    assert.equal(host.hidden, hidden);
    assert.equal(host.dataset.state, state);
    assert.equal(value.hidden, !number);
    assert.equal(value.textContent, number);
    assert.equal(host.title, host.attributes["aria-label"]);
  }
});

test("打开历史后异步读取 Claude 摘要，圆环点击可重试且保留会话 revision", async () => {
  const run = fixture(true);
  run(`
    const view = emptyDirectView("core");
    view.thread = {id:"session-claude",agent:"claude_code",history_revision:"a".repeat(64)};
    view.contextUsage = {used_tokens:46_638,limit_tokens:null,percent:null,source:"last_input"};
    direct.view = view;
    globalThis.contextCalls = [];
    globalThis.resolveContextRequest = null;
    request = async path => {
      contextCalls.push(path);
      if (contextCalls.length === 1) return new Promise(resolve => { resolveContextRequest = resolve; });
      return {history_revision:view.thread.history_revision,
        context_usage:{used_tokens:46_831,limit_tokens:262_000,percent:18,source:"claude_client_budget",model:"swe-2"}};
    };
    globalThis.indicator = createDirectContextIndicator(() => {
      globalThis.refreshPromise = requestDirectContextUsage(view,true);
      return refreshPromise;
    });
    view.syncContext = () => indicator.sync(view.contextUsage, true);
    view.syncContext();
    globalThis.initialPromise = requestDirectContextUsage(view);
    true;
  `);
  const initial = run("initialPromise");
  run("resolveContextRequest({history_revision:view.thread.history_revision,context_usage:{used_tokens:46_831,limit_tokens:262_000,percent:18,source:'claude_client_budget',model:'swe-2'}})");
  await initial;
  assert.equal(run("contextCalls.length"), 1);
  assert.match(run("contextCalls[0]"), /history_revision=a{64}/);
  assert.equal(run("view.contextUsage.percent"), 18);

  run("indicator.host.listeners.click()");
  await run("refreshPromise");
  assert.equal(run("contextCalls.length"), 2);
  assert.equal(run("view.contextUsage.used_tokens"), 46_831);
});

test("首轮立即采用已确认的原生标题，续聊保留已有名称", () => {
  const run = fixture(true);
  run(`
    function receive(id, text, title, existing) {
      const view = emptyDirectView("fixture");
      if (existing) view.thread = {id, agent: "codex", title: existing};
      direct.runs.set(id, {view, turn: {text}, cursor: 0});
      directEvent({run_id:id, id, agent:"codex", cursor:1, kind:"thread", title});
      return view.thread.title;
    }
  `);
  assert.equal(run('receive("a", "", "附件对话")'), "附件对话");
  assert.equal(run('receive("b", "> 引文\\n\\n正文", "正文")'), "正文");
  assert.equal(run('receive("c", "普通提问")'), "普通提问");
  assert.equal(run('receive("d", "新问题", "新名字", "已改名")'), "已改名");
  assert.equal(run('receive("e", "")'), "图片对话");
});

test("续聊后替换计量，其他会话和回放旧事件各自隔离", () => {
  const run = fixture(true);
  run(`
    const a = emptyDirectView("fixture");
    const b = emptyDirectView("fixture");
    a.thread = {id: "a", agent: "codex"};
    b.thread = {id: "b", agent: "dsh"};
    a.contextUsage = {used_tokens: 90, limit_tokens: 100, percent: 90};
    b.contextUsage = {used_tokens: 20, limit_tokens: 100, percent: 20};
    a.run = "r-a";
    b.run = "r-b";
    direct.runs.set(a.run, {view: a, turn: {}, cursor: 0});
    direct.runs.set(b.run, {view: b, turn: {}, cursor: 0});
    const current = createDirectContextIndicator();
    a.syncContext = () => current.sync(a.contextUsage, true);
    b.syncContext = () => current.sync(b.contextUsage, true);
    direct.view = a;
    a.syncContext();
  `);
  assert.equal(run("current.host.children[1].textContent"), "90%");
  run(`directEvent({run_id: "r-b", cursor: 1, kind: "context_usage",
          context_usage: {used_tokens: 29, limit_tokens: 100, percent: 29}})`);
  assert.equal(run("current.host.children[1].textContent"), "90%");
  run(`directEvent({run_id: "r-a", cursor: 3, kind: "context_usage", context_usage: null})`);
  assert.equal(run("current.host.hidden"), true);
  assert.equal(run("current.host.title"), "上下文占比暂不可用");
  run(`directEvent({run_id: "r-a", cursor: 4, kind: "context_usage",
          context_usage: {used_tokens: 18, limit_tokens: 100, percent: 18}})`);
  run(`directEvent({run_id: "r-a", cursor: 2, kind: "context_usage",
          context_usage: {used_tokens: 92, limit_tokens: 100, percent: 92}})`);
  assert.match(run("current.host.title"), /上下文已用 18%/);
  assert.equal(run("current.host.children[1].hidden"), true);
  run("direct.view = b; b.syncContext()");
  assert.match(run("current.host.title"), /上下文已用 29%/);
  assert.equal(run("current.host.children[1].hidden"), true);
  assert.equal(run("emptyDirectView().contextUsage ?? null"), null);
});

test("上下文环悬停与聚焦时显示两行已用量提示，离开或按 Esc 后隐藏", () => {
  const {host, sync} = fixture()("createDirectContextIndicator()");
  const tip = host.children[2];
  const [head, detail] = tip.children;
  const [title, pct] = head.children;
  sync({used_tokens: 30_000, limit_tokens: 258_400, percent: 12}, true);
  assert.equal(tip.hidden, false);
  assert.equal(host.dataset.tipOpen, "false");
  assert.equal(title.textContent, "上下文用量");
  assert.equal(pct.textContent, "12%");
  assert.equal(detail.textContent, "30,000 / 258,400 tokens");
  host.listeners.mouseenter();
  assert.equal(host.dataset.tipOpen, "true");
  host.listeners.keydown({key: "Escape"});
  assert.equal(host.dataset.tipOpen, "false");
  assert.equal(host.dataset.tipDismissed, "true");
  host.listeners.mouseleave();
  host.listeners.focus();
  assert.equal(host.dataset.tipOpen, "true");
  host.listeners.blur();
  assert.equal(host.dataset.tipOpen, "false");
});
