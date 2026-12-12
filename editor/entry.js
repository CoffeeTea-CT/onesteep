import {Editor} from "@tiptap/core";
import StarterKit from "@tiptap/starter-kit";
import CodeBlock from "@tiptap/extension-code-block";
import {Markdown} from "@tiptap/markdown";
import {TableKit} from "@tiptap/extension-table";
import TaskList from "@tiptap/extension-task-list";
import TaskItem from "@tiptap/extension-task-item";
import Image from "@tiptap/extension-image";
import DOMPurify from "dompurify";

let engine;
let queue = Promise.resolve();
let renderId = 0;
const cache = new Map();
const diagrams = new WeakMap();
const systemAppearance = matchMedia("(prefers-color-scheme: dark)");
let initializedTheme;

function mermaidTheme() {
  const theme = document.documentElement.dataset.theme;
  return (theme ? theme === "dark" : systemAppearance.matches) ? "dark" : "neutral";
}

function repaintDiagram(target, theme) {
  const record = diagrams.get(target);
  if (record && record.theme !== theme) diagram(target, record.source, record.fallback);
}

function repaintDiagrams() {
  const theme = mermaidTheme();
  for (const target of document.querySelectorAll("[data-diagram]")) repaintDiagram(target, theme);
}

const root = document.documentElement;
new MutationObserver(repaintDiagrams).observe(root, {attributes: true, attributeFilter: ["data-theme"]});
systemAppearance.addEventListener("change", repaintDiagrams);
// Direct-chat history keeps detached turns for reuse when switching conversations.
new MutationObserver(records => {
  const theme = mermaidTheme();
  for (const record of records) {
    for (const node of record.addedNodes) {
      if (node.nodeType !== Node.ELEMENT_NODE) continue;
      repaintDiagram(node, theme);
      for (const target of node.querySelectorAll("[data-diagram]")) repaintDiagram(target, theme);
    }
  }
}).observe(root, {childList: true, subtree: true});

async function loadMermaid() {
  const {default: mermaid} = await import("mermaid");
  return mermaid;
}

function initializeMermaid(mermaid, theme) {
  mermaid.initialize({
    startOnLoad: false, securityLevel: "strict", htmlLabels: false,
    suppressErrorRendering: true, maxTextSize: 60000,
    theme, fontFamily: "-apple-system, BlinkMacSystemFont, sans-serif",
    secure: ["secure", "securityLevel", "startOnLoad", "suppressErrorRendering",
      "maxTextSize", "maxEdges", "htmlLabels", "dompurifyConfig", "themeCSS", "theme", "themeVariables"],
  });
  initializedTheme = theme;
}

function render(source, theme) {
  if (!source.trim() || source.length > 60000) return Promise.resolve(null);
  const key = theme + "\0" + source;
  if (cache.has(key)) return cache.get(key);
  const result = queue.then(async () => {
    try {
      const mermaid = await (engine ||= loadMermaid());
      if (initializedTheme !== theme) initializeMermaid(mermaid, theme);
      if (!await mermaid.parse(source, {suppressErrors: true})) return null;
      const {svg} = await mermaid.render(`ctMermaid${++renderId}`, source);
      return DOMPurify.sanitize(svg, {USE_PROFILES: {svg: true, svgFilters: true},
        ADD_TAGS: ["style"], FORBID_TAGS: ["a", "foreignObject"],
        FORBID_ATTR: ["href", "xlink:href"]});
    } catch {
      return null;
    }
  });
  queue = result.then(() => {});
  cache.set(key, result);
  if (cache.size > 32) cache.delete(cache.keys().next().value);
  return result;
}

