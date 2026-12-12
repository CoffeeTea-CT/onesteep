// 生产输入舱、HTTP、真实 app-server 和隔离的回环模型。没有真实账号。
const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const visible = node => Boolean(node?.getClientRects().length && !node.closest('[hidden]'));
const expect = (value, error) => { if (!value) throw Error(error); };
const wait = async (test, error) => {
  for (let i = 0; i < 400; i++) {
    if (await test()) return;
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw Error(error + ' ' + ($('#direct-composer .error')?.innerText || direct.view?.turns?.at(-1)?.error || ''));
};
const screenshot = (name, width=1280, height=840) =>
  window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:name+'.png', width, height});
const click = selector => {
  const control = $(selector);
  expect(visible(control) && !control.disabled, '控件不可用 '+selector);
  control.click();
};
const input = () => $('.dsh-composer-input');
const type = text => {
  input().focus();
  input().value = text;
  input().setSelectionRange(text.length, text.length);
  input().dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText'}));
};
const press = key => input().dispatchEvent(new KeyboardEvent('keydown', {key,bubbles:true,cancelable:true}));
const command = text => {type(text);press('Enter');};
const state = () => request('/v2/qa/persistent');
const enabled = () => $('.dsh-persistent-trigger')?.getAttribute('aria-pressed') === 'true';
const checkPanel = selector => {
  const panel = $(selector);
  const box = panel.getBoundingClientRect();
  expect(visible(panel) && box.left >= 0 && box.right <= innerWidth + 1 && box.top >= 0 &&
    box.bottom < innerHeight && panel.scrollWidth <= panel.clientWidth+1, '面板越界 '+selector);
};
const summary = [];
try {
  await wait(() => direct.view?.workspace && input() && direct.view.selection.model === qaPaths.model, '未取得模型');
  await wait(() => visible($('.dsh-persistent-trigger')), '目录缺项后没有自动恢复');
  expect((await state()).refreshes===1, '未合并缺项查询');
  expect(!enabled() && visible($('.dsh-persistent-trigger')), '首次进入时模式应关闭');
  expect($('.dsh-fast-trigger').getAttribute('aria-pressed')==='true', '首次加载未沿用本机快速模式');
  click('.dsh-persistent-trigger');
  click('.dsh-model-trigger');
  for (const label of ['Claude Code', 'Antigravity', 'DSH']) {
    all('.dsh-segment').find(node => node.textContent === label).click();
    expect(!$('.dsh-persistent-trigger') && !$('.dsh-persistent-settings') &&
      !direct.view.selection.persistent && !$('.effort-popover').textContent.includes('持续'), label+' 误显示持续开关');
    press('Escape');
    type('/p');
    expect(!visible($('#direct-persistent-option')), label+' 误显示持续命令');
    type('');
    click('.dsh-model-trigger');
  }
  all('.dsh-segment').find(node => node.textContent==='Codex').click();
  press('Escape');
  expect(visible($('.dsh-persistent-trigger')) && !enabled(), '跨 Agent 后自动开启持续');
  expect($('.dsh-fast-trigger').getAttribute('aria-pressed')==='true', '切回 Codex 改写了快速模式');
  summary.push({case:'仅限 Codex',status:'通过',evidence:'依次切换 Claude Code、Antigravity 和 DSH，无持续图标、开关和命令'});
  click('.dsh-permission-trigger');
  all('.dsh-permission-option').find(b=>b.textContent.includes('仅可查看')).click();
  click('.dsh-effort-trigger');
  checkPanel('.effort-popover');
  await screenshot('01-effort');
  all('.effort-popover .dsh-option').find(b=>b.textContent==='High').click();
  click('.dsh-persistent-trigger');
  expect(enabled() && $('.dsh-effort-trigger').textContent==='持续', '未显示持续');
  click('.dsh-effort-trigger');
  expect(!$('.effort-popover .dsh-option') && $('.dsh-persistent-hint').textContent.includes('High'), '持续档位仍可选');
  await screenshot('02-on');
  click('.dsh-persistent-settings .dsh-switch');
  expect(!enabled() && $('.dsh-effort-trigger').textContent==='High', '关闭没有恢复 High');
  press('Escape');
  click('.dsh-persistent-trigger');
  click('.dsh-model-trigger');
  click('.dsh-model-list button[title="ordinary-only"]');
  expect(!visible($('.dsh-persistent-trigger')) && !direct.view.selection.persistent, '切模型仍保留持续');
  command('/persistent 不能发出');
  expect(input().value.includes('不能发出') && (await state()).calls.length===0, '不支持的命令被发送或丢失');
  type('');
  click('.dsh-model-trigger');
  click('.dsh-model-list button[title="'+qaPaths.model+'"]');
  type('/p');
  await wait(()=>visible($('#direct-persistent-option')), '斜杠列表没有持续模式');
  await screenshot('03-command');
  press('Enter');
  expect(!input().value && enabled() && !(await state()).calls.length, '选择命令产生了消息');
  command('/persistent off');
  expect(!enabled() && !input().value && !(await state()).calls.length, '关闭命令产生了消息');
  command('/持续');
  expect(enabled() && !input().value && !(await state()).calls.length, '中文开关异常');
  click('.dsh-persistent-trigger');
  summary.push({case:'开关和命令',status:'通过',evidence:'启动默认关闭、同档还原、跨模型退出、空命令不发送'});
  command('/goal 首轮测试');
  await wait(async()=>direct.view.thread?.id && (await state()).wire.length===1, '未能通过 /goal 启动首轮');
  let first=await state(), id=direct.view.thread.id;
  expect(first.calls.length===1 && first.calls[0].path.endsWith('/send') &&
    first.calls[0].body.fast_mode===true &&
    first.calls[0].body.effort==='persistent' && first.calls[0].body.text==='首轮测试' &&
    first.calls[0].body.permission_mode==='read_only', '原生首发参数不匹配');
  click('.dsh-persistent-trigger');
  expect($('.dsh-persistent-trigger').classList.contains('dsh-pending-change'), '缺少下次发送提示');
  command('保留普通档位的排队消息');
  expect(direct.view.pending.length===1 && !direct.view.pending[0].selection.persistent, '普通队列快照失效');
  click('.dsh-persistent-trigger');
  await screenshot('04-queue');
  await request('/v2/qa/release',{body:{}});
  await wait(async()=>!direct.view.run && !direct.view.busy && (await state()).wire.length===2, '队列未按原线程发送');
  const second=await state();
  expect(second.calls.length===2 && second.calls[1].body.effort==='ultra' &&
    second.calls[1].body.thread_id===id && second.calls[1].body.permission_mode==='read_only' &&
    second.calls[1].body.queued_request_id && !second.tasks, '队列受之后的模式变更影响');
  await wait(()=>all('.dsh-model-badge').some(node=>node.textContent.includes('持续')), '历史记录中未显示持续');
  summary.push({case:'持续和普通续聊',status:'通过',evidence:'真实 app-server 收到同一线程，先持续后普通，未额外创建目标或任务'});
  command('/persistent 测试停止');
  await wait(async()=>direct.view.run && (await state()).waiting, '未收到下一次持续请求');
  command('/persistent 再做一次核对');
  expect($('.followup-persistent')?.textContent==='持续', '持续队列缺少标识');
  click('.dsh-send-btn');
  await wait(()=>!direct.view.run && direct.view.turns.at(-1)?.cancelled,'未停止原生持续轮');
  expect(direct.view.pending.length===1 && direct.view.queuePaused && (await state()).calls.length===3, '停止后自动重发或丢失');
  click('#sidebar-toggle');
  document.documentElement.dataset.theme='dark';
  await screenshot('05-narrow',520,780);
  click('.dsh-effort-trigger');
  checkPanel('.effort-popover');
  await screenshot('06-narrow-menu',520,780);
  expect($('.dsh-persistent-settings .dsh-switch').getAttribute('aria-checked')==='true','持续状态未保留');
  press('Escape');
  click('.dsh-persistent-trigger');
  click('.dsh-effort-trigger');
  checkPanel('.effort-popover');
  await screenshot('07-narrow-normal',520,780);
  press('Escape');
  click('.direct-followup-row .followup-control:last-child');
  await wait(async()=>!direct.view.run && !direct.view.busy && (await state()).wire.length===4, '手动续发失败');
  const done=await state();
  expect(done.calls[3].body.effort==='persistent' && done.calls[3].body.thread_id===id &&
    done.calls[3].body.text==='再做一次核对' && done.calls.length===4 && !done.tasks, '持续排队参数异常');
  summary.push({case:'停止与重发',status:'通过',evidence:'停止后队列保留，主动续发沿用入队时的持续模式和原线程'});
  click('#sidebar-toggle');
  await screenshot('08-history',1280,840);
  click('#new-direct');
  await wait(()=>!direct.view.thread && visible($('.dsh-persistent-trigger')), '新对话未就绪');
  expect(!enabled(), '新对话继承了持续模式');
  type('持续模式未发草稿');
  click('.dsh-persistent-trigger');
  const draftRow = () => all('.direct-draft-row').find(node=>node.textContent.includes('持续模式未发草稿'));
  await direct.view.draftWrite;
  await wait(draftRow, '侧栏没有列出草稿');
  click('#new-direct');
  expect(!enabled() && !input().value, '新对话带入了其他草稿');
  $('#direct-drafts').open = true;
  draftRow().click();
  await wait(()=>input().value==='持续模式未发草稿' && enabled(), '持续模式未随草稿恢复');
  expect((await state()).calls.length===4, '打开未发草稿导致自动发送');
  summary.push({case:'恢复草稿',status:'通过',evidence:'新对话默认关闭，恢复 IndexedDB 草稿时恢复持续选择且不发送'});
} catch (error) {
  summary.push({case:'持续模式',status:'失败',evidence:error.message+' '+error.stack});
  await screenshot('failure').catch(()=>{});
}
return summary;
