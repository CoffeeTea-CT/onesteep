const $ = selector => document.querySelector(selector);
const check = (condition, detail) => { if (!condition) throw Error(detail); };
async function waitFor(test, detail) {
  for (let attempt = 0; attempt < 240; attempt++) {
    if (test()) return;
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  throw Error(detail);
}
const root = document.documentElement;
const controls = [...document.querySelectorAll('#appearance-options [role="radio"]')];
const [system, light, dark] = controls;
const styles = [...document.querySelectorAll('#style-options [role="radio"]')];
const [suci, moye, zimo] = styles;
check(styles.map(button => button.dataset.style).join(',') === 'suci,moye,zimo',
  '主题排序应为素瓷、墨叶、紫墨');
function checkStyle(expected) {
  check(root.dataset.style === expected.dataset.style, '主题未更新');
  for (const button of styles) {
    check(button.getAttribute('aria-checked') === String(button === expected) &&
      button.tabIndex === (button === expected ? 0 : -1), '主题的选中状态和键盘焦点不符');
  }
}
const dialog = $('#settings-dialog');
const bg = element => getComputedStyle(element).backgroundColor;
const capture = (name, width = 1280, height = 840) =>
  window.webkit.messageHandlers.chatUXSnapshot.postMessage({name: name + '.png', width, height});
const key = (option, key) =>
  option.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true}));
function checkSelected(expected) {
  for (const option of controls) {
    check(option.getAttribute('aria-checked') === String(option === expected), '外观 aria-checked 与主题不符');
    check(option.tabIndex === (option === expected ? 0 : -1), '外观 Tab 顺序与主题不符');
  }
}
function checkSingleRow(options, label) {
  const boxes = options.map(option => option.getBoundingClientRect());
  const bounds = dialog.getBoundingClientRect();
  check(boxes.every((box, index) => box.top === boxes[0].top && box.height === 28 &&
    box.left >= bounds.left && box.right <= bounds.right && box.width > 0 &&
    box.top >= bounds.top && box.bottom <= bounds.bottom &&
    options[index].scrollWidth <= options[index].clientWidth + 1 &&
    (!index || box.left >= boxes[index - 1].right)), label + '选项组未完整显示在同一行');
}
function checkSettingsRows() {
  checkSingleRow(styles, '主题');
  checkSingleRow(controls, '外观');
}

await waitFor(() => workspaceState && $('.dsh-composer-input'), '页面未完成隔离 Runner 的渲染');
check(!root.hasAttribute('data-theme'), '默认外观应跟随系统');
function checkEmptyWelcome() {
  const welcome = $('#direct-welcome');
  const heading = welcome.querySelector('h2');
  const mark = heading.querySelector('.welcome-question');
  check(heading.textContent === '有什么需要一起推进的？' && mark?.textContent === '？', '欢迎标题或全角标点异常');
  const character = document.createRange();
  character.setStart(mark.previousSibling, 0);
  character.setEnd(mark.previousSibling, 1);
  const han = character.getBoundingClientRect(), end = mark.getBoundingClientRect();
  check(end.width > 0 && end.left >= han.left && Math.abs((end.top + end.bottom - han.top - han.bottom) / 2) < 5,
    '问号应与前一个字同排，保持垂直对齐');
  if (root.dataset.style === 'suci') {
    check(getComputedStyle(mark).fontFamily.includes('PingFang SC') &&
      parseFloat(getComputedStyle(mark).fontSize) > parseFloat(getComputedStyle(heading).fontSize),
      '素瓷标题需要独立校准问号的字形和大小');
  } else {
    check(getComputedStyle(mark).fontFamily === getComputedStyle(heading).fontFamily &&
      getComputedStyle(mark).fontSize === getComputedStyle(heading).fontSize, '问号调整影响其他主题');
  }
  check(welcome.firstElementChild === heading && !welcome.querySelector('svg,img,.brand-mark') &&
    [welcome, heading].every(node => getComputedStyle(node).backgroundImage === 'none' &&
      ['none','normal'].includes(getComputedStyle(node, '::before').content)), '新对话标题上方多出了图标');
  check(Math.abs(welcome.getBoundingClientRect().top - heading.getBoundingClientRect().top) < 1, '标题前保留了多余的图标空位');
}
checkEmptyWelcome();
check(document.title === 'OneSteep' && $('.brand-copy').textContent === 'OneSteep' &&
  $('.brand').getAttribute('aria-label') === 'OneSteep 任务中心', '窗口、侧栏和导航显示名称不一致');
