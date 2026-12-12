// 从真实页面正常按钮触发操作。仅两次帧回调完成后的读数计入用户可见指标。
const $ = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const check = (value, detail) => { if (!value) throw Error(detail); return value; };
const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
const initial = await window.qaInitialList;
const report = {startup:initial.ms, startupDOM:initial.dom, startupRows:initial.count};

function endpoint(id) { return `/api/v2/direct/threads/codex/${id}`; }
function resources(path, since = 0) {
  return performance.getEntriesByType('resource').filter(entry => {
    const url = new URL(entry.name);
    return url.pathname === path && entry.startTime >= since;
  });
}
function metric(name, path, since) {
  const entry = resources(path, since).at(-1);
  check(entry, `${name} 缺少实际网络资源计量`);
  report[name] = entry.duration;
  report[`${name}Bytes`] = entry.decodedBodySize;
  return entry;
}
function visibleBox(node, scroller = $('#direct-scroll')) {
  if (!node?.getClientRects().length || !scroller || scroller.hidden) return false;
  const box = node.getBoundingClientRect(), viewport = scroller.getBoundingClientRect();
  return box.bottom > viewport.top && box.top < viewport.bottom && box.right > viewport.left && box.left < viewport.right;
}
async function ready(test, detail, max = 18000) {
  const deadline = performance.now() + max;
  while (performance.now() < deadline) {
    const outcome = test();
    if (outcome) return outcome;
    await frame();
  }
  throw Error(detail);
}
const capture = name => window.webkit.messageHandlers.chatUXSnapshot.postMessage({name:`${name}.png`, width:1280, height:840});

async function open(tag, id, text, apiRequired = true) {
  const button = check($(`.direct-session-more[data-library-key="codex/${id}"]`)?.closest('.direct-session-row')?.querySelector('.thread-row'),
    `${tag} 的真实侧栏条目缺失`);
  const start = performance.now();
  button.click();
  function latest() {
    if (direct.view?.thread?.id !== id) return null;
    const turns = all('#direct-turns .direct-reply');
    return turns.findLast(node => node.textContent.includes(text));
  }
  function readable() {
    const node = latest();
    if (!visibleBox(node)) return false;
    const box = node.getBoundingClientRect(), viewport = $('#direct-scroll').getBoundingClientRect();
    return box.top >= viewport.top - 2 && box.bottom <= viewport.bottom + 2;
  }
  function stable(max) {
    let consecutive = 0;
    return ready(() => {
      consecutive = readable() ? consecutive + 1 : 0;
      return consecutive >= 3;
    }, `${tag} 的最新答复未在连续画面中完整可见`, max);
  }
  await ready(latest, `${tag} 缺少最新正文 DOM`);
  report[`${tag}DOM`] = performance.now() - start;
  const automatic = await stable(500).then(() => true, () => false);
  report[`${tag}AutoRead`] = Number(automatic);
  report[`${tag}AutoMs`] = automatic ? performance.now() - start : null;
  if (!automatic) {
    // 额外记录一条真实的用户恢复路径。固定观察窗与后续操作单列，避免误称为自动可读。
    const recovery = await ready(() => $('#direct-latest:not([hidden])'), `${tag} 最新离屏且没有回到最新入口`);
    const clicked = performance.now();
    recovery.click();
    await stable(2000);
    report[`${tag}RecoveryMs`] = performance.now() - clicked;
  } else report[`${tag}RecoveryMs`] = null;
  report[tag] = performance.now() - start;
  if (!resources(endpoint(id), start).length && !apiRequired) {
    // 已读会话可即时展示。后台刷新可能晚于界面，独立等待该轮请求完成才测 HTTP。
    await ready(() => resources(endpoint(id), start).length, `${tag} 无重复请求`, 1200).catch(() => {});
  }
  const fetched = resources(endpoint(id), start).length;
  const prefetched = !fetched && apiRequired && resources(endpoint(id)).length;
  report[`${tag}HTTPRequests`] = fetched;
  report[`${tag}HTTPPrefetched`] = Number(Boolean(prefetched));
  if (fetched || prefetched) metric(`${tag}HTTP`, endpoint(id), fetched ? start : 0);
  else {
    report[`${tag}HTTP`] = null;
    report[`${tag}HTTPBytes`] = null;
  }
}

check(initial.count >= 10, '首批会话缺少足够的真实摘要');
metric('startupListHTTP', '/api/v2/direct/threads', 0);
await open('regularOpen', qaPaths.firstID, '常规会话最新可见答复');
await open('slowOpen', qaPaths.secondID, '重型会话最新可见答复');
await open('regularReturn', qaPaths.firstID, '常规会话最新可见答复', false);
await open('slowReturn', qaPaths.secondID, '重型会话最新可见答复', false);

const outline = check($('#direct-head button[aria-label="按提问跳转"]'), '没有按提问跳转入口');
const oldStart = performance.now();
outline.click();
const old = await ready(() => all('.direct-outline-entry').find(node => node.title === '旧轮 · 图片与长文'), '目录没有旧图片轮次');
old.click();
const oldRow = await ready(() => all('#direct-turns .direct-turn').find(row =>
  $('.dsh-user-bubble', row)?.textContent === '旧轮 · 图片与长文' && visibleBox(row)), '旧轮没有绘制到视口');
const oldBody = check($('.direct-reply', oldRow), '缺少旧消息正文');
const images = all('img', oldRow);
check(images.length === 2 && oldBody.textContent.length >= 3000, '旧轮次未含足够的真实文本和图片');
await ready(() => images.every(image => image.complete && image.naturalWidth > 0 && visibleBox(image)) &&
  visibleBox(oldBody) && oldBody.textContent.includes('旧轮正文校验标记'), '旧轮图片和正文没有共同进入视口');
await frame();
await frame();
report.oldWithImages = performance.now() - oldStart;
report.oldTextCharacters = oldBody.textContent.length;
report.oldDecodedImages = images.length;
if (qaCases.includes('screenshot')) await capture('perf-old-images');
return [{case:'PERF',status:'通过',evidence:JSON.stringify(report)}];
