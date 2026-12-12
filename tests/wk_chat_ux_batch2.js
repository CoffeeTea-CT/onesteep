// 通过生产页面、隔离原生会话和真实 Runner 验收侧栏、阅读和引用。
const $ = (selector, root = document) => root?.querySelector(selector);
const all = (selector, root = document) => root ? [...root.querySelectorAll(selector)] : [];
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const check = (value, detail) => { if (!value) throw Error(detail); return value; };
const wait = async (predicate, detail, limit = 320) => {
  for (let index = 0; index < limit; index++) {
    const observed = predicate();
    if (observed) return observed;
    await sleep(25);
  }
  throw Error(detail);
};
const visible = node => !!node && !!node.getClientRects().length && !node.closest('[hidden]');
const contentLeft = node => node.getBoundingClientRect().left + parseFloat(getComputedStyle(node).paddingLeft);
const buttonWith = (label, root = document) => all('button,summary', root).find(node => visible(node) && !node.disabled &&
  (node.getAttribute('aria-label') === label || node.textContent.trim() === label));
const click = async (label, root) => (await wait(() => buttonWith(label, root), `找不到 ${label}`)).click();
const capture = (name, width = 1280, height = 840) =>
  window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:`${name}.png`, width, height});
const input = () => $('#direct-composer .dsh-composer-input');
const menu = () => $('.direct-session-menu');
const scroll = () => $('#direct-scroll');
const sourceDialog = () => $('.direct-sources-dialog');
const currentKey = () => `${direct.view?.thread?.agent}/${direct.view?.thread?.id}`;
const fixtureRequest = (name, body) => request(`/v2/qa/${name}`, body === undefined ? undefined : {body});
const key = (value, control, extras = {}) => control.dispatchEvent(new KeyboardEvent('keydown',
  {key:value, bubbles:true, cancelable:true, ...extras}));
const type = (control, value) => {
  control.focus({preventScroll:true});
  control.value = value;
  control.setSelectionRange(value.length, value.length);
  control.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText'}));
};
const threadRow = (id, agent = 'codex') =>
  $(`.direct-session-more[data-library-key="${agent}/${id}"]`)?.closest('.direct-session-row');
const sidebarButton = (id, agent) => threadRow(id, agent)?.querySelector('.thread-row');
const sidebarTitle = (id, agent) => sidebarButton(id, agent)?.querySelector('strong')?.textContent;
const badge = (id, agent) => threadRow(id, agent)?.querySelector('.direct-session-badge')?.textContent;
const summary = [];

async function run(number, test) {
  if (!qaCases.includes(number)) return;
  try { summary.push({case:number, status:'通过', evidence:await test()}); }
  catch (error) {
    summary.push({case:number, status:'失败', evidence:error.message});
    await capture(`failed-${number}`).catch(() => {});
    document.querySelector('dialog[open]')?.close();
    if (visible(menu())) key('Escape', menu());
  }
}

async function openThread(id, agent = 'codex') {
  await revealThread(id, agent);
  const control = await wait(() => sidebarButton(id, agent), `没找到 ${agent} 会话 ${id}`);
  control.click();
  await wait(() => currentKey() === `${agent}/${id}` && input(), `会话未切换至 ${agent}/${id}`);
  await sleep(250);
}

async function actions(id, agent = 'codex') {
  await revealThread(id, agent);
  const anchor = () => threadRow(id, agent)?.querySelector('.direct-session-more');
  const hit = control => {
    const box = control.getBoundingClientRect();
    return control.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2));
  };
  const control = await wait(() => visible(anchor()) && anchor(), '会话菜单入口缺失');
  if (!hit(control)) control.scrollIntoView({block:'nearest'});
  await wait(() => {
    const current = anchor();
    if (!visible(current)) return;
    current.focus({preventScroll:true});
    if (!hit(current)) return;
    current.click();
    return true;
  }, `会话菜单按钮未进入侧栏视口 · ${agent}/${id}`);
  return await wait(() => visible(menu()) && menu(), `会话菜单未打开 · ${agent}/${id}`);
}

// 旧版示例目录启动后会迁移为 ws-UUID，创作目录的旧别名为 selfmedia。
const workspaceID = area => canonicalWorkspaceID(area === 'creative' ? 'selfmedia' : area);
const project = area => $(`.direct-session-project[data-workspace="${workspaceID(area)}"]`);
const projectItem = area => $(`.direct-project-item[data-workspace="${workspaceID(area)}"]`);
const projectTitle = area => $('.direct-session-project-title', project(area));
const projectIds = area => all('.direct-session-more', project(area)).map(button => button.dataset.libraryKey);
const projectOrder = () => all('.direct-project-item').map(node => node.dataset.workspace);
const moreSessions = area => $('.direct-project-more', project(area));

async function revealThread(id, agent) {
  const known = direct.threads.find(row => row.id === id && row.agent === agent);
  const area = threadRow(id, agent)?.closest('.direct-session-project')?.dataset.workspace || known?.workspace ||
    (id === qaPaths.other ? 'other' : id === qaPaths.ancient ? 'creative' : 'pm');
  if (visible(threadRow(id, agent)) || !project(area)) return;
  await openProject(area);
  for (let index = 0; index < 18 && !visible(threadRow(id, agent)); index++) {
    const current = moreSessions(area);
    if (!current || current.disabled) { await sleep(100); continue; }
    const before = projectIds(area).length;
    current.click();
    await wait(() => projectIds(area).length !== before || !moreSessions(area), '分页没有刷新项目会话');
  }
}

async function openProject(area) {
  const node = await wait(() => project(area), `缺少工作区 ${area} 的项目入口`);
  if (!node.open) projectTitle(area).click();
  await wait(() => project(area)?.open, `工作区 ${area} 未展开`);
}

function dragProject(source, target) {
  const drag = projectItem(source);
  check(drag.draggable && !$('.direct-project-drag', drag).draggable, '项目排序未从手柄迁到整行');
  const transfer = new DataTransfer();
  const dispatchDrag = (kind, node, fields = {}) => node.dispatchEvent(new DragEvent(kind, {
    bubbles:true, cancelable:true, dataTransfer:transfer, ...fields
  }));
  const dropTarget = projectTitle(target);
  const box = dropTarget.getBoundingClientRect();
  const pointer = {clientX:box.left + box.width / 2, clientY:box.top + 2};
  dispatchDrag('dragstart', drag);
  check(transfer.getData('application/x-steep-project') === drag.dataset.projectKey,
    '拖动未带上原项目数据类型');
  dispatchDrag('dragover', dropTarget, pointer);
  check(dropTarget.dataset.dropEdge === 'before', '项目未显示行首落点');
  dispatchDrag('drop', dropTarget, pointer);
  dispatchDrag('dragend', drag);
}

async function nativeMouse(action, node) {
  const box = node.getBoundingClientRect();
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({
    mouse:action, x:box.left + box.width / 2, y:box.top + box.height / 2
  });
}

