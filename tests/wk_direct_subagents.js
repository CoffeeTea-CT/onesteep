const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const check = (value, message) => { if (!value) throw Error(message); return value; };
const wait = async (fn, message) => {
  for (let tries = 0; tries < 300; tries++) {
    const value = fn();
    if (value) return value;
    await sleep(35);
  }
  throw Error(message);
};
const nativeInput = event => window.webkit.messageHandlers.chatUXSnapshot.postMessage(event);
const capture = (name, width=1280, height=840) =>
  nativeInput({name:`${name}.png`,width,height});
const input = () => $("#direct-composer .dsh-composer-input");
const panel = () => $(".direct-subagents-panel");
const log = () => $(".direct-subagents-log");
const visible = node => node && !node.closest("[hidden]") && !!node.getClientRects().length;
const sidebar = id => $(`.direct-session-more[data-library-key="codex/${id}"]`)?.closest(".direct-session-row")?.querySelector(".thread-row");
const action = text => all(".direct-subagents-inline-control").find(item => item.querySelector(".direct-subagents-name")?.textContent === text);
const close = () => $('[aria-label="关闭子 Agent 面板"]').click();
const reading = () => {
  const scroll = $("#direct-scroll"), top = scroll.getBoundingClientRect().top;
  const anchor = all("#direct-turns .direct-turn").find(turn => turn.getBoundingClientRect().bottom > top);
  return {id:anchor?.dataset.turnIndex, offset:(anchor?.getBoundingClientRect().top ?? top) - top};
};

async function openSession(id) {
  (await wait(() => sidebar(id), "找不到主会话")).click();
  await wait(() => direct.view?.thread?.id === id && input(), "未切换到主会话");
}

const css = (node, property) => getComputedStyle(check(node, `缺少 ${property} 样式节点`))[property];
function tokenColor(tokenName) {
  const probe = el("span");
  probe.style.color = `var(${tokenName})`;
  document.body.append(probe);
  const value = css(probe, "color");
  probe.remove();
  return value;
}

function assertMenu(panel) {
  check(visible(panel), "弹层未显示");
  check(css(panel, "borderRadius") === "12px" && css(panel, "padding") === "4px" &&
    css(panel, "borderTopWidth") === "1px" && css(panel, "backgroundColor") === tokenColor("--bg-popover"), "弹层规格不符");
  for (const option of panel.querySelectorAll("button[aria-pressed]")) {
    const selected = option.getAttribute("aria-pressed") === "true";
    const checkIcon = option.lastElementChild;
    const hasCheck = checkIcon instanceof SVGElement && checkIcon.innerHTML === icon("check").innerHTML;
    if (option.classList.contains("dsh-segment")) {
      check(css(option, "height") === "30px" && css(option, "borderRadius") === "6px" &&
        css(option, "fontSize") === "12px" && !hasCheck &&
        (!selected || css(option, "backgroundColor") === tokenColor("--bg-current-tab")), "Agent 分段尺寸或选中态不符");
      continue;
    }
    const heightOK = option.classList.contains("dsh-permission-option")
      ? option.getBoundingClientRect().height >= 44 : css(option, "height") === "30px";
    check(heightOK && css(option, "borderRadius") === "6px" &&
      css(option, "fontSize") === "13px", "菜单项尺寸不符");
    check(hasCheck === selected && (!selected || css(checkIcon, "width") === "14px" &&
      css(option, "backgroundColor") === tokenColor("--bg-selected")), "菜单项对勾与 aria-pressed 不一致");
  }
}