$('#sidebar-settings').click();
await waitFor(() => dialog.open && $('#settings-tab-roles'), '未打开设置与配置');
checkSelected(system);
checkStyle(suci);
checkSettingsRows();

dark.click();
check(root.dataset.theme === 'dark', '点击深色没有设置 data-theme');
check(bg(document.body) === 'rgb(36, 36, 33)', '素瓷深色页面底色不符');
check(bg(dialog) === 'rgb(44, 43, 40)', '素瓷深色弹层底色不符');
checkSelected(dark);
await capture('suci-settings-dark');
light.click();
checkStyle(suci);
check(bg(document.body) === 'rgb(255, 254, 250)' && bg(dialog) === 'rgb(255, 255, 253)', '素瓷浅色与菜单未联动');
await capture('suci-settings-light');
dialog.close();
checkEmptyWelcome();
await capture('suci-empty-light');
$('#sidebar-settings').click();
await waitFor(() => dialog.open, '重开设置失败');
dark.click();
moye.click();
checkStyle(moye);
check(bg(document.body) === 'rgb(30, 30, 34)', '深色页面底色不符');
check(bg(dialog) === 'rgb(42, 41, 47)', '深色对话框没有使用弹层底色');
check(getComputedStyle(dialog, '::backdrop').backgroundColor === 'rgba(0, 0, 0, 0.55)', '深色遮罩不符');
checkSelected(dark);

zimo.focus();
key(zimo, 'Home');
checkStyle(suci);
key(suci, 'ArrowRight');
checkStyle(moye);
key(moye, 'ArrowRight');
checkStyle(zimo);
checkSelected(dark);
check(bg(document.body) === 'rgb(32, 31, 33)' && bg(dialog) === 'rgb(48, 46, 50)', '紫墨深色与菜单未联动');
check(document.activeElement === zimo, '主题键盘焦点没有跟随');
light.click();
check(bg(document.body) === 'rgb(255, 253, 249)', '紫墨浅色未生效');
checkStyle(zimo);
if (qaCases.includes('blocked-storage')) {
  check(dialog.open && $('.dsh-composer-input'), '存储异常影响设置或编辑器渲染');
  return [{case: 'blocked-storage', status: '通过', evidence: 'localStorage 访问抛异常，页面仍完成渲染和切换'}];
}

check(localStorage.getItem('steep-style') === 'zimo', '紫墨未持久化');
await capture('zimo-settings-light');
dialog.close();
checkEmptyWelcome();
await capture('zimo-empty-light');
$('#sidebar-settings').click();
await waitFor(() => dialog.open, '重开设置失败');
system.click();
for (const appearance of ['light','dark']) {
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({appearance});
  const color = appearance === 'light' ? 'rgb(255, 253, 249)' : 'rgb(32, 31, 33)';
  await waitFor(() => bg(document.body) === color, '跟随系统时画布未随明暗改变');
  checkStyle(zimo);
  checkSelected(system);
}
dark.click();
await capture('zimo-settings-narrow', 520, 680);
checkSettingsRows();
moye.click();
checkStyle(moye);
checkSelected(dark);
check(localStorage.getItem('steep-theme') === 'dark', '浏览器主题未持久化');
await capture('dark-settings-expanded');
dark.focus();
key(dark, 'ArrowLeft');
check(root.dataset.theme === 'light' && bg(document.body) === 'rgb(253, 253, 253)', '左键未切到浅色');
checkSelected(light);
check(document.activeElement === light, '左键未移动焦点');
await capture('light-settings-expanded');
key(light, 'ArrowLeft');
check(!root.hasAttribute('data-theme'), '跟随系统时仍有 data-theme');
check(bg(document.body) === (matchMedia('(prefers-color-scheme: dark)').matches
  ? 'rgb(30, 30, 34)' : 'rgb(253, 253, 253)'), '跟随系统背景色不匹配');
checkSelected(system);
key(system, 'ArrowRight');
check(root.dataset.theme === 'light' && document.activeElement === light, '右键未切换或移动焦点');
checkSelected(light);
key(light, 'ArrowRight');
check(root.dataset.theme === 'dark', '右键未切到深色');
checkSelected(dark);
dialog.close();

checkEmptyWelcome();
await capture('dark-chat-expanded');
const exampleThread = qaPaths.secondID;
await loadDirectThread('codex', exampleThread);
await waitFor(() => direct.view?.thread?.id === exampleThread && !$('#direct-scroll').hidden,
  '排版验收未打开隔离会话');
