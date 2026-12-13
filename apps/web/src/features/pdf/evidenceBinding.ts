import type { PagePayload } from "../../api/types";

export interface RectLike {
  left: number;
  top: number;
  right?: number;
  bottom?: number;
  width?: number;
  height?: number;
}

export interface EvidenceHit {
  evidenceId: string;
  blockId: string | null;
  bbox: number[];
  overlap: number;
}

function normaliseQuote(text: string): string {
  return text.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
}

function rectOf(rect: RectLike) {
  return {
    left: rect.left,
    top: rect.top,
    right: rect.right ?? rect.left + (rect.width ?? 0),
    bottom: rect.bottom ?? rect.top + (rect.height ?? 0),
  };
}

function overlapArea(a: ReturnType<typeof rectOf>, b: ReturnType<typeof rectOf>): number {
  const width = Math.min(a.right, b.right) - Math.max(a.left, b.left);
  const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
  return width > 0 && height > 0 ? width * height : 0;
}

export function evidenceBlockId(
  evidence: { id?: string; block_id?: string | null; bbox: number[]; quote: string },
  blocks: Array<{ id: string; text: string; bbox: number[] }>,
): string | null {
  if (evidence.block_id) return evidence.block_id;
  const quote = normaliseQuote(evidence.quote);
  const exact = blocks.filter((block) => normaliseQuote(block.text) === quote);
  if (exact.length === 1) return exact[0].id;
  const [x0, y0, x1, y1] = evidence.bbox;
  const centerX = (x0 + x1) / 2;
  const centerY = (y0 + y1) / 2;
  const containing = blocks.filter(
    (block) => centerX >= block.bbox[0] && centerX <= block.bbox[2] && centerY >= block.bbox[1] && centerY <= block.bbox[3],
  );
  return containing.length === 1 ? containing[0].id : null;
}

export function evidenceHitsForRects(
  pageRect: RectLike,
  rects: RectLike[],
  evidence: PagePayload["evidence"],
): EvidenceHit[] {
  const page = rectOf(pageRect);
  const width = page.right - page.left;
  const height = page.bottom - page.top;
  if (width <= 0 || height <= 0) return [];
  return evidence
    .map((item) => {
      const [x0, y0, x1, y1] = item.bbox;
      const box = rectOf({
        left: page.left + x0 * width,
        top: page.top + y0 * height,
        right: page.left + x1 * width,
        bottom: page.top + y1 * height,
      });
      return {
        evidenceId: item.id,
        blockId: item.block_id ?? null,
        bbox: item.bbox,
        overlap: rects.reduce((sum, rect) => sum + overlapArea(rectOf(rect), box), 0),
      };
    })
    .filter((hit) => hit.overlap > 0)
    .sort((left, right) => right.overlap - left.overlap);
}

export function evidenceMapForBlocks(page: PagePayload, blocks: Array<{ id: string; text: string; bbox: number[] }>): Map<string, string> {
  const map = new Map<string, string>();
  for (const evidence of page.evidence) {
    const blockId = evidenceBlockId(evidence, blocks);
    if (blockId && !map.has(blockId)) map.set(blockId, evidence.id);
  }
  return map;
}
