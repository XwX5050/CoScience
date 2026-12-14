import { memo, useEffect, useRef, useState, type FormEvent, type MouseEvent, type KeyboardEvent } from "react";
import { api } from "../../api/client";
import type { Annotation } from "../../api/types";
import { FURNITURE_BLOCK_TYPES, readerBlockType, type ReaderBlock } from "./readingOrder";
import "./margin-notes.css";

interface ReaderAnnotation extends Annotation {
  locator?: { page_index?: number; block_id?: string; evidence_ids?: string[]; rects?: number[][] };
}

interface Props {
  projectId: string;
  paperId: string;
  pageIndex: number;
  blocks: ReaderBlock[];
  annotations: ReaderAnnotation[];
  evidenceByBlock: Map<string, string>;
  onCreated: (annotation: Annotation, requestedEvidenceId: string | null) => void;
  heading?: string | null;
  focusEvidenceBlockId?: string | null;
}

interface Selection {
  blockId: string;
  text: string;
  evidenceIds: string[];
}

interface MenuPosition {
  x: number;
  y: number;
}

type PopoverElement = HTMLElement & {
  showPopover: (options?: { source: HTMLElement }) => void;
  hidePopover: () => void;
};

function isPlaceholder(type: string | null, text: string): boolean {
  return (type === "table" || type === "equation") && !text.trim();
}

function blockContent(block: ReaderBlock, type: string | null) {
  switch (type) {
    case "heading":
      return <h3 className="reader-subheading" data-block-type="heading">{block.text}</h3>;
    case "table":
      return (
        <div className="reader-table-scroll" tabIndex={0} aria-label="宽表格横向滚动区">
          <pre className="reader-table" data-block-type="table">{block.text}</pre>
        </div>
      );
    case "table_caption":
    case "table_footnote":
    case "figure_caption":
    case "figure_footnote":
      return <p className="reader-paragraph reader-caption" data-block-type={type}>{block.text}</p>;
    case "equation":
      return <pre className="reader-equation" data-block-type="equation">{block.text}</pre>;
    case "code":
      return <pre className="reader-code" data-block-type="code">{block.text}</pre>;
    case "aside":
      return <p className="reader-paragraph reader-aside" data-block-type="aside">{block.text}</p>;
    case "footnote":
      return <p className="reader-paragraph reader-footnote" data-block-type="footnote">{block.text}</p>;
    case "list":
      return <p className="reader-paragraph reader-list" data-block-type="list">{block.text}</p>;
    case "reference":
      return <p className="reader-paragraph reader-reference" data-block-type="reference">{block.text}</p>;
    case "body":
      return <p className="reader-paragraph" data-block-type="body">{block.text}</p>;
    default:
      return <p className="reader-paragraph">{block.text}</p>;
  }
}