function diagram(target, source, fallback) {
  const record = {source, fallback, theme: mermaidTheme()};
  const previous = diagrams.get(target);
  diagrams.set(target, record);
  // A preview waiting for the new theme must not expose the previous SVG as its result.
  if (previous && previous.theme !== record.theme && target.dataset.diagram === "ready") target.replaceChildren();
  target.dataset.diagram = "loading";
  return render(source, record.theme).then((svg) => {
    if (diagrams.get(target) !== record) return;
    if (record.theme !== mermaidTheme()) return diagram(target, source, fallback);
    if (svg) {
      // 克隆脱离渲染文档的 SVG，避免同一图表的标记 ID 跨卡片冲突。
      const copyId = `ctCopy${++renderId}`;
      target.innerHTML = svg.replace(/ctMermaid\d+/g, copyId);
      const diagram = target.querySelector("svg");
      if (diagram && diagram.viewBox.baseVal.width > 0) {
        const naturalWidth = diagram.viewBox.baseVal.width;
        diagram.style.minWidth = `${Math.min(1400, Math.ceil(naturalWidth * .78))}px`;
      }
      target.dataset.diagram = "ready";
    } else {
      target.dataset.diagram = "invalid";
      target.replaceChildren(fallback);
    }
  });
}

function mermaidView({node, editor, getPos}) {
  const dom = document.createElement("figure");
  dom.className = "doc-mermaid";
  dom.contentEditable = "false";
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "diagram-edit";
  toggle.textContent = "编辑图表";
  toggle.setAttribute("aria-expanded", "false");
  const input = document.createElement("textarea");
  input.className = "diagram-source";
  input.setAttribute("aria-label", "Mermaid 源码");
  input.spellcheck = false;
  input.hidden = true;
  const preview = document.createElement("div");
  preview.className = "mermaid-preview";
  dom.append(toggle, input, preview);
  let current = node;
  let sequence = 0;
  let timer;
  const repaint = () => {
    const version = ++sequence;
    const source = current.textContent;
    const fallback = document.createElement("pre");
    fallback.textContent = source;
    const result = document.createElement("div");
    result.className = "mermaid-result";
    diagram(result, source, fallback).then(() => {
      if (version === sequence) preview.replaceChildren(result);
    });
  };
  const commit = () => {
    if (typeof getPos() !== "number") return;
    const start = getPos() + 1;
    if (input.value !== current.textContent) {
      const tr = editor.state.tr.replaceWith(start, start + current.content.size,
        input.value ? editor.schema.text(input.value) : []);
      editor.view.dispatch(tr);
    }
  };
  toggle.onclick = () => {
    input.hidden = !input.hidden;
    toggle.textContent = input.hidden ? "编辑图表" : "收起源码";
    toggle.setAttribute("aria-expanded", String(!input.hidden));
    if (!input.hidden) input.focus();
  };
  let composing = false;
  input.addEventListener("compositionstart", () => { composing = true; });
  input.addEventListener("compositionend", () => { composing = false; commit(); });
  input.addEventListener("input", () => { if (!composing) commit(); });
  input.value = node.textContent;
  repaint();
  return {dom, stopEvent: () => true, ignoreMutation: () => true, update(next) {
    if (next.type !== node.type || next.attrs.language?.toLowerCase() !== "mermaid") return false;
    current = next;
    if (input.value !== current.textContent) input.value = current.textContent;
    clearTimeout(timer);
    timer = setTimeout(repaint, 200);
    return true;
  }, destroy() { sequence++; clearTimeout(timer); }};
}

const DiagramCode = CodeBlock.extend({
  addNodeView() {
    return (props) => {
      if (props.node.attrs.language?.toLowerCase() === "mermaid") return mermaidView(props);
      const dom = document.createElement("pre");
      const contentDOM = document.createElement("code");
      dom.append(contentDOM);
      return {dom, contentDOM};
    };
  },
});

window.RunnerEditor = {
  diagram,
  create(element, content, update) {
    return new Editor({element, content, contentType: "markdown",
      extensions: [StarterKit.configure({codeBlock: false, link: {openOnClick: false}, trailingNode: false}),
        DiagramCode, Markdown.configure({markedOptions: {gfm: true}}),
        TableKit.configure({table: {resizable: true, renderWrapper: true}}),
        TaskList, TaskItem.configure({nested: true}), Image],
      editorProps: {attributes: {class: "doc-prose", spellcheck: "false", "aria-label": "Markdown 正文"}},
      onUpdate: ({editor}) => update(editor.getMarkdown()),
    });
  },
};
