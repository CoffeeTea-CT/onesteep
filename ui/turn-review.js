window.turnReview = (() => {
  let ui;
  let state;

  function patchRows(patch) {
    let old = null, next = null;
    return patch.split("\n").map(text => {
      const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
      if (hunk) {
        old = Number(hunk[1]); next = Number(hunk[2]);
        return {text, kind:"header"};
      }
      if (old === null || !/^[+ -]/.test(text)) return {text, kind:"metadata"};
      if (text.startsWith("+")) return {text, kind:"added", next:next++};
      if (text.startsWith("-")) return {text, kind:"removed", old:old++};
      return {text, kind:"context", old:old++, next:next++};
    });
  }

  function init() {
    const dialogTitle = el("h2", null, "本轮改动");
    dialogTitle.id = "turn-review-title";
    const description = el("p", "turn-review-hint", "点选行，按住 Shift 可连续选中同一段。");
    const files = el("div", "turn-review-files");
    const error = el("p", "error");
    error.setAttribute("role", "status");
    const note = el("textarea", "turn-review-note");
    note.rows = 2;
    note.maxLength = 1000;
    note.setAttribute("aria-label", "改动批注意见");
    note.placeholder = "写下所选行的批注意见";
    const collect = button("添加批注", () => collectNote(), "text-button");
    const editor = el("div", "turn-review-editor", note, collect);
    const chosen = el("ul", "turn-review-notes");
    const use = button("引用到草稿", () => insert(), "primary");
    const close = setControlLabel(button(icon("close"), () => ui.dialog.close(), "icon-button"), "关闭");
    const dialog = el("dialog", "task-dialog turn-review-dialog",
      el("div", "dialog-heading dialog-head", dialogTitle, close),
      el("div", "dialog-body turn-review-body", description, files, editor, chosen, error, use));
    dialog.setAttribute("aria-labelledby", dialogTitle.id);
    dialog.addEventListener("close", () => {
      if (dialog.open) return;
      const focus = state?.focus;
      state = null;
      if (focus?.isConnected) focus.focus({preventScroll:true});
    });
    note.addEventListener("input", update);
    document.body.append(dialog);
    ui = {dialog, files, note, collect, chosen, error, use};
  }

  function open(view, review, item = null) {
    if (!ui) init();
    state = {view, review, focus:document.activeElement, notes:[], selected:null};
    message(ui.error);
    ui.note.value = "";
    const files = review.files.map((file, index) => {
      const rows = patchRows(file.patch);
      const heading = file.old_path && file.new_path && file.old_path !== file.new_path ?
        `${file.old_path} → ${file.new_path}` : file.path;
      const panel = el("details", "turn-review-file", el("summary", null, heading));
      panel.dataset.reviewFile = String(index);
      panel.open = !item ? index === 0 : item.file === index;
      panel.append(el("div", "turn-review-code", ...rows.map((row, number) => {
        const value = el("code", null, row.text);
        if (row.old === undefined && row.next === undefined)
          return el("div", `turn-review-line turn-review-${row.kind}`, value);
        const control = button("", event => select(index, rows, number, event.shiftKey), `turn-review-line turn-review-${row.kind}`);
        control.dataset.reviewLine = String(number);
        control.setAttribute("aria-label", `旧行 ${row.old ?? "无"}，新行 ${row.next ?? "无"}，${row.text}`);
        control.setAttribute("aria-pressed", "false");
        control.append(el("span", "turn-review-number", String(row.old ?? "")),
          el("span", "turn-review-number", String(row.next ?? "")), value);
        return control;
      })));
      return panel;
    });
    replace(ui.files, ...files);
    if (!ui.dialog.open) ui.dialog.showModal();
    if (item) {
      const first = files[item.file]?.querySelector(`[data-review-line="${item.start}"]`);
      requestAnimationFrame(() => first?.scrollIntoView({block:"center"}));
    }
    update();
  }

  function select(file, rows, index, extend) {
    if (!state) return;
    const prior = state.selected;
    let anchor = extend && prior?.file === file ? prior.anchor : index;
    if (rows.slice(Math.min(anchor,index), Math.max(anchor,index)).some(row => row.kind === "header")) anchor = index;
    state.selected = {file, anchor, start:Math.min(anchor,index), end:Math.max(anchor,index)};
    update();
  }

  function label(file, rows) {
    const ranges = [["旧版", "old"], ["新版", "next"]].flatMap(([side, key]) => {
      const numbers = rows.map(row => row[key]).filter(Number.isSafeInteger);
      if (!numbers.length) return [];
      const first = numbers[0], last = numbers.at(-1);
      return [`${side}第 ${first}${first === last ? "" : `–${last}`} 行`];
    });
    return [file.path, ...ranges].join(" · ");
  }

  function collectNote() {
    if (!state?.selected || !ui.note.value.trim()) return;
    const {file:index, start, end} = state.selected;
    const file = state.review.files[index];
    const rows = patchRows(file.patch).slice(start, end + 1);
    const text = rows.map(row => row.text).join("\n");
    const source = {kind:"review", run:state.review.run, file:index, start, label:label(file, rows)};
    state.notes.push({text, comment:ui.note.value.trim(), source});
    state.selected = null;
    ui.note.value = "";
    update();
  }

  function update() {
    if (!state) return;
    const {selected, notes} = state;
    for (const line of ui.files.querySelectorAll("[data-review-line]")) {
      const file = Number(line.closest("[data-review-file]").dataset.reviewFile);
      const index = Number(line.dataset.reviewLine);
      line.setAttribute("aria-pressed", String(selected?.file === file && selected.start <= index && index <= selected.end));
    }
    ui.note.disabled = !selected;
    ui.collect.disabled = !selected || !ui.note.value.trim();
    ui.use.disabled = !notes.length;
    ui.chosen.hidden = !notes.length;
    replace(ui.chosen, ...notes.map((note, index) =>
      el("li", null, el("span", null, `${note.source.label} · ${note.comment}`),
        setControlLabel(button(icon("close"), () => { notes.splice(index,1); update(); }, "icon-button"), "移除批注"))));
  }

  function insert() {
    const input = byId("direct-composer").querySelector(".dsh-composer-input");
    if (!state?.notes.length || state.view !== direct.view || !input?.addQuote || input.readOnly) {
      message(ui.error, "当前会话已变化或暂不可编辑，请稍后重试。");
      return;
    }
    if (quotedDraftText({...state.view, quotes:[...(state.view.quotes || []), ...state.notes]}).length > 25_000) {
      message(ui.error, "加入这些批注后会超过 25000 字，请缩小范围。");
      return;
    }
    for (const item of state.notes) {
      if (!input.addQuote(item.text, {source:item.source, comment:item.comment})) return;
    }
    state.focus = input;
    ui.dialog.close();
    input.focus({preventScroll:true});
  }

  function completed(view, turn, event) {
    view.latestReviewRun = null;
    if (!event.review?.length || event.cancelled || event.error) return;
    view.latestReviewRun = event.run_id;
    const review = {run:event.run_id, nativeTurn:event.native_turn_id, files:event.review};
    (view.turnReviews ||= new Map()).set(review.run, review);
    if (view.turnReviews.size > 10) view.turnReviews.delete(view.turnReviews.keys().next().value);
    turn.reviewRun = review.run;
  }

  function buttonFor(view, turn = null) {
    let review = turn ? view.turnReviews?.get(turn.reviewRun) :
      view.run ? null : view.turnReviews?.get(view.latestReviewRun);
    if (turn && !review && turn.native_turn_id)
      review = [...(view.turnReviews?.values() || [])].find(item => item.nativeTurn === turn.native_turn_id);
    return review ? button("本轮改动", () => open(view, review), "text-button turn-review-trigger") : null;
  }

  function locate(view, source) {
    const review = view.turnReviews?.get(source.run);
    if (!review) return false;
    open(view, review, source);
    return true;
  }

  return {completed, buttonFor, locate};
})();
