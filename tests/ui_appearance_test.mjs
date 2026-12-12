import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";

const boot = readFileSync(new URL("../ui/theme-boot.js", import.meta.url), "utf8");
const app = readFileSync(new URL("../ui/app.js", import.meta.url), "utf8");
const markup = readFileSync(new URL("../ui/index.html", import.meta.url), "utf8");
const styleValues = ["suci", "moye", "zimo"];

function screen({values = {}, native, blocked = [], dark = false} = {}) {
  const dataset = {};
  const meta = {};
  const messages = [];
  const reads = [];
  const writes = [];
  const storage = {
    getItem(key) { reads.push(key); if (blocked.includes(key)) throw Error("blocked"); return values[key]; },
    setItem(key, value) { if (blocked.includes(key)) throw Error("blocked"); writes.push([key, value]); values[key] = value; },
  };
  const media = {matches:dark, addEventListener: (type, handler) => { if (type === "change") media.update = handler; }};
  const window = {matchMedia: () => media};
  if (native) {
    window.__steepNativeTheme = native.theme;
    window.__steepNativeStyle = native.style;
    window.webkit = {messageHandlers: {steepAppearance: {postMessage(payload) { messages.push({...payload}); }}}};
  }
  function controls(key, options) {
    return {options:options.map(value => ({
      dataset:{[key]:value}, setAttribute(name, val) { this[name] = val; },
      addEventListener(event, cb) { this[event] = cb; }, focus() { this.focused = true; },
    })), querySelectorAll() { return this.options; }, addEventListener(type, cb) { this[type] = cb; }};
  }
  const nodes = {
    "style-options":controls("style", styleValues),
    "appearance-options":controls("appearance", ["system","light","dark"]),
    "direct-scroll":{getBoundingClientRect() { return {top:0}; }},
  };
  const context = {document:{documentElement:{dataset},querySelector:()=>meta}, window,localStorage:storage,
    byId:id=>nodes[id],direct:{active:false,followBottom:false}};
  runInNewContext(boot, context);
  assert.equal(meta.content, dataset.theme ?? "light dark");
  const binding = app.slice(app.indexOf("function bindAppearance()"), app.indexOf("async function start()"));
  runInNewContext(binding + "\nbindAppearance();", context);
  return {dataset,meta,messages,media,reads,writes,style:nodes["style-options"],appearance:nodes["appearance-options"]};
}

function selected(group, index) {
  assert.deepEqual(group.options.map(b => [b["aria-checked"], b.tabIndex]),
    group.options.map((_, i) => [String(i === index), i === index ? 0 : -1]));
}

test("浏览器兼容旧明暗偏好，默认素瓷，独立读写两项", () => {
  for (const theme of ["light", "dark", "system", "unexpected", null]) {
    const values = {"steep-theme":theme};
    const view = screen({values});
    assert.equal(view.dataset.style, "suci");
    selected(view.style, 0);
    assert.equal(view.dataset.theme, ["light","dark"].includes(theme) ? theme : undefined);
    assert.deepEqual(view.reads, ["steep-theme","steep-style"]);
    assert.deepEqual(view.writes, []);
    view.style.options[2].click();
    assert.deepEqual(view.writes, [["steep-style","zimo"]]);
    assert.equal(values["steep-theme"],theme);
    const next = screen({values});
    selected(next.style, 2);
    next.appearance.options[2].click();
    assert.deepEqual(next.writes, [["steep-theme","dark"]]);
    assert.equal(next.dataset.style,"zimo");
  }
});

test("浏览器按原值恢复三套已保存主题及明暗偏好", () => {
  for (const [index, style] of styleValues.entries()) {
    for (const theme of ["system", "light", "dark"]) {
      const view = screen({values: {"steep-theme": theme, "steep-style": style}});
      assert.equal(view.dataset.style, style);
      assert.equal(view.dataset.theme, theme === "system" ? undefined : theme);
      selected(view.style, index);
      assert.deepEqual(view.writes, []);
    }
  }
});