const draft = $('.dsh-composer-input');
const bubble = $('.dsh-user-bubble');
const text = '保留这条未发送的草稿。';
draft.value = text;
draft.dispatchEvent(new Event('input', {bubbles:true}));
const previous = direct.view;
const compound = directTurn({
  text: '附带目录的测试消息', paths: [{path: qaPaths.cwd, name: '验收目录', kind: 'dir'}],
  supplements: ['本轮补充测试'], reply: '测试答复',
}, previous);
const taskChat = document.createElement('div');
taskChat.className = 'chat-thread';
taskChat.append(userBubble({account: 'app', text_plain: '任务中心测试消息'}, []));
$('#direct-turns').append(compound, taskChat);
const attachedBubble = compound.querySelector('.dsh-user-row .dsh-user-bubble');
const supplement = compound.querySelector('.direct-supplement-row');
const taskBubble = taskChat.querySelector('.chat-user');
function checkRightBubble(element, row, label) {
  const bounds = row.getBoundingClientRect();
  const box = element.getBoundingClientRect();
  const style = getComputedStyle(element);
  check(box.width > 0 && box.left >= bounds.left + 8 && Math.abs(box.right - bounds.right) <= 1,
    label + '没有实际右对齐于消息行');
  check(style.borderLeftWidth === '0px' && style.backgroundColor !== 'rgba(0, 0, 0, 0)' &&
    ['none', 'normal'].includes(getComputedStyle(element, '::before').content),
    label + '没有使用实底气泡，或仍带有左侧引文样式');
}
const layouts = [[zimo, '708px', '紫墨'], [suci, '678px', '素瓷'], [moye, '760px', '墨叶']];
for (const [option, columnWidth, label] of layouts) {
  $(option === zimo ? '#sidebar-status' : '#sidebar-settings').click();
  await waitFor(() => dialog.open, '未能从设置入口切换' + label);
  option.click();
  checkStyle(option);
  checkSelected(dark);
  dialog.close();
  check(direct.view === previous && draft === $('.dsh-composer-input') && draft.value === text &&
    bubble === $('.dsh-user-bubble'), '风格切换替换了原会话、消息节点、编辑器或草稿');
  checkRightBubble(bubble, bubble.parentElement, label + '普通提问');
  checkRightBubble(attachedBubble, attachedBubble.parentElement, label + '附带目录的消息');
  checkRightBubble(supplement.querySelector('.dsh-user-bubble'), supplement, label + '本轮补充');
  checkRightBubble(taskBubble, taskChat, label + '任务消息');
  const copy = bubble.parentElement.querySelector('.user-message-copy');
  const copyBox = copy.getBoundingClientRect();
  const bubbleBox = bubble.getBoundingClientRect();
  check(copyBox.width > 0 && copyBox.right <= bubbleBox.left &&
    Math.abs((copyBox.top + copyBox.bottom) - (bubbleBox.top + bubbleBox.bottom)) <= 1,
    label + '纯文字消息复制按钮未与气泡同行');
  check(getComputedStyle(draft.closest('.dsh-composer-card')).maxWidth === columnWidth, label + '输入区宽度不符');
  await capture(option.dataset.style + '-chat-dark');
}
compound.remove();
taskChat.remove();
const oldTitle = $('.direct-heading h1').textContent;
$('.direct-heading h1').textContent = '很长的对话标题'.repeat(30);
const workspaceTag = $('.dsh-workspace-tag .dsh-truncate');
check(workspaceTag.clientWidth >= workspaceTag.scrollWidth && workspaceTag.clientWidth > 0, '长标题挤压工作区名称');
$('.direct-heading h1').textContent = oldTitle;
const wide = markdown('| ' + new Array(15).fill('一列很长的表头').join(' | ') +
  ' |\n|' + new Array(15).fill('---:').join('|') + '|\n|' + new Array(15).fill('100').join('|') + '|', true);