async function projectSessions() {
  const sidebar = $('#direct-nav');
  const projectArea = () => $('.direct-session-section-projects');
  const pinned = () => $('.direct-session-section-pinned');
  const search = $('#thread-search');
  check(!$('.workspace-filter-menu', sidebar) && $('#workspace-manage').closest('.direct-session-section-projects'),
    '侧栏仍有重复工作区导航，或管理没有回到项目区');
  const tools = [$('.thread-search'), $('.agent-filter-trigger'), $('#new-direct')].map(node => node.getBoundingClientRect());
  const center = rect => rect.top + rect.height / 2;
  check(tools.every((rect, index) => rect.width > 0 && Math.abs(center(rect) - center(tools[0])) < 2 &&
    (index === 0 || tools[index - 1].right < rect.left)), '搜索、Agent 和新对话没有按顺序放在同一行');
  await openProject('pm');
  await wait(() => projectIds('pm').length === 5 && visible(moreSessions('pm')), '默认展开数量不是 5 条');
  check(!project('other').open && !moreSessions('other'), '收起的项目渲染了更多按钮');
  await openProject('other');
  await wait(() => projectIds('other').length === 1 && visible(threadRow(qaPaths.other)), '未载入单会话项目');
  check(!moreSessions('other'), '单会话项目渲染了更多按钮');
  projectTitle('other').click();
  await wait(() => !project('other').open, '未收起单会话项目');
  const actionState = (opacity, pointerEvents) => {
    const style = getComputedStyle($('.direct-project-new', projectTitle('pm')));
    return style.opacity === opacity && style.pointerEvents === pointerEvents;
  };
  document.activeElement.blur();
  await nativeMouse('move', $('#sidebar-toggle'));
  await wait(() => !projectTitle('pm').matches(':hover') && actionState('0', 'none'), '项目新建默认可见或可点击');
  const activeTitle = $('.direct-session-project-title.is-active', projectArea());
  check(activeTitle && !activeTitle.matches(':hover'), '未找到非悬停态的当前工作区项目标题');
  check(getComputedStyle(activeTitle).backgroundColor === 'rgba(0, 0, 0, 0)',
    '当前工作区项目标题在非悬停态下有选中底色');
  check(moreSessions('pm').parentElement === project('pm') && !projectTitle('pm').contains(moreSessions('pm')),
    '项目更多按钮未渲染在项目标题的同级');
  projectTitle('pm').scrollIntoView({block:'nearest'});
  await nativeMouse('move', projectTitle('pm'));
  await wait(() => projectTitle('pm').matches(':hover') && actionState('1', 'auto'), '悬停项目行后新建没有出现');
  await nativeMouse('move', $('#sidebar-toggle'));
  await wait(() => actionState('0', 'none'), '鼠标离开后项目新建仍然可点击');
  projectTitle('pm').focus({preventScroll:true});
  await wait(() => projectTitle('pm').matches(':focus-within') && actionState('1', 'auto'), '键盘聚焦项目行后新建没有出现');
  const pmFive = projectIds('pm');
  const target = qaPaths.pin;
  await click('置顶', await actions(target));
  await wait(() => pinned()?.contains(threadRow(target)) && projectIds('pm').length === 5,
    '置顶后项目未补足 5 条会话');
  check(getComputedStyle(sidebarButton(target)).paddingLeft === '8px', '置顶会话左内边距不是 8px');
  check(!projectIds('pm').includes('codex/' + target), '置顶在项目中重复');
  type(search, sidebarTitle(target));
  await wait(() => pinned()?.contains(threadRow(target)) && !projectOrder().length &&
    $('#workspace-manage').closest('.direct-session-section-projects'),
    '仅有置顶命中时列出了不匹配的项目，或工作区管理入口消失');
  type(search, '');
  const pinMenu = await actions(target);
  const pinScroller = $('.direct-session-section-body', pinned());
  pinScroller.dispatchEvent(new Event('scroll'));
  check(visible(pinMenu), '没有实际滚动时，晚到的滚动事件关闭了置顶菜单');
  await click('取消置顶', pinMenu);
  await wait(() => projectIds('pm').join() === pmFive.join(), '取消置顶后没有回到原项目顺序');

  const ancient = () => projectIds('creative');
  check(!direct.threads.some(row => row.id === qaPaths.ancient) && !project('creative').open,
    '最近 60 条外项目夹具无效，或默认全部项目展开');
  await openProject('creative');
  await wait(() => ancient().length === 5, '展开旧项目后未补齐首批 5 条');
  check(ancient()[0] === 'codex/' + qaPaths.ancient, '项目历史未按最近更新时间排列');
  await capture('sidebar-five-per-project', 1280, 840);
  const initialMore = moreSessions('creative');
  const moreStyle = getComputedStyle(initialMore);
  check(initialMore.textContent.trim() === '显示更多（5）' && moreStyle.opacity === '1' &&
    moreStyle.pointerEvents === 'auto' && moreStyle.fontSize === '12px' && moreStyle.fontWeight === '400' &&
    initialMore.getBoundingClientRect().height === 30, '继续展开文案、常显状态或尺寸不符');
  const projectNameLeft = $('.direct-project-name', projectTitle('creative')).getBoundingClientRect().left;
  for (const row of [...all('.direct-session-row .thread-row', project('creative')), initialMore]) {
    const actualLeft = contentLeft(row);
    check(Math.abs(actualLeft - projectNameLeft) <= 1,
      `项目子项未与项目名对齐 · ${row.className} · ${actualLeft}/${projectNameLeft}`);
  }
  for (const expected of [10, 15, 20, 22]) {
    const added = expected === 22 ? 2 : 5;
    const more = await wait(() => {
      const control = moreSessions('creative');
      return control?.textContent.trim() === `显示更多（${added}）` && control;
    }, `旧项目未提示可显示更多（${added}）`);
    more.click();
    await wait(() => ancient().length === expected, `继续展开后的会话数并非 ${expected}`);
  }
  check(!visible(moreSessions('creative')) && new Set(ancient()).size === 22,
    '末页继续按钮错误，或出现重复的会话');
  check((await fixtureRequest('metrics')).projects.some(row => row.workspace === workspaceID('creative') && row.cursor),
    '继续展开没有跨过一批原生项目摘要');
  const scroller = () => $('.direct-session-section-body', projectArea());
  scroller().scrollTop = 150;
  const beforeScroll = scroller().scrollTop;
  check(beforeScroll > 0, '长项目列表不能独立滚动');
  const focused = $('summary', project('creative'));
  focused.focus({preventScroll:true});
  const initial = direct.threads.find(row => row.id === qaPaths.firstID);
  const originalTitle = initial.title;
  initial.title += '（异步刷新）';
  renderThreads();
  check(scroller().scrollTop === beforeScroll && document.activeElement === projectTitle('creative'),
    '项目异步刷新后丢失列表滚动位置或组标题焦点');
  initial.title = originalTitle;
  renderThreads();
  projectTitle('creative').click();
  await wait(() => !project('creative').open, '折叠未生效');
  type(search, '较早的创作会话 01');
  await wait(() => project('creative')?.open && ancient().join() === 'codex/' + qaPaths.ancient,
    '标题搜索未找到刚访问的旧项目，或没有临时展开命中');
  type(search, '');
  await wait(() => !project('creative')?.open, '清空标题搜索未恢复原折叠状态');
  await openProject('creative');
  await wait(() => ancient().length === 5, '折叠重开没有恢复 5 条');
  projectTitle('creative').click();

  const order = projectOrder();
  const lower = order.at(-1);
  const first = order[0];
  dragProject(lower, first);
  await wait(() => projectOrder()[0] === lower, '把最后一个项目拖到首个项目之前没有移动');
  const move = $('.direct-project-drag', projectItem(lower));
  move.focus({preventScroll:true});
  key('ArrowDown', move);
  await wait(() => projectOrder()[1] === lower, '键盘未把项目下移一级');
  const ordered = projectOrder();
  const menu = $('.agent-filter-menu');
  menu.open = true;
  await click('Claude Code', menu);
  await wait(() => direct.agentFilter === 'claude_code' && projectOrder().join() === ordered.join(),
    'Agent 筛选打乱项目顺序或隐藏无此 Agent 会话的项目');
  $('.agent-filter-menu').open = true;
  await click('全部 Agent', $('.agent-filter-menu'));
  await wait(() => direct.agentFilter === 'all' && projectOrder().join() === ordered.join(),
    '退出 Agent 筛选未恢复项目顺序');
  const prior = workspaceState;
  applyWorkspaceState({...prior, workspaces:[...prior.workspaces,
    {id:'qa-empty', name:'新增空白验收项目', path:qaPaths.cwd + '/new', legacy:false}],
    draft_bindings:{...prior.draft_bindings, 'qa-empty':'qa-local-binding'}});
  await wait(() => projectOrder().at(-1) === 'qa-empty', '新项目未排在已手工排序项目之后');
  applyWorkspaceState(prior);
  await wait(() => projectOrder().join() === ordered.join(), '移除项目后打乱其余项目顺序');
  check(JSON.stringify(JSON.parse(localStorage.getItem('steep-project-order'))).includes(lower),
    '项目顺序没有保存到本机');
  if (qaCases.includes('project-reopen')) {
    localStorage.setItem('qa-expected-project-order', ordered.join());
    check(!project('creative').open, '重开验收需要一个已手动折叠的项目');
  }
  return '项目默认 5 条并分页到末尾，旧项目可回访，置顶去重，工作区全列，拖动和键盘顺序本地保存';
}

function imageTransfer() {
  const bytes = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aC1cAAAAASUVORK5CYII='), char => char.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([bytes], '项目切换草稿.png', {type:'image/png'}));
  return transfer;
}

function pasteImage() {
  const transfer = imageTransfer();
  input().dispatchEvent(new ClipboardEvent('paste', {bubbles:true, cancelable:true, clipboardData:transfer}));
}