export const MarginNotes = memo(function MarginNotes({
  paperId,
  pageIndex,
  blocks,
  annotations,
  evidenceByBlock,
  onCreated,
  heading,
  focusEvidenceBlockId = null,
}: Props) {
  const [notes, setNotes] = useState<ReaderAnnotation[]>(annotations);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [menu, setMenu] = useState<MenuPosition | null>(null);
  const [editingBlock, setEditingBlock] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const anchorRef = useRef<HTMLSpanElement>(null);

  useEffect(() => setNotes(annotations), [annotations]);

  useEffect(() => {
    if (!menu || !menuRef.current || !anchorRef.current) return;
    const element = menuRef.current as PopoverElement;
    if (typeof element.showPopover === "function") element.showPopover({ source: anchorRef.current });
    else element.setAttribute("open", "");
    element.querySelector<HTMLButtonElement>("button")?.focus();
    const onToggle = (event: Event) => {
      if ((event as Event & { newState?: string }).newState === "closed") setMenu(null);
    };
    element.addEventListener("toggle", onToggle);
    return () => element.removeEventListener("toggle", onToggle);
  }, [menu]);

  const openMenu = (event: MouseEvent<HTMLDivElement>, blockId: string) => {
    const text = window.getSelection()?.toString().trim();
    if (!text) return;
    event.preventDefault();
    const evidenceId = evidenceByBlock.get(blockId);
    setSelection({ blockId, text, evidenceIds: evidenceId ? [evidenceId] : [] });
    setMenu({ x: event.clientX, y: event.clientY });
  };

  const openMenuWithKeyboard = (event: KeyboardEvent<HTMLDivElement>, blockId: string) => {
    if (event.key !== "F10" && !(event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "n")) return;
    if (event.key === "F10" && !event.shiftKey) return;
    event.preventDefault();
    const rect = event.currentTarget.getBoundingClientRect();
    const text = window.getSelection()?.toString().trim() || blocks.find((block) => block.id === blockId)?.text.trim() || "";
    if (!text) return;
    const evidenceId = evidenceByBlock.get(blockId);
    setSelection({ blockId, text, evidenceIds: evidenceId ? [evidenceId] : [] });
    setMenu({ x: rect.left + 12, y: rect.top + 12 });
  };

  const noteBlock = (note: ReaderAnnotation) => {
    const notePage = note.locator?.page_index;
    if (typeof notePage === "number" && notePage !== pageIndex) return undefined;
    if (note.locator?.block_id && blocks.some((block) => block.id === note.locator?.block_id)) {
      return note.locator.block_id;
    }
    if (note.evidence_id) {
      const evidenceEntry = [...evidenceByBlock.entries()].find(([, evidenceId]) => evidenceId === note.evidence_id);
      if (evidenceEntry) return evidenceEntry[0];
    }
    return undefined;
  };

  const noteNumber = (note: ReaderAnnotation) => {
    const index = notes.findIndex((item) => item.id === note.id);
    return index + 1;
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!selection || (!draft.trim() && !selection.text.trim())) return;
    setSaving(true);
    setError(null);
    try {
      const requestedEvidenceId = selection.evidenceIds[0] ?? null;
      const body = {
        evidence_id: requestedEvidenceId,
        kind: "support",
        comment: draft.trim(),
        quote: selection.text,
        locator: { page_index: pageIndex, block_id: selection.blockId, evidence_ids: selection.evidenceIds },
      };
      const created = await api.post<Annotation>(`/api/v1/documents/${paperId}/annotations`, body);
      setNotes((current) => [
        ...current,
        {
          ...created,
          project_id: created.project_id ?? "",
          document_id: created.document_id ?? paperId,
          evidence_id: created.evidence_id ?? null,
          kind: created.kind ?? body.kind,
          comment: created.comment ?? body.comment,
          quote: created.quote ?? body.quote,
          locator: created.locator ?? body.locator,
          created_at: created.created_at ?? new Date().toISOString(),
        },
      ]);
      onCreated(created, requestedEvidenceId);
      setDraft("");
      setEditingBlock(null);
      setSelection(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "保存批注失败");
    } finally {
      setSaving(false);
    }
  };

  const visibleBlocks = blocks.filter((block) => {
    const type = readerBlockType(block);
    return type === null || !FURNITURE_BLOCK_TYPES.has(type);
  });
  const headingSections = new Set<string>();
  let previousSection: string | null | undefined;

  return (
    <div className="reader-blocks">
      {visibleBlocks.map((block, index) => {
        const type = readerBlockType(block);
        const structured = type !== null;
        const isHeading = type === "heading";
        const placeholder = isPlaceholder(type, block.text);
        const blockNotes = notes.filter((note) => noteBlock(note) === block.id);
        const editing = editingBlock === block.id;
        const headingText = heading === null ? null : heading ?? block.section ?? "正文";
        const section = block.section ?? "";
        const showHeading =
          headingText !== null &&
          (heading !== undefined
            ? index === 0
            : !placeholder &&
              !isHeading &&
              (index === 0 || previousSection !== block.section) &&
              !(structured && headingSections.has(section)));
        previousSection = block.section;
        if (structured && isHeading && section) headingSections.add(section);
        return (
          <section className="reader-section" key={block.id}>
            {showHeading ? <h2>{headingText}</h2> : null}
            {placeholder ? (
              <div
                className="reader-block-placeholder"
                data-placeholder-key={block.id}
                data-block-type={type ?? undefined}
                aria-disabled="true"
              >
                {type === "equation" ? "公式未能识别" : "表格未能提取文本"}
              </div>
            ) : (
              <div
                className={`paragraph-block${blockNotes.length ? " has-notes" : ""}${editing ? " is-editing" : ""}${
                  focusEvidenceBlockId === block.id ? " is-evidence-focus" : ""
                }`}
                data-paragraph-key={block.id}
                data-block-id={block.id}
                tabIndex={0}
                onContextMenu={(event) => openMenu(event, block.id)}
                onKeyDown={(event) => openMenuWithKeyboard(event, block.id)}
              >
                {blockContent(block, type)}
                <div className="paragraph-notes" aria-label="段旁批注">
                  {blockNotes.map((note) => (
                    <article className="margin-note" key={note.id} data-note-id={note.id}>
                      <div className="margin-note-head">
                        <span className="annotation-marker" aria-label={`笔记 ${noteNumber(note)}`}>{noteNumber(note)}</span>
                        <span className="margin-note-label">我的批注</span>
                      </div>
                      {note.comment ? <p>{note.comment}</p> : <p className="small muted">（仅引文高亮）</p>}
                    </article>
                  ))}
                  {editing ? (
                    <form className="margin-note-form" onSubmit={(event) => void save(event)}>
                      <label htmlFor={`note-input-${block.id}`}>添加批注</label>
                      <textarea id={`note-input-${block.id}`} value={draft} autoFocus placeholder="写下对这段内容的理解（可留空只高亮）…" onChange={(event) => setDraft(event.target.value)} />
                      {error ? <span className="error-block" role="alert">{error}</span> : null}
                      <div>
                        <button className="btn btn-ghost btn-sm" type="button" onClick={() => { setEditingBlock(null); setDraft(""); setError(null); }}>取消</button>
                        <button className="btn btn-primary btn-sm" type="submit" disabled={saving || (!draft.trim() && !selection?.text.trim())}>{saving ? "保存中…" : "保存"}</button>
                      </div>
                    </form>
                  ) : null}
                </div>
              </div>
            )}
          </section>
        );
      })}

      {menu && selection ? (
        <>
          <span ref={anchorRef} className="menu-anchor" style={{ left: menu.x, top: menu.y }} />
          <div ref={menuRef} className="annotation-context-menu" role="menu" aria-label="选区操作" style={{ left: menu.x, top: menu.y }} {...({ popover: "auto" } as object)}>
            <button type="button" role="menuitem" onClick={() => { setEditingBlock(selection.blockId); setMenu(null); }}>加批注</button>
          </div>
        </>
      ) : null}
    </div>
  );
});
