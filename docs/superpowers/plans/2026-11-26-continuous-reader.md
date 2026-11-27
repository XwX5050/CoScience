# Continuous Reader and Administrative Metadata Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让解析正文跨页连续滚动，把出版与作者辅助信息默认折叠在全文末尾，同时保留原始 PDF、证据定位和批注。

**Architecture:** 新增纯函数划分正文和辅助信息，`PdfPage` 使用现有 React Query 页面缓存组成连续正文；复用 `MarginNotes`，不修改后端块和证据。`IntersectionObserver` 同步当前页、阅读进度和右侧单页 PDF，PDF.js 文档实例跨页复用。

**Tech Stack:** React 18、TypeScript、React Query、React Router、PDF.js、Vitest、Testing Library、CSS。

**约束：** 只修改 `apps/web/src/features/pdf/`、`apps/web/tests/` 中的相关文件。没有 Git 元数据，不执行 commit。不改后端、主题系统、依赖清单或原 PDF。遵循 `defer-rendering-heavy-content`：屏外正文才使用 `content-visibility:auto`，且必须提供估计尺寸。

---

### Task 1: 辅助信息的保守识别与归末

**Files:**
- Create: `apps/web/src/features/pdf/readingOrder.ts`
- Test: `apps/web/tests/reading-order.test.ts`

- [ ] **Step 1: 写失败测试**

```tsx
import { describe, expect, it } from "vitest";
import { arrangeReadingPages } from "../src/features/pdf/readingOrder";

const block = (id: string, text: string) => ({ id, text, section: null });

describe("出版与作者信息归末", () => {
  it("移动显式字段及首页后续行，不移动正文中的相同词语", () => {
    const result = arrangeReadingPages([
      { pageIndex: 0, blocks: [
        block("title", "论文标题"),
        block("fund", "基金项目：国家自然科学基金（12345678）"),
        block("fund-more", "福建省自然科学基金（2023J0001）"),
        block("abstract", "摘要：本文研究反馈对学习的影响。"),
        block("body", "基金资助机构在正文中承担的是研究对象角色。"),
      ] },
      { pageIndex: 1, blocks: [
        block("class", "中图分类号：G434 文献标识码：A"),
        block("received", "Received October 28, 2013; Accepted January 14, 2014"),
        block("next", "研究方法：参与者为九十六名儿童。"),
      ] },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["fund", "fund-more", "class", "received"]);
    expect(result.bodyPages.flatMap((page) => page.blocks.map((item) => item.id))).toEqual(["title", "abstract", "body", "next"]);
  });

  it("识别 OCR 空格、作者简介和审稿日期，保留普通研究段落", () => {
    const result = arrangeReadingPages([
      { pageIndex: 0, blocks: [
        block("bio", "作 者 简 介 ： 张三，教授。"),
        block("date", "收稿日期：2025-01-01；修回日期：2025-02-01"),
        block("research", "作者简介理论在相关研究中被讨论。"),
      ] },
    ]);
    expect(result.auxiliary.map((entry) => entry.block.id)).toEqual(["bio", "date"]);
    expect(result.bodyPages[0].blocks.map((item) => item.id)).toEqual(["research"]);
  });
});
```

Run: `pnpm --dir apps/web test -- reading-order`
Expected: FAIL，模块尚不存在。

- [ ] **Step 2: 实现纯展示排序函数**

导出这些精确类型和接口：

```ts
export interface ReaderBlock {
  id: string;
  text: string;
  section: string | null;
}

export interface ReadingPage {
  pageIndex: number;
  blocks: ReaderBlock[];
}

export interface AuxiliaryBlock {
  pageIndex: number;
  block: ReaderBlock;
}

const CJK_ADMIN = /^(?:中图分类号|中国分类号|文献标识码|文章编号|审稿日期|收稿日期|修回日期|录用日期|基金项目|作者简介)\s*[:：]/;
const EN_ADMIN = /^(?:received|revised|accepted|funding|author\s+biography)(?:\s+date)?\s*(?:[:：]|\s)/i;
const BODY_START = /^(?:摘要|abstract|引言|前言|关键词|key\s*words)\s*[:：]?/i;

function isAdministrative(text: string): boolean {
  const trimmed = text.trimStart();
  const compactStart = trimmed.slice(0, 40).replace(/\s+/g, "");
  return CJK_ADMIN.test(compactStart) || EN_ADMIN.test(trimmed);
}

export function arrangeReadingPages(pages: ReadingPage[]): {
  bodyPages: ReadingPage[];
  auxiliary: AuxiliaryBlock[];
} {
  const auxiliary: AuxiliaryBlock[] = [];
  let continuation = false;
  const bodyPages = pages.map((page) => {
    const blocks = page.blocks.filter((block) => {
      const bodyStart = BODY_START.test(block.text.trimStart());
      const administrative = isAdministrative(block.text);
      if (administrative || (continuation && page.pageIndex === 0 && !bodyStart)) {
        auxiliary.push({ pageIndex: page.pageIndex, block });
        continuation = page.pageIndex === 0 && !bodyStart;
        return false;
      }
      continuation = false;
      return true;
    });
    return { ...page, blocks };
  });
  return { bodyPages, auxiliary };
}
```

