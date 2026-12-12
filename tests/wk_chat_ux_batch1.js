// 生产页面从隔离 Runner 启动。只替换模型请求及外部应用的唤起。
const $ = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const sleep = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
const check = (value, detail) => { if (!value) throw Error(detail); return value; };
const wait = async (test, detail, limit = 275) => {
  for (let step = 0; step < limit; step++) {
    const value = test();
    if (value) return value;
    await sleep(25);
  }
  throw Error(detail);
};
const visible = control => !!control && !!control.getClientRects().length && !control.closest('[hidden]');
const ctl = (label, root = document) => all('button,summary', root).find(node => visible(node) && !node.disabled &&
  (node.getAttribute('aria-label') === label || node.textContent.trim() === label));
const click = async (label, root) => (await wait(() => ctl(label, root), `找不到操作 ${label}`)).click();
const settle = () => sleep(270);
const qaCall = (name, body) => request(`/v2/qa/${name}`, body === undefined ? undefined : {body});
const input = () => $('.dsh-composer-input');
const type = (value, control = input()) => {
  control.focus({preventScroll:true});
  control.value = value;
  control.setSelectionRange(value.length, value.length);
  control.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText'}));
};
const key = (value, control = input(), extras = {}) => control.dispatchEvent(new KeyboardEvent('keydown',
  {key:value, bubbles:true, cancelable:true, ...extras}));
const capture = (name, width = 1280, height = 840) =>
  window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:`${name}.png`, width, height});
const viewed = () => all('#direct-turns .direct-turn');
const scroll = () => $('#direct-scroll');
const draftRows = () => all('#direct-drafts .direct-draft-row');
const quoteRows = () => all('#direct-composer .quote-card');
const queueRows = () => all('#direct-composer .direct-followup-row');
const lastRun = () => direct.view.run;
const activeTitle = () => $('#direct-head').textContent;
const summary = [];

async function run(number, test) {
  if (!qaCases.includes(number)) return;
  try {
    summary.push({case:number, status:'通过', evidence:await test()});
  } catch (error) {
    summary.push({case:number, status:'失败', evidence:`${error.message} · ${error.stack?.split('\n')[0] || ''}`});
    await capture(`failed-${number}-${qaPhase}`).catch(() => {});
  }
}

async function openThread(title = '退货长会话测试') {
  if ($('.app-shell').classList.contains('sidebar-collapsed')) $('#sidebar-toggle').click();
  const row = await wait(() => all('#thread-list .thread-row').find(item => item.querySelector('strong')?.textContent === title), `会话列表缺少 ${title}`);
  row.click();
  const long = title === '退货长会话测试';
  await wait(() => activeTitle().includes(title) && direct.view?.thread?.id === (long ? qaPaths.firstID : qaPaths.secondID) &&
    input() && viewed().length >= (long ? 26 : 1), `打不开 ${title}`);
  await settle();
}

async function clearComposer() {
  while ($('.composer-quotes .quote-remove:not([disabled])')) $('.composer-quotes .quote-remove:not([disabled])').click();
  while ($('#direct-composer [aria-label="移除附件"]:not([disabled])'))
    $('#direct-composer [aria-label="移除附件"]:not([disabled])').click();
  for (const panel of all('.direct-text-material')) {
    const current = $(`.direct-text-material[data-material-id="${panel.dataset.materialId}"]`);
    if (current) {
      current.open = true;
      await click('移除', current);
    }
  }
  type('');
}

function selectText(root, phrase) {
  check(root, '待选内容未呈现');
  const text = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let piece; (piece = text.nextNode());) {
    const from = piece.textContent.indexOf(phrase);
    if (from < 0) continue;
    piece.parentElement.scrollIntoView({block:'center'});
    const selected = document.createRange();
    selected.setStart(piece, from);
    selected.setEnd(piece, from + phrase.length);
    getSelection().removeAllRanges();
    getSelection().addRange(selected);
    document.dispatchEvent(new Event('selectionchange'));
    return;
  }
  throw Error(`找不到要选的原话 ${phrase}`);
}

async function pickFile(query, folder) {
  type(`请看 @${query}`);
  const options = () => all('.dsh-mention-option[data-kind="file"]').filter(visible);
  const match = await wait(() => options().find(item => item.textContent.includes(folder)), `文件候选缺少 ${folder}`);
  match.click();
  await wait(() => $('#direct-composer .dsh-context-path')?.title.includes(folder), '选中文件未进入附件栏');
}

