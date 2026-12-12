// 导航开始后立即观察首批会话，避免 didFinish 回调晚于列表首次绘制。
(() => {
  const painted = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  window.qaInitialList = new Promise(resolve => {
    const observer = new MutationObserver(() => {
      const rows = [...document.querySelectorAll('#thread-list .thread-row')];
      const first = rows.find(row => !row.disabled && row.getClientRects().length);
      if (!first) return;
      observer.disconnect();
      const dom = performance.now();
      void painted().then(() => resolve({dom, ms:performance.now(), count:rows.length}));
    });
    observer.observe(document, {subtree:true, childList:true});
  });
})();