const panel = $('#direct-scroll');
$('.direct-reply').append(wide);
const wrapper = wide.querySelector('.prose-table');
check(wrapper.scrollWidth > wrapper.clientWidth && panel.scrollWidth <= panel.clientWidth + 1, '宽表格带动整段对话横向滚动');
check(getComputedStyle(wide.querySelector('td')).textAlign === 'right', '未保留 Markdown 数值列对齐');
wide.remove();
const replyFixture = document.createElement('article');
replyFixture.className = 'direct-agent';
replyFixture.style.maxWidth = '620px';
const renderReplyFixture = (complete) => {
  const heading = '### 如果你确实想汉化客户端界面';
  const lead = '参考正文。';
  const link = '[Markdown 渲染](</workspace/项目资料/Agent-Automation-App/ui/app.js:1188>) · ';
  const styleLink = '[对话样式](</workspace/项目资料/Agent-Automation-App/ui/style.css:938>';
  const docLink = '[参考文档](</workspace/项目资料/README.md:5>)';
  const pending = lead + ' ' + (complete ? link + styleLink + ') · ' + docLink : styleLink);
  replyFixture.replaceChildren(markdown([
    heading,
    '- 建议先在 IDE 中检查语言设置。',
    '- 正文和列表字号保持一致。',
    pending,
  ].join('\n'), true, '/workspace', {streaming: !complete}));
};
const feed = $('#direct-turns');
feed.append(replyFixture);
renderReplyFixture(false);
$('#direct-scroll').scrollTop = $('#direct-scroll').scrollHeight;
check(replyFixture.getBoundingClientRect().height > 0, '排版样本没有显示');
const headingSize = parseFloat(getComputedStyle(replyFixture.querySelector('h5')).fontSize);
const bodySize = parseFloat(getComputedStyle(replyFixture.querySelector('li')).fontSize);
check(headingSize >= bodySize, '三级 Markdown 标题小于正文');
check(!replyFixture.textContent.includes('/workspace/') && !replyFixture.querySelector('.dsh-file-ref'),
  '流式链接提前暴露路径或变成可点链接');
await capture('dark-reply-streaming');
renderReplyFixture(true);
const fileRefs = [...replyFixture.querySelectorAll('.dsh-file-ref')];
check(fileRefs.map(ref => ref.dataset.fileLineStart).join(',') === '1188,938,5', '完整链接丢失行号');
check(fileRefs[0].querySelector('.dsh-file-badge') && fileRefs[1].querySelector('.icon'), '同一行须使用两种图标');
const paragraph = fileRefs[0].parentElement;
const range = document.createRange();
// 用同一行的中文取样，避免比较拉丁字形与中文字体回退的边界。
const textTop = node => {
  const offset = node.textContent.search(/[\u4e00-\u9fff]/);
  range.setStart(node, offset);
  range.setEnd(node, offset + 2);
  return range.getBoundingClientRect().top;
};
const proseTop = textTop(paragraph.firstChild);
const fileLabelTops = fileRefs.map(ref => textTop(ref.querySelector('.dsh-file-name').firstChild));
check(fileLabelTops.every(top => Math.abs(top - proseTop) <= 0.5),
  `文件链接文字和正文不齐：正文 ${proseTop} px，链接 ${fileLabelTops.join(', ')} px`);
await capture('dark-reply-complete');
root.dataset.theme = 'light';
await capture('light-reply-complete');
root.dataset.theme = 'dark';
replyFixture.remove();

// 同一段消息混排网页、文件和普通代码。原文、路径、点击目标不随主题切换。
const url = 'https://demo.feishu.cn/wiki/AbC123';
const references = directTurn({
  text: '帮我对照 ' + url + '（已更新）和附件，看看哪些字段需要调整。',
  paths: [{path: 'docs/库存同步接口说明.docx', name: '库存同步接口说明.docx', kind: 'file'}],
  reply: '按[最新字段说明](' + url + ')，`stock` 只传可售库存，冻结数量需要单独传。\n\n' +
    '字段对照见[库存字段映射.xlsx](docs/库存字段映射.xlsx)，两处变更都已记入[12 月更新清单.md](docs/清单.md)。',
}, previous);
feed.append(references);
const webRefs = [...references.querySelectorAll('.dsh-ext-link')];
const chips = [...references.querySelectorAll('.dsh-file-ref')];
const attachment = references.querySelector('.dsh-user-paths .dsh-context-name');
const taskRefs = userBubble({account: 'app', text_plain: url}, [
  {id: 'fixture', kind: 'file', title: '核对表.xlsx', local_path: 'docs/核对表.xlsx'},
]);
check(webRefs.length === 2 && webRefs.every(a => a.href === url && a.target === '_blank') &&
  webRefs[0].textContent === url && webRefs[0].nextSibling.textContent.startsWith('（已更新）') &&
  webRefs[1].textContent === '最新字段说明', '用户和回复的外链原文或目标错误');
