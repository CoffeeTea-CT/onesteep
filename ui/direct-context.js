"use strict";

function createDirectContextIndicator(onRefresh) {
  const host = document.createElement("span");
  host.className = "dsh-context-usage";
  host.hidden = true;
  host.setAttribute("role", typeof onRefresh === "function" ? "button" : "img");
  if (typeof onRefresh === "function") {
    host.tabIndex = 0;
    host.addEventListener("click", () => { void onRefresh(); });
  }
  const ring = document.createElement("span");
  ring.className = "dsh-context-usage__ring";
  const value = document.createElement("span");
  value.className = "dsh-context-usage__value";
  const tip = document.createElement("span");
  tip.className = "dsh-context-usage__tip";
  tip.setAttribute("role", "tooltip");
  const tipHead = document.createElement("span");
  tipHead.className = "dsh-context-usage__tip-head";
  const tipTitle = document.createElement("span");
  tipTitle.className = "dsh-context-usage__tip-title";
  const tipPct = document.createElement("strong");
  tipPct.className = "dsh-context-usage__tip-pct";
  const tipDetail = document.createElement("span");
  tipDetail.className = "dsh-context-usage__tip-detail";
  tipHead.append(tipTitle, tipPct);
  tip.append(tipHead, tipDetail);
  tip.hidden = true;
  for (const item of [ring, value]) item.setAttribute("aria-hidden", "true");
  host.append(ring, value, tip);
  const numbers = new Intl.NumberFormat("zh-CN");
  let currentLabel = "";
  let hovering = false;
  let focused = false;
  let dismissed = false;

  function placeTip() {
    tip.style.removeProperty?.("--tip-shift");
    if (typeof tip.getBoundingClientRect !== "function" || !Number.isFinite(window.innerWidth)) return;
    const box = tip.getBoundingClientRect();
    const margin = 12;
    let shift = 0;
    if (box.left < margin) shift = Math.ceil(margin - box.left);
    else if (box.right > window.innerWidth - margin) shift = Math.floor((window.innerWidth - margin) - box.right);
    if (shift) tip.style.setProperty("--tip-shift", `${shift}px`);
  }

  function syncTip() {
    const hasTip = !host.hidden && Boolean(tipDetail.textContent);
    const show = hasTip && !dismissed && (hovering || focused);
    tip.hidden = !hasTip;
    host.dataset.tipDismissed = dismissed ? "true" : "false";
    host.dataset.tipOpen = show ? "true" : "false";
    if (show) placeTip();
  }

  host.addEventListener("mouseenter", () => {
    hovering = true;
    dismissed = false;
    host.removeAttribute?.("title");
    syncTip();
  });
  host.addEventListener("mouseleave", () => {
    hovering = false;
    dismissed = false;
    if (currentLabel) host.title = currentLabel;
    syncTip();
  });
  host.addEventListener("focus", () => { focused = true; dismissed = false; syncTip(); });
  host.addEventListener("blur", () => { focused = false; dismissed = false; syncTip(); });
  host.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && (hovering || focused)) {
      dismissed = true;
      syncTip();
      return;
    }
    if (typeof onRefresh === "function" && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      void onRefresh();
    }
  });

  function sync(usage, hasReply) {
    const used = usage?.used_tokens;
    const limit = usage?.limit_tokens;
    const percent = usage?.percent;
    const valid = Number.isSafeInteger(used) && used >= 0 && Number.isSafeInteger(limit) && limit > 0 &&
      Number.isInteger(percent) && percent >= 0 && percent <= 100;
    const partial = usage?.source === "last_input" && limit === null && percent === null &&
      Number.isSafeInteger(used) && used >= 0;
    const heading = usage?.source === "claude_client_budget" ? "Claude 客户端预算" : "上下文用量";
    const label = valid ? usage.source === "claude_client_budget" ?
      `Claude 客户端预算已用 ${percent}% · ${numbers.format(used)} / ${numbers.format(limit)} tokens` :
      `上下文已用 ${percent}% · ${numbers.format(used)} / ${numbers.format(limit)} tokens` :
      partial ? `最近一次模型请求输入 ${numbers.format(used)} tokens，窗口容量未提供` : "上下文占比暂不可用";
    currentLabel = label;
    host.hidden = !hasReply || !valid;
    if (!hovering) host.title = label;
    host.setAttribute("aria-label", label);
    tipTitle.textContent = valid ? heading : "";
    tipPct.textContent = valid ? `${percent}%` : "";
    tipDetail.textContent = valid ? `${numbers.format(used)} / ${numbers.format(limit)} tokens` : "";
    host.dataset.state = !hasReply ? "unknown" : valid ? (percent >= 70 ? "near" : "known") : partial ? "partial" : "unknown";
    host.style.setProperty("--context-used", `${valid ? percent : 0}%`);
    value.hidden = host.dataset.state !== "near";
    value.textContent = value.hidden ? "" : `${percent}%`;
    syncTip();
  }

  return {host, sync};
}