async function sidebarRefresh() {
  await wait(() => projectIds('pm').length === 5, '侧栏缺少项目会话夹具');
  check(!$('#direct-drafts'), '0 条草稿仍在 DOM');
  const attention = () => $('.thread-toolbar [aria-keyshortcuts="Meta+Alt+A"]');
  check(!attention(), '无待处理会话仍渲染跳转按钮');

  const now = new Date(2030, 11, 3, 15, 0).getTime();
  const minute = 60000, day = 1440 * minute;
  const times = [
    [now - 20000, '刚刚'], [now - 3 * minute, '3 分钟'], [now - 2 * 60 * minute, '2 小时'],
    [now - day, '昨天'], [now - 3 * day, '3 天'], [now - 7 * day, '11/26'],
    [new Date(2029, 11, 28, 12).getTime(), '2029/12/28'],
  ];
  const originalNow = Date.now;
  const row = await wait(() => !direct.threadRequest && direct.threads.find(thread => thread.id === qaPaths.pin),
    '重置 Agent 筛选后未恢复置顶测试会话');
  const timestamp = row.updated_at_ms;
  await click('置顶', await actions(qaPaths.pin));
  try {
    Date.now = () => now;
    for (const [value, expected] of times) {
      row.updated_at_ms = value;
      renderThreads();
      check($('.direct-session-time', threadRow(row.id))?.textContent === expected,
        `相对时间应显示 ${expected}，实际为 ${$('.direct-session-time', threadRow(row.id))?.textContent}`);
    }
  } finally {
    row.updated_at_ms = timestamp;
    Date.now = originalNow;
    renderThreads();
  }
  check(sidebarButton(row.id).title.includes('Codex') && !$('.thread-meta', threadRow(row.id)),
    '来源 Agent 没有移入 tooltip');

  $('#new-direct').click();
  type(input(), '侧栏草稿计数验收');
  const shelf = await wait(() => $('#direct-drafts'), '1 条草稿未进入 DOM');
  check($('.direct-draft-title', shelf).textContent === '草稿 1', '草稿件数未显示');
  shelf.open = true;
  const rows = [$('#direct-view'), $('#tasks-view'), sidebarButton(row.id), projectTitle('pm'),
    $('.thread-row', project('pm')),
    $('.direct-draft-title', shelf), $('.direct-draft-row', shelf), $('.sidebar-bottom')];
  const left = node => [...node.children].find(visible)?.getBoundingClientRect().left;
  const right = node => node.getBoundingClientRect().right;
  const navigation = $('.view-switch');
  const [first, second] = rows.slice(0, 2).map(node => node.getBoundingClientRect());
  check(first.top === second.top && first.right < second.left && Math.abs(first.width - second.width) < 1 &&
    first.height === 30 && second.height === 30, '直接对话与任务中心没有等宽并排');
  const expectedLeft = new Map([
    [rows[4], $('.direct-project-name', rows[3]).getBoundingClientRect().left],
    [rows[6], contentLeft(rows[5]) + $('.direct-session-project-chevron', rows[5]).getBoundingClientRect().width +
      parseFloat(getComputedStyle(rows[5]).columnGap)],
  ]);
  const aligned = node => {
    const actualLeft = expectedLeft.has(node) ? contentLeft(node) : left(node);
    const targetLeft = expectedLeft.get(node) ?? navigation.getBoundingClientRect().left + 8;
    check(visible(node) && Math.abs(actualLeft - targetLeft) <= 1 && Math.abs(right(node) - right(navigation)) <= 1,
      `侧栏行未对齐 ${node?.className} · ${actualLeft}/${right(node)} · 预期 ${targetLeft}/${right(navigation)}`);
  };
  rows.slice(2).forEach(aligned);
  for (const node of rows.slice(2, -1)) {
    check(getComputedStyle(node).height === '30px', `侧栏行高不是 30px · ${node.className}`);
  }
  const status = $('#sidebar-status'), settings = $('#sidebar-settings');
  const box = node => node.getBoundingClientRect();
  check(box($('.sidebar-bottom')).height === 44 && box(status).top === box(settings).top && box(settings).width === 28 && box(settings).height === 28,
    '连接状态和设置按钮不在同一行，或设置尺寸错误');
  await capture('sidebar-refresh-expanded');
  $('#sidebar-toggle').click();
  await capture('sidebar-refresh-collapsed');
  check(!visible(shelf) && !visible($('#thread-list')) && visible(settings) &&
    getComputedStyle($('.sidebar')).paddingTop === '52px', '收起态漏出内容或交通灯避让改变');
  $('#sidebar-toggle').click();
  await capture('sidebar-refresh-narrow', 680, 660);
  check(visible(shelf) && visible($('#thread-list')), '重新展开未恢复草稿和项目');

  const agent = () => $('.agent-filter-trigger');
  check(box(agent()).width === 28 && box(agent()).height === 28 &&
    ['none', 'normal'].includes(getComputedStyle(agent(), '::after').content), '全部 Agent 的筛选按钮尺寸或状态点错误');
  $('.agent-filter-menu').open = true;
  await capture('sidebar-refresh-narrow-filter', 680, 660);
  await click('Claude Code', $('.agent-filter-menu'));
  const dot = getComputedStyle(agent(), '::after');
  check(dot.width === '6px' && dot.height === '6px' && dot.backgroundColor === getComputedStyle($('.sidebar')).color &&
    agent().getAttribute('aria-label').includes('Claude Code'), '筛选状态点或无障碍标签错误');
  $('.agent-filter-menu').open = true;
  await click('全部 Agent', $('.agent-filter-menu'));
  await wait(() => sidebarButton(row.id), '重置筛选没有恢复置顶会话');
  await click('取消置顶', await actions(row.id));
  type(input(), '');
  await wait(() => !$('#direct-drafts'), '清空后草稿区仍留在 DOM');

  const title = () => projectTitle('core');
  title().scrollIntoView({block:'nearest'});
  document.activeElement.blur();
  await nativeMouse('move', $('#sidebar-toggle'));
  const create = () => $('.direct-project-new', title());
  const handle = () => $('.direct-project-drag', title());
  const revealed = action => getComputedStyle(action).opacity === '1' && getComputedStyle(action).pointerEvents === 'auto';
  check(!revealed(create()) && getComputedStyle(handle()).width === '0px', '项目动作默认可见或占位');
  await nativeMouse('move', title());
  await wait(() => title().matches(':hover') && revealed(create()), '鼠标悬停项目行未显示新建');
  await nativeMouse('move', $('#sidebar-toggle'));
  await wait(() => !title().matches(':hover'), '鼠标离开后项目行仍然悬停');
  title().focus({preventScroll:true});
  await wait(() => revealed(create()), '项目行键盘焦点未显示新建');
  handle().focus({preventScroll:true});
  await wait(() => handle().matches(':focus-visible') && revealed(handle()) && getComputedStyle(title()).height === '30px',
    '键盘手柄未浮现或浮现后改变行高');
  handle().blur();

  const session = () => threadRow(qaPaths.firstID);
  const more = () => $('.direct-session-more', session());
  session().scrollIntoView({block:'nearest'});
  check(!revealed(more()), '会话行更多操作默认可见');
  await nativeMouse('move', session());
  await wait(() => revealed(more()), '鼠标悬停会话行未显示更多');
  await nativeMouse('move', $('#sidebar-toggle'));
  await wait(() => !revealed(more()), '鼠标离开会话行后仍显示更多');
  more().focus({preventScroll:true});
  await wait(() => revealed(more()), '键盘聚焦会话行未显示更多');
  $('#tasks-view').click();
  all('#filters > .nav-item').forEach(aligned);
  $('#direct-view').click();
  return '行边界和 30px 行高、7 档时间、草稿 0/1/0、筛选状态点、项目鼠标与键盘焦点、底部同行和收起/展开';
}

async function newProjectChat() {
  await openProject('other');
  await openThread(qaPaths.other);
  const original = direct.view;
  projectTitle('pm').click();
  check(direct.view === original && direct.view.workspace === workspaceID('other'),
    '浏览另一项目改变了当前会话所属工作区');
  const agentMenu = $('.agent-filter-menu');
  agentMenu.open = true;
  await click('Claude Code', agentMenu);
  await wait(() => direct.agentFilter === 'claude_code', 'Agent 筛选未生效');
  $('#new-direct').click();
  await wait(() => !direct.view.thread && direct.view.workspace === workspaceID('other'),
    '顶部新对话没有继承筛选前已打开的 Other 会话所属工作区');
  check(!input().value && !direct.view.files.length, '顶部新对话继承了上一会话正文或附件');
  await direct.view.receivePaths({items:[{kind:'dir', path:workspacePath(workspaceID('pm')), name:'Primary-Project'}]});
  check(direct.view.workspace === workspaceID('other') && direct.view.paths.some(item => item.path === workspacePath(workspaceID('pm'))),
    '将另一项目当附件添加时改变了新对话的工作区');
  type(input(), '从顶部在 Other 新建的隔离对话');
  const before = (await fixtureRequest('metrics')).accepted.length;
  await click('发送', $('#direct-composer'));
  let delivery;
  for (let attempt = 0; attempt < 80 && !delivery; attempt++) {
    const {accepted} = await fixtureRequest('metrics');
    delivery = accepted[before];
    if (!delivery) await sleep(30);
  }
  check(delivery?.body.workspace === workspaceID('other') && delivery.body.workspace_binding === directDraftBinding(workspaceID('other')) &&
    !delivery.body.thread_id && delivery.body.agent === 'codex',
    '顶部新建发送命中了错误工作区、旧会话或筛选中的 Agent');
  await wait(() => direct.view.run === delivery.run_id, '隔离运行未进入模拟发送');
  await simulateStatus(delivery.run_id, 'finish');
  await wait(() => !direct.view.run, '隔离模型未完成顶部新建的验收请求');
  $('.agent-filter-menu').open = true;
  await click('全部 Agent', $('.agent-filter-menu'));

  $('#new-direct').click();
  type(input(), '留在 Other 的未发草稿');
  pasteImage();
  await wait(() => direct.view.files.length === 1 && direct.view.files[0].preview?.startsWith('blob:'),
    '草稿附件未进入输入舱');
  await openProject('core');
  projectTitle('core').click();
  projectTitle('core').scrollIntoView({block:'nearest'});
  const create = await wait(() => {
    const control = $('.direct-project-new', projectItem('core'));
    if (!control) return;
    control.focus({preventScroll:true});
    if (document.activeElement === control && getComputedStyle(control).opacity === '1') return control;
  }, '项目行新建无法用键盘定位').catch(error => {
    const control = $('.direct-project-new', projectItem('core'));
    throw Error(`${error.message} · 焦点 ${document.activeElement?.className}，按钮 ${control?.getAttribute('aria-label') || '缺失'}，透明度 ${control && getComputedStyle(control).opacity}`);
  });
  check(create.getAttribute('aria-label').includes(workspaceName(workspaceID('core'))), '项目新建的辅助功能标签未指明项目');
  create.blur();
  await nativeMouse('move', projectTitle('core'));
  await wait(() => projectTitle('core').matches(':hover') && getComputedStyle(create).opacity === '1',
    '悬停目标项目未显示新建按钮');
  await nativeMouse('click', create);
  await wait(() => direct.view.workspace === workspaceID('core') && !direct.view.thread, '空项目行新建没有选中对应项目');
  check(!input().value && !direct.view.files.length && !project('core').open,
    '项目新建继承了其他草稿，或误触了项目折叠');
  await capture('sidebar-new-in-empty-project', 980, 660);
  type(input(), '从项目行在 Core 新建的隔离对话');
  const projectSend = (await fixtureRequest('metrics')).accepted.length;
  await click('发送', $('#direct-composer'));
  const projectRun = await wait(() => direct.view.run, '项目行的新对话未进入模拟发送');
  const projectDelivery = (await fixtureRequest('metrics')).accepted[projectSend];
  check(projectDelivery?.run_id === projectRun && projectDelivery.body.workspace === workspaceID('core') &&
    projectDelivery.body.workspace_binding === directDraftBinding(workspaceID('core')) && !projectDelivery.body.thread_id,
    '项目行的新对话实际发送去了错误工作区或旧会话');
  await simulateStatus(projectRun, 'finish');
  await wait(() => !direct.view.run, '项目行新建的隔离请求未完成');
  const shelf = $('#direct-drafts');
  $('summary', shelf).click();
  await wait(() => all('.direct-draft-row', shelf).some(row => row.textContent.includes('留在 Other 的未发草稿')),
    '新建到另一项目后未找到原草稿');
  all('.direct-draft-row', shelf).find(row => row.textContent.includes('留在 Other 的未发草稿')).click();
  await wait(() => direct.view.workspace === workspaceID('other') && input().value === '留在 Other 的未发草稿' &&
    direct.view.files.length === 1 && direct.view.files[0].preview?.startsWith('blob:'), '跨项目恢复草稿丢失内容、附件或绑定');
  return '顶部继承当前工作区并模拟发出新会话，Agent 筛选独立，空项目可新建，切回原草稿保留图片';
}

