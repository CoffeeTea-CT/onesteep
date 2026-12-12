"use strict";

// 每条主会话有自己的临时对话面板；只有显式引用会写入主会话草稿。
window.directAside = (() => {
  const panels = new Map(), runs = new Map();
  let visible = null;
  function selection() {
    const selected = document.getSelection(), feed = byId("direct-turns");
    if (!selected || selected.isCollapsed || !feed?.contains(selected.anchorNode) || !feed.contains(selected.focusNode)) return "";
    return selected.toString().trim();
  }
  function allowed(view) {
    return view?.thread?.id && directViewSupports(view, "aside") && !!workspaceEntry(view.workspace);
  }
  function hide() {
    if (visible) visible.element.hidden = true;
    visible = null;
  }
  function render(panel) {
    const turns = panel.turns.map(turn => {
      const actions = turn.reply && !turn.running ? button("引用到主对话", () => {
        if (direct.view !== panel.owner || !workspaceEntry(panel.workspace)) return;
        const input = byId("direct-composer").querySelector(".dsh-composer-input");
        if (input?.addQuote(turn.reply)) input.focus();
      }) : null;
      return el("article", "aside-turn", el("p", "aside-user", turn.prompt),
        el("div","aside-answer", turn.reply || (turn.running ? "正在回复…" : "")),
        turn.error ? el("p","error",turn.error) : null, actions);
    });
    const atBottom = panel.log.scrollHeight - panel.log.clientHeight - panel.log.scrollTop < 20;
    replace(panel.log, ...turns);
    if (atBottom) panel.log.scrollTop = panel.log.scrollHeight;
    panel.send.disabled = !!panel.running || panel.sending || !panel.input.value.trim();
    panel.input.readOnly = panel.sending;
    panel.add.disabled = panel.remove.disabled = panel.sending;
    panel.context.hidden = !panel.excerpt;
    panel.context.textContent = panel.excerpt || "";
    panel.remove.hidden = !panel.excerpt;
  }
  function event(item) {
    const panel = runs.get(item.run_id);
    if (!panel) return false;
    if (Number.isInteger(item.cursor)) {
      if (item.cursor <= panel.cursor) return true;
      panel.cursor = item.cursor;
    }
    const turn = panel.turns.at(-1);
    if (item.kind === "question" || item.kind === "question_resolved") {
      panel.questions?.handle(item);
      return true;
    }
    if (item.kind === "thread") panel.id = item.id;
    else if (item.kind === "delta") {
      turn.reply += clean(item.text);
      if (!panel.paintTimer) panel.paintTimer = setTimeout(() => {
        panel.paintTimer = null;
        render(panel);
      }, 40);
      return true;
    }
    else if (item.kind === "reply") turn.reply = clean(item.text);
    else if (item.kind === "done") {
      panel.questions?.close();
      panel.running = null;
      panel.id ||= item.thread_id;
      turn.running = false;
      turn.error = item.error || (item.cancelled ? "已停止" : "");
      runs.delete(item.run_id);
    } else return true;
    render(panel);
    return true;
  }
  async function submit(panel) {
    if (panel.sending || panel.running || direct.view !== panel.owner || !allowed(panel.owner) ||
        directDraftBinding(panel.workspace) !== panel.binding) return;
    const submittedText = panel.input.value, submittedExcerpt = panel.excerpt;
    const prompt = submittedText.trim();
    if (!prompt) return;
    const text = quotedDraftText({quotes: panel.excerpt ? [panel.excerpt] : [], text: prompt});
    if (text.length > 25000) { notice("临时对话与引文合计超过消息长度，请缩短后发送"); return; }
    panel.sending = true;
    direct.submitting++;
    render(panel);
    try {
      const {agent,model,effort} = panel.owner.selection;
      const body = {
        agent,model,effort,workspace:panel.workspace,thread_id:panel.id || null,
        aside_parent:panel.owner.thread.id, aside_parent_scope:panel.owner.grantScope,
        origin_parent:Boolean(panel.owner.origin),
        permission_mode:"read_only",text,attachments:[],context_paths:[]
      };
      const fingerprint = JSON.stringify(body);
      if (panel.request?.fingerprint !== fingerprint) panel.request = {fingerprint,id:crypto.randomUUID()};
      const result = await request("/v2/direct/send", {scope:panel.scope, body:{...body,queued_request_id:panel.request.id}});
      if (!result?.run_id) throw Error("未收到临时对话回执");
      panel.request = null;
      panel.turns.push({prompt, reply:"",running:true});
      panel.running = result.run_id;
      if (panel.input.value === submittedText) panel.input.value = "";
      if (panel.excerpt === submittedExcerpt) panel.excerpt = "";
      panel.cursor = -1;
      runs.set(result.run_id, panel);
      const early = direct.early.get(result.run_id) || [];
      direct.early.delete(result.run_id);
      directReplayEvents(result.run_id, result.replay, early).forEach(event);
    } catch (problem) {
      notice(problem.message);
      if (problem.message.includes("关联已失效")) panel.restart.hidden = false;
    }
    finally {
      direct.submitting--;
      if (!direct.submitting) direct.early.clear();
      panel.sending = false;
      render(panel);
    }
  }
  function open(owner, excerpt = "") {
    if (!allowed(owner)) return;
    window.directSubagents?.close();
    hide();
    const key = owner.thread.agent + "/" + owner.thread.id;
    let panel = panels.get(key);
    if (!panel || panel.binding !== directDraftBinding(owner.workspace)) {
      panel?.element.remove();
      const title = el("h2",null,"临时对话");
      title.title = "在独立的只读会话里提问，主对话继续运行";
      const context = el("blockquote","aside-context");
      const add = button("带入主对话选区", () => {
        const text = selection();
        if (!text) { notice("先在主对话中选一段原文"); return; }
        if (text.length > 25000) { notice("请选择较短的原文"); return; }
        panel.excerpt = text;
        render(panel);
        panel.input.focus();
      });
      add.addEventListener("mousedown", e => e.preventDefault());
      const remove = button("移除引文", () => { panel.excerpt = ""; render(panel); });
      const restart = button("新建临时对话", () => {
        panel.scope = crypto.randomUUID();
        panel.id = null;
        panel.request = null;
        restart.hidden = true;
        panel.input.focus();
      });
      restart.hidden = true;
      const log = el("div","aside-log");
      const questions = el("div","direct-question-list");
      questions.hidden = true;
      const input = el("textarea","aside-input");
      input.placeholder = "问一个独立问题…";
      input.setAttribute("aria-label","临时对话内容");
      input.maxLength = 25000;
      const send = button("发送", () => submit(panel), "button button-primary");
      const close = setControlLabel(button(icon("close"), hide, "direct-reading-button"), "收起临时对话");
      const element = el("aside","direct-aside", el("header",null,title,close),log,questions,
        el("div","aside-materials",add,remove),context,restart,el("div","aside-composer",input,send));
      element.setAttribute("aria-label","临时对话");
      byId("direct-main").append(element);
      panel = {key,owner,workspace:owner.workspace,binding:directDraftBinding(owner.workspace),
        scope:crypto.randomUUID(),element,log,context,input,send,add,remove,restart,turns:[],excerpt:"",cursor:-1};
      if (directViewSupports(owner, "questions")) {
        panel.questions = window.directQuestions?.create(questions, () => panel.scope);
      }
      input.addEventListener("input", () => { send.disabled = !input.value.trim() || panel.sending || !!panel.running; });
      input.addEventListener("keydown", e => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
          e.preventDefault(); void submit(panel);
        }
      });
      panels.set(key,panel);
    }
    panel.owner = owner;
    if (excerpt && excerpt.length <= 25000 && !panel.sending) panel.excerpt = excerpt;
    else if (excerpt.length > 25000) notice("选区超过消息长度，请在主对话中重新选择较短的原文");
    panel.element.hidden = false;
    visible = panel;
    render(panel);
    panel.input.focus();
  }
  function header(view) {
    if (visible && (visible.owner !== view || !allowed(view))) hide();
    if (!allowed(view)) return null;
    const action = setControlLabel(button(icon("split"), () => open(view, selection()), "direct-reading-button"), "打开临时对话");
    action.addEventListener("mousedown", e => e.preventDefault());
    return action;
  }
  return {open,hide,event,header};
})();
