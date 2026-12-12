const $ = selector => document.querySelector(selector);
const visible = node => Boolean(node?.getClientRects().length && !node.closest("[hidden]"));
const assert = (condition, message) => { if (!condition) throw Error(message); };
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const native = body => window.webkit.messageHandlers.nativeCloseProbe.postMessage(body);
const closeSelector = '[aria-label="关闭子 Agent 面板"]';
const refreshSelector = ".direct-subagents-quiet";
const findSelector = ".direct-head-controls [aria-label='查找当前对话']";
const panel = () => $(".direct-subagents-panel");
const composer = () => $("#direct-composer textarea");
const note = "关闭子 Agent 后保留的主会话草稿";

async function wait(predicate, message) {
  const end = performance.now() + 9000;
  while (performance.now() < end) {
    const value = await predicate();
    if (value) return value;
    await pause(28);
  }
  throw Error(message);
}

function center(selector) {
  const element = $(selector);
  assert(visible(element), "看不到真实控件 " + selector);
  const rect = element.getBoundingClientRect();
  const point = {x:rect.x + rect.width / 2, y:rect.y + rect.height / 2};
  assert(element.contains(document.elementFromPoint(point.x, point.y)), "控件中心被遮挡 " + selector);
  return point;
}

function readingPosition() {
  const top = $("#direct-scroll").getBoundingClientRect().top;
  const turn = [...document.querySelectorAll("#direct-turns .direct-turn")]
    .find(node => node.getBoundingClientRect().bottom > top);
  return [turn?.dataset.turnIndex, (turn?.getBoundingClientRect().top || 0) - top];
}

async function click(selector) {
  return native({action:"point", ...center(selector), click:true});
}

async function verifyBlankTitlebar(width) {
  const head = $(".direct-head");
  const box = head.getBoundingClientRect();
  const y = box.y + box.height * 0.65;
  for (let x = box.x + 35; x < box.right - 10; x += 9) {
    const hit = document.elementFromPoint(x, y);
    if (!head.contains(hit) || hit.closest(".direct-heading, button, a, summary, input")) continue;
    const candidate = await native({action:"point", x, y});
    if (!candidate.nativeDragRegion) continue;
    const clicked = await native({action:"point", x, y, click:true});
    assert(clicked.windowDragCalls === 1, width + " 主标题栏空白没有调用原生拖动");
    return;
  }
  throw Error(width + " 主标题栏找不到原生可拖的空白");
}

let refreshes = 0, refreshPending = false, deferRefresh = false;
const originalRequest = request;
request = async (path, options) => {
  if (path.startsWith("/v2/direct/subagents?") && new URLSearchParams(path.split("?")[1]).has("child")) {
    refreshes++;
    if (deferRefresh) {
      refreshPending = true;
      return new Promise((_, reject) => {
        const cancel = () => {
          refreshPending = false;
          reject(new DOMException("隔离刷新取消", "AbortError"));
        };
        if (options.signal.aborted) cancel();
        else options.signal.addEventListener("abort", cancel, {once:true});
      });
    }
  }
  return originalRequest(path, options);
};

const trusted = {close:0, refresh:0, find:0};
const nativeEvents = [];
for (const type of ["pointerdown", "pointerup", "mousedown", "mouseup", "click"]) {
  document.addEventListener(type, event => {
    if (event.isTrusted) nativeEvents.push([type, event.clientX, event.clientY]);
  }, true);
}
document.addEventListener("click", event => {
  if (!event.isTrusted) return;
  for (const [name, selector] of [["close", closeSelector], ["refresh", refreshSelector], ["find", findSelector]]) {
    if (event.target.closest(selector)) trusted[name]++;
  }
}, true);