async function verifyConversationStyles() {
  close();
  const [previous, latest] = all(".dsh-msg-footer:not([hidden])").slice(-2);
  previous.scrollIntoView({block:"center"});
  await nativeInput({mouse:"move", x:10, y:10});
  await wait(() => css(latest, "opacity") === "1" && css(previous, "opacity") === "0", "最后回复或倒数第二条默认 footer 透明度错误");
  const reply = previous.parentElement.querySelector(".direct-reply").getBoundingClientRect();
  await nativeInput({mouse:"move", x:reply.left + 8, y:reply.top + 8});
  await wait(() => css(previous, "opacity") === "1", "悬停没有显示倒数第二条 footer");
  await nativeInput({mouse:"move", x:10, y:10});
  const copy = previous.querySelector('button[aria-label="复制回复"]');
  const before = previous.parentElement.parentElement.querySelector(".user-message-copy");
  before.focus();
  await wait(() => css(previous, "opacity") === "0", "移开鼠标后 footer 没有恢复隐藏");
  for (let attempts = 0; document.activeElement !== copy && attempts < 5; attempts++) {
    await nativeInput({key:"tab"});
    await sleep(35);
  }
  check(document.activeElement === copy && copy.tabIndex === 0, "原生 Tab 未能进入透明 footer");
  await wait(() => css(previous, "opacity") === "1", "footer 键盘聚焦后仍不可见");
  check(css(copy, "width") === "28px" && css(copy, "height") === "28px" &&
    css(copy.firstElementChild, "width") === "14px" && css(copy.firstElementChild, "strokeWidth") === "1.6px",
    "footer 图标按钮尺寸或描边错误");
  const originalCopy = writeClipboard;
  let copied;
  try {
    writeClipboard = async value => { copied = value; return true; };
    await nativeInput({key:"enter"});
    await wait(() => copied && copy.getAttribute("aria-label") === "已复制", "复制动作未收到回复正文或回执");
    check(copied === direct.view.turns.at(-2).reply, "复制的内容不是倒数第二条原始回复");
  } finally { writeClipboard = originalCopy; }
  const modelTurn = direct.view.turns.at(-1);
  const oldModel = modelTurn.model;
  const models = direct.catalog.codex.models;
  models.push({id:"devin/claude-opus-5-5",label:"Claude Opus 5.5 · 来源"});
  for (const [id, name] of [["devin/claude-opus-5-5", "Claude Opus 5.5"], ["devin/swe-2[1m]", "swe-2"]]) {
    modelTurn.model = id;
    modelTurn.element.paintModel();
    const badge = latest.querySelector(".dsh-model-badge");
    check(badge.textContent.split(" · ", 1)[0] === name && badge.title === id, "回复的型号可读名或原始 ID 错误");
  }
  models.pop();
  modelTurn.model = oldModel;
  modelTurn.element.paintModel();
  copy.blur();

  const synthetic = directSubagents.turnControl(direct.view, {subagent_calls:[
    {task_name:"/root/solo", label:"单独", status:"failed", description:"任务说明", task_description:"任务说明",
      started_at:"2026-12-03T01:00:00Z", ended_at:"2026-12-03T01:03:05Z"}
  ]});
  $("#direct-turns").append(synthetic);
  check(!synthetic.querySelector(".direct-subagents-group-title") &&
    synthetic.querySelector(".direct-subagents-row-status") instanceof SVGElement &&
    synthetic.querySelector(".direct-subagents-row-status").dataset.state === "failed" &&
    synthetic.querySelector(".direct-subagents-description").textContent === "任务说明" &&
    synthetic.querySelector(".direct-subagents-avatar").textContent === "单" &&
    synthetic.querySelector(".direct-subagents-elapsed").textContent === "3m 05s", "单子 Agent 行、失败 SVG、任务说明、首字头像或耗时错误");
  const description = synthetic.querySelector(".direct-subagents-description");
  check(synthetic.querySelectorAll(".direct-subagents-description").length === 1 &&
    description.parentElement.title === description.textContent &&
    description.parentElement.querySelector(".direct-subagents-name").textContent === "单独", "名称与描述未各自渲染一次");
  const hoverRule = [...document.styleSheets].flatMap(sheet => [...sheet.cssRules])
    .find(rule => rule.selectorText === ".direct-subagents-row:hover");
  check(hoverRule?.style.getPropertyValue("background") === "var(--bg-subtle)", "子 Agent 行缺少 bg-subtle 悬停背景");
  synthetic.remove();
  const running = directSubagents.turnControl(direct.view, {subagent_calls:[
    {task_name:"/root/running", label:"运行", status:"started", started_at:Date.now() - 12000},
    {task_name:"/root/stopped", label:"停止", status:"stopped"}
  ]});
  $("#direct-turns").append(running);
  directSubagents.updateClock();
  const elapsed = running.querySelector(".direct-subagents-elapsed");
  const start = elapsed.textContent;
  await wait(() => elapsed.textContent !== start, "运行中耗时未逐秒更新");
  Object.defineProperty(document, "hidden", {configurable:true, value:true});
  try {
    document.dispatchEvent(new Event("visibilitychange"));
    const paused = elapsed.textContent;
    await sleep(1150);
    check(elapsed.textContent === paused, "页面不可见时仍在更新子 Agent 耗时");
  } finally {
    delete document.hidden;
    document.dispatchEvent(new Event("visibilitychange"));
  }
  check(running.querySelector('[data-state="stopped"]') instanceof SVGElement, "停止状态没有使用 SVG");
  check(!/\p{Extended_Pictographic}/u.test($("#direct-main").textContent), "#direct-main 含 Emoji 字符");
  const sampleButtons = ["button button-primary", "button button-quiet", "button button-outline", "text-button"]
    .map(className => button("样式", null, className));
  $("#direct-main").append(...sampleButtons);
  for (const [index, control] of sampleButtons.entries()) {
    const ghost = index === 3;
    check(css(control, "height") === (ghost ? "28px" : "30px") &&
      css(control, "borderRadius") === (ghost ? "6px" : "8px") &&
      (ghost ? css(control, "borderTopWidth") === "0px" :
        css(control, "backgroundColor") === tokenColor(index === 0 ? "--accent" : "--bg-app")),
    "Primary、Secondary 或 Ghost computed style 不符");
  }
  check(css(sampleButtons[3], "backgroundColor") === "rgba(0, 0, 0, 0)", "Ghost 背景不透明");
  check(css(previous, "transitionDuration") === (matchMedia("(prefers-reduced-motion: reduce)").matches ? "0s" : "0.12s"),
    "footer 动画并非 120ms");
  // Activate the actual media rules in this isolated WebView without changing macOS accessibility settings.
  const reducedRules = [...document.styleSheets].flatMap(sheet => [...sheet.cssRules])
    .filter(rule => rule.media?.mediaText === "(prefers-reduced-motion: reduce)");
  check(reducedRules.length, "缺少 reduced-motion 规则");
  reducedRules.forEach(rule => { rule.media.mediaText = "all"; });
  check(css(previous, "transitionDuration") === "0s" &&
    css(sampleButtons[0], "transitionDuration") === "0s" &&
    css(running.querySelector('[data-state="started"]'), "animationName") === "none",
    "reduced-motion 下仍有过渡或 spinner 动画");
  const iconButton = $(".icon-button");
  check(iconButton && [null, "::before", "::after"].every(pseudo => {
    const style = getComputedStyle(iconButton, pseudo);
    const zero = value => value.split(",").every(duration => duration.trim() === "0s");
    return zero(style.transitionDuration) && zero(style.animationDuration) && style.animationIterationCount === "1";
  }) && running.querySelector('[data-state="started"] path')?.getAttribute("d") === "M12 3a9 9 0 1 1-9 9",
  "reduced-motion 下图标按钮、伪元素或静态圆弧样式不符");
  reducedRules.forEach(rule => { rule.media.mediaText = "(prefers-reduced-motion: reduce)"; });
  running.remove();
  sampleButtons.forEach(node => node.remove());
  directSubagents.updateClock();

  const selectedThread = sidebar(qaPaths.firstID);
  check(css(selectedThread.querySelector(".direct-session-time"), "color") === tokenColor("--muted"), "选中会话时间未使用 muted");
  const library = window.directLibrary;
  try {
    window.directLibrary = null;
    renderThreads();
    check(css($('.thread-row[aria-current="true"] .thread-origin'), "color") === tokenColor("--muted"),
      "有来源文字的选中会话未使用 muted");
  } finally {
    window.directLibrary = library;
    renderThreads();
  }
  check(css($(".dsh-code-header > span"), "color") === tokenColor("--muted") &&
    css($(".dsh-code-header .dsh-copy"), "color") === tokenColor("--muted"), "代码头或复制按钮未使用 muted");
  check(css($(".dsh-workspace-tag"), "color") === tokenColor("--faint") &&
    css($(".dsh-workspace-tag"), "fontSize") === "12px" &&
    css($(".dsh-workspace-tag"), "padding") === "0px" &&
    css($(".dsh-user-bubble"), "borderBottomRightRadius") === "6px", "工作区标签或用户气泡样式错误");
  for (const [trigger, popup, filename] of [
    [".dsh-model-trigger", ".model-popover", "batch4-model"],
    [".dsh-effort-trigger", ".effort-popover", "batch4-effort"],
    [".dsh-permission-trigger", ".permission-popover", "batch4-permission"],
    [".dsh-plus-btn", ".composer-add-popover", "batch4-add"]
  ]) {
    $(trigger).click();
    assertMenu($(popup));
    if (popup === ".model-popover") check(css($(".dsh-segment[aria-pressed=false]"), "color") === tokenColor("--muted"),
      "未选中 Agent 分段未使用 muted");
    await capture(filename);
    check(css($(popup), "opacity") === "1", "截图时弹层仍透明");
    $(trigger).click();
  }

  const root = document.documentElement;
  const theme = root.dataset.theme;
  const source = "flowchart LR\nA[验收节点] --> B[目标节点]";
  root.dataset.theme = "dark";
  const message = markdown(`\`\`\`mermaid\n${source}\n\`\`\``, true);
  const card = message.querySelector(".chat-mermaid");
  const bad = mermaidCard("invalid mermaid", true);
  latest.before(message, bad);
  const chatRect = () => card.querySelector("svg .node rect");
  try {
    const darkNode = await wait(chatRect, "历史消息中的深色 Mermaid 未渲染");
    const darkFill = css(darkNode, "fill");
    root.dataset.theme = "light";
    await Promise.resolve();
    const node = await wait(chatRect, "明色 Mermaid 未渲染");
    const fill = css(node, "fill");
    check(node !== darkNode && fill !== darkFill && card.isConnected,
      "从深色切到浅色后，消息中的 Mermaid 仍返回旧 SVG 或旧填色");
    await wait(() => bad.querySelector('[data-diagram="invalid"] pre')?.textContent === "invalid mermaid",
      "失败的 Mermaid 没有保留原代码");
    root.dataset.theme = "dark";
    await wait(() => chatRect() && css(chatRect(), "fill") !== fill,
      "切换到深色后既有 Mermaid 节点填色未变化");
    check(card.querySelector("pre code").textContent === source, "主题重绘后 Mermaid 源码丢失");
    card.scrollIntoView({block:"center"});
    await capture("batch4-mermaid-dark");
    card.remove();
    root.dataset.theme = "light";
    await sleep(35);
    message.append(card);
    await wait(() => chatRect() && css(chatRect(), "fill") === fill,
      "缓存的对话轮次在重新挂载后没有应用当前浅色主题");
    await capture("batch4-mermaid-light");
    const editorNode = el("div");
    latest.before(editorNode);
    const api = await loadEditor();
    const editor = api.create(editorNode, `\`\`\`mermaid\n${source}\n\`\`\``, () => {});
    try {
      const editorRect = () => editorNode.querySelector("svg .node rect");
      await wait(() => editorRect() && css(editorRect(), "fill") === fill, "编辑器 Mermaid 浅色未渲染");
      await nativeInput({appearance:"dark"});
      await wait(() => matchMedia("(prefers-color-scheme: dark)").matches, "WKWebView 未收到系统外观信号");
      check(css(editorRect(), "fill") === fill, "系统外观覆盖了显式浅色主题");
      delete root.dataset.theme;
      await wait(() => editorRect() && css(editorRect(), "fill") !== fill, "系统深色下编辑器图表未重绘");
      await wait(() => chatRect() && css(chatRect(), "fill") === darkFill, "系统深色下消息图表未重绘");
      await nativeInput({appearance:"light"});
      await wait(() => editorRect() && css(editorRect(), "fill") === fill, "系统回到浅色后编辑器图表未重绘");
      await wait(() => chatRect() && css(chatRect(), "fill") === fill, "系统浅色下消息图表未重绘");
      check(editor.getMarkdown().includes(source), "编辑器重绘改变了 Mermaid 源码");
    } finally {
      editor.destroy();
      editorNode.remove();
    }
  } finally {
    card.remove();
    message.remove();
    bad.remove();
    if (theme === undefined) delete root.dataset.theme;
    else root.dataset.theme = theme;
  }
  $("#sidebar-toggle").click();
  await capture("batch4-sidebar-collapsed", 980, 660);
  $("#sidebar-toggle").click();
  await capture("batch4-sidebar-expanded");
  action("Alpha").click();
  await wait(() => visible(panel()) && log().textContent.includes("最终答复已核对两条记录。"), "窄窗截图前无法恢复子 Agent 面板");
}

