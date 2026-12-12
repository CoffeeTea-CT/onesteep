// 真实 Runner 协议和页面入口，外部模型及工作区均为隔离夹具。
const $ = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const check = (value, detail) => { if (!value) throw Error(detail); return value; };
const wait = async (predicate, detail, limit = 350) => {
  for (let index = 0; index < limit; index++) {
    const result = await predicate();
    if (result) return result;
    await sleep(25);
  }
  throw Error(detail);
};
const visible = node => !!node && !!node.getClientRects().length && !node.closest('[hidden]');
const buttonWith = (label, root = document) => all('button', root).find(node => visible(node) && !node.disabled &&
  (node.getAttribute('aria-label') === label || node.textContent.trim() === label));
const click = async (label, root) => (await wait(() => buttonWith(label, root), `找不到 ${label}`)).click();
const capture = (name, width = 1280, height = 840) =>
  window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:`${name}.png`, width, height});
const input = () => $('#direct-composer .dsh-composer-input');
const feed = () => $('#direct-turns');
const currentKey = () => `${direct.view?.thread?.agent}/${direct.view?.thread?.id}`;
const fixtureRequest = (name, body) => request(`/v2/qa/${name}`, body === undefined ? undefined : {body});
const qaRun = (run_id, action, fields = {}) => fixtureRequest('run', {run_id, action, ...fields});
const rows = () => all('.direct-turn', feed());
const quotes = () => all('#direct-composer .quote-card');
const key = (value, control, extras = {}) => control.dispatchEvent(new KeyboardEvent('keydown',
  {key:value, bubbles:true, cancelable:true, ...extras}));
const summary = [];

function type(control, value) {
  control.focus({preventScroll:true});
  control.value = value;
  if (control.setSelectionRange) control.setSelectionRange(value.length, value.length);
  control.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText'}));
}

async function run(number, test) {
  if (!qaCases.includes(number)) return;
  try { summary.push({case:number, status:'通过', evidence:await test()}); }
  catch (error) {
    summary.push({case:number, status:'失败', evidence:error.message});
    await capture(`failed-${number}`).catch(() => {});
    document.querySelector('dialog[open]')?.close();
  }
}

async function openThread(id, agent = 'codex') {
  const row = await wait(() => $(`.direct-session-more[data-library-key="${agent}/${id}"]`)?.closest('.direct-session-row')
    ?.querySelector('.thread-row'), `隔离原生会话未列出 ${agent}/${id}`);
  row.click();
  await wait(() => currentKey() === `${agent}/${id}` && input(), `无法加载 ${agent}/${id}`);
  await sleep(240);
}

async function send(text) {
  type(input(), text);
  await click('发送', $('#direct-composer'));
  return wait(() => direct.view.run, '真实 Runner 未接受当前会话请求');
}

async function complete(run_id, reply) {
  const originalEvent = directEvent;
  const received = [];
  directEvent = event => {
    const row = event.run_id === run_id ? {kind:event.kind, cursor:event.cursor} : null;
    if (row) received.push(row);
    try { return originalEvent(event); }
    catch (error) { if (row) row.error = error.message; throw error; }
  };
  try {
    await qaRun(run_id, 'finish', {reply});
    await wait(() => !direct.view.run, '原会话未收到完成回执');
  } catch (error) {
    const active = direct.runs.get(run_id);
    const events = (await fixtureRequest('events')).filter(event => event.run_id === run_id)
      .map(({kind,cursor}) => ({kind,cursor}));
    throw Error(`${error.message} · ${JSON.stringify({events, received, cursor:active?.cursor,
      activeView:active?.view === direct.view, run:direct.view.run})}`);
  } finally { directEvent = originalEvent; }
}

function selectText(root, phrase) {
  const iterator = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let piece; (piece = iterator.nextNode());) {
    const start = piece.data.indexOf(phrase);
    if (start < 0) continue;
    piece.parentElement.scrollIntoView({block:'center'});
    const selection = getSelection();
    const range = document.createRange();
    range.setStart(piece, start);
    range.setEnd(piece, start + phrase.length);
    selection.removeAllRanges();
    selection.addRange(range);
    document.dispatchEvent(new Event('selectionchange'));
    return;
  }
  throw Error(`没有可选择的原文 ${phrase}`);
}