async function activateControl(name, selector) {
  const previous = trusted[name];
  const point = center(selector);
  const verdict = await native({action:"point", ...point, click:true});
  assert(!verdict.nativeDragRegion && verdict.windowDragCalls === 0 && verdict.appKitForwards === 1 &&
    verdict.hitView === "WKWebView", "原生输入没有交给 WebKit · " + JSON.stringify({name, point, verdict}));
  await pause(200);
  if (trusted[name] > previous) return "RunnerWindow";
  const queued = await native({action:"point", ...point, click:true, delivery:"queue"});
  if (trusted[name] > previous) return "NSApp";
  const forwarded = await native({action:"point", ...point, click:true, delivery:"web"});
  await pause(200);
  if (trusted[name] > previous) return "WKWebView";
  throw Error("原生窗口已转交，但 WebKit 未送出可信点击 · " +
    JSON.stringify({name, point, verdict, queued, forwarded, nativeEvents}));
}

await wait(() => token && workspaceState, "隔离工作区未启动");
assert(await window.__steepOpenChat("codex", firstID), "未能打开隔离主对话");
await wait(() => visible($(".direct-subagents-trigger")), "隔离子 Agent 未显示");
composer().value = note;
composer().dispatchEvent(new InputEvent("input", {bubbles:true, inputType:"insertText"}));
const parent = direct.view;
const results = [];

async function openPanel() {
  $(".direct-subagents-trigger").click();
  await wait(() => visible(panel()) && visible($(".direct-subagents-choice")), "验收面板未打开");
  $(".direct-subagents-choice").click();
  await wait(() => $(".direct-subagents-log")?.textContent.includes("核对资料已核对来源"), "验收子 Agent 未读到正文");
}

for (const [width, height] of [[1280, 840], [980, 660]]) {
  await native({action:"resize", width, height});
  await wait(() => innerWidth === width && innerHeight === height, width + " 原生窗口尺寸未生效");
  await openPanel();
  await verifyBlankTitlebar(width);
  await native({action:"snapshot", name:(expectDrag ? "before-" : "after-") + width});
  const oldClosed = trusted.close;
  const oldRefresh = trusted.refresh;
  const closePoint = center(closeSelector), refreshPoint = center(refreshSelector);
  if (expectDrag) {
    const refresh = await click(refreshSelector);
    const close = await click(closeSelector);
    await pause(160);
    assert(close.nativeDragRegion && close.windowDragCalls === 1 &&
      close.appKitForwards === 0 && visible(panel()) && trusted.close === oldClosed,
      width + " 没有复现关闭被原生拖动分支截获");
    if (width === 1280) {
      assert(refresh.nativeDragRegion && refresh.windowDragCalls === 1 && trusted.refresh === oldRefresh,
        width + " 没有复现刷新被原生拖动分支截获");
    }
    results.push({width, closePoint, refreshPoint, close, refresh, panelStillOpen:visible(panel())});
    if (visible(panel())) $(closeSelector).click();
    continue;
  }
  deferRefresh = true;
  const readsBefore = refreshes;
  const refreshRoute = await activateControl("refresh", refreshSelector);
  await wait(() => refreshPending && refreshes > readsBefore, width + " 刷新没有读取子 Agent");
  direct.followBottom = false;
  $("#direct-scroll").scrollTop = Math.max(1, $("#direct-scroll").scrollTop - 310);
  await pause(80);
  const before = readingPosition();
  const closeRoute = await activateControl("close", closeSelector);
  await wait(() => !visible(panel()) && !refreshPending,
    width + " 原生点击后没有关闭面板并取消刷新");
  deferRefresh = false;
  const after = readingPosition();
  assert(parent === direct.view && composer().value === note && before[0] === after[0] && Math.abs(before[1] - after[1]) < 8,
    width + " 关闭后主会话、草稿或阅读位置变化");
  const findRoute = await activateControl("find", findSelector);
  await wait(() => visible($("#direct-find-input")), width + " 主标题栏查找未打开");
  $('[aria-label="关闭查找"]').click();
  await openPanel();
  const reopenRoute = await activateControl("close", closeSelector);
  await wait(() => !visible(panel()), width + " 重开后关闭失败");
  results.push({width, closePoint, refreshPoint, dragCalls:0, refreshRoute, closeRoute, findRoute, reopenRoute});
}
return JSON.stringify({expectDrag, results, trusted});
