// Loaded by wk_direct_history_snapshot.swift after the production page is ready.
const view = emptyDirectView("core");
view.thread = {id:"11111111-1111-4111-8111-111111111111", agent:"codex", workspace:"core",
  title:"运行中补充消息", cwd:"/fixture/core"};
view.selection = {agent:"codex", model:"fixture-model"};
view.turns = [{text:"帮我核对附件", reply:"正在读取附件。", steps:[], images:[], running:true}];
view.run = "active-1";
direct.view = view;
direct.runs.set(view.run, {view, turn:view.turns[0], cursor:0});
const calls = [];
let refuseSteer = false;
let pendingSteer = false;
request = async (path, options = {}) => {
  const body = options.body;
  if (body) calls.push({path, body, scope:options.scope});
  if (path === "/v2/direct/steer") {
    if (refuseSteer) throw Error("当前轮已结束");
    return {accepted:!pendingSteer, pending:pendingSteer, run_id:body.run_id,
      thread_id:body.thread_id, request_id:body.request_id};
  }
  if (path === "/v2/direct/stop") return {stopping:true};
  if (path === "/v2/direct/send") return {run_id:"queued-" + calls.length};
  if (path.startsWith("/v2/direct/threads/")) return {...view.thread, turns:[]};
  if (path.startsWith("/v2/direct/threads")) return [];
  throw Error(path);
};
renderDirect();
const input = () => document.querySelector("#direct-composer textarea");
const type = text => {
  input().value = text;
  input().dispatchEvent(new Event("input", {bubbles:true}));
};
const enter = extras => input().dispatchEvent(new KeyboardEvent("keydown",
  {key:"Enter", bubbles:true, cancelable:true, ...extras}));
const tick = () => new Promise(done => setTimeout(done, 30));
const sent = (type) => calls.filter(c => c.path === "/v2/direct/" + type);
const check = (value, error) => { if (!value) throw Error(error); };
const queueRows = () => [...document.querySelectorAll(".direct-followup-row")];
const click = (node, label) => {
  const button = [...node.querySelectorAll("button")].find(b => !b.hidden && b.getAttribute("aria-label") === label);
  check(button && !button.disabled, "缺少操作 " + label);
  button.click();
};
type("这条等你答完再处理");
enter({isComposing:true});
enter({shiftKey:true});
check(!view.pending.length && !calls.length, "输入法选词或换行误发送");
enter();
check(queueRows().length === 1 && !calls.length && input().value === "", "Enter 应只排队");
directEvent({run_id:view.run, kind:"steer_ready", enabled:true, cursor:1});
directEvent({run_id:view.run, kind:"progress", item_id:"p1", text:"正在核对"});
directEvent({run_id:view.run, kind:"progress", item_id:"p1", text:"正在核对第一张截图。"});
type("先核对第二份附件");
enter({metaKey:true});
await tick();
check(sent("steer").length === 1 && !sent("stop").length && !sent("send").length &&
  sent("steer")[0].body.run_id === view.run && sent("steer")[0].body.thread_id === view.thread.id &&
  sent("steer")[0].scope === view.grantScope && view.turns[0].supplements[0] === "先核对第二份附件",
  "立即插入没有绑定当前轮");
check(queueRows().length === 1 && document.querySelector(".direct-supplements").textContent.includes("先核对第二份附件"),
  "插入回执未呈现，或者触发了早先排队消息");
directEvent({run_id:view.run, kind:"progress", item_id:"p2", text:"第二份附件也已核对。"});
await tick();
const sequence = [...view.turns[0].element.querySelector(".direct-supplements").children];
check(sequence.length === 3 && sequence[0].textContent === "正在核对第一张截图。" &&
  sequence[1].textContent.includes("先核对第二份附件") && sequence[2].textContent === "第二份附件也已核对。" &&
  !view.turns[0].reply.includes("正在核对"), "实时进度、增量回显或追问位置不一致");
type("保留正在编辑的输入");
directEvent({run_id:view.run, kind:"done", cursor:2});
await tick();
check(sent("send").length === 1 && sent("send")[0].body.text === "这条等你答完再处理" &&
  sent("send")[0].body.thread_id === view.thread.id && sent("send")[0].body.queued_request_id &&
  input().value === "保留正在编辑的输入", "自动续发或草稿恢复错误");
type("改一下方向");
click(document.querySelector(".direct-followup-actions"), "停止后发送");
await tick();
check(sent("stop").length === 1 && sent("send").length === 1, "收到结束回执前误发新轮");
directEvent({run_id:view.run, kind:"done", cancelled:true, cursor:1});
await tick();
check(sent("send").length === 2 && sent("send")[1].body.text === "改一下方向", "停止后续发失败");
directEvent({run_id:view.run, kind:"steer_ready", enabled:true, cursor:1});
type("插入失败时应保留");
refuseSteer = true;
enter({ctrlKey:true});
await tick();
check(queueRows().length === 1 && view.queuePaused && view.sendError.includes("已结束"), "失败时丢失补充");
directEvent({run_id:view.run, kind:"done", cursor:2});
await tick();
check(sent("send").length === 2, "插入失败后误建下一轮");
click(queueRows()[0], "编辑排队消息");
check(!view.pending.length && input().value === "插入失败时应保留", "取回待发消息失败");
type("先梳理流程，再看异常分支");
document.querySelector(".dsh-send-btn").click();
await tick();
directEvent({run_id:view.run, kind:"steer_ready", enabled:true, cursor:1});
refuseSteer = false;
pendingSteer = true;
type("收到后请调整排序");
enter({metaKey:true});
await tick();
check(queueRows()[0]?.querySelector('[aria-label="待客户端确认"]') &&
  !view.turns.at(-1).supplements?.length, "尚未消费的补充被标成已插入");