async function questions() {
  await openThread(qaPaths.secondID);
  const before = await fixtureRequest('state');
  const activeRun = await send('保持同轮处理原生问答。');
  const identity = await qaRun(activeRun, 'question', {blocking:false});
  check(identity.request_id && identity.thread_id === qaPaths.secondID, '原生问题未关联正确会话');
  const card = () => $(`.direct-question-card[data-request-id="${identity.request_id}"]`);
  const alternative = () => all('.direct-question-option', card() || document).find(control => control.textContent.includes('样本甲'));
  await wait(() => card()?.textContent.includes('本轮仍在继续，可稍后回答') && alternative(), '未出现带描述的非阻塞原生问题');
  const url = `/v2/direct/question?${new URLSearchParams(identity)}`;
  check(await request(url, {scope:crypto.randomUUID()}).then(() => false, error => error.status === 409),
    '原生问题可被其他窗口读取');
  await qaRun(activeRun, 'delta');
  await wait(() => feed().textContent.includes('等待答复期间仍然生成的内容。'), '非阻塞原生问题后本轮停止了生成');
  check(direct.view.run === activeRun && $('.direct-question-submit', card())?.disabled === true, '待答期间原轮或提交初始状态错误');
  alternative().click();
  const field = $('.direct-question-other', card());
  type(field, '只检查隔离样本，不改记录。');
  await capture('16-question-open', 980, 660);
  const submit = $('.direct-question-submit', card());
  submit.click();
  submit.click();
  await wait(() => card()?.textContent.includes('已把答复交回本轮'), '选项加文字的答复未交回原轮');
  const state = await fixtureRequest('state');
  check(state.accepted.length === before.accepted.length + 1 && state.wire.length === before.wire.length + 1 &&
    state.wire.at(-1).run_id === activeRun && state.wire.at(-1).turn_id === identity.turn_id &&
    state.wire.at(-1).value.answers.pick.answers[0] === '样本甲' &&
    state.wire.at(-1).value.answers.more.answers[0] === '只检查隔离样本，不改记录。', '双击重复或原生答复结构、会话、轮次错误');
  const replay = () => request('/v2/direct/answer', {scope:direct.view.grantScope,
    body:{...identity, answers:{pick:{option:0}, more:{text:'重复答复'}}}});
  check(await replay().then(() => false, error => error.status === 409), '重复或过期的问题仍接受第二次提交');
  const later = await qaRun(activeRun, 'question', {blocking:true});
  const blocking = () => $(`.direct-question-card[data-request-id="${later.request_id}"]`);
  await wait(() => blocking()?.textContent.includes('答复后继续本轮'), '阻塞式请求没有独立提示');
  const publicEvents = (await fixtureRequest('events')).filter(item => item.kind === 'question');
  check(publicEvents.length >= 2 && !JSON.stringify(publicEvents).includes('需要检查哪个样本'), '事件流泄漏私有问题内容');
  await complete(activeRun, '同一原生会话在选项答复后结束。');
  await wait(() => blocking()?.classList.contains('settled'), '原生轮结束后剩余待答仍可提交');
  return '真实提问服务、跨窗口拒绝、同轮流式/阻塞、选项及自由文本、双击和重复保护，事件流仅公开身份';
}