check(chips.length === 2 && chips[0].dataset.filePath === 'docs/库存字段映射.xlsx' &&
  chips[1].dataset.filePath === 'docs/清单.md' && attachment, '附件或本地文件目标丢失');
for (const theme of ['light', 'dark']) {
  root.dataset.theme = theme;
  root.dataset.style = 'suci';
  const isLight = theme === 'light';
  const blue = isLight ? 'rgb(9, 100, 208)' : 'rgb(134, 189, 249)';
  const plainFile = chip => getComputedStyle(chip).color === blue &&
    getComputedStyle(chip).borderTopWidth === '0px' && bg(chip) === 'rgba(0, 0, 0, 0)' &&
    getComputedStyle(chip).textDecorationLine === 'none';
  check(webRefs.every(a => getComputedStyle(a).color === blue && getComputedStyle(a).textDecorationLine === 'underline' &&
    getComputedStyle(a).textDecorationColor === blue && getComputedStyle(a, '::after').color === blue),
    '素瓷的外链、下划线和箭头应使用相同蓝色');
  await waitFor(() => [...chips, attachment].every(chip => plainFile(chip) &&
    getComputedStyle(chip.querySelector('.icon')).color === blue), '素瓷文件应为蓝色图标和文字，无边框或底色');
  const sameInk = node => getComputedStyle(node).color === getComputedStyle(webRefs[1]).color &&
    getComputedStyle(node).fontWeight === getComputedStyle(webRefs[1]).fontWeight;
  check(chips.every(chip => sameInk(chip.querySelector('.dsh-file-name'))) && sameInk(attachment) &&
    sameInk(webRefs[0]), '素瓷网页、文件名、附件的实际颜色和字重不一致');
  check(bg(references.querySelector('code')) !== bg(chips[0]) &&
    chips.every(chip => Math.abs(textTop(chip.querySelector('.dsh-file-name').firstChild) -
      textTop(chips[0].parentElement.firstChild)) <= 0.5), '文件与代码未区分，或行内文件和正文基线不齐');
  panel.scrollTop = panel.scrollHeight;
  await capture('suci-links-' + theme);
  const hoverBlue = isLight ? 'rgb(6, 78, 166)' : 'rgb(180, 216, 255)';
  for (const target of [webRefs[1], chips[0]]) {
    const rect = target.getBoundingClientRect();
    await window.webkit.messageHandlers.chatUXSnapshot.postMessage({
      mouse: 'move', x: rect.left + rect.width / 2, y: rect.top + rect.height / 2,
    });
    await waitFor(() => target.matches(':hover') && getComputedStyle(target).color === hoverBlue,
      '素瓷网页和文件悬停颜色不一致');
  }
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({mouse: 'move', x: 8, y: 8});
  await waitFor(() => chips.every(plainFile), '文件悬停结束后未恢复原色');
  feed.append(taskRefs);
  await waitFor(() => getComputedStyle(taskRefs.querySelector('a')).color === blue &&
    plainFile(taskRefs.querySelector('.chat-files button')), '任务消息中的网页与文件样式不一致');
  taskRefs.remove();
  const sampleTable = markdown([
    '| 文档 | 调整内容 | 依据 |', '|---|---|---|',
    '| [9. 订单履约触发与库存预占链路.md](docs/订单.md) | 核对订单触发时点、分仓规则与库存占用，补充取消订单后的释放条件。 | `ab123456` / `cd987654` / `ef654321` |',
    '| [10. 运输计划与排柜履约链路.md](docs/运输.md) | 补充运输计划、排柜和交接节点的异常处理。 | `ab456789` / `cd234567` |',
  ].join('\n'), true);
  references.querySelector('.direct-reply').append(sampleTable);
  panel.scrollTop = panel.scrollHeight;
  await capture('suci-table-files-' + theme);
  const cells = [...sampleTable.querySelectorAll('td .dsh-file-ref')];
  check(cells.length === 2 && cells.every(cell => {
    const label = cell.querySelector('.dsh-file-name');
    range.selectNodeContents(label);
    return plainFile(cell) && sameInk(label) && cell.querySelector('.icon').getBoundingClientRect().right <= range.getClientRects()[0].left &&
      new Set([...range.getClientRects()].map(rect => rect.top)).size <= 2;
  }), '常用窗口中文档列挤压文件名或图标与文字重叠');
  sampleTable.style.maxWidth = '310px';
  check([...sampleTable.querySelectorAll('td code')].every(code => code.getClientRects().length === 1) &&
    sampleTable.scrollWidth <= sampleTable.clientWidth + 1, '文件列不应挤断相邻的短版本号或撑开阅读区');
  sampleTable.remove();
  for (const other of ['moye', 'zimo']) {
    root.dataset.style = other;
    await waitFor(() => getComputedStyle(webRefs[0]).color === getComputedStyle(chips[0]).color &&
      getComputedStyle(chips[0]).borderTopWidth === '0px', other + ' 受到素瓷的文件样式影响');
  }
}
root.dataset.style = 'suci';
const longName = 'inventory-field-mapping-'.repeat(4) + '核对表.xlsx';
references.querySelector('.direct-reply').append(markdown('详见[' + longName + '](docs/details.xlsx)。', true));
await capture('suci-links-narrow', 520, 720);
const longLabel = references.querySelector('[data-file-path="docs/details.xlsx"] .dsh-file-name');
const longChip = longLabel.parentElement.getBoundingClientRect();
range.selectNodeContents(longLabel);
const lines = [...range.getClientRects()];
check(lines.length > 1 && lines.every(line => line.left >= longChip.left && line.right <= longChip.right + 1) &&
  panel.scrollWidth <= panel.clientWidth + 1, '窄窗中的长文件名被截断或撑开了阅读列');