function paste(text, image) {
  const transfer = new DataTransfer();
  if (text !== undefined) transfer.setData('text/plain', text);
  if (image) {
    const bytes = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aC1cAAAAASUVORK5CYII='), char => char.charCodeAt(0));
    transfer.items.add(new File([bytes], '验收截图.png', {type:'image/png'}));
  }
  input().dispatchEvent(new ClipboardEvent('paste', {bubbles:true, cancelable:true, clipboardData:transfer}));
}

async function findCurrent() {
  await openThread();
  const startCalls = (await qaCall('calls')).length;
  type('保留查询之外的草稿，不参与查询验收词');
  input().focus();
  key('f', input(), {metaKey:true});
  const search = await wait(() => visible($('#direct-find-input')) && $('#direct-find-input'), '⌘F 没打开会话查找');
  const counter = () => $('#direct-find-status').textContent.trim();
  type('查询验收词', search);
  await wait(() => /1\s*\/\s*4/.test(counter()), `应仅从正文、补充和代码中找到 4 处，实际 ${counter()}`);
  key('Enter', search, {isComposing:true});
  check(/1\s*\/\s*4/.test(counter()), '中文选词的回车错误切换命中');
  key('Enter', search);
  await wait(() => /2\s*\/\s*4/.test(counter()), 'Enter 没有移到下一处');
  key('Enter', search, {shiftKey:true});
  await wait(() => /1\s*\/\s*4/.test(counter()), '⇧Enter 没有移到上一处');
  key('g', search, {metaKey:true});
  await wait(() => /2\s*\/\s*4/.test(counter()), '⌘G 没有移到下一处');
  key('g', search, {metaKey:true, shiftKey:true});
  await wait(() => /1\s*\/\s*4/.test(counter()), '⇧⌘G 没有移到上一处');
  await capture('01-find-expanded');
  type('绝对无匹配的词', search);
  await wait(() => /没有|未找到|无匹配|0/.test(counter()), '零命中没有明确状态');
  type('查询验收词', search);
  key('Enter', search);
  await settle();
  const position = scroll().scrollTop;
  await qaCall('append', {question:'外部历史新增的问题', reply:'原生历史刷新时追加的答复'});
  await wait(() => $('#direct-turns').textContent.includes('原生历史刷新时追加的答复'), '未收到真实日志追加的回显');
  check(Math.abs(scroll().scrollTop - position) < 12, '外部历史刷新导致命中位置移走');
  const stream = 'qa-fixture-search-stream';
  direct.runs.set(stream, {view:direct.view, turn:direct.view.turns.at(-1), cursor:-1});
  directEvent({kind:'delta', run_id:stream, text:' 流式新增查询验收词。'});
  await wait(() => /2\s*\/\s*5/.test(counter()), '增量回复加入新同词时命中顺序或总数未更新');
  direct.runs.delete(stream);
  check(Math.abs(scroll().scrollTop - position) < 12, '流式回复导致正在阅读的搜索命中跳动');
  key('Escape', search);
  check(!visible(search) && Math.abs(scroll().scrollTop - position) < 12, 'Esc 查找退出后未留在命中');
  const located = viewed()[3].querySelector('.direct-reply');
  selectText(located, '查到查询验收词');
  await click('引用文本');
  check(quoteRows().some(row => row.textContent.includes('查到查询验收词')), '搜索命中不能作为引用');
  check(input().value.includes('保留查询之外的草稿') && (await qaCall('calls')).length === startCalls,
    '查找中改动草稿或触发了发送');
  return '消息、补充及代码命中，排除折叠过程与草稿。选择键、输入法事件、零命中、外部历史与流式更新、退出后引用及零发送';
}