async function reviewingDiffs() {
  await openThread(qaPaths.firstID);
  const before = await fixtureRequest('state');
  const activeRun = await send('审阅当前轮的文件变更。');
  await fixtureRequest('other-window-save', {});
  await qaRun(activeRun, 'review');
  await fixtureRequest('other-window-save', {same_file:true});
  await complete(activeRun, '本轮只改了已捕获补丁的文件。');
  check(rows().at(-1).querySelector('.dsh-updated-docs')?.textContent.includes('qa-other-window.md'),
    '只有原生路径时未保留既有已更新文件入口');
  await click('本轮改动');
  const modal = await wait(() => $('.turn-review-dialog[open]'), '本轮可信差异未打开');
  const fileNames = all('.turn-review-file summary', modal).map(node => node.textContent.trim());
  check(fileNames.length === 1 && fileNames[0].endsWith('qa-review.txt') &&
    !modal.textContent.includes('另一窗口'), '并行保存或路径-only 变更错误混进本轮差异');
  const add = all('.turn-review-line', modal).find(node => node.textContent.includes('仓库初审口径'));
  const tail = all('.turn-review-line', modal).find(node => node.textContent.includes('替换后末尾说明'));
  check(add && tail && modal.textContent.includes('仓库旧口径'), '差异缺少可核对的前后版本');
  add.click();
  const note = $('textarea[aria-label="改动批注意见"]', modal);
  type(note, '这里补一个退件举例。');
  await click('添加批注', modal);
  tail.click();
  type(note, '末尾保持三行以内。');
  await click('添加批注', modal);
  await capture('17-turn-review', 980, 660);
  await click('引用到草稿', modal);
  await wait(() => !modal.open && quotes().length === 2, '没有同时回填两处批注');
  check(quotes()[0].textContent.includes('仓库初审口径') && quotes()[0].textContent.includes('这里补一个退件举例') &&
    quotes()[1].textContent.includes('替换后末尾说明') && quotes()[1].textContent.includes('末尾保持三行以内'),
    '回填原话与用户逐条批注不一致');
  const after = await fixtureRequest('state');
  check(after.accepted.length === before.accepted.length + 1, '审阅与引用触发了额外发送');
  if (buttonWith('查看出处', quotes()[1])) {
    await click('查看出处', quotes()[1]);
    await wait(() => modal.open, '回到批注出处没有打开该轮差异');
    modal.close();
  }
  const feedback = await send('请一次处理两条修改意见。');
  const delivered = await fixtureRequest('state');
  const payload = delivered.accepted.at(-1).body.text;
  check(delivered.accepted.length === after.accepted.length + 1 &&
    ['仓库初审口径', '这里补一个退件举例。', '替换后末尾说明', '末尾保持三行以内。', '请一次处理两条修改意见。']
      .every(fragment => payload.includes(fragment)), '显式发送时本轮改动、逐条批注或正文没有一次提交');
  await complete(feedback, '收到两条批注和本轮要求。');
  return '仅本轮补丁、隔离并行保存、文件路径降级、两处按行批注，显式合并提交且零自动发送';
}