async function projectSearchScope() {
  await openProject('pm');
  await openThread(qaPaths.firstID);
  const search = $('#thread-search');
  check(!visible($('.direct-body-search')), '空搜索时仍有第二个常驻搜索入口');
  type(search, '旧草稿回访');
  await click('搜索会话正文');
  const panel = await wait(() => sourceDialog()?.open && sourceDialog(), '没有打开正文检索');
  const scopes = $('.direct-source-workspaces', panel);
  check(scopes?.textContent.includes('Primary-Project'), '正文检索默认范围没有标出已打开会话的工作区');
  scopes.open = true;
  const target = all('.direct-source-workspace-option', scopes)
    .find(button => button.textContent.includes('Creative-Project'));
  check(target, '无法从搜索面板切换工作区');
  target.click();
  await wait(() => $('.direct-source-results', panel).textContent.includes('旧草稿回访'), '切换正文范围后未检出另一个项目的原文');
  check(currentKey() === 'codex/' + qaPaths.firstID && direct.view.workspace === workspaceID('pm'),
    '切换搜索范围改变了当前会话');
  panel.close();
  type(search, '');
  $('#sidebar-toggle').click();
  await wait(() => !visible(project('pm')), '收起侧栏后仍显示项目');
  await capture('sidebar-collapsed', 980, 660);
  $('#sidebar-toggle').click();
  await wait(() => visible(project('pm')) && visible($('#new-direct')), '窄窗重开侧栏未恢复工具与项目');
  return '正文从同一个搜索框进入，项目范围可切换且不影响当前会话，窄窗收放保留工具';
}

async function obsoleteProjectPage() {
  const originalRequest = request;
  let delayed = null;
  const isOldFilter = path => path.startsWith('/v2/direct/project-threads?') && (() => {
    const fields = new URLSearchParams(path.split('?')[1]);
    return fields.get('workspace') === workspaceID('creative') && fields.get('agent') === 'all';
  })();
  request = async (path, options) => {
    if (!isOldFilter(path) || delayed) return originalRequest(path, options);
    // 模拟已经从本机取得摘要，但网络层在切换筛选后才交回这个结果。
    const release = new Promise(resolve => { delayed = {resolve, signal:options.signal}; });
    const result = await originalRequest(path, {...options, signal:undefined});
    await release;
    return result;
  };
  try {
    if (project('creative').open) projectTitle('creative').click();
    await openProject('creative');
    await wait(() => delayed, '没有捕捉到切换前发出的原项目查询', 800);
    $('.agent-filter-menu').open = true;
    await click('Claude Code', $('.agent-filter-menu'));
    await wait(() => direct.agentFilter === 'claude_code' && delayed.signal.aborted,
      '切换筛选没有取消在途项目查询');
    delayed.resolve();
    await sleep(500);
    check(projectIds('creative').length === 0 && direct.agentFilter === 'claude_code',
      '迟到的全部 Agent 结果污染了 Claude Code 筛选');
    $('.agent-filter-menu').open = true;
    await click('全部 Agent', $('.agent-filter-menu'));
    await wait(() => projectIds('creative').length === 5, '恢复筛选后不能正常加载原项目');
    projectTitle('creative').click();
  } finally {
    delayed?.resolve();
    request = originalRequest;
  }
  return '切换 Agent 时取消已发出的项目请求，旧响应释放后不回填，新范围可重新正常读取';
}

async function unboundDraft() {
  await openProject('other');
  await openThread(qaPaths.other);
  $('#new-direct').click();
  type(input(), '工作区解绑时保留这段草稿');
  const before = (await fixtureRequest('metrics')).accepted.length;
  await request('/v2/workspaces/unbind', {body:{id:workspaceID('other')}});
  await wait(() => !workspaceEntry(workspaceID('other')) && direct.view.workspaceNeedsSelection && !project('other'),
    '移除当前草稿所属项目后没有要求重新选择');
  check(input().value === '工作区解绑时保留这段草稿' &&
    $('#direct-composer .dsh-send-btn').disabled && (await fixtureRequest('metrics')).accepted.length === before,
    '解绑清空了未发草稿，或仍可把草稿发往其他项目');
  return '解绑当前草稿所属项目，文字保留、提交禁用、项目树同步移除，模型请求仍为零';
}

async function organize() {
  const active = await fixtureRequest('raw-pin');
  const row = direct.threads.find(item => item.agent === 'codex' && item.id === qaPaths.pin);
  localStorage.setItem('steep-session-pref:codex/' + row.id, JSON.stringify({
    workspace:row.workspace, binding:directDraftBinding(row.workspace), alias:'本地名称保留于较早会话'
  }));
  renderThreads();
  await click('置顶', await actions(qaPaths.pin));
  await wait(() => threadRow(qaPaths.pin)?.dataset.pinned === 'true', '置顶后没有出现在置顶区');
  await fixtureRequest('age-pinned', {});
  await refreshThreads(true);
  await wait(() => !direct.threads.some(row => row.id === qaPaths.pin), '原生列表仍包含被移到 60 条之后的旧会话');
  await wait(() => threadRow(qaPaths.pin)?.dataset.pinned === 'true', '超出最近 60 条后失去置顶会话');
  await capture('10-pinned-after-limit');
  await click('归档', await actions(qaPaths.pin));
  await wait(() => !threadRow(qaPaths.pin), '归档后仍出现在最近列表');
  await click('已归档 · 1');
  await wait(() => sidebarTitle(qaPaths.pin) === '本地名称保留于较早会话', '无法在归档中找到 60 条外的旧会话');
  await capture('10-archive');
  await click('从归档恢复', await actions(qaPaths.pin));
  await wait(() => !!sidebarButton(qaPaths.pin), '归档恢复后无法查看原会话');
  await openThread(qaPaths.pin);
  const source = await fixtureRequest('raw-pin');
  check(JSON.stringify(active) === JSON.stringify(source) && currentKey().endsWith(qaPaths.pin),
    '会话整理修改了原生标题、归档标记、原文或会话 ID');
  return '最近 60 条以外的旧别名、置顶与归档恢复，原生索引与原文哈希保持';
}

async function renameNative() {
  const id = qaPaths.same, agent = 'claude_code';
  const row = direct.threads.find(item => item.id === id && item.agent === agent);
  const initial = await fixtureRequest('native-title');
  const oldAlias = '仓储评审 · 原来的本地别名';
  const prefKey = 'steep-session-pref:' + agent + '/' + id;
  localStorage.setItem(prefKey, JSON.stringify({binding:directDraftBinding(row.workspace), workspace:row.workspace,
    alias:oldAlias, pinned:true}));
  renderThreads();
  await openThread(id, agent);
  async function editor() {
    await click('重命名会话', await actions(id, agent));
    return wait(() => $('input[aria-label="会话标题"]', menu()), '缺失标题输入框');
  }
  let field = await editor();
  check(field.value === oldAlias, '没有带入旧版的本地别名');
  await capture('native-rename', 980, 660);
  key('Enter', field);
  await wait(() => !visible(menu()) && $('#direct-head h1').textContent === oldAlias &&
    !JSON.parse(localStorage.getItem(prefKey)).alias, '同名保存没有同步原生标题或清除旧别名');
  await revealThread(id, 'codex');
  const updated = await fixtureRequest('native-title');
  check(updated.title === oldAlias && initial.messages === updated.messages &&
    sidebarTitle(id, agent) === oldAlias && sidebarTitle(id, 'codex') === initial.title &&
    threadRow(id, agent).dataset.pinned === 'true', '改名覆盖了历史、置顶或其他 Agent 下的同名会话');
  field = await editor();
  await fixtureRequest('external-title', {title:'另一窗口改过的标题'});
  type(field, '待确认的标题');
  key('Enter', field);
  await wait(() => visible($('.direct-rename-error', menu())), '没有展示标题发生冲突的原因');
  check(field.isConnected && field.value === '待确认的标题' &&
    (await fixtureRequest('native-title')).title === '另一窗口改过的标题', '失败后丢失输入或覆盖了新标题');
  await capture('native-rename-conflict', 980, 660);
  key('Escape', menu());
  await refreshThreads(true);
  await wait(() => sidebarTitle(id, agent) === '另一窗口改过的标题' &&
    $('#direct-head h1').textContent === '另一窗口改过的标题', '来自原生历史的标题未刷新');
  field = await editor();
  type(field, initial.title);
  await click('保存', menu());
  await wait(() => !visible(menu()) && sidebarTitle(id, agent) === initial.title, '保存后未恢复原生标题');
  await click('取消置顶', await actions(id, agent));
  check((await fixtureRequest('native-title')).messages === initial.messages, '历史消息在改名后发生变化');
  return '原生 Claude 标题、列表和已开会话一致，旧别名可用同名保存，原生冲突保护输入与历史';
}

