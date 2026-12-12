import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import vm from "node:vm";

const library = readFileSync(new URL("../ui/direct-library.js", import.meta.url), "utf8");
function fixture() {
  const state = new Map();
  const binding = new Map([["work", "1:2"], ["other", "1:3"]]);
  const ctx = vm.createContext({
    window:{}, directDraftBinding: workspace => binding.get(workspace),
    localStorage:{getItem:key => state.get(key) || null}
  });
  vm.runInContext(library, ctx);
  return {lib:ctx.window.directLibrary, state, binding};
}

test("本地改名只在原工作区仍为同一目录时恢复", () => {
  const {lib,state,binding} = fixture();
  const row = {agent:"codex",id:"same",workspace:"work"};
  state.set("steep-session-pref:codex/same", JSON.stringify({binding:"1:2",alias:"第 2 份 PRD"}));
  assert.equal(lib.preference(row).alias,"第 2 份 PRD");
  assert.equal(lib.preference({...row,agent:"dsh"}).alias,undefined);
  assert.equal(lib.preference({...row,workspace:"other"}).alias,undefined);
  binding.set("work", "2:3");
  assert.equal(lib.preference(row).alias,undefined);
});

test("复制会话只包含按时序的用户内容、插话和已结束的回复", () => {
  const {lib} = fixture();
  const result = lib.conversationMarkdown("会话名称",[
    {text:"第一条问题",supplements:["运行中插话"],reply:"最终答复",steps:[{label:"有隐藏内容"}]},
    {text:"第二条问题",reply:"未结束的回复",running:true}
  ]);
  assert.equal(result,"# 会话名称\n\n## 用户\n\n第一条问题\n\n### 运行中补充\n\n运行中插话\n\n## Agent\n\n最终答复\n\n## 用户\n\n第二条问题\n");
});
