"use strict";

// 在现有正文上保留 Range，查找和来源跳转不替换 DOM 或原生选区。
window.directReading = (() => {
  const bodies = ".direct-turn > .dsh-user-row .dsh-user-bubble, .direct-supplement-row .dsh-user-bubble, " +
    ".direct-reply > .prose, .direct-progress > .prose, .dsh-user-row .quote-full";
  const ignored = ".dsh-code-header, .diagram-actions, svg, [hidden]";
  const blocks = "p,h1,h2,h3,h4,h5,h6,li,td,th,pre,dd,dt,blockquote";
  const textCache = new WeakMap();
  let ui, view, matches = [], cursor = -1, frame = 0;
  let launch, returnTop, composing = false, outlineTurns;

  function textNodes(body) {
    const nodes = [];
    let text = "";
    let previousBlock;
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.length || node.parentElement?.closest(ignored)) continue;
      const block = node.parentElement?.closest(blocks);
      if (nodes.length && previousBlock !== block) text += "\n";
      previousBlock = block;
      nodes.push({node, offset: text.length});
      text += node.data;
    }
    return {text, nodes};
  }

  function textRange(nodes, from, to) {
    const first = nodes.find(({node, offset}) => offset + node.length > from);
    const last = nodes.find(({node, offset}) => offset + node.length >= to);
    if (!first || !last) return null;
    const range = document.createRange();
    range.setStart(first.node, from - first.offset);
    range.setEnd(last.node, to - last.offset);
    return range;
  }

  function promptIdentity(turn) {
    let hash = 2166136261;
    for (const char of turn?.text || "") hash = Math.imul(hash ^ char.codePointAt(0), 16777619);
    return String(turn?.id || turn?.turn_id || hash >>> 0);
  }

  function messageSource(body, range) {
    const turn = body.closest(".direct-turn");
    const user = turn?.querySelector(".dsh-user-row");
    const reply = turn?.querySelector(".direct-reply");
    const supplement = body.closest(".direct-supplement-row");
    const progress = body.closest(".direct-progress");
    const region = supplement ? "supplement" : progress ? "progress" : reply?.contains(body) ? "reply" : "user";
    const group = supplement || progress || (region === "reply" ? reply : user);
    const index = direct.view?.turns.findIndex(item => item.element === turn);
    if (!group || index == null || index < 0 || !direct.view.thread?.id) return null;
    const visibleBodies = group.querySelectorAll(".prose, .dsh-user-bubble, .quote-full");
    const bodyIndex = Array.from(visibleBodies).indexOf(body);
    if (bodyIndex < 0) return null;
    const {nodes, text} = textNodes(body);
    const offsets = rangeOffsets(nodes, range);
    if (!offsets) return null;
    const {from, to} = offsets;
    return {kind: "message", session: direct.view.thread.id, agent: direct.view.thread.agent,
      index, identity: promptIdentity(direct.view.turns[index]), bodyIndex, region,
      supplement: supplement ? Number(supplement.dataset.supplementIndex) : null,
      progress: progress ? Number(progress.dataset.progressIndex) : null,
      from, to, raw: text.slice(from, to), before: text.slice(Math.max(0, from - 20), from),
      after: text.slice(to, to + 20)};
  }

  function rangeOffsets(nodes, range) {
    let from, to;
    for (const {node, offset} of nodes) {
      if (!range.intersectsNode(node)) continue;
      const start = node === range.startContainer ? range.startOffset : 0;
      const end = node === range.endContainer ? range.endOffset : node.length;
      if (end <= start) continue;
      from ??= offset + start;
      to = offset + end;
    }
    return to > from ? {from, to} : null;
  }

  async function locateSource(source) {
    if (!ui || !view || source.session !== view.thread?.id || source.agent !== view.thread?.agent) return false;
    const owner = view;
    if (!await waitForDirectHistory(owner, source.index) || owner !== view) return false;
    const turn = view.turns[source.index];
    if (!turn?.element || promptIdentity(turn) !== source.identity) return false;
    let group;
    if (source.region === "reply") group = turn.element.querySelector(".direct-reply");
    else if (source.region === "supplement") group = turn.element.querySelector(`[data-supplement-index="${Number(source.supplement)}"]`);
    else if (source.region === "progress") group = turn.element.querySelector(`[data-progress-index="${Number(source.progress)}"]`);
    else group = turn.element.querySelector(".dsh-user-row");
    const body = group?.querySelectorAll(".prose, .dsh-user-bubble, .quote-full")[source.bodyIndex];
    if (!body) return false;
    const {text, nodes} = textNodes(body);
    if (text.slice(source.from, source.to) !== source.raw ||
        text.slice(Math.max(0, source.from - source.before.length), source.from) !== source.before ||
        text.slice(source.to, source.to + source.after.length) !== source.after) return false;
    const range = textRange(nodes, source.from, source.to);
    if (!range) return false;
    const details = body.closest("details");
    if (details) details.open = true;
    returnTop = ui.scroll.scrollTop;
    ui.back.hidden = false;
    reveal(range, turn.element);
    window.getSelection()?.removeAllRanges();
    window.getSelection()?.addRange(range);
    return true;
  }

  function reveal(range, body, alignment = "center") {
    direct.followBottom = false;
    const quote = range?.startContainer.parentElement?.closest(".quote-details");
    if (quote) quote.open = true;
    const box = range?.getBoundingClientRect() || body.getBoundingClientRect();
    const scroller = ui.scroll.getBoundingClientRect();
    const offset = alignment === "start" ? 14 : Math.max(14, (ui.scroll.clientHeight - box.height) / 2);
    ui.scroll.scrollTop += box.top - scroller.top - offset;
    updateLatest();
  }

  function highlight() {
    if (window.CSS?.highlights && window.Highlight) {
      CSS.highlights.delete("direct-find-matches");
      CSS.highlights.delete("direct-find-current");
      if (matches.length) {
        const all = new Highlight();
        for (const match of matches) all.add(match.range);
        CSS.highlights.set("direct-find-matches", all);
      }
      if (cursor >= 0) {
        const active = new Highlight(matches[cursor].range);
        active.priority = 1;
        CSS.highlights.set("direct-find-current", active);
      }
    }
    ui.feed.querySelector(".direct-find-current")?.classList.remove("direct-find-current");
    if (!window.CSS?.highlights && cursor >= 0) matches[cursor].body.classList.add("direct-find-current");
    ui.status.textContent = !ui.input.value.trim() ? "" : matches.length ? `${cursor + 1} / ${matches.length}` :
      view.historyRendering ? "正在读取较早消息" : "无匹配";
    ui.previous.disabled = ui.next.disabled = !matches.length;
  }

  function scan(jump = false) {
    if (!ui || ui.find.hidden || composing) return;
    const previous = matches[cursor];
    const query = ui.input.value.trim();
    matches = [];
    if (query) {
      const escaped = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const pattern = new RegExp(escaped, "giu");
      for (const [offset, turn] of Array.from(ui.feed.children).entries()) {
        const index = turn.dataset.turnIndex ?? offset;
        for (const [part, body] of Array.from(turn.querySelectorAll(bodies)).entries()) {
          if (!textCache.has(body)) textCache.set(body, textNodes(body));
          const {text, nodes} = textCache.get(body);
          for (const item of text.matchAll(pattern)) {
            const range = textRange(nodes, item.index, item.index + item[0].length);
            if (range) matches.push({range, body, key: `${index}/${part}/${item.index}`});
          }
        }
      }
    }
    const preserved = jump ? -1 : matches.findIndex(match => match.key === previous?.key);
    cursor = preserved >= 0 ? preserved : matches.length ? Math.min(jump ? 0 : Math.max(0, cursor), matches.length - 1) : -1;
    highlight();
    if ((jump || !previous) && cursor >= 0) reveal(matches[cursor].range, matches[cursor].body);
  }

  function move(delta) {
    if (!matches.length || composing) return;
    cursor = (cursor + delta + matches.length) % matches.length;
    highlight();
    reveal(matches[cursor].range, matches[cursor].body);
  }

  function closeFind(restoreFocus = false) {
    if (!ui || ui.find.hidden) return;
    ui.find.hidden = true;
    matches = [];
    cursor = -1;
    composing = false;
    updateControls();
    highlight();
    if (restoreFocus) {
      const target = launch?.isConnected ? launch : ui.findButton;
      target?.focus({preventScroll: true});
    }
  }

  function openFind() {
    if (!ui || !direct.active || !view?.thread || byId("direct-head").hidden) return false;
    if (ui.find.hidden) {
      launch = document.activeElement;
      ui.find.hidden = false;
      ui.outline.hidden = true;
      direct.followBottom = false;
      updateControls();
      scan();
    }
    ui.input.focus({preventScroll: true});
    ui.input.select();
    return true;
  }

  function updateLatest() {
    if (!ui) return;
    ui.latest.hidden = !view?.turns.length || ui.scroll.hidden || direct.followBottom ||
      ui.scroll.scrollHeight - ui.scroll.clientHeight - ui.scroll.scrollTop < 34;
  }

  function outlineEntries() {
    outlineTurns = view.turns;
    const entries = view.turns.map((turn, index) => {
      const prompt = turn.text?.replace(/\s+/g, " ").trim() || turn.paths?.[0]?.name || "图片或附件";
      const row = button(el("span", null, prompt), async () => {
        ui.outline.hidden = true;
        updateControls();
        const selected = view;
        if (await waitForDirectHistory(selected, index) && selected === view && turn.element?.isConnected)
          reveal(null, turn.element, "start");
        ui.outlineButton.focus({preventScroll: true});
      }, "direct-outline-entry");
      row.title = prompt;
      row.prepend(el("span", "direct-outline-number", String(index + 1)));
      row.setAttribute("aria-label", `第 ${index + 1} 轮 · ${prompt}`);
      return row;
    });
    replace(ui.outline, ...entries);
  }

  function toggleOutline() {
    if (!view?.turns.length) return;
    ui.outline.hidden = !ui.outline.hidden;
    if (!ui.outline.hidden) {
      closeFind();
      outlineEntries();
      const top = ui.scroll.getBoundingClientRect().top;
        const current = view.turns.findIndex(turn => turn.element?.getBoundingClientRect().bottom > top);
      ui.outline.children[Math.max(current, 0)]?.focus();
    }
    updateControls();
  }

  function updateControls() {
    if (!ui) return;
    ui.findButton?.setAttribute("aria-expanded", String(!ui.find.hidden));
    ui.outlineButton?.setAttribute("aria-expanded", String(!ui.outline.hidden));
    if (ui.outlineButton) ui.outlineButton.hidden = !view?.turns.length;
    updateLatest();
  }

  function bind() {
    if (ui) return;
    const input = el("input", "direct-find-input");
    input.id = "direct-find-input";
    input.placeholder = "查找当前对话";
    input.setAttribute("aria-label", "查找当前对话正文");
    const status = el("span", "direct-find-status");
    status.id = "direct-find-status";
    status.setAttribute("role", "status");
    const previous = setControlLabel(button(icon("chevron"), () => move(-1),
      "direct-reading-button direct-find-previous"), "上一处匹配");
    const next = setControlLabel(button(icon("chevron"), () => move(1), "direct-reading-button"), "下一处匹配");
    const close = setControlLabel(button(icon("close"), () => closeFind(true), "direct-reading-button"), "关闭查找");
    const find = el("div", "direct-find", input, status, previous, next, close);
    find.id = "direct-find";
    find.hidden = true;
    const outline = el("nav", "direct-outline");
    outline.id = "direct-outline";
    outline.hidden = true;
    outline.setAttribute("aria-label", "按提问跳转");
    const latest = setControlLabel(button(icon("arrowDown"), () => {
      followDirectBottom(view);
      ui.scroll.focus({preventScroll: true});
    }, "direct-reading-pill direct-latest-button"), "回到最新");
    latest.id = "direct-latest";
    latest.hidden = true;
    const back = button("返回阅读位置", () => {
      document.getSelection()?.removeAllRanges();
      ui.scroll.scrollTop = returnTop ?? ui.scroll.scrollTop;
      ui.back.hidden = true;
      returnTop = null;
      updateLatest();
      ui.scroll.focus({preventScroll: true});
    }, "direct-reading-pill");
    back.hidden = true;
    const scroll = byId("direct-scroll"), feed = byId("direct-turns");
    scroll.tabIndex = 0;
    byId("direct-head").after(find, outline);
    scroll.after(el("div", "direct-reading-pills", back, latest));
    ui = {input, status, previous, next, find, outline, latest, scroll, feed, back};
    input.addEventListener("compositionstart", () => { composing = true; });
    input.addEventListener("compositionend", () => { composing = false; scan(true); });
    input.addEventListener("input", event => { if (!event.isComposing) scan(true); });
    document.addEventListener("keydown", event => {
      if (!direct.active || !view?.thread || event.isComposing || event.keyCode === 229 || composing ||
          document.querySelector("dialog[open]") || event.target.closest?.(".doc-split-pane")) return;
      const key = event.key.toLowerCase();
      const command = (event.metaKey || event.ctrlKey) && !event.altKey;
      if (command && key === "f" && openFind()) event.preventDefault();
      else if (!find.hidden && (command && key === "g" || event.target === input && key === "enter")) {
        event.preventDefault();
        move(event.shiftKey ? -1 : 1);
      } else if (key === "escape" && !find.hidden) {
        event.preventDefault();
        closeFind(true);
      } else if (!outline.hidden && (key === "escape" || ["arrowup", "arrowdown", "home", "end"].includes(key))) {
        const outlineEntry = event.target.closest?.(".direct-outline-entry");
        if (!outlineEntry && key !== "escape") return;
        event.preventDefault();
        if (key === "escape") {
          outline.hidden = true;
          updateControls();
          ui.outlineButton.focus();
        } else {
          const rows = Array.from(outline.children);
          const index = rows.indexOf(outlineEntry);
          const number = key === "home" ? 0 : key === "end" ? rows.length - 1 :
            Math.min(rows.length - 1, Math.max(0, index + (key === "arrowdown" ? 1 : -1)));
          rows[number]?.focus();
        }
      }
    });
    document.addEventListener("pointerdown", event => {
      if (!outline.hidden && !event.composedPath().includes(outline) &&
          !event.composedPath().includes(ui.outlineButton)) { outline.hidden = true; updateControls(); }
    });
    scroll.addEventListener("scroll", updateLatest, {passive: true});
    new ResizeObserver(updateLatest).observe(scroll);
    new MutationObserver(records => {
      for (const record of records) {
        const node = record.target.nodeType === Node.ELEMENT_NODE ? record.target : record.target.parentElement;
        const body = node?.closest(bodies);
        if (body) textCache.delete(body);
      }
      if (!view || frame) return;
      frame = setTimeout(() => {
        frame = 0;
        updateControls();
        if (!outline.hidden && outlineTurns !== view.turns) outlineEntries();
        if (!find.hidden) scan();
      }, 32);
    }).observe(feed, {subtree: true, childList: true, characterData: true});
  }

  function controls(nextView) {
    bind();
    if (view !== nextView) {
      closeFind();
      ui.input.value = "";
      ui.outline.hidden = ui.back.hidden = true;
      returnTop = null;
      view = nextView;
    }
    ui.findButton = setControlLabel(button(icon("search"), openFind, "direct-reading-button"), "查找当前对话");
    ui.findButton.setAttribute("aria-controls", "direct-find");
    ui.findButton.setAttribute("aria-keyshortcuts", "Meta+F Control+F");
    ui.outlineButton = setControlLabel(button(icon("outline"), toggleOutline, "direct-reading-button"), "按提问跳转");
    ui.outlineButton.setAttribute("aria-controls", "direct-outline");
    updateControls();
    return [ui.findButton, ui.outlineButton];
  }

  function leave() {
    if (!ui) return;
    closeFind();
    ui.outline.hidden = ui.back.hidden = true;
    returnTop = null;
    updateControls();
  }

  return {bind, controls, leave, locateSource, messageSource, closeFind, updateLatest,
    isFinding: () => Boolean(ui && !ui.find.hidden)};
})();