async function messageTimeline() {
  await openThread(qaPaths.timeline);
  const turn = direct.view.turns[0].element;
  const user = $(':scope > .dsh-user-row', turn);
  const messages = $('.direct-supplements', turn);
  const order = [...messages.children].map(row => row.textContent);
  check(order.length === 4 && order[0].includes('我先核对') && order[1].includes('改名也要同步') &&
    order[2].includes('已经读回') && order[3].includes('再看一下'), '公开回复和追问排列错误');
  check(all('.material-image', user).length === 1 && all('.material-image', messages.children[1]).length === 0 &&
    all('.material-image', messages.children[3]).length === 1 && all('.material-image', turn).length === 2,
    '图片回显重复或被分配给错误的追问');
  check($('.direct-reply', turn).textContent.includes('两张附件分别属于') &&
    !$('.dsh-process-row', turn).textContent.includes('已经读回'), '过程同时出现在工具或最终回答中');
  await capture('conversation-timeline', 1280, 900);
  await openThread(qaPaths.secondID);
  await openThread(qaPaths.timeline);
  check(all('#direct-turns .material-image').length === 2 && all('#direct-turns .direct-progress').length === 2,
    '切换后重复添加了图片或公开回复');
  return '两次追问前后各有公开回复，原生回显去重，同一张主动重发的图片仍属于对应消息，回切计数一致';
}

function viewportOffset(turn) {
  return turn.getBoundingClientRect().top - scroll().getBoundingClientRect().top;
}

async function conversationTrail() {
  const before = (await fixtureRequest('metrics')).model_jobs.length;
  await openThread(qaPaths.firstID);
  await wait(() => all('.direct-turn').length >= 26, '长会话没有完整加载');
  const findAnchor = () => all('#direct-turns .direct-turn')[12];
  const displacement = -38;
  const oldTop = scroll().scrollTop;
  scroll().scrollTop += viewportOffset(findAnchor()) - displacement;
  scroll().dispatchEvent(new Event('scroll'));
  await sleep(250);
  const anchor = viewportOffset(findAnchor());
  check(Math.abs(anchor - displacement) < 3 && scroll().scrollTop < oldTop, '验收夹具未正确设置阅读锚点');
  type(input(), '仍在 A 会话的未发正文');
  await openThread(qaPaths.secondID);
  const b = input();
  key('ArrowLeft', b, {metaKey:true, altKey:true});
  check(currentKey().endsWith(qaPaths.secondID), '快捷键劫持了文本输入的系统键位');
  await fixtureRequest('append-first', {});
  const from = sidebarButton(qaPaths.secondID);
  from.focus({preventScroll:true});
  key('ArrowLeft', from, {metaKey:true, altKey:true});
  await wait(() => currentKey().endsWith(qaPaths.firstID) && Math.abs(viewportOffset(findAnchor()) - anchor) < 8,
    '前一个会话没有恢复原消息和阅读偏移');
  await wait(() => $('#direct-turns').textContent.includes('新的独立历史。'), '切回时未重新检查真实原生历史');
  check(input().value === '仍在 A 会话的未发正文' && Math.abs(viewportOffset(findAnchor()) - anchor) < 8,
    '真实外部历史增加后，阅读偏移或草稿丢失');
  await capture('11-restored-anchor');
  const to = sidebarButton(qaPaths.firstID);
  to.focus({preventScroll:true});
  key('ArrowRight', to, {metaKey:true, altKey:true});
  await wait(() => currentKey().endsWith(qaPaths.secondID), '后一个会话快捷键未切回 B');
  check(input().value === '' && (await fixtureRequest('metrics')).model_jobs.length === before,
    '切换串草稿或启动模型');
  return `快捷键前后切、文本快捷键保留、外部历史增量后仍回同条消息偏移 ${Math.round(anchor)} 点，草稿归 A`;
}

async function scanHistory() {
  await openThread(qaPaths.firstID);
  check(!direct.threads.some(item => item.id === qaPaths.old), '夹具里的目标不在最近 60 条之外');
  const before = await fixtureRequest('metrics');
  type($('#thread-search'), '鹭港退件专线');
  await click('搜索会话正文');
  const panel = await wait(() => sourceDialog()?.open && sourceDialog(), '没有打开跨会话搜索');
  let unreadableMessage = false;
  let hit;
  for (let page = 0; page < 5; page++) {
    const next = await wait(() => {
      const alert = $('.direct-source-body [role="status"]', panel)?.textContent;
      if (/无法读取|没有本机|无法在本机/.test(alert || '')) unreadableMessage = true;
      hit = all('.direct-source-result', panel).find(result => visible(result) && result.textContent.includes('早期仓储讨论'));
      return hit || buttonWith('继续查找', panel);
    }, '搜索没有返回命中或继续分页入口');
    if (hit) break;
    next.click();
    await wait(() => !next.isConnected || next.disabled !== true && !!next.textContent.match(/继续查找/) &&
      !$('.direct-source-search-form button:disabled', panel), '下一页没有完成');
    await sleep(275);
  }
  check(hit?.querySelector('mark')?.textContent === '鹭港退件专线', '60 条之外的中文片段未高亮');
  check(unreadableMessage && !$('.direct-source-results').textContent.includes('其他工作区隔离'),
    '没有标注本机缺正文的范围或搜索泄漏另一个工作区');
  await capture('12-chinese-history-result', 980, 660);
  hit.click();
  await wait(() => !panel.open && currentKey().endsWith(qaPaths.old) &&
    $('#direct-turns').textContent.includes('早期历史里确认了鹭港退件专线'), '搜索结果未打开已核对的目标消息');
  type($('#thread-search'), '');
  const after = await fixtureRequest('metrics');
  check(['accepted', 'model_jobs', 'partners'].every(key => JSON.stringify(before[key]) === JSON.stringify(after[key])),
    '纯本机历史搜索启动了模型或写请求');
  return '超过 60 条仍查到中文正文、显示片段和时间；缺正文标注、跨区隔离及零模型调用';
}

async function simulateStatus(runId, action, reply) {
  return fixtureRequest('job-status', {run_id:runId, action, reply});
}

