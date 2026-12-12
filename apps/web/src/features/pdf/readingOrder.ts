export interface ReaderBlock {
  id: string;
  text: string;
  section: string | null;
  blockType?: string | null;
}

export interface ReadingPage {
  pageIndex: number;
  blocks: ReaderBlock[];
  textSource?: string | null;
}

export interface AuxiliaryBlock {
  pageIndex: number;
  block: ReaderBlock;
}

export interface ReadingArrangement {
  bodyPages: ReadingPage[];
  auxiliary: AuxiliaryBlock[];
  references: AuxiliaryBlock[];
  unavailablePages: number[];
}

export const FURNITURE_BLOCK_TYPES = new Set(["title", "header", "footer", "page_number"]);
export const REFERENCE_SECTION_SLUGS = new Set(["references", "acknowledgements", "appendix", "supplementary"]);

export function readerBlockType(block: ReaderBlock): string | null {
  return typeof block.blockType === "string" && block.blockType.length > 0 ? block.blockType : null;
}

function isStructuredBlock(block: ReaderBlock): boolean {
  return readerBlockType(block) !== null;
}

function isFurnitureBlock(type: string | null): boolean {
  return type !== null && FURNITURE_BLOCK_TYPES.has(type);
}

function isReferenceBlock(block: ReaderBlock, type: string | null): boolean {
  if (type === "reference") return true;
  return block.section !== null && REFERENCE_SECTION_SLUGS.has(block.section.trim().toLowerCase());
}

const CJK_ADMIN = /^(?:中图分类号|中国分类号|文献标识码|文章编号|审稿日期|收稿日期|修回日期|录用日期|基金项目|作者简介)\s*[:：]/;
const EN_ADMIN_LABEL = /^(?:received|revised|accepted)(?:\s+date)?\s*/i;
const EN_ADMIN_COLON = /^(?:funding|author\s+biography)(?:\s+date)?\s*[:：]/i;
const EN_MONTH = "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?";
const EN_DATE_PREFIX = new RegExp(
  `^(?:(?:${EN_MONTH})\\.?\\s+(?:\\d{1,2}(?:,?\\s+\\d{4})?|\\d{4})|\\d{1,2}\\s+(?:${EN_MONTH})\\.?,?\\s+\\d{4}|\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}|\\d{1,2}[-/.]\\d{1,2}[-/.]\\d{2,4}|\\d{4}年\\d{1,2}月\\d{1,2}日)`,
  "i",
);
const BODY_START = /^(?:摘要|abstract|引言|前言|关键词|key\s*words)\s*[:：]?/i;
const FUNDING_ORGANIZATION = /(?:基金|项目|课题|fund|grant|award)/i;
const FUNDING_CONTEXT = /(?:基金|(?<![-\w])(?:fund(?:s|ing)?|grant(?:s)?|award(?:s)?)(?![-\w]))/i;
const FUNDING_ACTION_END = /(?:资助|funded|supported|sponsored|awarded)\.?$/i;
const CONTINUATION_FIELD =
  /^(?:批准号|(?:基金|课题|项目|资助|合同)?编号|项目号|grant\s*(?:no\.?|number)|project\s*(?:no\.?|number)|award\s*(?:no\.?|number)|contract\s*(?:no\.?|number)|no\.?)\s*[:：]/i;
const PARENTHESIZED_CODE = /[（(](?=[A-Z0-9./-]*[A-Z])(?=[A-Z0-9./-]*\d)[A-Z0-9./-]{2,}[）)]/;
const STANDALONE_CODE = /^(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]{4,}$/;
const NUMBERED_HEADING = /^(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)\s*[.、．]?\s*(.+)$/;
const CJK_HEADING_KEYWORD =
  /^(?:引言|前言|研究背景|问题提出|文献综述|文献回顾|理论框架|研究设计|研究方法|研究对象|研究工具|数据收集|数据分析|研究结果|结果|讨论|结论|结语|参考文献)/;
const EN_HEADING_KEYWORD =
  /^(?:introduction|background|literature\s+review|theoretical\s+framework|methods?|methodology|research\s+design|participants|data\s+collection|data\s+analysis|results?|discussion|conclusions?|references)\b/i;
const BODY_SECTION = /^(?:introduction|background|methods?|methodology|results?|discussion|conclusions?|正文|引言|方法|结果|讨论|结论)/i;
const SENTENCE_END = /[。！？!?]|\.(?:\s|$)/;

function isDatedEnglishAdmin(text: string): boolean {
  const trimmed = text.trimStart();
  const label = trimmed.match(EN_ADMIN_LABEL);
  if (!label) return false;
  const rest = trimmed.slice(label[0].length);
  return /^[:：]/.test(rest) || EN_DATE_PREFIX.test(rest);
}

function isAdministrativeField(text: string): boolean {
  const trimmed = text.trimStart();
  const compactStart = trimmed.slice(0, 40).replace(/\s+/g, "");
  return CJK_ADMIN.test(compactStart) || isDatedEnglishAdmin(trimmed) || EN_ADMIN_COLON.test(trimmed);
}