try {
  await wait(() => token && direct.threads.length >= 2, "隔离 Runner 未启动");
  await openSession(qaPaths.firstID);
  await wait(() => visible(action("Alpha")) && visible(action("Beta")), "本轮历史缺少两位子 Agent 的派工名入口");
  await wait(() => $(".direct-subagents-group-title")?.textContent === "2 个子 Agent · 1 运行中",
    "行内缺少子 Agent 分组与真实运行中计数");
  check($(".direct-subagents-open-icon") instanceof SVGElement, "行内缺少 SVG 打开提示");
  check(action("Alpha").querySelector('[data-state="started"]') instanceof SVGElement &&
    action("Beta").querySelector('[data-state="unknown"]') instanceof SVGElement, "真实状态没有用 SVG 表示");
  check(all(".direct-subagents-inline-control").every(node => node.getBoundingClientRect().height === 34),
    "子 Agent 行高不等于 34px");
  check(!sidebar(qaPaths.alpha) && !sidebar(qaPaths.beta), "子 Agent 进入了主会话列表");
  const note = "从子 Agent 面板返回后应保留的主会话草稿";
  input().value = note;
  input().dispatchEvent(new InputEvent("input", {bubbles:true, inputType:"insertText"}));
  const parentBefore = direct.view;
  action("Alpha").focus();
  await nativeInput({key:"enter"});
  await wait(() => visible(panel()) && log().textContent.includes("核对资料已核对来源。"), "第一位子 Agent 公开进度未加载");
  check(action("Alpha").getAttribute("aria-pressed") === "true" &&
    $('.direct-subagents-choice[aria-pressed="true"]').dataset.child === qaPaths.alpha,
    "Enter 打开面板后两处没有选中同一子 Agent");
  // 先核对语义选中，再等 120 毫秒的高亮过渡完成后核对最终色值。
  await wait(() => action("Alpha").getAttribute("aria-current") === "true" &&
    css(action("Alpha"), "backgroundColor") === tokenColor("--bg-selected") &&
    !action("Beta").hasAttribute("aria-current"), "主对话未高亮当前子 Agent");
  check(log().textContent.includes("执行命令") && log().textContent.includes("已开始"), "没有子 Agent 的原生状态或工具摘要");
  const firstContent = [...log().children].map(element => element.className);
  check(!log().textContent.includes("显示原生记录中最近的公开内容") &&
    firstContent.join(",") === "direct-subagents-summary,direct-subagents-events",
    "截断日志已返回内容时，子 Agent 状态后仍塞入了重复提示");
  check(!log().textContent.includes("私有") && !log().textContent.includes("继承父") &&
    !log().textContent.includes("不可展示"), "右栏暴露非公开原生记录");
  await capture("subagent-progress");
  $("#direct-scroll").scrollTop -= 100;
  const scroll = reading();
  close();
  const restored = reading();
  check(!visible(panel()) && action("Alpha").getAttribute("aria-pressed") === "false" && direct.view === parentBefore && restored.id === scroll.id &&
    Math.abs(restored.offset - scroll.offset) < 6 && input().value === note,
    "关闭时主会话滚动、对象或草稿发生变化");
  check(!all(".direct-subagents-inline-control[aria-current]").length, "关闭面板后主对话子 Agent 行仍标记为当前");
  await wait(() => [...panel().querySelectorAll(".direct-subagents-choice"), action("Alpha"), action("Beta")].every(item =>
    !item.hasAttribute("aria-current") && item.getAttribute("aria-pressed") === "false" &&
    css(item, "backgroundColor") !== tokenColor("--bg-selected")), "关闭面板后子 Agent 行仍保留选中状态");

  action("Beta").click();
  await wait(() => log().textContent.includes("Beta") && log().textContent.includes("状态未记录"),
    "第二位子 Agent 的未知状态没有诚实呈现");
  await wait(() => action("Beta").getAttribute("aria-current") === "true" &&
    css(action("Beta"), "backgroundColor") === tokenColor("--bg-selected") &&
    !action("Alpha").hasAttribute("aria-current"), "选择 Beta 后主对话高亮未移动");
  const currentChoices = all('.direct-subagents-choice[aria-current="true"]');
  await wait(() => currentChoices.length === 1 && currentChoices[0].dataset.child === qaPaths.beta &&
    currentChoices[0].getAttribute("aria-pressed") === "true" &&
    css(currentChoices[0], "backgroundColor") === tokenColor("--bg-selected"),
    "重新打开后面板没有选中新打开的子 Agent");
  const tab = all(".direct-subagents-choice").find(item => item.dataset.child === qaPaths.alpha);
  check(tab, "没有在右栏选择其他子 Agent 的入口").click();
  await wait(() => log().textContent.includes("核对资料已核对来源。"), "右栏切换到了错误的子 Agent");
  check(action("Alpha").getAttribute("aria-pressed") === "true" && action("Beta").getAttribute("aria-pressed") === "false" &&
    $('.direct-subagents-choice[aria-pressed="true"]').dataset.child === qaPaths.alpha,
    "从右栏切换后主对话高亮未同步");
  await wait(() => action("Alpha").getAttribute("aria-current") === "true" &&
    css(action("Alpha"), "backgroundColor") === tokenColor("--bg-selected") &&
    !action("Beta").hasAttribute("aria-current"), "右栏切换后主对话 aria-current 或背景未同步");
  await request("/v2/qa/subagents-finish", {body:{}});
  await wait(() => log().textContent.includes("新增进度已进入本机记录。") &&
    log().textContent.includes("最终答复已核对两条记录。") && log().textContent.includes("已完成"),
    "可见面板没有自动读取新增进度及最终答复");
  check($(".direct-subagents-group-title").textContent === "2 个子 Agent · 已全部结束" &&
    action("Alpha").querySelector('[data-state="completed"]') instanceof SVGElement, "完成后主列表计数或 SVG 未更新");
  check(all(".direct-subagents-reply").length === 1, "原生回显与最终答复重复展示");
  await request("/v2/qa/subagents-fail-once", {body:{}});
  $(".direct-subagents-quiet").click();
  await wait(() => log().textContent.includes("隔离验证的临时读取错误"), "右栏没有显示临时读取错误");
  await wait(() => log().textContent.includes("最终答复已核对两条记录。"), "刷新失败后没有恢复读取");
  const scope = parentBefore.grantScope;
  const binding = directDraftBinding(parentBefore.workspace);
  async function rejects(parent, child) {
    const query = new URLSearchParams({parent, child, workspace:parentBefore.workspace, binding});
    try { await request(`/v2/direct/subagents?${query}`, {scope}); return false; }
    catch (error) { return error.message.includes("已验证"); }
  }
  check(await rejects(qaPaths.secondID, qaPaths.alpha) && await rejects(qaPaths.firstID, qaPaths.foreign) &&
    await rejects(qaPaths.firstID, qaPaths.mismatch), "跨父、跨工作区或来源不符的子会话未被拒绝");
  await openSession(qaPaths.secondID);
  await wait(() => !visible(panel()) && !visible($(".direct-subagents-trigger")), "切到无子 Agent 的会话后仍占用入口");
  await openSession(qaPaths.firstID);
  await wait(() => visible(action("Alpha")), "重开主会话没有恢复历史原生子 Agent 链接");
  action("Alpha").click();
  await wait(() => log().textContent.includes("最终答复已核对两条记录。"), "重开主会话读不回原生子 Agent 最终答复");
  await verifyConversationStyles();
  // 后台窗口缩窄后可能被 macOS 判为隐藏，先完成需要可见窗口订阅的交互。
  await capture("subagent-completed-narrow", 980, 660);
  const box = panel().getBoundingClientRect();
  check(box.right <= innerWidth && box.left >= 0 && box.height <= innerHeight, "窄窗右栏超出视口");
  check(panel().contains(document.elementFromPoint(box.right - 40, box.bottom - 30)), "窄窗输入舱遮住了右栏滚动区域");
  return [{case:"subagents",status:"通过",evidence:"分组、SVG、耗时、键盘打开、双向选中、更新、隐私、草稿与阅读位置、重开、窄窗"},
    {case:"conversation-style",status:"通过",evidence:"footer 悬停和 Tab、复制、按钮与菜单、主题对比度、reduced-motion 样式、Mermaid 重绘"}];
} catch (error) {
  await capture("subagent-failed").catch(() => {});
  return [{case:"subagents",status:"失败",evidence:error.message}];
}