async function projectFiles() {
  await openThread();
  const before = (await qaCall('calls')).length;
  const own = {workspace:canonicalWorkspaceID('pm'), owner:'codex', thread_id:qaPaths.firstID, q:'退货'};
  const found = await request(`/v2/direct/project-files?${new URLSearchParams(own)}`);
  const paths = found.files.map(file => file.path);
  check(paths.length === 2 && paths.every(path => path.startsWith(qaPaths.cwd + '/')) &&
    !paths.some(path => path.includes('越界') || path.includes('目录外')), '真实续聊 API 返回了目录外、越界或重复文件');
  check(found.files.some(file => file.relative === 'A 库/退货规则.md') &&
    found.files.some(file => file.relative === 'B 库/退货规则.md'), '未按相对路径区分两个同名中文文件');
  const mismatched = await request(`/v2/direct/project-files?${new URLSearchParams({...own, workspace:canonicalWorkspaceID('core')})}`)
    .then(() => false, error => error.status === 409);
  check(mismatched, '续聊会话 ID 被用来查不同工作区');
  type('核对 @退货');
  await wait(() => all('.dsh-mention-option[data-kind="file"]').filter(visible).length === 2,
    '输入框未显示两个项目文件候选');
  await capture('02-file-picker-expanded');
  key('Escape');
  check(input().value === '核对 @退货' && !all('.dsh-mention-option').some(visible), 'Esc 未关闭候选或改写了原输入');
  await pickFile('退货', 'B 库');
  const path = $(`#direct-composer .dsh-context-path[title]`).title;
  check(path === qaPaths.cwd + '/B 库/退货规则.md' && (await qaCall('calls')).length === before,
    '组件选择的文件错误或点文件触发发送');
  await click('移除附件', $('#direct-composer'));
  type('@退货');
  await wait(() => all('.dsh-mention-option[data-kind="file"]').some(visible), '键盘复验缺少文件候选');
  key('ArrowDown');
  for (let step = 0; step < 8; step++) {
    const option = document.getElementById(input().getAttribute('aria-activedescendant'));
    if (option?.dataset.kind === 'file') break;
    key('ArrowDown');
  }
  key('Enter');
  await wait(() => $('#direct-composer .dsh-context-path'), '键盘选择未添加文件附件');
  check((await qaCall('calls')).length === before, '键盘选文件被误作发送');
  const selectedPath = $('#direct-composer .dsh-context-path').title;
  type('使用选中的退货说明。');
  await click('发送', $('#direct-composer'));
  const sentRun = await wait(() => lastRun(), '显式发送没有走直接会话 API');
  const sent = (await qaCall('calls')).slice(before);
  check(sent.length === 1 && !sent[0].body.collaboration_targets && sent[0].body.context_paths.length === 1 &&
    sent[0].body.context_paths[0].path === selectedPath, '文件选中与显式发送的路径不一致或产生搭档调用');
  directEvent({kind:'done', run_id:sentRun});
  return '真实文件检索 API、子目录续聊、同名中文路径与空格、越界拒绝、鼠标/键盘及发送准确路径，零委派';
}

async function documentQuote() {
  await openThread();
  const before = (await qaCall('calls')).length;
  type('已有追问正文保持。');
  const initial = quoteRows().length;
  await documents.open(qaPaths.cwd + '/A 库/退货规则.md', null, {scope:direct.view.grantScope});
  const prose = await wait(() => $('.doc-editor [contenteditable="true"]'), '工作台未显示 Markdown 富文本');
  prose.focus({preventScroll:true});
  selectText(prose, '部分上架即可关单。');
  check(getSelection().toString() === '部分上架即可关单。', 'WK 未保留富文本设定的选区');
  await click('引用到对话');
  await wait(() => quoteRows().length === initial + 1, '富文本原话未进入草稿');
  check(quoteRows().at(-1).textContent.includes('部分上架即可关单。') &&
    quoteRows().at(-1).textContent.includes('退货规则.md'), '富文本引用缺原话或文件名');
  await click('源码', $('.doc-split-pane'));
  const source = await wait(() => $('.doc-source'), '工作台未切换到源码');
  source.focus();
  source.value = source.value.replace('下一行保留。','尚未保存的验收改稿。');
  source.dispatchEvent(new InputEvent('input', {bubbles:true}));
  const start = source.value.indexOf('尚未保存的验收改稿。');
  source.setSelectionRange(start, start + '尚未保存的验收改稿。'.length);
  source.dispatchEvent(new Event('select', {bubbles:true}));
  await click('引用到对话');
  await wait(() => quoteRows().length === initial + 2, '源码原话未进入草稿');
  check(quoteRows().at(-1).textContent.includes('尚未保存的验收改稿。') &&
    quoteRows().at(-1).textContent.includes('选取时的内容'), '未保存源码的选中原文或来源提示失真');
  await documents.open(qaPaths.cwd + '/return.py', null, {scope:direct.view.grantScope});
  selectText(await wait(() => $('.doc-code-view .doc-code-line[data-line="2"] code'), '代码预览缺少第 2 行'), '退货代码标记');
  await click('引用到对话');
  await wait(() => quoteRows().length === initial + 3, '只读代码未引用');
  check(quoteRows().at(-1).textContent.includes('return.py') && quoteRows().at(-1).textContent.includes('退货代码标记'),
    '代码引用缺文件和原文');
  check(input().value === '已有追问正文保持。' && (await qaCall('calls')).length === before,
    '引用工作台改变正文或发送了消息');
  await capture('04-document-quote-split');
  await click('收起分栏');
  return '真实文件接口、富文本／源码／只读代码选段、识别未保存原文、原草稿保留及零发送';
}

