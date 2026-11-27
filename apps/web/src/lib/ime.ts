/** Enter-to-send rules shared by the composer and its unit tests. */
export interface KeyLike {
  key: string;
  shiftKey?: boolean;
  isComposing?: boolean;
  keyCode?: number;
}

export function shouldSendOnEnter(event: KeyLike): boolean {
  if (event.key !== "Enter") return false;
  if (event.shiftKey) return false;
  if (event.isComposing) return false;
  if (event.keyCode === 229) return false;
  return true;
}

export function formatPaperLabel(paperNo: string, pageNumber?: number): string {
  return pageNumber ? `${paperNo} · p.${pageNumber}` : paperNo;
}