const acknowledgment = sent("steer").at(-1).body;
directEvent({run_id:view.run, kind:"steer_status", state:"accepted", thread_id:view.thread.id,
  request_id:acknowledgment.request_id, cursor:2});
check(!queueRows().length && view.turns.at(-1).supplements[0] === "收到后请调整排序",
  "原生异步确认没有关联到待确认条目");
type("答完再整理测试用例");
enter();
type("先看取消分支");
const contextUsage = () => document.querySelector(".dsh-context-usage");
const usageValue = () => contextUsage().querySelector(".dsh-context-usage__value");
view.contextUsage = {used_tokens:110855, limit_tokens:null, percent:null, source:"last_input"};
view.syncContext();
check(contextUsage().hidden && usageValue().hidden && contextUsage().title.includes("110,855"),
  "缺少容量时应隐藏环和数字，同时保留最近输入量文案");
view.contextUsage = {used_tokens:33492, limit_tokens:262000, percent:13, source:"claude_client_budget"};
view.syncContext();
check(usageValue().hidden && contextUsage().title.includes("13%") && contextUsage().title.includes("客户端预算"),
  "Claude 客户端预算与模型窗口混淆");
view.contextUsage = {used_tokens:12000, limit_tokens:200000, percent:6};
view.syncContext();

// Reproduce the queued row from the DSH screenshot. The active adapter can
// become ready after the user has pressed Enter.
const originalStops = sent("stop").length, originalSends = sent("send").length;
pendingSteer = false;
for (const agent of ["antigravity", "dsh"]) {
  const threadId = (agent === "dsh" ? "session-" : "") + crypto.randomUUID();
  const live = emptyDirectView("core");
  const model = agent === "dsh" ? "DeepSeek V4 Flash" : "Gemini";
  if (agent === "dsh") direct.catalog.dsh = {available:true, default_model:model, models:[{id:model, label:model, efforts:[]}]};
  live.selection = {agent, model};
  live.thread = {id:threadId, agent, workspace:"core", cwd:"/fixture/core", title:"运行中的原会话"};
  live.run = "active-" + agent;
  live.turns = [{text:"核对退件流程", reply:"正在核对。", steps:[], images:[], running:true}];
  direct.view = live;
  direct.runs.set(live.run, {view:live, turn:live.turns[0], cursor:0});
  renderDirect();
  type("等下吧");
  enter();
  check(queueRows().length === 1, agent + " 未生成队列行: " + JSON.stringify({
    running:live.run, busy:live.busy, pending:live.pending.length, draft:input().value,
    status:document.querySelector("#direct-composer .error")?.textContent,
    sameView:direct.view === live
  }));
  directEvent({run_id:live.run, kind:"steer_ready", thread_id:threadId, enabled:true, cursor:1});
  const buttons = [...queueRows()[0].querySelectorAll("button")];
  check(buttons.every(b => !b.textContent.trim() && b.querySelector("svg") && b.hasAttribute("aria-label")),
    "队列操作应使用有无障碍名称的图标");
  buttons.at(-1).focus();
  check(!document.querySelector(".followup-hint").hidden &&
    document.querySelector(".followup-hint").textContent.includes("插入本轮"), "键盘聚焦时缺少插入说明");
  click(queueRows()[0], "插入本轮");
  await tick();
  const delivered = sent("steer").at(-1);
  check(delivered.body.run_id === live.run && delivered.body.thread_id === threadId &&
    delivered.body.text === "等下吧" && live.turns.length === 1 &&
    live.turns[0].supplements[0] === "等下吧" && !live.pending.length, agent + " 队列插话未回到原轮");
  check(sent("stop").length === originalStops && sent("send").length === originalSends,
    agent + " 插入时停止了原轮或发起了下一轮");
  live.contextUsage = {used_tokens:20_000, limit_tokens:1_000_000, percent:2};
  live.syncContext();
  type("撤回这一条");
  enter();
  click(queueRows()[0], "移除排队消息");
  check(!live.pending.length && !queueRows().length && live.run === "active-" + agent,
    "垃圾桶应只移除当前排队条目");
  type("等下吧");
  enter();
}
return JSON.stringify({sameTurnInsert:true, queuedNextTurn:true, keepDraft:true, explicitStopThenSend:true,
  preserveOnError:true, imeAndShiftEnter:true, confirmedTokenSources:true, queuedNativeInsert:["dsh","antigravity"],
  nativeCalls:calls.length});
