"use strict";

window.directQuestions = (() => {
  const labels = {
    answered: "已把答复交回本轮",
    cancelled: "本轮已停止",
    expired: "问题已过期",
    resolved: "原生会话已关闭该问题",
    closed: "本轮已结束",
    unavailable: "无法读取这个问题"
  };

  function store() { return {records: new Map(), redraw: null}; }

  function scopeTag(event) {
    return {run_id:event.run_id, request_id:event.request_id, thread_id:event.thread_id};
  }

  function sameRequest(value, event) {
    return value?.run_id === event.run_id && value?.request_id === event.request_id && value?.thread_id === event.thread_id;
  }

  function settle(state, entry, status) {
    if (entry.status && entry.status !== "unavailable") return;
    entry.status = status;
    entry.inputs.clear();
    entry.busy = false;
    entry.error = "";
    state.redraw?.();
  }

  function read(state, entry, scope) {
    if (entry.reading) return;
    entry.status = null;
    entry.reading = true;
    state.redraw?.();
    void request("/v2/direct/question?" + new URLSearchParams(scopeTag(entry.event)), {scope}).then(value => {
      if (entry.status) return;
      if (!sameRequest(value, entry.event) || !Array.isArray(value.questions)) throw Error("问题回执与活动会话不一致");
      entry.card = value;
    }).catch(error => {
      if (!entry.status) {
        entry.status = "unavailable";
        entry.error = error.message;
      }
    }).finally(() => {
      entry.reading = false;
      state.redraw?.();
    });
  }

  function feed(state, event, scope) {
    if (!event?.request_id || !event.run_id || !event.thread_id) return false;
    if (event.kind === "question") {
      if (state.records.has(event.request_id)) return true;
      const entry = {event, inputs:new Map(), card:null, status:null, reading:false, busy:false, error:""};
      state.records.set(event.request_id, entry);
      read(state, entry, scope);
      return true;
    }
    if (event.kind !== "question_resolved") return false;
    const entry = state.records.get(event.request_id);
    if (entry && sameRequest(event, entry.event)) settle(state, entry, labels[event.state] ? event.state : "closed");
    return true;
  }

  function closeState(state) {
    for (const entry of state.records.values()) {
      if (!entry.status || entry.status === "unavailable") settle(state, entry, "closed");
    }
  }

  function form(state, entry, scope) {
    const panel = el("section", "direct-question-card");
    panel.dataset.requestId = entry.event.request_id;
    const heading = el("div", "direct-question-head", icon("clock"),
      el("strong", null, "Agent 等你回答"),
      el("small", null, entry.event.blocking ? "答复后继续本轮" : "本轮仍在继续，可稍后回答"));
    panel.append(heading);
    if (entry.status && entry.status !== "unavailable") {
      panel.classList.add("settled");
      replace(heading, icon(entry.status === "answered" ? "check" : "clock"), el("strong", null, labels[entry.status]));
      return panel;
    }
    if (entry.status === "unavailable") {
      panel.append(el("p", "error", entry.error || labels.unavailable),
        button("重试读取问题", () => read(state, entry, scope), "direct-question-action"));
      return panel;
    }
    if (!entry.card) {
      panel.append(el("p", "muted", "正在读取问题…"));
      return panel;
    }

    const body = el("form", "direct-question-form");
    const error = el("p", "error", entry.error);
    error.setAttribute("role", "alert");
    error.hidden = !entry.error;
    const send = el("button", "button button-primary direct-question-submit", "提交答复");
    send.type = "submit";
    function sync() {
      send.disabled = entry.busy || !entry.card.questions.every(question => {
        const value = entry.inputs.get(question.id);
        return value && ("option" in value || value.text?.trim());
      });
    }

    for (const question of entry.card.questions) {
      const alternatives = el("div", "direct-question-options");
      const field = question.custom ? el("textarea", "direct-question-other") : null;
      const value = entry.inputs.get(question.id);
      const buttons = question.options.map(option => {
        const choice = button(el("span", "direct-question-option-body",
          el("strong", null, option.label), option.description ? el("small", null, option.description) : null), () => {
          entry.inputs.set(question.id, {option:option.index});
          if (field) field.value = "";
          paintOptions();
          sync();
        }, "direct-question-option");
        choice.disabled = entry.busy;
        return {choice, index:option.index};
      });
      function paintOptions() {
        const selected = entry.inputs.get(question.id);
        for (const {choice, index} of buttons) choice.setAttribute("aria-pressed", String(selected?.option === index));
      }
      paintOptions();
      alternatives.append(...buttons.map(({choice}) => choice));
      if (field) {
        field.placeholder = buttons.length ? "也可以写自己的回答" : "填写你的回答";
        field.setAttribute("aria-label", question.header ? `${question.header}的补充回答` : "补充回答");
        field.value = value?.text || "";
        field.rows = 2;
        field.maxLength = 4000;
        field.disabled = entry.busy;
        field.addEventListener("input", () => {
          entry.inputs.set(question.id, {text:field.value});
          paintOptions();
          sync();
        });
      }
      const group = el("fieldset", "direct-question-group", el("legend", null, question.header || question.prompt),
        question.header && question.header !== question.prompt ? el("p", "direct-question-prompt", question.prompt) : null,
        buttons.length ? alternatives : null, field);
      body.append(group);
    }

    body.append(error, el("div", "direct-question-actions", send));
    body.addEventListener("submit", async event => {
      event.preventDefault();
      if (send.disabled || entry.busy || entry.status) return;
      entry.busy = true;
      entry.error = "";
      sync();
      for (const control of body.querySelectorAll("button,textarea")) control.disabled = true;
      try {
        const result = await request("/v2/direct/answer", {scope, body:{
          ...scopeTag(entry.event), answers:Object.fromEntries(entry.inputs)
        }});
        if (!sameRequest(result, entry.event) || result.answered !== true) throw Error("未收到本轮答复的有效回执");
        settle(state, entry, "answered");
      } catch (error) {
        if (entry.status) return;
        entry.busy = false;
        entry.error = error.message;
        state.redraw?.();
      }
    });
    sync();
    panel.append(body);
    return panel;
  }

  function create(host, getScope, state = store()) {
    function render() {
      if (state.redraw !== render) return;
      host.hidden = !state.records.size;
      if (!host.hidden) replace(host, ...[...state.records.values()].map(entry => form(state, entry, getScope())));
    }
    state.redraw = render;
    render();
    return {
      handle: event => feed(state, event, getScope()),
      close: () => closeState(state),
      state
    };
  }
  function focusPending() {
    const card = document.querySelector("#direct-turns .direct-question-card:not(.settled)");
    if (!card) return false;
    direct.followBottom = false;
    card.scrollIntoView({block: "center", behavior: "instant"});
    card.querySelector("button:not([disabled]),textarea:not([disabled])")?.focus({preventScroll: true});
    return true;
  }
  return {create, feed, store, closeState, focusPending};
})();