async function largePaste() {
  await openThread('另一个测试会话');
  const before = (await qaCall('calls')).length;
  const one = `第一份材料\n${'包含完整记录和原始换行。\n'.repeat(115)}末行甲`;
  const two = `第二份材料\n${'原话不能被删除或改写。\n'.repeat(115)}末行乙`;
  type('已有提问。');
  paste(one);
  paste(two);
  await wait(() => all('.direct-text-material').length === 2, '两份长文没有分别转为材料');
  check(input().value === '已有提问。', '收纳长文时修改了原草稿');
  const cards = () => all('.direct-text-material');
  const preview = $('.direct-text-material-preview', cards()[0]);
  check(preview?.textContent.includes('第一份材料') && preview.textContent.includes(String(one.length)), '预览缺少首行或准确字数');
  preview.click();
  await wait(() => cards()[0].textContent.includes('末行甲'), '展开未展示长文本末行');
  await capture('05-long-paste-expanded');
  await click('放回正文', cards()[0]);
  check(input().value.includes(one) && all('.direct-text-material').length === 1, '放回正文有截断或重复材料');
  paste(`超额原文\n${'长'.repeat(25000)}末尾保留`);
  key('Enter');
  await settle();
  check((await qaCall('calls')).length === before, '超过原有上限的材料被静默送出');
  check(cards().at(-1).textContent.includes('超额原文'), '超限后材料被丢弃');
  cards().at(-1).querySelector('summary').click();
  await click('缩短材料', cards().at(-1));
  const editor = await wait(() => $('.direct-text-material textarea') || $('dialog[open] textarea'), '超限后没有可用的缩短入口');
  check(editor.value.endsWith('末尾保留'), '超限原文末尾被截断');
  type('缩短后的附加材料。', editor);
  await click('保存材料', cards().at(-1));
  check((await qaCall('calls')).length === before, '编辑材料产生了发送');
  await click('发送', $('#direct-composer'));
  const persistedRun = await wait(() => lastRun(), '缩短材料后无法正常提交');
  const calls = (await qaCall('calls')).slice(before);
  const submitted = calls[0]?.body.text;
  const expected = '已有提问。' + one + two + '缩短后的附加材料。';
  check(calls.length === 1 && submitted === expected,
    '已编辑材料随正文传输时发生截断、重复或顺序变化');
  directEvent({kind:'done', run_id:persistedRun});
  return '预览、展开、放回正文、超限阻止与编辑，以及一次传输的原文、顺序和换行';
}

async function promptRecall() {
  await openThread();
  const before = (await qaCall('calls')).length;
  await clearComposer();
  const latest = direct.view.turns.findLast(turn => turn.text)?.text;
  key('ArrowUp', input(), {isComposing:true});
  check(input().value === '', '中文输入法合成期间误召回了历史');
  key('ArrowUp');
  check(input().value === latest && input().selectionStart === latest.length, '未回填本会话最后提问或光标错误');
  type('我在编辑的新文本');
  key('ArrowUp');
  check(input().value === '我在编辑的新文本', '已有草稿时历史问题覆盖了输入');
  type('');
  await pickFile('退货', 'A 库');
  type('');
  key('ArrowUp');
  check(input().value === '', '仅有路径附件时错误召回了历史');
  await click('移除附件', $('#direct-composer'));
  check((await qaCall('calls')).length === before, '回填历史请求误发了消息');
  return '空输入才回填、输入法事件、已有文字或文件不覆盖、当前会话及零发送';
}