async function composerRefresh() {
  const card = () => $('.dsh-composer-card');
  const settings = () => $('.dsh-composer-settings');
  const ring = () => $('.dsh-context-usage');
  const effort = () => $('.dsh-effort-trigger');
  const plus = () => $('.dsh-plus-btn');
  const rect = node => node.getBoundingClientRect();
  const themeColor = name => {
    const sample = document.createElement('span');
    sample.style.color = `var(${name})`;
    document.body.append(sample);
    const color = getComputedStyle(sample).color;
    sample.remove();
    return color;
  };
  const send = () => $('.dsh-send-btn');
  const sendStyle = (running, background, opacity) => {
    const control = send();
    const svg = control.querySelector('svg');
    const {borderRadius, backgroundColor, color, opacity: actualOpacity} = getComputedStyle(control);
    return control.dataset.running === String(running) && rect(control).width === 30 && rect(control).height === 30 &&
      borderRadius === '50%' && backgroundColor === themeColor(background) && color === themeColor('--on-accent') &&
      actualOpacity === opacity && rect(svg).width === 16 && rect(svg).height === 16 &&
      getComputedStyle(svg).color === color && svg.innerHTML === icon(running ? 'stop' : 'send').innerHTML;
  };
  const option = label => click(label, $('.composer-add-popover'));
  const label = () => $('.dsh-model-name');
  const setUsage = async (run, percent) => {
    await fixtureRequest('job-status', {run_id:run, action:'usage',
      usage: {used_tokens:percent, limit_tokens:100, percent}});
    await wait(() => direct.view.contextUsage?.percent === percent, '用量事件未进入当前会话');
  };
  if ($('.app-shell').classList.contains('sidebar-collapsed')) $('#sidebar-toggle').click();
  await openThread(qaPaths.other);
  $('#new-direct').click();
  await wait(() => !direct.view.thread && direct.view.workspace === workspaceID('other'), '未打开 Other 新对话');
  const group = $('.dsh-model-group');
  const effortHost = $('.dsh-effort-trigger').parentElement;
  const fastTrigger = $('.dsh-fast-trigger');
  const frame = getComputedStyle(group);
  check(rect(group).height === 28 && frame.borderTopWidth === '0px' &&
    getComputedStyle(effortHost).borderLeftWidth === '0px' &&
    rect(effortHost).left - rect(group.firstElementChild).right === 2 &&
    rect(fastTrigger).width === 28 && rect(fastTrigger).height === 28, '无边框模型组或独立快速模式按钮尺寸不符');
  await wait(() => group.title === 'Codex · 测试模型 · Medium', 'Codex 模型 tooltip 不符');
  check(ring().hidden, '新会话出现上下文环');
  check(card().nextElementSibling === settings() && rect(settings()).height === 24 &&
    rect(card()).left === rect(settings()).left && rect(card()).width === rect(settings()).width,
    '舱外设置行的位置、高度或列宽错误');
  check(getComputedStyle(card()).maxWidth === '760px' &&
    getComputedStyle($('#direct-turns')).maxWidth === '760px' &&
    getComputedStyle(card()).getPropertyValue('--chat-column').trim() === '760px',
    '消息列与输入舱没有共享 760px 变量');
  input().focus();
  await wait(() => card().matches(':focus-within') &&
    getComputedStyle(card()).borderTopColor === themeColor('--accent') &&
    getComputedStyle(card()).boxShadow === `${themeColor('--focus-ring')} 0px 0px 0px 3px`, '输入舱聚焦描边或外环不符');
  check(!card().querySelector('select, input[type=checkbox]'), '输入舱含原生下拉或复选框');
  await nativeMouse('move', input());
  await wait(() => send().disabled && sendStyle(false, '--accent', '0.4'), '禁用发送按钮的尺寸、圆角、图标或颜色错误');
  for (const trigger of [$('[aria-label="选择工作区"]', settings()), $('.dsh-permission-trigger', settings())]) {
    check(getComputedStyle(trigger).color === themeColor('--faint'), '舱外工作区或权限触发器常态未使用 faint');
    await nativeMouse('move', trigger);
    await wait(() => getComputedStyle(trigger).color === themeColor('--muted') &&
      getComputedStyle(trigger).backgroundColor === themeColor('--bg-subtle'), '舱外触发器悬停颜色或背景错误');
    await nativeMouse('move', input());
  }
  const permissionTrigger = $('.dsh-permission-trigger', settings());
  permissionTrigger.classList.add('dsh-full-access');
  try {
    await wait(() => getComputedStyle(permissionTrigger).color === themeColor('--red'), '完全权限常态未使用 red');
    await nativeMouse('move', permissionTrigger);
    await wait(() => getComputedStyle(permissionTrigger).color === themeColor('--red') &&
      getComputedStyle(permissionTrigger).backgroundColor === themeColor('--bg-subtle'), '完全权限悬停时未保留 red');
  } finally {
    permissionTrigger.classList.remove('dsh-full-access');
    await nativeMouse('move', input());
  }

  // resize 会关闭菜单，先恢复标准窗口再打开。
  if (innerWidth !== 1280 || innerHeight !== 840) await capture('composer-standard');
  await click('选择工作区', settings());
  await capture('composer-workspace');
  await click('Primary-Project', $('.workspace-popover'));
  check(direct.view.workspace === workspaceID('pm'), '舱外工作区没有切到 PM');
  type(input(), 'AB');
  await wait(() => !send().disabled && sendStyle(false, '--accent', '1'), '可发送按钮样式错误');
  await nativeMouse('move', send());
  await wait(() => sendStyle(false, '--accent-hover', '1'), '发送按钮悬停未使用 accent-hover');
  await nativeMouse('move', input());
  input().setSelectionRange(1, 1);
  plus().click();
  await option('引用本机文件');
  check(input().value === 'A@B' && input().selectionStart === 2 &&
    $('.dsh-mention-popover:not([hidden])').textContent.includes('输入文件名'), '+ 没在光标处打开文件候选');
  input().setRangeText('退货规则', 2, 2, 'end');
  input().dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText'}));
  const file = await wait(() => all('.dsh-mention-option[data-kind=file]').find(node =>
    visible(node) && node.textContent.includes('A 库')), '文件模式没有返回现有项目文件');
  check(!$('.dsh-mention-option:not([data-kind=file])'), '文件模式混入了协作候选');
  file.click();
  await wait(() => $('.dsh-context-path')?.title.includes('A 库') && input().value === 'AB', '引用文件未加入草稿');
  await click('移除附件', card());

  const before = await fixtureRequest('metrics');
  async function sendImage(method) {
    type(input(), '输入舱图片上传验收 ' + method);
    if (method === '选择') {
      const chooser = $('.dsh-image-input');
      check(chooser.hidden && chooser.type === 'file' && chooser.accept === 'image/*' && chooser.multiple,
        '隐藏图片选择器规格错误');
      chooser.addEventListener('click', event => {
        event.preventDefault();
        chooser.files = imageTransfer().files;
        chooser.dispatchEvent(new Event('change', {bubbles:true}));
      }, {once:true});
      plus().click();
      await capture('composer-add-menu');
      await option('添加图片');
    } else pasteImage();
    const entry = await wait(() => direct.view.files.length === 1 && direct.view.files[0], '图片未进入 view.files');
    check(entry.preview.startsWith('blob:') && visible($('.dsh-attachment-preview')), '图片没有使用现有预览入口');
    const shape = [Object.keys(entry).sort(), entry.file.name, entry.file.type, entry.file.size,
      [...new Uint8Array(await entry.file.arrayBuffer())]];
    await click('发送', card());
    const run = await wait(() => direct.view.run && direct.view.thread && direct.view.run, '隔离发送未收到运行与会话回执');
    return {run, shape};
  }
  effort().click();
  const fast = check($('.effort-popover:not([hidden]) button[role=switch]'), 'Codex 档位弹层缺少快速模式开关');
  check(fast.getAttribute('aria-checked') === 'false', '夹具的快速模式初值错误');
  fastTrigger.click();
  check(fast.getAttribute('aria-checked') === 'true' && fastTrigger.getAttribute('aria-pressed') === 'true',
    '闪电按钮未同步档位弹层开关');
  effort().click();
  fast.click();
  check(fastTrigger.getAttribute('aria-pressed') === 'false', '档位弹层开关未同步闪电按钮');
  fast.click();
  check(fast.getAttribute('aria-checked') === 'true' && rect($('.dsh-effort-trigger svg')).width === 12,
    '开启快速模式未更新开关或 12px 档位图标');
  await capture('composer-effort-fast');
  effort().click();
  const selected = await sendImage('选择');
  await wait(() => !send().disabled && sendStyle(true, '--accent', '1'), '停止按钮尺寸、圆角、图标或颜色错误');
  await nativeMouse('move', send());
  await wait(() => sendStyle(true, '--accent-hover', '1'), '停止按钮悬停未使用 accent-hover');
  await nativeMouse('move', input());
  const delivery = (await fixtureRequest('metrics')).accepted.find(row => row.run_id === selected.run);
  const {model_cwd} = await fixtureRequest('metrics');
  check(delivery?.body.workspace === workspaceID('pm') && delivery.body.workspace_binding === directDraftBinding(workspaceID('pm')) &&
    delivery.body.fast_mode === true && model_cwd[selected.run] === workspacePath(workspaceID('pm')),
    '舱外工作区、Runner 实际 cwd 或快速模式未传入正常发送路径');

  await setUsage(selected.run, 50);
  check(ring().hidden && ring().dataset.state === 'unknown', '首条回复前用量事件错误展示了环');
  await click('权限模式：工作区内修改', settings());
  await click('仅可查看可以读取文件，禁止文件修改', $('.permission-popover'));
  const permission = $('.dsh-permission-trigger');
  check(permission.classList.contains('dsh-pending-change') && permission.title.includes('下次发送生效'),
    '运行中改权限缺少待生效圆点或标题');
  permission.click();
  const permissionPanel = $('.permission-popover:not([hidden])');
  check(all('.dsh-option', permissionPanel).every(option => rect(option).height >= 44) &&
    getComputedStyle($('.dsh-option[aria-pressed=true] > .icon', permissionPanel)).color === themeColor('--accent'),
    '权限条目高度或选中对勾颜色不符');
  check(visible($('.dsh-popover-note', permissionPanel)) && $('.dsh-popover-note', permissionPanel).textContent.includes('下次发送生效'),
    '运行中权限面板缺少待生效说明');
  await capture('composer-permission-pending');
  check(rect(permissionPanel).bottom <= rect(settings()).top && rect(permissionPanel).top >= 0, '舱外权限弹层被裁切');
  permission.click();
  await simulateStatus(selected.run, 'finish', '首条模拟回复携带上下文用量。');
  await wait(() => !ring().hidden && ring().dataset.state === 'known' && !direct.view.run, '首条回复后 50% 环未出现');
  check($('.dsh-context-usage__value').hidden && ring().title.includes('50%'), '低于阈值的数字未隐藏或文案丢失');
  const pasted = await sendImage('粘贴');
  check(JSON.stringify(selected.shape) === JSON.stringify(pasted.shape), '选择与粘贴产生不同 view.files 条目');
  const after = await fixtureRequest('metrics');
  const uploads = after.uploads.slice(before.uploads.length);
  check(uploads.length === 2 && JSON.stringify(uploads[0].body) === JSON.stringify(uploads[1].body) &&
    delivery.body.attachments.includes(uploads[0].id) &&
    after.accepted.find(row => row.run_id === pasted.run)?.body.attachments.includes(uploads[1].id),
    '图片选择和粘贴的上传请求不同，或发送附件缺失');
  await setUsage(pasted.run, 75);
  check(!ring().hidden && ring().dataset.state === 'near' && $('.dsh-context-usage__value').textContent === '75%' &&
    rect($('.dsh-context-usage__ring')).width === 14, '75% 上下文环的数值、尺寸或状态错误');

  const layout = width => {
    const boxes = [plus(), $('.dsh-model-group'), ring(), $('.dsh-send-btn')].map(rect);
    check(innerWidth === width && boxes.every((box, index) => box.width > 0 &&
      (index === 0 || boxes[index - 1].right <= box.left)), `${width}px 工具栏控件相交或缺失`);
    check(boxes[0].width === 28 && boxes[1].height === 28 && boxes[3].width === 30 && boxes[3].height === 30 &&
      boxes[2].left - boxes[1].right === 6 && boxes[3].left - boxes[2].right === 6,
      `${width}px 工具栏尺寸或右侧间距错误`);
    check(width === 520 ? !visible(label()) : visible(label()) && label().scrollWidth <= label().clientWidth,
      `${width}px 模型短名可见性或裁切错误`);
    check(visible($('.dsh-permission-label')) && visible(effort()), `${width}px 权限或档位缺失`);
  };
  await capture('composer-expanded-840', 840, 660);
  layout(840);
  await capture('composer-expanded-520', 520, 660);
  layout(520);
  $('#sidebar-toggle').click();
  await capture('composer-collapsed-520', 520, 660);
  layout(520);
  plus().click();
  await capture('composer-collapsed-menu-520', 520, 660);
  plus().click();
  await simulateStatus(pasted.run, 'finish');
  await wait(() => !direct.view.run, '第二次图片发送未完成');
  $('#new-direct').click();
  $('.dsh-model-trigger').click();
  await click('Claude Code', $('.model-popover'));
  check(!$('.effort-popover button[role=switch]') && $('.dsh-fast-trigger').hidden &&
    $('.dsh-effort-trigger svg').innerHTML === icon('chevron').innerHTML, '非 Codex 快速模式可见性或档位图标错误');
  closeComposerPopover();
  const line = 'MMMMMMMMMMMMMMMMMMMMMMMM';
  type(input(), line);
  await capture('composer-first-line-before-drag', 840, 660);
  check(visible(label()) && label().textContent === 'Sonnet 5.5' && label().scrollWidth <= label().clientWidth &&
    $('.dsh-model-group').title.includes('Claude Code · Claude Sonnet 5.5'),
    '840px Claude 模型短名被裁切，或缺少完整模型名称');
  check($('.dsh-model-group').title === 'Claude Code · Claude Sonnet 5.5 · Medium', 'Claude Code 模型 tooltip 不符');
  const entry = rect(input());
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({
    mouse:'drag', x:entry.left + 5, y:entry.top + 11, toX:entry.left + 211, toY:entry.top + 11
  });
  await wait(() => input().selectionStart === 0 && input().selectionEnd > 10, '原生拖动没有选中首行文字');
  await capture('composer-first-line-selection', 840, 660);
  $('.dsh-model-trigger').click();
  await click('DSH', $('.model-popover'));
  await wait(() => $('.dsh-model-group').title === 'DSH · 测试模型 · Medium', 'DSH 模型 tooltip 不符');
  closeComposerPopover();
  $('#sidebar-toggle').click();
  return `舱外工作区与 Runner cwd、图片入队和上传一致、文件候选、运行中权限、快速模式 payload、首条回复用量及 840/520 窄窗；选区首行 y=${entry.top}.. ${entry.top + 22}`;
}