range.selectNodeContents(longLabel.parentElement.nextSibling);
check(Math.abs(range.getBoundingClientRect().top - lines.at(-1).top) <= 1, '句号没有跟在文件名末行');
references.remove();
root.dataset.style = 'moye';

const resizer = $('#sidebar-resizer');
const sidebar = $('.sidebar');
key(resizer, 'Home');
await waitFor(() => Math.abs(sidebar.getBoundingClientRect().width - 190) <= 0.5, '未切到最窄展开宽度');
for (const option of styles) {
  $('#sidebar-settings').click();
  await waitFor(() => dialog.open, '无法打开设置以检查品牌名称');
  option.click();
  dialog.close();
  await document.fonts.ready;
  const wordmark = $('.brand-copy');
  const bounds = wordmark.getBoundingClientRect();
  const toggleBounds = $('#sidebar-toggle').getBoundingClientRect();
  const text = document.createRange();
  text.selectNodeContents(wordmark);
  const letters = text.getBoundingClientRect();
  check(letters.width > 0 && wordmark.scrollWidth <= wordmark.clientWidth + 1 &&
    letters.right <= bounds.right + 0.5 && bounds.right < toggleBounds.left,
    option.textContent.trim() + '主题的品牌名称与侧栏折叠按钮重叠或被裁切');
}
await capture('onesteep-sidebar-minimum', 980, 660);
resizer.dispatchEvent(new MouseEvent('dblclick', {bubbles:true}));
$('#sidebar-settings').click();
await waitFor(() => dialog.open, '无法恢复设置页');
moye.click();
dialog.close();
$('#sidebar-toggle').click();
await capture('dark-chat-collapsed', 980, 660);
check(getComputedStyle($('.brand-copy')).display === 'none' &&
  $('.brand .brand-mark').getBoundingClientRect().width > 0, '折叠后侧栏应保留标志');
const model = $('.dsh-model-trigger');
check(model && !model.disabled, '模型弹层入口不可用');
model.click();
await waitFor(() => $('.model-popover:not([hidden])'), '未打开模型弹层');
check(bg($('.model-popover')) === 'rgb(42, 41, 47)', '模型弹层底色不符');
const agentSegments = [...document.querySelectorAll('.model-popover .dsh-segment')];
check(agentSegments.length === 4 && agentSegments.every(segment => !segment.querySelector('.icon') &&
  segment.getBoundingClientRect().top === agentSegments[0].getBoundingClientRect().top),
  '标准宽度下 Agent 分段应为同一行且不带图标');
await capture('dark-model-collapsed', 980, 660);
closeComposerPopover();
$('#sidebar-settings').click();
await waitFor(() => dialog.open && $('#settings-tab-roles'), '窄窗未打开设置');
await capture('dark-settings-collapsed', 980, 660);
checkSettingsRows();
return [{case: 'appearance', status: '通过', evidence: '三主题、右侧消息气泡、明暗与系统信号、键盘、存储、草稿、工作区、宽表、流式链接、素瓷网页与文件同色和悬停、窄窗长文件名和 PNG'}];