async function turnNavigation() {
  await openThread();
  const viewportHeight = scroll().clientHeight;
  const start = (await qaCall('calls')).length;
  await click('按提问跳转');
  const entries = await wait(() => all('.direct-outline-entry').filter(visible).length >= 26 &&
    all('.direct-outline-entry').filter(visible), '长对话目录缺少轮次');
  const duplicate = entries.filter(node => node.textContent.includes('核对同名提问'));
  check(duplicate.length === 2, '同名提问被误去重');
  duplicate[0].click();
  await settle();
  const first = scroll().scrollTop;
  await click('按提问跳转');
  const again = all('.direct-outline-entry').filter(node => visible(node) && node.textContent.includes('核对同名提问'));
  again[1].focus();
  // 调用浏览器的按钮激活动作，保证焦点所在的同名条目与点击目标一致。
  document.activeElement.click();
  await settle();
  check(scroll().scrollTop > first + 200, '第二个同名提问未跳到另一轮');
  await wait(() => visible($('#direct-latest')), '向上阅读未显示回到最新入口');
  check(scroll().clientHeight === viewportHeight && getComputedStyle($('.direct-reading-pills')).position === 'absolute',
    '回到最新按钮改变了正文视口高度');
  await capture('07-navigation-wide');
  $('#sidebar-toggle').click();
  const compact = await wait(() => {
    const width = $('.sidebar').getBoundingClientRect().width;
    return width > 0 && width <= 70 && width;
  }, '侧栏图标已收起但面板宽度未收至 64 点');
  await capture('07-navigation-collapsed', 980, 660);
  await click('按提问跳转');
  await capture('07-navigation-narrow-menu', 980, 660);
  key('Escape', document.activeElement);
  $('#direct-latest').click();
  await wait(() => scroll().scrollHeight - scroll().scrollTop - scroll().clientHeight < 8, '返回最新未滚到底部');
  check((await qaCall('calls')).length === start, '导航触发了发送');
  await capture('07-navigation-restored', 1280, 840);
  return `重复标题跳到各自轮次、焦点激活、底部跟随、展开与窄窗、侧栏收起到 ${compact} 点及零发送`;
}

async function imagePreviewAndFollow() {
  await openThread();
  await clearComposer();
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance:'light'});
  const canvas = document.createElement('canvas');
  canvas.width = 1680;
  canvas.height = 1024;
  const paint = canvas.getContext('2d');
  const theme = getComputedStyle(document.documentElement);
  paint.fillStyle = theme.getPropertyValue('--bg-app').trim();
  paint.fillRect(0, 0, canvas.width, canvas.height);
  paint.fillStyle = theme.getPropertyValue('--ink').trim();
  paint.font = '48px sans-serif';
  paint.fillText('Steep 图片预览验收', 36, 80);
  const blob = await new Promise(resolve => canvas.toBlob(resolve));
  const file = new File([blob], '原尺寸验收.png', {type:'image/png'});
  direct.view.addFiles([file, file]);
  const dialog = $('#image-dialog');
  const preview = $('#image-preview');
  const zoom = $('#image-zoom');
  $('.dsh-attachment-remove').click();
  check(!dialog.open && all('.dsh-attachment-preview').length === 1, '移除图片时意外打开预览');
  $('.dsh-attachment-preview .material-image').click();
  await wait(() => dialog.open && preview.naturalWidth === canvas.width, '输入舱缩略图没有显示原图');
  check(!$('h2', dialog) && getComputedStyle(dialog).backgroundColor === 'rgba(0, 0, 0, 0)' &&
    getComputedStyle(dialog).borderTopWidth === '0px', '灯箱仍有标题或背景边框');
  check(preview.getBoundingClientRect().height <= innerHeight * 0.78, '适应窗口时图片高于 78vh');
  await capture('10-image-fit');
  zoom.click();
  check(preview.getBoundingClientRect().width === canvas.width &&
    $('.image-dialog-scroll').scrollWidth > $('.image-dialog-scroll').clientWidth &&
    $('.image-dialog-scroll').scrollHeight > $('.image-dialog-scroll').clientHeight, '原尺寸图片无法双向滚动');
  await capture('10-image-actual-narrow', 980, 660);
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({mouse:'click', x:2, y:2});
  await wait(() => !dialog.open && zoom.getAttribute('aria-pressed') === 'false', '遮罩未关闭弹窗或缩放没有复位');
  check(document.activeElement !== scroll(), '关闭灯箱后焦点留在消息滚动区');
  scroll().focus();
  check(getComputedStyle(scroll()).outlineStyle === 'none', '消息滚动区仍有整块焦点框');

  $('#sidebar-toggle').click();
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance:'dark'});
  $('.dsh-attachment-preview .material-image').click();
  await wait(() => dialog.open && preview.naturalWidth === canvas.width, '深色窄窗未打开图片');
  await capture('10-lightbox-dark-collapsed', 520, 660);
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({key:'escape'});
  await wait(() => !dialog.open, 'Esc 未关闭灯箱');
  $('#sidebar-toggle').click();
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance:'light'});

  scroll().scrollTop = 0;
  await wait(() => visible($('#direct-latest')), '阅读上方历史时缺少回到底部入口');
  type('验证发送包含截图的消息。\n同时确认输入舱缩小后贴底。');
  key('Enter');
  await wait(() => lastRun() && viewed().at(-1)?.querySelector('.material-image'), '发送后正文没有显示图片');
  await wait(() => $('#direct-latest').hidden && scroll().scrollHeight - scroll().scrollTop - scroll().clientHeight < 3,
    '发送后没有贴底或回到底部按钮未隐藏');
  viewed().at(-1).querySelector('.material-image').click();
  await wait(() => dialog.open && preview.src.startsWith('data:image/png') && preview.naturalWidth === canvas.width,
    '运行中消息的原图失效');
  $('button[data-close]', dialog).click();
  await capture('10-send-bottom-narrow', 980, 660);
  return '缩略图移除与预览、适应窗口、原尺寸双向滚动、遮罩关闭、运行中图片及发送贴底';
}