function isBodyStart(text: string): boolean {
  const trimmed = text.trimStart();
  return BODY_START.test(trimmed) || BODY_START.test(trimmed.slice(0, 30).replace(/\s+/g, ""));
}

function hasContinuationFieldPrefix(text: string): boolean {
  return CONTINUATION_FIELD.test(text.trimStart().slice(0, 40).replace(/\s+/g, ""));
}

function looksLikeAdministrativeContinuation(text: string): boolean {
  const trimmed = text.trimStart();
  const compact = trimmed.replace(/\s+/g, "");
  if (hasContinuationFieldPrefix(trimmed) || STANDALONE_CODE.test(compact)) return true;
  const fundingContext = FUNDING_CONTEXT.test(trimmed) || FUNDING_CONTEXT.test(compact);
  if (PARENTHESIZED_CODE.test(trimmed) && fundingContext) return true;
  return FUNDING_ACTION_END.test(compact) && FUNDING_ORGANIZATION.test(compact);
}

function isNumberedBodyHeading(text: string): boolean {
  const match = text.trimStart().match(NUMBERED_HEADING);
  if (!match) return false;
  const heading = match[1].trim();
  return CJK_HEADING_KEYWORD.test(heading) || EN_HEADING_KEYWORD.test(heading);
}

function looksLikeBodyProse(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed) return false;
  if (isAdministrativeField(trimmed) || hasContinuationFieldPrefix(trimmed)) return false;
  return SENTENCE_END.test(trimmed) && trimmed.replace(/\s+/g, "").length >= 10;
}

function looksLikeMixedAdministrativeBlock(text: string, section: string | null): boolean {
  const trimmed = text.trim();
  if (!trimmed) return false;
  const sentenceCount = (trimmed.match(/[。！？!?]|\.(?:\s|$)/g) ?? []).length;
  if (sentenceCount >= 2) return true;
  if (trimmed.length >= 160) return true;
  return Boolean(section && BODY_SECTION.test(section.trim()) && trimmed.length >= 120);
}

/**
 * Splits blocks into continuous body content, a trailing administrative
 * section, and (for structured parses) a references/appendix fold. Explicit
 * administrative fields move wherever they appear; their conservative
 * continuation lines move only on the first page before the body starts.
 * Ordinary paragraphs that merely mention the same words stay in body.
 *
 * A page with at least one `blockType` is a structured parse: furniture
 * (`title`/`header`/`footer`/`page_number`) leaves the body flow, and
 * `reference` blocks plus references/acknowledgements/appendix/supplementary
 * sections leave the body for the fold. Pages whose blocks are all legacy
 * (`blockType` null) keep the previous rendering untouched.
 */
export function arrangeReadingPages(pages: ReadingPage[]): ReadingArrangement {
  const auxiliary: AuxiliaryBlock[] = [];
  const references: AuxiliaryBlock[] = [];
  const unavailablePages: number[] = [];
  let continuation = false;
  let bodyStarted = false;

  const bodyPages = pages.map((page) => {
    if (page.textSource === "unavailable") unavailablePages.push(page.pageIndex);

    let flow = page.blocks;
    let filtered = false;
    if (page.blocks.some(isStructuredBlock)) {
      const kept: ReaderBlock[] = [];
      for (const block of page.blocks) {
        const type = readerBlockType(block);
        if (isFurnitureBlock(type)) {
          filtered = true;
          continue;
        }
        if (isReferenceBlock(block, type)) {
          references.push({ pageIndex: page.pageIndex, block });
          filtered = true;
          continue;
        }
        kept.push(block);
      }
      flow = kept;
    }

    let moved = false;
    const blocks = flow.filter((block) => {
      const administrativeField = isAdministrativeField(block.text);
      const mixedBody = administrativeField && looksLikeMixedAdministrativeBlock(block.text, block.section);
      const auxiliaryField = administrativeField && !mixedBody;
      const bodyStart = !auxiliaryField && (isBodyStart(block.text) || isNumberedBodyHeading(block.text));
      const bodyProse = mixedBody || (!administrativeField && looksLikeBodyProse(block.text));
      const continuationLike = continuation && looksLikeAdministrativeContinuation(block.text);
      const firstPageContinuation =
        continuationLike && page.pageIndex === 0 && !bodyStart && !bodyProse && !bodyStarted;
      const sectionedBody =
        !auxiliaryField &&
        !bodyStart &&
        !bodyProse &&
        !firstPageContinuation &&
        Boolean(block.section?.trim());

      if (page.pageIndex === 0 && (bodyStart || bodyProse || sectionedBody)) {
        bodyStarted = true;
      }

      if (auxiliaryField || firstPageContinuation) {
        moved = true;
        auxiliary.push({ pageIndex: page.pageIndex, block });
        continuation = page.pageIndex === 0 && !bodyStart && !bodyStarted;
        return false;
      }

      continuation = false;
      return true;
    });
    return filtered || moved ? { ...page, blocks } : page;
  });

  return { bodyPages, auxiliary, references, unavailablePages };
}