不要把 `section` 改成新类型，不修改输入数组。`ReaderBlock` 的额外结构字段可由 TypeScript 结构类型兼容，不需要删除。

- [ ] **Step 3: 运行纯函数测试**

Run: `pnpm --dir apps/web test -- reading-order`
Expected: PASS。

### Task 2: 连续正文、末尾折叠区与屏外延迟渲染

**Files:**
- Modify: `apps/web/src/features/pdf/PdfPage.tsx:37-47,188-205`
- Modify: `apps/web/src/features/pdf/reader.css:12-16`
- Test: `apps/web/tests/reader-continuous.test.tsx`

- [ ] **Step 1: 建立三页阅读器的失败 DOM 测试**

使用 `QueryClientProvider` 和 `MemoryRouter initialEntries={["/p/prj_test/pdf/doc_1?page=1"]}`，路由为 `/p/:projectId/pdf/:paperId`。Mock：

- `useWorkspace()` 返回只有 `doc_1`、页数 3 的项目。
- `api.get` 对 `/api/v1/documents/doc_1` 返回 `page_count:3,title:"连续阅读论文",authors:[]`；对 `pages/0..2` 分别返回正文 `第一页正文`、`第二页正文`、`第三页正文`，每页都有唯一 block id 和空 `evidence`；annotations 返回 `{items:[]}`。
- `api.put` 返回 `{}`。
- `useChat()` 返回 `{ask:vi.fn()}`；`useUiStore` 返回 `setDrawerOpen` 和 `pushToast`。
- PDF.js `getDocument().promise` 返回 `getPage`／`destroy`，每页 `getViewport` 返回 `{width:600,height:800}`，`render` 返回 `{promise:Promise.resolve(),cancel:vi.fn()}`；worker URL mock 为 `"worker"`。
- `HTMLCanvasElement.prototype.getContext` 返回 `{}`。
- `IntersectionObserver` mock 记录 `observe`、`disconnect`，并允许测试手动触发回调。

核心断言：

```tsx
expect(await screen.findByText("第一页正文")).toBeInTheDocument();
expect(await screen.findByText("第二页正文")).toBeInTheDocument();
expect(await screen.findByText("第三页正文")).toBeInTheDocument();
expect(document.querySelectorAll("[data-page-index]")).toHaveLength(3);
expect(screen.queryByRole("button", { name: "上一页" })).not.toBeInTheDocument();
expect(screen.queryByRole("button", { name: "下一页" })).not.toBeInTheDocument();
expect(document.querySelectorAll(".reader-page-deferred")).toHaveLength(1);
expect(document.querySelector(".reader-page-deferred")).toHaveStyle({
  contentVisibility: "auto",
  containIntrinsicSize: "auto 900px",
});
expect(document.querySelector(".reader-page-deferred")).toHaveAttribute("data-page-index", "2");
```

Run: `pnpm --dir apps/web test -- reader-continuous`
Expected: FAIL，目前只有一页且存在翻页按钮。

- [ ] **Step 2: 用缓存的各页查询组成连续正文**

将单个 `useQuery` 改为：