test("原生明暗、风格和旧版本回退均优先于网页缓存", () => {
  for (const theme of ["system","light","dark"]) {
    for (const style of [...styleValues, "", undefined, "invalid"]) {
      const view = screen({values:{"steep-theme":"dark","steep-style":"zimo"},native:{theme,style}});
      assert.equal(view.dataset.theme, theme === "system" ? undefined : theme);
      const expected = styleValues.includes(style) ? style : "suci";
      assert.equal(view.dataset.style, expected);
      selected(view.style, styleValues.indexOf(expected));
      assert.deepEqual(view.reads,[]);
      view.style.options[2].click();
      view.appearance.options[0].click();
      view.style.options[0].click();
      assert.deepEqual(view.messages, [
        {theme, style: "zimo"}, {theme: "system", style: "zimo"}, {theme: "system", style: "suci"},
      ]);
      assert.deepEqual(view.writes,[]);
    }
  }
});

test("存储不可用或单项损坏时仍可单独选择风格与明暗", () => {
  const values = {"steep-theme":"dark","steep-style":"zimo"};
  assert.equal(screen({values,blocked:["steep-theme"]}).dataset.style,"zimo");
  assert.equal(screen({values,blocked:["steep-style"]}).dataset.theme,"dark");
  const view = screen({values,blocked:Object.keys(values)});
  assert.equal(view.dataset.style, "suci");
  assert.equal(view.dataset.theme,undefined);
  view.style.options[2].click();
  view.appearance.options[1].click();
  assert.equal(view.dataset.style,"zimo");
  assert.equal(view.dataset.theme,"light");
  assert.deepEqual(view.writes,[]);
  assert.equal(screen({values:{"steep-style":"unknown"}}).dataset.style, "suci");
});

test("两组方向键独立循环，Home 和 End 可用，跟随系统不改写存储", () => {
  const view = screen({dark:true});
  const {style,appearance,dataset,media} = view;
  selected(style,0); selected(appearance,0);
  const key = (group,index,key) => group.keydown({target:group.options[index],key,preventDefault(){}});
  key(style,0,"ArrowLeft");
  selected(style, 2); selected(appearance, 0);
  assert.equal(style.options[2].focused, true);
  assert.equal(dataset.systemTheme,"dark");
  media.matches=false; media.update();
  assert.equal(dataset.systemTheme,"light");
  assert.equal(dataset.theme,undefined);
  assert.equal(dataset.style,"zimo");
  assert.deepEqual(view.writes,[["steep-style","zimo"]]);
  key(appearance,0,"End"); selected(appearance,2);
  key(style,2,"ArrowRight"); selected(style,0); selected(appearance,2);
  key(style,0,"ArrowDown"); selected(style,1); selected(appearance,2);
  key(style,1,"End"); selected(style,2); selected(appearance,2);
  key(style,2,"Home"); selected(style,0); selected(appearance,2);
  key(appearance,2,"ArrowDown"); selected(appearance,0);
  assert.equal(view.meta.content,"light dark");
});

test("启动脚本在样式前，主题位于设置静态区且没有原生表单控件", () => {
  assert.ok(markup.indexOf("theme-boot.js") < markup.indexOf('href="style.css"'));
  const start=markup.indexOf('id="style-options"'),end=markup.indexOf('id="settings-body"');
  assert.ok(start>0 && start<end);
  const controls=markup.slice(start,end);
  assert.deepEqual(Array.from(controls.matchAll(/data-style="([^"]+)"/g),m=>m[1]),styleValues);
  assert.deepEqual(Array.from(controls.matchAll(/data-appearance="([^"]+)"/g),m=>m[1]),["system","light","dark"]);
  assert.doesNotMatch(controls,/<select|type="checkbox"/);
});

test("标签页、侧栏和任务中心入口都显示 OneSteep", () => {
  assert.match(markup, /<title>OneSteep<\/title>/);
  assert.match(markup, /class="brand" href="#main" aria-label="OneSteep 任务中心"/);
  assert.match(markup, /class="brand-copy">OneSteep<\/strong>/);
});

test("新对话首页只显示原有标题与说明，三套主题都不在标题上方添加标志", () => {
  const welcome = markup.slice(markup.indexOf('id="direct-welcome"'), markup.indexOf('id="workspace-first-run"'));
  const heading = welcome.match(/<h2>(.*?)<\/h2>/)?.[1];
  assert.equal(heading?.replace(/<[^>]+>/g, ""), "有什么需要一起推进的？");
  assert.match(heading, /class="welcome-question">？<\/span>/);
  assert.doesNotMatch(welcome, /<svg|<img|brand-mark|welcome-mark/);
  assert.match(markup, /class="brand-row"[\s\S]*?class="brand-mark"/);
});