async function forkNative() {
  check(qaPaths.fork && qaPaths.firstTurn && qaPaths.secondTurn, '缺少真实原生 Codex 分支夹具');
  await openThread(qaPaths.fork);
  const original = () => feed().textContent;
  check(original().includes('INCLUDED_MARKER') && original().includes('EXCLUDED_MARKER') && rows().length === 2,
    '原生双轮夹具没有经正式历史接口完整加载');
  const before = await fixtureRequest('state');
  const scope = direct.view.grantScope;
  check(!buttonWith('从这一轮建立分支', $('#direct-composer')), '分支入口意外挂在输入草稿');
  await click('从这一轮建立分支', rows()[0]);
  const confirmed = buttonWith('建立分支') || buttonWith('确认建立分支');
  if (confirmed) confirmed.click();
  await wait(() => currentKey() !== `codex/${qaPaths.fork}` && feed().textContent.includes('INCLUDED_MARKER'),
    '原生分支没有打开派生会话');
  check(!feed().textContent.includes('EXCLUDED_MARKER') && rows().length === 1, '派生会话继承了所选轮之后的历史');
  const after = await fixtureRequest('state');
  const branch = after.forks.at(-1);
  check(after.model_requests === before.model_requests && after.forks.length === before.forks.length + 1 &&
    branch.source === qaPaths.fork && branch.through === qaPaths.firstTurn && branch.scope === scope &&
    currentKey() === `codex/${branch.id}`, '原生回执缺范围、会话来源或窗口绑定，或多启动了模型');
  const reused = await request('/v2/direct/fork', {body:branch.body, scope});
  check(reused.id === branch.id, '重复请求产生第二个分支');
  const forged = await request('/v2/direct/fork', {body:{...branch.body, turn_id:crypto.randomUUID(), request_id:crypto.randomUUID()}, scope})
    .then(() => false, error => error.status === 409);
  check(forged, '伪造轮次被原生接口接受');
  check(buttonWith('分支 · 查看来源会话', $('#direct-head')), '两个同名会话无法从标题辨认分支和来源');
  await capture('18-native-fork');
  await click('分支 · 查看来源会话', $('#direct-head'));
  await wait(() => currentKey() === `codex/${qaPaths.fork}` && rows().length === 2,
    '来源会话按钮没有返回精确的直接父会话');
  check(rows().length === 2 && original().includes('EXCLUDED_MARKER'), '建立分支改写了旧会话');
  const persisted = await request(`/v2/direct/threads/codex/${branch.id}`);
  check(persisted.turns.length === 1 && persisted.turns[0].text.includes('INCLUDED_MARKER') &&
    !JSON.stringify(persisted.turns).includes('EXCLUDED_MARKER') && (await fixtureRequest('state')).model_requests === before.model_requests,
    '派生会话后续从真实 API 重开时未保留边界或启动了模型');
  return '真实 Codex app-server 双轮，正式 UI/API 分支严格继承首轮，原会话保持，幂等及伪造轮次拒绝';
}