```tsx
const pageQueries = useQueries({
  queries: Array.from({ length: document.data?.page_count ?? 0 }, (_, index) => ({
    queryKey: ["page", paperId, index],
    queryFn: () => api.get<PagePayload>(`/api/v1/documents/${paperId}/pages/${index}`),
    retry: false,
  })),
});
const page = pageQueries[pageIndex];
const loadedPages = pageQueries.flatMap((query, index) =>
  query.data ? [{ pageIndex: index, payload: query.data }] : [],
);
const reading = useMemo(
  () => arrangeReadingPages(loadedPages.map(({ pageIndex, payload }) => ({ pageIndex, blocks: payload.blocks }))),
  [loadedPages.map(({ pageIndex, payload }) => `${pageIndex}:${payload.blocks.length}`).join("|")],
);
```

从 `@tanstack/react-query` 引入 `useQueries`，从 `readingOrder` 引入 `arrangeReadingPages`。保留 `page.data` 作为右侧 PDF、焦点证据和 `NOT_PARSED` 的当前页数据。

正文区域只显示一次文档标题。`reading.bodyPages` 每项渲染：

```tsx
<section
  className={`reader-page-continuous${page.pageIndex > 1 ? " reader-page-deferred" : ""}`}
  data-page-index={page.pageIndex}
  key={page.pageIndex}
>
  <div className="reader-page-label" aria-label={`第 ${page.pageIndex + 1} 页`}>第 {page.pageIndex + 1} 页</div>
  <MarginNotes
    projectId={projectId}
    paperId={paperId}
    pageIndex={page.pageIndex}
    blocks={page.blocks}
    annotations={annotations.data?.items ?? []}
    evidenceByBlock={evidenceMaps.get(page.pageIndex) ?? new Map()}
    onCreated={() => void annotations.refetch()}
  />
</section>
```

`evidenceMaps` 必须是每页独立的 Map，构造方式沿用现有 `evidenceByBlock` 的 quote 精确匹配逻辑，不得混用页间 block id。加载失败页渲染对应错误和 `pageQueries[index].refetch()`，成功页保持挂载。删除正文“上一页／下一页”按钮，保留页码指示、文章切换、缩放和返回。

在正文最后渲染：

```tsx
{reading.auxiliary.length ? (
  <details className="reader-administrative">
    <summary>出版与作者信息（{reading.auxiliary.length}）</summary>
    {reading.auxiliary.map(({ pageIndex, block }) => (
      <MarginNotes
        key={block.id}
        projectId={projectId}
        paperId={paperId}
        pageIndex={pageIndex}
        blocks={[block]}
        annotations={annotations.data?.items ?? []}
        evidenceByBlock={evidenceMaps.get(pageIndex) ?? new Map()}
        onCreated={() => void annotations.refetch()}
      />
    ))}
  </details>
) : null}
```

- [ ] **Step 3: 只为屏外正文增加估计尺寸**

在 `reader.css` 添加：

```css
.reader-page-continuous { scroll-margin-top: 18px; }
.reader-page-deferred {
  content-visibility: auto;
  contain-intrinsic-size: auto 900px;
}
.reader-page-label { margin: 24px 0 8px; color: #777a81; font-size: 11px; }
.reader-administrative { margin-top: 36px; border-top: 1px solid #e6e6e8; padding-top: 16px; }
.reader-administrative > summary { cursor: pointer; color: #66776f; font-size: 0.86rem; }
```

前两页不得使用 `reader-page-deferred`。原有三页测试期望只有第三页延迟，不能为了性能给首屏或第二页增加该属性。

- [ ] **Step 4: 重跑 DOM 测试**

Run: `pnpm --dir apps/web test -- reader-continuous`
Expected: 三页正文同时存在，末尾折叠区存在，只有第三页延迟。

### Task 3: 当前页同步、深链接和阅读进度

**Files:**
- Modify: `apps/web/src/features/pdf/PdfPage.tsx:19-140`
- Modify: `apps/web/src/features/pdf/reader.css`
- Test: `apps/web/tests/reader-continuous.test.tsx`

- [ ] **Step 1: 添加观察器和深链接失败测试**

让 mock `IntersectionObserver` 保存 callback。打开 `?page=1&evidence=EV-2` 后，断言目标页存在，第二页的证据使用第二页 payload 的 bbox。手动触发：

```tsx
observerCallback([
  { isIntersecting: true, target: pageElement, boundingClientRect: { top: 100 } },
] as unknown as IntersectionObserverEntry[], observer);
```

