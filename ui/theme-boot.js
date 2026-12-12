// 在载入样式前恢复明暗与风格，避免重开时先闪过默认主题。
(() => {
  const root = document.documentElement;
  const native = window.webkit?.messageHandlers?.steepAppearance;
  function read(key) {
    try { return localStorage.getItem(key); } catch { return null; }
  }
  const theme = native ? window.__steepNativeTheme : read("steep-theme");
  const style = native ? window.__steepNativeStyle : read("steep-style");
  root.dataset.style = ["suci", "moye", "zimo"].includes(style) ? style : "suci";
  const explicit = theme === "light" || theme === "dark";
  if (explicit) root.dataset.theme = theme;
  else delete root.dataset.theme;
  document.querySelector('meta[name="color-scheme"]').content = explicit ? theme : "light dark";

  // 系统信号独立保存，CSS 只在没有明确明暗偏好时使用它。
  const system = window.matchMedia?.("(prefers-color-scheme: dark)");
  if (system) {
    const update = () => { root.dataset.systemTheme = system.matches ? "dark" : "light"; };
    update();
    system.addEventListener("change", update);
  }
})();
