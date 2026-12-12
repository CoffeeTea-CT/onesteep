// Claude Code 的真实索引生成前仅在夹具等待一秒。验证较快来源可先交互，最终仍为全量正确排序。
const check = (value, detail) => { if (!value) throw Error(detail); return value; };
const frames = () => new Promise(resolve => requestAnimationFrame(resolve));
const pending = () => direct.threadRequest?.partial === true;
const ready = async (test, detail) => {
  const limit = performance.now() + 12000;
  while (performance.now() < limit) {
    const value = test();
    if (value) return value;
    await frames();
  }
  throw Error(detail);
};
const full = () => performance.getEntriesByType('resource').filter(entry =>
  new URL(entry.name).pathname === '/api/v2/direct/threads' && entry.decodedBodySize > 0);
const initial = await window.qaInitialList;
check(pending() && full().length === 0, '首批可点行来自全量结果，未使用慢索引进度摘要');
const opener = check(document.querySelector(`.direct-session-more[data-library-key="codex/${qaPaths.firstID}"]`)
  ?.closest('.direct-session-row')?.querySelector('.thread-row'), '进度结果缺少较快来源的会话');
check(!opener.disabled, '进度会话不可点击');
const clicked = performance.now();
opener.click();
const getAnswer = () => [...document.querySelectorAll('#direct-turns .direct-reply')]
  .find(node => node.textContent.includes('常规会话最新可见答复'));
await ready(() => {
  if (direct.view?.thread?.id !== qaPaths.firstID) return false;
  const box = getAnswer()?.getBoundingClientRect();
  const visible = document.querySelector('#direct-scroll').getBoundingClientRect();
  return box && box.top >= visible.top && box.bottom <= visible.bottom;
}, '较快来源的会话未实际进入最新可读正文');
const readable = performance.now();
check(pending() && full().length === 0, '全量响应已经返回，无法证明进度上的点击先完成');
if (qaCases.includes('screenshot')) {
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:'perf-slow-index-clicked.png', width:1280, height:840});
}
await ready(() => !direct.threadRequest && direct.threads[0]?.id === qaPaths.slowAgentID && full().length,
  '慢来源最终刷新未保留真实全量会话');
const completed = performance.now();
const observed = direct.threads.map(item => `${item.agent}/${item.id}`);
const independent = await request('/v2/direct/threads?workspace=all&limit=60');
check(observed.length === 60 && new Set(observed).size === 60 &&
  JSON.stringify(observed) === JSON.stringify(independent.map(item => `${item.agent}/${item.id}`)),
  '最终会话顺序、身份或条目数与独立真实全量请求不一致');
check(direct.view.thread.id === qaPaths.firstID, '全量会话回包改变了已打开的对话');
if (qaCases.includes('screenshot')) {
  await window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:'perf-slow-index-complete.png', width:1280, height:840});
}
return [{case:'PERF',status:'通过',evidence:JSON.stringify({firstListMs:initial.ms, firstListCount:initial.count,
  clickToReadableMs:readable-clicked, readableMs:readable, completeMs:completed, finalCount:observed.length})}];
