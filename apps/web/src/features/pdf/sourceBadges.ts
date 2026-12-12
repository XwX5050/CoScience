export type PageSourceTone = "ocr" | "upgrade" | "standard" | "rotation" | "unavailable";

export interface PageSourceBadge {
  label: string;
  title: string;
  tone: PageSourceTone;
}

const PAGE_SOURCE_BADGES: Record<string, PageSourceBadge> = {
  mineru_ocr: {
    label: "OCR",
    title: "该页通过 OCR 识别，文字可能有误差。",
    tone: "ocr",
  },
  mineru_basic: {
    label: "结构升级",
    title: "该页经结构升级解析，表格与公式可能更完整。",
    tone: "upgrade",
  },
  mineru_standard: {
    label: "增强解析",
    title: "该页经增强解析兜底，解析耗时更长。",
    tone: "standard",
  },
  mineru_rotation: {
    label: "旋转校正",
    title: "该页已按方向旋转校正后解析。",
    tone: "rotation",
  },
  unavailable: {
    label: "本页不可用",
    title: "该页没有可提取的文本层，请阅读右侧原始 PDF。",
    tone: "unavailable",
  },
};

export const UNAVAILABLE_PAGE_MESSAGE = "该页没有可提取的文本层，请阅读右侧原始 PDF。";

export function pageSourceBadge(textSource: string | null | undefined): PageSourceBadge | null {
  if (!textSource) return null;
  return PAGE_SOURCE_BADGES[textSource] ?? null;
}