async function attention() {
  await openThread(qaPaths.pin);
  await click('置顶', await actions(qaPaths.pin));
  type(input(), '另一个会话先完成并保持未读。');
  await click('发送', $('#direct-composer'));
  const priorRun = await wait(() => direct.view.run, '优先级验收未创建已完成会话');
  await openThread(qaPaths.firstID);
  await simulateStatus(priorRun, 'finish', '另一会话保持未读。');
  await wait(() => badge(qaPaths.pin) === '有新回复', '优先级验收缺少已完成未读项');
  await openThread(qaPaths.secondID);
  type(input(), '这是待关注状态的隔离一轮');
  await click('发送', $('#direct-composer'));
  const runId = await wait(() => direct.view.run, '隔离模型未进入运行中');
  await wait(() => badge(qaPaths.secondID) === '运行中', '真实活跃任务没有运行中标记');
  await openThread(qaPaths.firstID);
  await simulateStatus(runId, 'pending');
  await wait(() => badge(qaPaths.secondID) === '等你回答' && badge(qaPaths.pin) === '有新回复',
    '原生未答与完成未读没有同时出现');
  const jump = buttonWith('跳到下一个需处理会话（2）');
  const bar = $('.thread-toolbar'), jumpBox = jump?.getBoundingClientRect();
  const tools = ['.thread-search', '.agent-filter-trigger', '#new-direct'].map(selector => $(selector, bar).getBoundingClientRect());
  check(jump?.parentElement === bar && jump.title === jump.getAttribute('aria-label') &&
    jumpBox.width === 28 && jumpBox.height === 28 && tools.every(box => box.top + box.height / 2 === jumpBox.top + 14),
    '待处理入口尺寸、同行或含数量的标签错误');
  const dot = $('.direct-session-badge', threadRow(qaPaths.secondID)).getBoundingClientRect();
  const time = $('.direct-session-time', threadRow(qaPaths.secondID)).getBoundingClientRect();
  check(dot.width === 6 && dot.height === 6 && dot.right < time.left, '会话状态点尺寸或位置错误');
  await capture('13-attention-waiting');
  const current = sidebarButton(qaPaths.firstID);
  current.focus({preventScroll:true});
  key('å', current, {code:'KeyA', metaKey:true, altKey:true});
  await wait(() => currentKey().endsWith(qaPaths.secondID), 'macOS Option+A 键值没有优先打开待答会话');
  check(badge(qaPaths.secondID) === '等你回答', '单纯打开未答会话错误地清除了请求');
  await simulateStatus(runId, 'resolved');
  await wait(() => badge(qaPaths.secondID) === '运行中', '问题解除后没有恢复运行中');
  await openThread(qaPaths.firstID);
  await simulateStatus(runId, 'finish', '未读完成标记对应的唯一正文。');
  await wait(() => badge(qaPaths.secondID) === '有新回复', '后台完成一个会话未形成未读标记');
  await capture('13-attention-unread');
  const nativeFocus = document.hasFocus.bind(document);
  document.hasFocus = () => false;
  await click('跳到下一个需处理会话（2）');
  await wait(() => currentKey().endsWith(qaPaths.secondID) && $('#direct-turns').textContent.includes('未读完成标记对应的唯一正文。'),
    '跳转后的原生消息与后台完成标记不一致');
  check(badge(qaPaths.secondID) === '有新回复', '窗口没有焦点时误清除未读');
  document.hasFocus = () => true;
  scroll().scrollTop = scroll().scrollHeight;
  scroll().dispatchEvent(new Event('scroll'));
  window.dispatchEvent(new Event('focus'));
  await wait(() => badge(qaPaths.secondID) !== '有新回复', '前台读到最终正文后未清除未读标记');
  document.hasFocus = nativeFocus;
  await click('取消置顶', await actions(qaPaths.pin));
  return '真实 Runner API 与 SSE，待答优先于未读、macOS Option+A 键值，运行／待答／解除／未读和前后台已读判断';
}

async function openSource(agentName) {
  await click('添加选材', $('.dsh-composer-bar'));
  await click('从其他会话选材', $('.composer-add-popover'));
  const panel = await wait(() => sourceDialog()?.open && sourceDialog(), '跨会话选材面板未打开');
  const options = await wait(() => {
    const rows = all('.direct-source-result', panel).filter(result => visible(result) && result.textContent.includes('同名来源对话'));
    return rows.length >= 2 && rows;
  }, '同一 UUID 和同标题的两种 Agent 没有各自候选');
  const source = check(options.find(row => row.textContent.includes(agentName)), `未标出 ${agentName} 来源`);
  source.click();
  await wait(() => all('.direct-source-fragment', panel).some(visible), '选中的客户端没有可预览的来源正文');
  return panel;
}

async function quotePart(panel, substring) {
  const field = all('.direct-source-fragment', panel).find(item => visible(item) && item.value.includes(substring));
  check(field, `来源找不到原文 ${substring}`);
  const from = field.value.indexOf(substring);
  field.focus();
  field.setSelectionRange(from, from + substring.length);
  await click('选择此消息', field.closest('.direct-source-piece'));
  await click('引用到草稿', panel);
  await wait(() => !panel.open, '选段未加入草稿');
}

