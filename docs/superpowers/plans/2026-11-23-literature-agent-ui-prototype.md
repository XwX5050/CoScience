# Literature Agent UI Prototype Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Build a zero-dependency static browser prototype of the local literature Agent workstation.

**Architecture:** One self-contained `index.html` contains semantic HTML, design tokens, responsive CSS, built-in demonstration data, and vanilla JavaScript interactions. No backend, model call, package installation, or build step is required.

**Tech Stack:** HTML5, CSS Grid/Flexbox, vanilla JavaScript, native `<dialog>`, Playwright for browser verification.

---

### Task 1: Build the semantic workstation shell

**Files:**
- Create: `index.html`

- [x] **Step 1: Add the page landmarks and three-region layout**

Use one header, one left navigation, one main workspace, one Agent aside, and one footer status bar. Include a skip link targeting `#workspace-title` and set the document language to `zh-CN`.

```html
<a class="skip-link" href="#workspace-title">跳到主工作区</a>
<header class="topbar">...</header>
<div class="app-shell">
  <aside class="library" aria-label="文献与导航">...</aside>
  <main class="workspace" aria-labelledby="workspace-title">...</main>
  <aside class="agent" aria-label="文献 Agent">...</aside>
</div>
```

- [x] **Step 2: Add design tokens and responsive behavior**

Use neutral surfaces, an indigo accent, visible focus outlines, 8px spacing rhythm, and three columns on wide screens. Collapse the library and Agent panels into overlay controls below 1100px; below 720px use a single content column.

```css
:root {
  --bg: #f5f6f8;
  --surface: #ffffff;
  --ink: #182230;
  --muted: #667085;
  --accent: #4f46e5;
  --border: #e3e7ed;
}
.app-shell { display: grid; grid-template-columns: 236px minmax(0, 1fr) 370px; }
:where(a, button, input, textarea, select):focus-visible {
  outline: 3px solid color-mix(in srgb, var(--accent), white 35%);
  outline-offset: 2px;
}
```

- [x] **Step 3: Add the selected-tab initial state**

Render the overview panel visible and all other panels hidden in the initial HTML. Use native buttons with `role="tab"`, `aria-selected`, labelled panels, and an underline in addition to color.

```html
<div class="tabs" role="tablist" aria-label="文献工作区">
  <button type="button" role="tab" id="overview-tab" aria-selected="true">精读概览</button>
  <button type="button" role="tab" id="matrix-tab" aria-selected="false" tabindex="-1">观点矩阵</button>
</div>
<section role="tabpanel" aria-labelledby="overview-tab">...</section>
<section role="tabpanel" aria-labelledby="matrix-tab" hidden>...</section>
```

### Task 2: Add literature content and prototype interactions

**Files:**
- Modify: `index.html`

- [x] **Step 1: Add built-in demonstration content**

Include six papers, one five-sentence summary with citation chips, a semantic comparison table, research-use cards, evidence cards, unresolved questions, and a simulated PDF excerpt. Clearly label the page as a demonstration with built-in data.

- [x] **Step 2: Implement tabs, paper switching, evidence opening, and Agent messages**

Maintain a small state object and event delegation. Agent answers must use local scripted responses only. Enter submits the composer; Shift+Enter inserts a newline.

```js
const state = { view: 'overview', paperId: 'P2', evidenceOpen: false };
function selectView(view, focus = false) {
  document.querySelectorAll('[role="tab"]').forEach((tab) => {
    const selected = tab.dataset.view === view;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (selected && focus) tab.focus();
  });
  document.querySelectorAll('[role="tabpanel"]').forEach((panel) => {
    panel.hidden = panel.dataset.panel !== view;
  });
}
```

- [x] **Step 3: Implement the native report dialog and evidence actions**

The report opens only after an explicit button click. Use `showModal()`, `method="dialog"`, a visible cancel button, and no custom focus trap. Evidence actions open a non-modal right-side panel without blocking the workspace.

```js
document.querySelector('#generate-report').addEventListener('click', () => {
  document.querySelector('#report-dialog').showModal();
});
```

- [x] **Step 4: Make the matrix readable and keyboard-scrollable**

Use a labelled scroll region, semantic column and row headers, sticky headers, and stacked rows below a narrow container threshold. Every matrix cell must expose status as text, not color alone.

```html
<div class="matrix-scroll" tabindex="0" role="region" aria-label="六篇论文观点对比矩阵">
  <table>
    <caption>核心观点、方法与结论对比</caption>
    <thead><tr><th scope="col">比较维度</th><th scope="col">P1</th></tr></thead>
    <tbody><tr><th scope="row">核心观点</th><td>支持 · 证据 2</td></tr></tbody>
  </table>
</div>
```

### Task 3: Verify the delivered browser experience

**Files:**
- Verify: `index.html`

- [x] **Step 1: Serve the prototype locally**

Run: `python3 -m http.server 8000`
Expected: the prototype opens at `http://127.0.0.1:8000/index.html` without a build step.

- [x] **Step 2: Exercise the main interactions in a real browser**

Use Playwright or the built-in desktop browser to verify: overview loads, paper selection updates the summary, matrix tab opens, a matrix cell opens evidence, citation opens the simulated PDF excerpt, Agent submission appends a response, question filters work, and the report dialog opens and closes with both the button and Escape.

- [x] **Step 3: Check layout and basic accessibility**

Inspect screenshots at 1440×900 and 390×844. Verify no page-level horizontal overflow, all visible form controls have labels, keyboard focus is visible, tab arrow keys work, native dialog focus returns to its invoker, and reduced-motion CSS suppresses transitions.

- [x] **Step 4: Clean up generated artifacts**

Stop the local server and remove only screenshots or logs created during verification that are not needed for delivery. Do not modify `项目功能.md` or delete user-provided files.