其中 `pageElement` 是 `document.querySelector('[data-page-index="2"]')`。断言 `api.put` 最终包含 `/progress` 且 body 为 `{page_index:2}`，页码指示为第 3 页，并且 `disconnect()` 在卸载时调用。再检查初始 `page=1` 不被观察器初始化时无条件覆盖为第 1 页。

Run: `pnpm --dir apps/web test -- reader-continuous`
Expected: FAIL，现有实现没有连续容器观察器。

- [ ] **Step 2: 实现单一滚动容器观察器**

给 `.reader-document` 增加 `scrollRef`。每页区段加入 `data-page-index`。观察器只观察已挂载区段：

```tsx
useEffect(() => {
  const root = scrollRef.current;
  if (!root) return;
  const observer = new IntersectionObserver((entries) => {
    const visible = entries
      .filter((entry) => entry.isIntersecting)
      .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
    if (!visible) return;
    const next = Number((visible.target as HTMLElement).dataset.pageIndex);
    if (!Number.isInteger(next) || next === pageIndex) return;
    observedUrlPage.current = next;
    const nextParams = new URLSearchParams(params);
    nextParams.set("page", String(next));
    setParams(nextParams, { replace: true });
  }, { root, rootMargin: "-15% 0px -65% 0px", threshold: 0 });
  root.querySelectorAll("[data-page-index]").forEach((element) => observer.observe(element));
  return () => observer.disconnect();
}, [paperId, loadedPages.length, pageIndex, params, setParams]);
```

`observedUrlPage` 是 `useRef<number | null>(null)`。深链接 effect 在目标页挂载后运行，如果 `observedUrlPage.current === pageIndex` 则不滚动；否则对 `[data-page-index="..."]` 调用 `scrollIntoView({block:"start"})`。effect 必须记录 `${paperId}:${pageIndex}:${focusEvidence ?? ""}`，避免观察器更新 URL 后形成循环。没有目标节点时保留现状，不跳到第一页。

保存进度改为 300ms 防抖：

```tsx
useEffect(() => {
  const timer = window.setTimeout(() => saveProgress.mutate(pageIndex), 300);
  return () => window.clearTimeout(timer);
  // eslint-disable-next-line react-hooks/exhaustive-deps
}, [paperId, pageIndex]);
```

`pageIndex` 必须先限制在 `0..page_count-1`；无文档页数时使用 URL 中的非负整数，非法值回退 0。不要新增第二套阅读进度存储。

- [ ] **Step 3: 复用 PDF.js 文档而不是每页重新下载**

使用 `useRef<PDFDocumentProxy | null>(null)` 保存文档。`paperId` 或 `retryToken` 改变的 effect 只负责动态导入 PDF.js、`getDocument` 和销毁；`pageIndex` 或 `scale` 改变的 effect 只负责 `getPage(pageIndex+1)`、viewport、canvas 和 render task 取消。渲染 effect 必须忽略已取消或已销毁文档的迟到结果，保留现有 `describePdfLoadError` 和“重试渲染”。类型从已安装的 `pdfjs-dist` 导入，不添加依赖。

- [ ] **Step 4: 重跑阅读器测试和既有相关测试**

Run: `pnpm --dir apps/web test -- reader-continuous margin-notes evidence-backlinks note-links pdf-document`
Expected: 全部通过；批注 locator 仍是原始页索引，证据链接仍含 `page` 和 `evidence`。

### Task 4: 验证与交付

**Files:**
- Test only: no new production files

- [ ] **Step 1: 检查可访问性与长文档性能**

确认 `<details><summary>` 可用键盘展开，屏外内容仍有估计尺寸，首屏正文没有 `content-visibility:auto`。用测试中的观察器实例验证进入后续页后仍能聚焦段落和批注，不添加只支持鼠标的交互。

- [ ] **Step 2: 运行完整前端验证**

Run: `pnpm --dir apps/web test && pnpm --dir apps/web build`
Expected: 全部测试及 TypeScript／Vite 构建通过。

- [ ] **Step 3: 在真实应用中检查**

重建应用后，打开至少三页的真实论文：向下滚动从第 1 页进入第 2、3 页，无翻页按钮；右侧 PDF 和页码跟随；展开末尾“出版与作者信息”可见原始字段；从证据链接进入时能定位正确页；退出再打开后阅读进度可恢复。记录真实验证结果，不把 DOM 测试当作真实 PDF 渲染证明。
