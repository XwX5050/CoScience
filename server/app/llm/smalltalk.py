"""Conservative routing between ordinary conversation and evidence research.

A casual "你好" must reach the model as natural text; a literature question
must keep the evidence whitelist and the strict JSON contract.  The check is
deliberately narrow: a message is casual only when the whole message is made of
known greeting/acknowledgement tokens and contains no paper reference, explicit
document/evidence scope or research vocabulary.  Anything ambiguous stays on
the research path.
"""

from __future__ import annotations

import re
from typing import Any

SMALLTALK_SYSTEM_PROMPT = """你是 CoScience 的本地文献研究助手。当前是普通对话，不是文献证据问答。
规则：
1. 用自然、简洁的中文直接回答；不要输出 JSON、Markdown 代码块、引用编号、页码或原文摘录。
2. 不得编造论文、作者、数据、页码或原文；没有本地证据时必须明确说明。
3. 如果用户提出需要文献证据的研究问题，简要说明应在具体文献项目中提问，由系统检索本地证据后再回答。
4. 回答控制在 120 字以内，语气友好。"""

# An explicit scope selection always means research, even for a short message.
# ``query`` is an internal retrieval override; if present the caller intended
# the evidence pipeline, so it must not be swallowed by casual routing.
_SCOPE_FIELDS = ("document_ids", "evidence_ids", "query")

_PAPER_REF = re.compile(r"(?<![A-Za-z0-9_])P\d{1,2}(?![0-9A-Za-z_])")

_RESEARCH_MARKERS = (
    # Chinese markers. "项目" is included because a project question needs
    # project data even when the wording is short.
    "论文",
    "文献",
    "证据",
    "引用",
    "原文",
    "页码",
    "样本",
    "方法",
    "结论",
    "研究",
    "分析",
    "总结",
    "概括",
    "比较",
    "解释",
    "回答",
    "数据",
    "实验",
    "作者",
    "摘要",
    "精读",
    "矩阵",
    "材料",
    "检索",
    "报告",
    "章节",
    "观点",
    "结果",
    "局限",
    "假设",
    "变量",
    "文档",
    "文章",
    "期刊",
    "问卷",
    "调查",
    "理论",
    "定义",
    "测量",
    "差异",
    "影响",
    "这篇",
    "那篇",
    "本文",
    "全文",
    "项目",
    "贡献",
    # English markers (lower-cased input).
    "paper",
    "document",
    "evidence",
    "citation",
    "quote",
    "study",
    "studies",
    "research",
    "method",
    "result",
    "sample",
    "dataset",
    "analysis",
    "summarize",
    "summarise",
    "compare",
    "page",
    "author",
    "abstract",
    "literature",
    "pdf",
    "finding",
)

# The whole message must decompose into these tokens.  Longer tokens are
# matched first so "测试一下" is not split into "测试" + "一下".
_CASUAL_TOKENS = frozenset(
    {
        "你好",
        "您好",
        "嗨",
        "哈喽",
        "嘿",
        "hello",
        "hi",
        "hey",
        "早上好",
        "上午好",
        "中午好",
        "下午好",
        "晚上好",
        "晚安",
        "早安",
        "午安",
        "辛苦了",
        "节日快乐",
        "生日快乐",
        "新年快乐",
        "周末愉快",
        "在吗",
        "在不在",
        "有人吗",
        "最近怎么样",
        "最近好吗",
        "你好吗",
        "你还好吗",
        "还好吗",
        "在干嘛",
        "你在干嘛",
        "吃了吗",
        "吃饭了吗",
        "你吃了吗",
        "今天天气怎么样",
        "天气怎么样",
        "天气",
        "下雨",
        "下雨了",
        "晴天",
        "好冷",
        "好热",
        "讲个笑话",
        "讲笑话",
        "笑话",
        "无聊",
        "howareyou",
        "whatsup",
        "goodmorning",
        "goodnight",
        "nicetomeetyou",
        "howisitgoing",
        "谢谢",
        "多谢",
        "感谢",
        "谢谢你",
        "谢谢您",
        "多谢了",
        "thanks",
        "thankyou",
        "thx",
        "好",
        "好的",
        "行",
        "可以",
        "ok",
        "okay",
        "收到",
        "明白",
        "明白了",
        "嗯",
        "嗯嗯",
        "是的",
        "对",
        "对的",
        "没问题",
        "再见",
        "拜拜",
        "bye",
        "goodbye",
        "回头见",
        "测试",
        "测试一下",
        "试一下",
        "试试",
        "test",
        "testing",
        "你是谁",
        "你叫什么",
        "你叫什么名字",
        "你能做什么",
        "你能干什么",
        "你会什么",
        "你可以做什么",
        "你能帮我做什么",
        "介绍一下你自己",
        "自我介绍",
        "介绍你自己",
        "你是什么模型",
        "你用的什么模型",
        "there",
        "1",
        "123",
    }
)
_CASUAL_ORDERED = tuple(sorted(_CASUAL_TOKENS, key=len, reverse=True))
_TRAILING_PARTICLES = ("呀", "啊", "呢", "吧", "啦", "哈", "哦", "嘛", "哟", "喔", "咯")
_NON_WORD = re.compile(r"[\s\W_]+", re.UNICODE)


def _normalize(text: str) -> str:
    return _NON_WORD.sub("", text.lower())


def _strip_trailing_particles(text: str) -> str:
    changed = True
    while changed and text:
        changed = False
        for particle in _TRAILING_PARTICLES:
            if text.endswith(particle) and len(text) > len(particle):
                text = text[: -len(particle)]
                changed = True
                break
    return text


def _is_casual_tokens(text: str) -> bool:
    if not text:
        return False
    remaining = text
    while remaining:
        match = next((token for token in _CASUAL_ORDERED if remaining.startswith(token)), None)
        if match is None:
            return False
        remaining = remaining[len(match) :]
    return True


def is_smalltalk_question(text: str, scope: dict[str, Any] | None = None) -> bool:
    """Return True only for an unambiguous short casual message.

    ``scope`` is the turn's explicit scope.  Supplying any scope field --
    even an empty list or empty query -- means the user intended the evidence
    pipeline, so the message stays research.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped or len(stripped) > 40:
        return False
    if scope:
        # Presence, not truthiness: document_ids: [], evidence_ids: [] and
        # query: "" are still explicit scopes and must keep research semantics.
        if any(field in scope for field in _SCOPE_FIELDS):
            return False
    if _PAPER_REF.search(stripped):
        return False

    normalized = _normalize(stripped)
    if normalized in _CASUAL_TOKENS:
        return True
    # Check research vocabulary before token decomposition so a greeting
    # prefixed to a real question can never win.
    lowered = stripped.lower()
    if any(marker in lowered for marker in _RESEARCH_MARKERS):
        return False
    return _is_casual_tokens(_strip_trailing_particles(normalized))