async function replyAnnotations() {
  await openThread();
  const source = viewed()[6];
  const before = (await qaCall('calls')).length;
  await clearComposer();
  type('统一追问正文。');
  const paragraph = prefix => all('.direct-reply p', source).find(node => node.textContent.includes(prefix));
  for (const [prefix, note] of [['前段', '保留。'], ['中段', '补部分上架案例。']]) {
    selectText(paragraph(prefix), '相同原话');
    (await wait(() => visible($('.message-annotate')) && $('.message-annotate'), '选段浮层缺少添加批注')).click();
    const card = quoteRows().at(-1);
    const field = await wait(() => $('textarea,input', card) || $('dialog[open] textarea'), '选段后无可编辑的批注字段');
    type(note, field);
    const save = ctl('保存批注', card) || ctl('保存批注');
    if (save) save.click();
    else field.blur();
    await settle();
  }
  check(quoteRows().length === 2, '相同原话应保留两条独立批注');
  const second = quoteRows().at(-1);
  await click('查看出处', second);
  await settle();
  const originalSelection = getSelection();
  const selected = originalSelection.anchorNode?.parentElement;
  const target = paragraph('中段');
  const exact = originalSelection.toString() === '相同原话' && target.contains(selected);
  check(exact || target.querySelector('mark,.is-quote-source,.direct-source-location'), '定位重复文字未回到准确的中段');
  await capture('08-annotation-origin');
  await click('返回阅读位置');
  await click('编辑批注', second);
  const edit = await wait(() => $('textarea,input', second) || $('dialog[open] textarea'), '不能逐条修改批注');
  type('修改后的意见。', edit);
  const save = ctl('保存批注', second) || ctl('保存批注');
  if (save) save.click();
  else edit.blur();
  await settle();
  check((await qaCall('calls')).length === before, '批注和定位时发生自动发送');
  await click('发送', $('#direct-composer'));
  const sent = await wait(() => lastRun(), '两段批注未发送');
  const calls = await qaCall('calls');
  const body = calls.at(-1).body;
  check(calls.length === before + 1 && body.text.includes('保留。') && body.text.includes('修改后的意见。') &&
    body.text.includes('统一追问正文。') && body.text.split('相同原话').length === 3,
    '提交未按同一轮发送两组原文、意见与正文');
  directEvent({kind:'done', run_id:sent});
  return '相同段落两组独立批注、定位准确、返回阅读、逐条编辑与一次完整发送';
}