async function aside() {
  await openThread(qaPaths.firstID);
  const before = await fixtureRequest('state');
  const existingQuotes = quotes().length;
  const mainRun = await send('主线继续研究。');
  type(input(), '主线保留的未发草稿。');
  const source = $('.direct-reply', rows()[0]);
  selectText(source, '第 1 轮测试答复');
  await click('打开临时对话', $('#direct-head'));
  const panel = await wait(() => $('.direct-aside:not([hidden])'), '主会话运行中没有打开临时对话');
  check($('.aside-context', panel).textContent.includes('第 1 轮测试答复'), '临时对话没有明确显示选择的原文');
  const field = $('textarea[aria-label="临时对话内容"]', panel);
  const card = $('.aside-composer', panel);
  check($('h2', panel).textContent === '临时对话' && field.placeholder === '问一个独立问题…' &&
    getComputedStyle(field).resize === 'none' && parseFloat(getComputedStyle(card).paddingBottom) >= 10 &&
    parseFloat(getComputedStyle(card).borderBottomLeftRadius) >= 12, '临时对话输入卡片样式或文案错误');
  type(field, '在旁边核对术语。');
  await click('发送', panel);
  const bring = all('button', panel).find(node => node.textContent === '带入主对话选区');
  const remove = all('button', panel).find(node => node.textContent === '移除引文');
  await wait(() => field.readOnly && bring?.disabled && remove?.disabled, '发送等待回执期间仍可修改临时对话或引用');
  remove.click();
  check(field.value === '在旁边核对术语。' && $('.aside-context', panel).textContent.includes('第 1 轮测试答复') &&
    !$('.aside-log .aside-user', panel), '收到回执前已丢失正文、引用或错误展示已发送');
  await wait(async () => (await fixtureRequest('state')).accepted.length >= before.accepted.length + 2,
    '未观察到待回执的真实临时对话请求');
  check((await fixtureRequest('release-aside', {})).waiting, '没有实际延迟回执的测试证据');
  await wait(() => $('.aside-log', panel).textContent.includes('在旁边核对术语'), '临时对话未进入独立运行');
  const state = await fixtureRequest('state');
  const side = state.accepted.at(-1);
  check(state.accepted.length === before.accepted.length + 2 && side.run_id !== mainRun &&
    side.body.permission_mode === 'read_only' && side.body.aside_parent === qaPaths.firstID && !side.body.thread_id &&
    side.body.text.includes('第 1 轮测试答复') && direct.view.run === mainRun && quotes().length === existingQuotes,
    '临时对话运行共享了主轮次、缺来源、越权或提前修改了主草稿');
  await qaRun(side.run_id, 'finish', {reply:'这是仅有临时对话可见的术语答复。'});
  await wait(() => $('.aside-answer', panel)?.textContent.includes('这是仅有临时对话可见的术语答复'), '临时对话回执没有回到独立面板');
  check(direct.view.run === mainRun && !feed().textContent.includes('仅有临时对话可见') && input().value === '主线保留的未发草稿。',
    '临时对话完成时覆盖、停止或串入了主会话');
  const events = await fixtureRequest('events');
  const child = events.find(event => event.run_id === side.run_id && event.kind === 'thread')?.id;
  check(child && child !== qaPaths.firstID && child !== qaPaths.secondID, '原生临时对话子 ID 错误');
  const adjacent = await request(`/v2/direct/threads/codex/${qaPaths.secondID}`);
  check(adjacent.cwd === qaPaths.cwd, '相邻会话夹具并非相同目录');
  const bad = {...side.body, thread_id:qaPaths.secondID, queued_request_id:crypto.randomUUID(), text:'这条伪造续聊不得送出'};
  check(await request('/v2/direct/send', {scope:side.scope, body:bad}).then(() => false,
    error => error.status === 409 && /关联已失效/.test(error.message)), '同目录相邻会话被错误接受为临时对话子会话');
  check((await fixtureRequest('state')).accepted.length === state.accepted.length, '伪造续聊已到达执行入口');
  type(field, '继续同一条临时对话。');
  await click('发送', panel);
  await wait(() => all('.aside-user', panel).some(node => node.textContent.includes('继续同一条临时对话')), '真实临时对话子会话无法续聊');
  const continued = await fixtureRequest('state');
  const follow = continued.accepted.at(-1);
  check(continued.accepted.length === state.accepted.length + 1 && follow.body.thread_id === child &&
    follow.scope === side.scope && follow.body.aside_parent === qaPaths.firstID && direct.view.run === mainRun,
    '续聊没有由同一临时对话面板使用原生子 ID，或导致主轮变化');
  await qaRun(follow.run_id, 'finish', {reply:'临时对话续聊保持相同子会话。'});
  await wait(() => all('.aside-answer', panel).some(node => node.textContent.includes('临时对话续聊保持相同子会话')),
    '续聊内容没有回到临时对话');
  check(!feed().textContent.includes('临时对话续聊保持相同子会话'), '续聊回复串入主对话');
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance:'light'});
  await capture('19-aside-main-running', 980, 660);
  const heading = $('#direct-head h1');
  check(heading.textContent === '退货长会话测试' && heading.getBoundingClientRect().width >= 70 &&
    $('#direct-head [aria-label="在 Codex 中打开原会话"]'), '窄窗临时对话挤没主会话标题或原生入口可访问名称');
  $('#sidebar-toggle').click();
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance:'dark'});
  await capture('19-aside-dark-collapsed', 520, 660);
  $('#sidebar-toggle').click();
  await click('引用到主对话', panel);
  check(quotes().length === existingQuotes + 1 && quotes().at(-1).textContent.includes('仅有临时对话可见的术语答复') &&
    input().value === '主线保留的未发草稿。' && (await fixtureRequest('state')).accepted.length === continued.accepted.length,
    '明确引用没有只回填草稿，或者多发请求');
  await click('收起临时对话', panel);
  await complete(mainRun, '主会话保持独立并正常完成。');
  return '首轮回执前保护正文和引用，拒绝同目录伪造子 ID，原子 ID 续聊并保持主轮，显式引用只更新主草稿';
}

await wait(() => token && workspaceState && input() && direct.threads.length >= (qaPaths.fork ? 1 : 2),
  '生产页面未完成隔离登录');
await run('16', questions);
await run('17', reviewingDiffs);
await run('19', aside);
await run('18', forkNative);
return summary;
