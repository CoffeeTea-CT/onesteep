import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8").replace(/\nstart\(\);\s*$/, "");
function fixture() {
  const c = vm.createContext({crypto, navigator:{userAgent:""}, window:{}, document:{getElementById(){}}});
  vm.runInContext(source, c);
  const run = code => vm.runInContext(code, c);
  run(`
    const owner = emptyDirectView("pm"), other = emptyDirectView("other");
    owner.thread = {id:"original", agent:"claude_code"};
    owner.text = "要排队的补充"; owner.quotes = ["已核实的依据"];
    owner.permissionMode = "read_only";
    const draft = captureDirectDraft(owner, {agent:"claude_code",model:"fixture"});
    owner.pending = [draft];
    clearDirectDraft(owner);
    owner.text = "后续正在编辑";
    direct.view = other;
    const requests = [];
    let fail = false;
    submitDirectPayload = async (grants, body) => {
      requests.push({scope:grants.grantScope, body});
      if (fail) throw Error("传输中断");
      return {run_id:"next"};
    };
  `);
  return run;
}

test("后台会话的队列沿用原 ID、权限、引文与 scope，保留新草稿", async () => {
  const run = fixture();
  await run("sendDirectDraft(owner, draft, true)");
  assert.deepEqual(JSON.parse(run("JSON.stringify(requests[0].body)")), {
    agent:"claude_code",model:"fixture",text:"> 已核实的依据\n\n要排队的补充",attachments:[],
    queued_request_id:run("draft.id"),workspace:"pm",thread_id:"original",origin:false,
    permission_mode:"read_only",context_paths:[]
  });
  assert.equal(run("requests[0].scope"),run("owner.grantScope"));
  assert.equal(run("owner.text"),"后续正在编辑");
  assert.equal(run("other.turns.length"),0);
  assert.equal(run("owner.pending.length"),0);
});

test("排队后切换设置时，出队沿用入队选择，下一次普通发送使用新选择", async () => {
  const run = fixture();
  run(`
    owner.selection = {agent:"claude_code", model:"new-model", effort:"high"};
    owner.permissionMode = "workspace_write";
  `);
  await run("sendDirectDraft(owner, draft, true)");
  assert.equal(run("requests[0].body.model"), "fixture");
  assert.equal(run("requests[0].body.effort"), undefined);
  assert.equal(run("requests[0].body.permission_mode"), "read_only");
  assert.equal(run("direct.runs.get(owner.run).turn.permission_mode"), "read_only");
  await run(`
    direct.runs.delete(owner.run);
    owner.run = null;
    sendDirectDraft(owner, captureDirectDraft(owner, owner.selection));
  `);
  assert.equal(run("requests[1].body.model"), "new-model");
  assert.equal(run("requests[1].body.effort"), "high");
  assert.equal(run("requests[1].body.permission_mode"), "workspace_write");
});

test("失败后保留队首；重复触发刷新不重发，手动重试复用请求 ID", async () => {
  const run = fixture();
  await run("fail=true; sendDirectDraft(owner, draft, true)");
  run("drainDirectQueue(owner); drainDirectQueue(owner)");
  assert.equal(run("requests.length"),1);
  assert.equal(run("owner.pending[0] === draft && owner.queuePaused"),true);
  await run("fail=false; owner.queuePaused=false; sendDirectDraft(owner, draft, true)");
  assert.equal(run("requests[0].body.queued_request_id === requests[1].body.queued_request_id"),true);
  assert.equal(run("owner.pending.length"),0);
});

test("粘贴材料保留锚点、原始换行并避免把材料里的点名当成委派", async () => {
  const run = fixture();
  run(String.raw`
    owner.pending = [];
    owner.text = "开头结尾";
    owner.materials = [
      {id:"first", at:2, text:"第一份\r\n@role:review 请审这段原话\r\n"},
      {id:"second", at:2, text:"第二份\n保留空行\n\n"},
    ];
    moveDirectMaterials(owner.materials, owner.text, "新开头结尾");
    owner.text = "新开头结尾";
    fail = true;
  `);
  await run("sendDirectDraft(owner, captureDirectDraft(owner, {agent:'claude_code'}))");
  assert.equal(run("owner.materials.length"), 2);
  assert.equal(run("requests[0].body.text"), "新开头第一份\r\n@role:review 请审这段原话\r\n第二份\n保留空行\n\n结尾");
  assert.equal(run("requests[0].body.collaboration_targets"), undefined);
  await run("fail=false; sendDirectDraft(owner, captureDirectDraft(owner, {agent:'claude_code'}))");
  assert.equal(run("requests[0].body.queued_request_id === requests[1].body.queued_request_id"), true);
  assert.equal(run("owner.materials.length"), 0);
});