async function queueReorder() {
  await openThread('另一个测试会话');
  const shown = text => all('#direct-turns .dsh-user-bubble').filter(node => node.textContent === text).length;
  check(shown('另一个会话原问题') === 1, '已有历史问题缺失或重复渲染');
  await clearComposer();
  const before = (await qaCall('calls')).length;
  type('先启动隔离执行');
  await click('发送', $('#direct-composer'));
  const original = await wait(() => lastRun(), '首次模拟发送未进入运行中');
  type('输出方案');
  key('Enter');
  check(queueRows().length === 1, '第一条待发消息未入队');
  queueRows()[0].focus();
  key('ArrowUp', queueRows()[0]);
  check(queueRows().length === 1, '单条队列的上移触发了不相干操作');
  type('先核实样本');
  key('Enter');
  type('最后再汇总');
  key('Enter');
  queueRows()[1].focus();
  key('ArrowUp', queueRows()[1]);
  check(queueRows()[0].textContent.includes('先核实样本'), '键盘上移没有调整队列');
  key('ArrowDown', queueRows()[0]);
  check(queueRows()[1].textContent.includes('先核实样本'), '键盘下移没有恢复队列');
  const transfer = new DataTransfer();
  const dragged = queueRows()[1];
  const init = {bubbles:true, cancelable:true, dataTransfer:transfer};
  dragged.dispatchEvent(new DragEvent('dragstart', init));
  queueRows()[0].dispatchEvent(new DragEvent('dragover', init));
  await capture('09-queue-drag');
  queueRows()[0].dispatchEvent(new DragEvent('drop', init));
  dragged.dispatchEvent(new DragEvent('dragend', init));
  check(queueRows()[0].textContent.includes('先核实样本'), '拖放没有调整队列');
  const late = queueRows()[0];
  directEvent({kind:'done', run_id:original});
  late.dispatchEvent(new DragEvent('drop', init));
  const next = await wait(() => lastRun() && lastRun() !== original && lastRun(), '完成后未发队首');
  directEvent({kind:'done', run_id:next});
  const third = await wait(() => lastRun() && lastRun() !== next && lastRun(), '未继续第二条队列');
  directEvent({kind:'done', run_id:third});
  const fourth = await wait(() => lastRun() && lastRun() !== third && lastRun(), '未继续第三条队列');
  directEvent({kind:'done', run_id:fourth});
  const sent = (await qaCall('calls')).slice(before).map(item => item.body);
  check(sent.map(item => item.text).join('|') === '先启动隔离执行|先核实样本|输出方案|最后再汇总' &&
    new Set(sent.slice(1).map(item => item.queued_request_id)).size === 3 && queueRows().length === 0,
    '完成事件与拖放竞争时出现队列乱序、重复或漏发');
  check(['另一个会话原问题', '先启动隔离执行', '先核实样本', '输出方案', '最后再汇总'].every(text => shown(text) === 1),
    '已有历史或队列发送后的消息缺失或重复渲染');
  return '单条边界、键盘双向、实际 WebKit 拖放事件、领取竞态及每项只送一次';
}

async function draftInitial() {
  await openThread();
  await clearComposer();
  await pickFile('退货', 'B 库');
  paste(undefined, true);
  await wait(() => $('#direct-composer .dsh-attachment-preview img')?.alt === '验收截图.png', '粘贴截图未入附件');
  type('主窗口未发的草稿。');
  for (const prefix of ['前段', '中段']) {
    selectText(all('.direct-reply p', viewed()[6]).find(p => p.textContent.includes(prefix)), `${prefix} 相同原话`);
    await click('引用文本');
  }
  await wait(() => draftRows().some(row => row.textContent.includes('主窗口未发的草稿')), '侧栏未登记有会话草稿')
    .catch(error => { throw Error(`${error.message} · ${JSON.stringify({rows:draftRows().map(row => row.textContent),
      id:direct.view.draftId, signature:direct.view.draftSignature?.slice(0, 250), notice:$('#notice').textContent})}`); });
  $('#new-direct').click();
  check(input().value === '', '新对话应打开空白');
  type('未首发的报表草稿。');
  await wait(() => draftRows().some(row => row.textContent.includes('未首发的报表草稿')), '未首发草稿未列在侧栏');
  $('#direct-drafts').open = true;
  await capture('03-drafts-sidebar-expanded');
  return '独立新草稿和长会话草稿具备可见入口，后者含两条引用、文件和粘贴图片';
}

async function draftSecond() {
  await openThread();
  type('第二窗口未发草稿。');
  await wait(() => draftRows().some(row => row.textContent.includes('第二窗口未发草稿')) &&
    draftRows().some(row => row.textContent.includes('主窗口未发的草稿')), '同会话第二窗口覆盖了第一窗口草稿');
  return '同一会话在两个真实 WK 窗口中生成不同版本';
}