async function crossSessionQuote() {
  await openThread(qaPaths.firstID);
  type(input(), '只向主 Agent 发送两个已选片段。');
  const before = await fixtureRequest('metrics');
  const sourceText = '请保留这句 @Claude Code，不要触发搭档。';
  await quotePart(await openSource('Codex'), 'Codex 唯一材料。');
  await quotePart(await openSource('Claude Code'), sourceText);
  const receipts = all('.composer-quotes .quote-card');
  check(receipts.length === 2 && receipts[0].textContent.includes('Codex 唯一材料。') &&
    receipts[1].textContent.includes(sourceText) && receipts[1].textContent.includes('Claude Code'),
    '同名跨端来源没有按身份区分，或者没有保持仅选片段');
  await capture('14-cross-session-quote', 980, 660);
  $('#sidebar-toggle').click();
  $('.sidebar').getBoundingClientRect();
  for (const node of [$('.sidebar'), $('#direct-main')]) node.getAnimations().forEach(animation => animation.finish());
  await wait(() => $('.sidebar').getBoundingClientRect().width < 72, '窄窗侧栏收起宽度没有完成');
  await capture('14-cross-session-quote-collapsed', 980, 660);
  $('#sidebar-toggle').click();
  check((await fixtureRequest('metrics')).accepted.length === before.accepted.length, '预览或引用自动发送');
  await click('发送', $('#direct-composer'));
  const delivered = await wait(() => direct.view.run, '真实校验没有接受来源一致的引用');
  const after = await fixtureRequest('metrics');
  const payload = after.accepted.at(-1)?.body;
  check(after.accepted.length === before.accepted.length + 1 && after.partners.length === before.partners.length &&
    payload?.context_quotes?.length === 2 && payload.context_quotes[0].agent === 'codex' &&
    payload.context_quotes[1].agent === 'claude_code' && !payload.collaboration_targets && payload.text.includes(sourceText),
    '原生引用标识、原话或引文内点名隔离错误');
  const originalEvent = directEvent;
  const originalOnEvent = window.directLibrary.onEvent;
  const originalRead = ReadableStreamDefaultReader.prototype.read;
  const received = [];
  const ingress = [];
  const frames = [];
  window.directLibrary.onEvent = event => {
    const row = event.run_id === delivered ? {kind:event.kind, cursor:event.cursor} : null;
    if (row) ingress.push(row);
    try { return originalOnEvent(event); }
    catch (error) { if (row) row.error = error.message; throw error; }
  };
  ReadableStreamDefaultReader.prototype.read = function (...args) {
    return originalRead.apply(this, args).then(part => {
      if (part.value) {
        const text = new TextDecoder().decode(part.value);
        if (text.includes(delivered)) {
          frames.push({bytes:part.value.byteLength, kinds:Array.from(text.matchAll(/"kind":\s*"([^"\n]+)"/g), match => match[1])});
        }
      }
      return part;
    });
  };
  directEvent = event => {
    const row = event.run_id === delivered ? {kind:event.kind, cursor:event.cursor} : null;
    if (row) received.push(row);
    try { return originalEvent(event); }
    catch (error) { if (row) row.error = error.message; throw error; }
  };
  try {
    await simulateStatus(delivered, 'finish');
    await wait(() => !direct.view.run, '模拟回复未完成');
  } catch (error) {
    const run = direct.runs.get(delivered);
    const events = (await fixtureRequest('events')).filter(event => event.run_id === delivered);
    throw Error(`${error.message} · ${JSON.stringify({events, frames, ingress, received, cursor:run?.cursor, activeView:run?.view === direct.view,
      run:direct.view.run, reply:run?.turn.reply})}`);
  } finally {
    directEvent = originalEvent;
    window.directLibrary.onEvent = originalOnEvent;
    ReadableStreamDefaultReader.prototype.read = originalRead;
  }
  type(input(), '改检测已变化的历史来源。');
  await quotePart(await openSource('Claude Code'), sourceText);
  await fixtureRequest('rewrite-source', {});
  await click('发送', $('#direct-composer'));
  await wait(() => /变更|改变|更新|重新选择/.test($('#direct-composer .error:not([hidden])')?.textContent || ''),
    '变更后的历史原话没有阻止提交');
  check(!direct.view.run && all('.composer-quotes .quote-card').length === 1 &&
    (await fixtureRequest('metrics')).accepted.length === after.accepted.length,
    '过时的引用被提交，或者重试所需的草稿被清除');
  await openSource('Codex');
  await request('/v2/workspaces/unbind', {body:{id:workspaceID('pm')}});
  await wait(() => !sourceDialog()?.open && !workspaceEntry(workspaceID('pm')), '源工作区真实解绑后仍能预览/加入旧来源');
  check(!all('.composer-quotes .quote-card').length && !input().value &&
    !(await window.__steepOpenChat('codex', qaPaths.firstID)), '解绑后的草稿或旧深链接泄露原工作区内容');
  return '同名同 UUID 跨端正确取片段，原话点名无委派，服务端拒绝来源变更，真实解绑使来源和旧链接失效';
}

async function copyConversation() {
  await openThread(qaPaths.firstID);
  const before = await fixtureRequest('metrics');
  const clipboard = [];
  const originalClipboard = writeClipboard;
  const intercept = async value => { clipboard.push(value); return true; };
  writeClipboard = intercept;
  Object.defineProperty(navigator, 'clipboard', {configurable:true, value:{writeText:intercept,
    async write(items) { clipboard.push(await (await items[0].getType('text/plain')).text()); }} });
  try {
    await click('复制本机会话链接', await actions(qaPaths.firstID));
    await wait(() => clipboard.length === 1, '没有写入本机会话链接');
    const parsed = new URL(clipboard[0]);
    check(parsed.protocol === 'steep:' && parsed.hostname === 'chat' &&
      parsed.pathname === `/codex/${qaPaths.firstID}` && !parsed.search && !parsed.hash,
      '本机会话复制链接格式、来源或 token 错误');
    await click('复制为 Markdown', await actions(qaPaths.firstID));
    await wait(() => clipboard.length === 2, '会话 Markdown 未写入剪贴板');
    const toast = await wait(() => visible($('#notice')) && $('#notice').textContent.includes('已复制会话 Markdown') && $('#notice'),
      '复制后的明确回执不可见');
    const box = toast.getBoundingClientRect();
    const composerBox = $('#direct-composer').getBoundingClientRect();
    check(box.bottom < composerBox.top && toast.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)),
      '复制回执仍被输入舱或其他控件遮挡');
    await capture('15-copy-receipt', 980, 660);
    const markdown = clipboard[1];
    check(markdown.startsWith('# 退货长会话测试\n') && markdown.includes('## 用户') && markdown.includes('## Agent') &&
      markdown.includes('### 运行中补充') && markdown.includes('最后一条历史答复') && !markdown.includes('折叠过程同样'),
      'Markdown 遗漏消息，或包含内部执行详情');
    check(markdown.indexOf('第 1 次排查') < markdown.indexOf('第 1 轮测试答复') &&
      markdown.indexOf('第 1 轮测试答复') < markdown.indexOf('最后一条历史答复'), 'Markdown 用户问题和回复顺序错误');
    const after = await fixtureRequest('metrics');
    check(['accepted', 'model_jobs', 'partners'].every(key => JSON.stringify(before[key]) === JSON.stringify(after[key])),
      '复制动作触发了 Agent 或委派');
    await openThread(qaPaths.secondID);
    check(await window.__steepOpenChat(...parsed.pathname.substring(1).split('/')), '应用内的深链接回跳未加载原会话');
    await wait(() => currentKey().endsWith(qaPaths.firstID), '回跳后不是精确原会话');
    await actions(qaPaths.firstID);
    await capture('15-copy-conversation-menu');
    key('Escape', menu());
  } finally {
    writeClipboard = originalClipboard;
    delete navigator.clipboard;
  }
  return '链接本机原始 ID 与应用内回跳，Markdown 顺序和步骤排除，使用模拟剪贴板且无发送或委派';
}

if (qaPhase === 'drag-reopen') {
  await wait(() => token && workspaceState && input() && projectOrder().length, '拖动后重开未加载项目');
  await run('sidebar-drag-reopen', async () => {
    const saved = localStorage.getItem('qa-expected-project-order');
    check(projectOrder().join() === saved, '重开 WK 进程未保留整行拖动顺序');
    const [first, second] = projectOrder();
    const handle = area => $('.direct-project-drag', projectItem(area));
    handle(second).focus({preventScroll:true});
    key('ArrowUp', handle(second));
    check(projectOrder()[0] === second, '重开后键盘无法向上排序');
    key('ArrowDown', handle(second));
    check(projectOrder()[0] === first && projectOrder()[1] === second, '重开后键盘无法向下排序');
    key('ArrowDown', handle(second));
    check(projectOrder()[2] === second, '键盘未留下与拖动结果不同的排序');
    localStorage.setItem('qa-expected-project-order', projectOrder().join());
    return '第 1 次重开读回整行拖动顺序，随后按 ↑、↓ 留下不同的键盘排序';
  });
  return summary;
}

if (qaPhase === 'reopen') {
  await wait(() => token && workspaceState && input() && projectOrder().length, '重启后没有加载项目清单');
  await run('project-reopen', async () => {
    const saved = localStorage.getItem('qa-expected-project-order');
    // 引用用例可在同批末尾真实解绑 PM。重开时仍要保持剩余项目的相对顺序。
    const expected = saved?.split(',').filter(workspace => workspaceEntry(workspace)).join();
    check(expected && projectOrder().join() === expected && !project('creative').open,
      '重启 WK 进程后项目拖动结果或折叠状态未保留');
    return '使用同一隔离浏览器数据目录重开时，排序和手动折叠状态均保留';
  });
  return summary;
}

await wait(() => token && workspaceState && input() && direct.threads.length >= 60,
  '隔离 Runner 未启动，或者最近会话夹具不足 60 条');

await run('baseline', async () => {
  await wait(() => sidebarButton(qaPaths.firstID), '会话管理功能尚未加载');
  await openThread(qaPaths.firstID);
  return '真实 Codex 与 Claude Code 夹具标题共存，默认仅最近 60 条';
});
await run('legacy-new', async () => {
  await openThread(qaPaths.other);
  check(direct.view.workspace === workspaceID('other'), '未打开用于复现的 Other 会话');
  $('#new-direct').click();
  check(!direct.view.thread && direct.view.workspace === workspaceID('pm'), '旧版没有复现回落到 PM 的行为');
  return '2.20.0 的 Other 会话点击顶部新建，实际打开 PM 新草稿';
});
await run('projects', projectSessions);
await run('sidebar-refresh', sidebarRefresh);
await run('new-chat', newProjectChat);
await run('search-scope', projectSearchScope);
await run('project-race', obsoleteProjectPage);
await run('draft-binding', unboundDraft);
await run('10', organize);
await run('rename', renameNative);
await run('timeline', messageTimeline);
await run('11', conversationTrail);
await run('12', scanHistory);
await run('13', attention);
await run('15', copyConversation);
await run('14', crossSessionQuote);
await run('composer-refresh', composerRefresh);
await run('sidebar-drag-reopen', async () => {
  const order = projectOrder();
  dragProject(order.at(-1), order[0]);
  check(projectOrder()[0] === order.at(-1), '重开前整行拖动未移动项目');
  localStorage.setItem('qa-expected-project-order', projectOrder().join());
  return '整行拖动后等待重开读回';
});
return summary;