async function draftReopen() {
  async function restore(label) {
    const row = await wait(() => draftRows().find(item => item.textContent.includes(label)), `重开后找不到「${label}」`);
    const shelf = $('#direct-drafts');
    if (shelf instanceof HTMLDetailsElement) shelf.open = true;
    row.click();
    await wait(() => input()?.value.includes(label), `点击后未恢复「${label}」`);
  }
  const before = (await qaCall('calls')).length;
  await restore('未首发的报表草稿');
  await qaCall('fail-next', {});
  await click('发送', $('#direct-composer'));
  await wait(() => $('#direct-composer .error').textContent.includes('隔离测试拒绝'), '发送拒绝未传回页面');
  check(input().value === '未首发的报表草稿。' && draftRows().some(row => row.textContent.includes('未首发的报表草稿')),
    '发送失败导致草稿消失');
  await click('发送', $('#direct-composer'));
  const accepted = await wait(() => lastRun(), '重试没有取得成功回执');
  await wait(() => !draftRows().some(row => row.textContent.includes('未首发的报表草稿')), '发送成功的草稿没有清理');
  directEvent({kind:'done', run_id:accepted});
  await qaCall('remove-file', {});
  await restore('主窗口未发的草稿');
  check(quoteRows().map(row => row.textContent).filter(body => body.includes('相同原话')).length === 2 &&
    quoteRows()[0].textContent.includes('前段') && quoteRows()[1].textContent.includes('中段'), '重开后引用顺序有误');
  const image = $('#direct-composer .dsh-attachment-preview img');
  await wait(() => image?.alt === '验收截图.png' && image.complete && image.naturalWidth > 0, '重开后真实持久化截图未恢复');
  await wait(() => $('#direct-composer .dsh-context-path.is-unavailable')?.textContent.includes('退货规则.md') &&
    /不存在|移动|失效|重新|不可/.test($('#direct-composer .dsh-context-path.is-unavailable').title),
    '文件删除后未显示原名和可操作提示');
  await capture('03-recovered-draft');
  await restore('第二窗口未发草稿');
  check((await qaCall('calls')).length === before + 2, '恢复草稿执行了额外发送');
  const beforeUnbind = (await qaCall('calls')).length;
  $('#new-direct').click();
  if (direct.view.workspace !== canonicalWorkspaceID('pm')) {
    await click('选择工作区', $('#direct-composer'));
    await click('Primary-Project', $('.workspace-popover'));
  }
  type('解绑后不能转嫁的未首发草稿。');
  await wait(() => draftRows().some(row => row.textContent.includes('解绑后不能转嫁')), '解绑验收的原草稿未登记');
  $('#workspace-manage').click();
  const pm = await wait(() => all('.workspace-manager-rows li').find(row => $('strong', row)?.textContent === 'Primary-Project'),
    '管理窗缺少待解绑的项目');
  check($('button[aria-label="工作区设置 · Primary-Project"]', pm), '找不到 PM 解绑入口').click();
  await click('移除绑定…', $('#workspace-manager-detail'));
  await click('确认移除', $('#workspace-manager-detail'));
  await wait(() => !workspaceState.workspaces.some(area => area.id === canonicalWorkspaceID('pm')), '真实 Runner 未完成解绑');
  $('#workspaces-dialog').close();
  check(!draftRows().some(row => /未发草稿|未发的草稿|解绑后不能转嫁/.test(row.textContent)), '已解绑工作区的草稿仍显示');
  check(direct.view.workspace !== canonicalWorkspaceID('pm') && input().value === '' && quoteRows().length === 0 &&
    !$('#direct-composer .dsh-context-path') && (await qaCall('calls')).length === beforeUnbind,
    '解绑把旧草稿、引用或文件迁移到其他区，或触发了请求');
  await capture('03-unbound-draft-hidden');
  return '浏览器进程退出再启动、模拟成功与失败、独立窗口、图片与引用、移动文件和真实解绑隔离';
}

await wait(() => token && workspaceState && input() && all('#thread-list .thread-row').length >= 2,
  '真实生产页未完成隔离 Runner 握手或会话索引未就绪');

if (qaPhase === 'main') {
  await run('baseline', async () => {
    await openThread();
    check(viewed().length === 26, '真实原生日志没有读取 26 轮');
    await capture('00-isolated-real-wk');
    return '真实 Runner、真实历史和独立 WKWebView 正常';
  });
  await run('06', promptRecall);
  await run('01', findCurrent);
  await run('07', turnNavigation);
  await run('02', projectFiles);
  await run('04', documentQuote);
  await run('08', replyAnnotations);
  await run('05', largePaste);
  await run('09', queueReorder);
  await run('03', draftInitial);
  await run('10', imagePreviewAndFollow);
} else if (qaPhase === 'second') {
  await run('03', draftSecond);
} else {
  await run('03', draftReopen);
}

return summary;
