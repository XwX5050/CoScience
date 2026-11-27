"""Error model shared by HTTP routes, services and the task runner.

Every failure surfaced to the user must carry a stable machine code, a Chinese
human-readable message, retryability, the affected scope and a recovery hint.
Backend stack traces never reach the client.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# code -> (http status, default Chinese message, retryable)
ERROR_CATALOG: dict[str, tuple[int, str, bool]] = {
    "PDF_ENCRYPTED": (422, "该 PDF 已加密，无法读取。请解除密码后重新导入。", False),
    "PDF_CORRUPTED": (422, "该 PDF 文件已损坏或不完整，请重新导出后导入。", False),
    "NOT_PARSED": (409, "该文献尚未解析，请先启动解析任务。PDF 原文仍可阅读。", True),
    "PDF_NO_TEXT_LAYER": (422, "该 PDF 没有可提取的文本层，已降级为仅可人工翻阅。", False),
    "OCR_LOW_CONFIDENCE": (422, "该页 OCR 置信度低，引用需人工确认后才可作为证据。", True),
    "MODEL_AUTH_FAILED": (502, "模型鉴权失败，请检查设置中的密钥。", False),
    "MODEL_RATE_LIMITED": (503, "模型接口触发限流，请稍后重试。", True),
    "MODEL_TIMEOUT": (504, "模型响应超时，可对该阶段单独重试。", True),
    "MODEL_SCHEMA_VIOLATION": (422, "模型返回结构不符合契约，已拒绝写入结果。", True),
    "MODEL_OUTPUT_TRUNCATED": (422, "模型在输出有效 JSON 前耗尽输出预算。请降低思考强度或增大输出预算后重试。", True),
    "MODEL_REQUEST_REJECTED": (422, "模型接口拒绝了本次请求，请检查模型配置或请求内容。", False),
    "CONTEXT_TOO_LARGE": (422, "本次请求超出模型上下文限制，请缩小检索范围。", False),
    "DEADLINE_EXCEEDED": (504, "本轮任务超出时间预算，已保留完成部分。", True),
    "EVIDENCE_QUOTE_NOT_FOUND": (422, "引用原文无法在指定论文页面唯一定位，请重新解析或选择原文。", True),
    "EVIDENCE_CROSS_PROJECT": (422, "引用属于其他项目，已拒绝。", False),
    "EVIDENCE_OUT_OF_SCOPE": (422, "证据不属于当前论文范围，已拒绝。", False),
    "EVIDENCE_STALE": (409, "引用的解析版本已失效，请重新解析该论文。", True),
    "EVIDENCE_UNKNOWN_ALIAS": (422, "模型返回了不存在的证据别名，已拒绝该陈述。", True),
    "EVIDENCE_INVALID_LOCATION": (422, "证据页码或坐标无效，已拒绝该引用。", True),
    "EVIDENCE_IDS_NOT_LIST": (422, "模型返回的 evidence_ids 不是数组，已拒绝该结果。", True),
    "EVIDENCE_ALIAS_NOT_STRING": (422, "模型返回的证据别名不是字符串，已拒绝该结果。", True),
    "PROJECT_LOCKED": (409, "项目正被另一个实例使用，请先关闭该实例。", True),
    "CANCELLED": (409, "任务已取消。", True),
    "SIDECAR_UNAVAILABLE": (503, "本地服务未就绪，请稍后重试。", True),
    "SIDECAR_UNAUTHORIZED": (401, "本地服务握手校验失败，请从应用内重新打开。", False),
    "INVALID_ORIGIN": (403, "请求来源不被允许。", False),
    "DISK_FULL": (507, "磁盘空间不足，无法写入。", False),
    "NOT_FOUND": (404, "请求的资源不存在。", False),
    "METHOD_NOT_ALLOWED": (405, "该接口不支持此请求方法。", False),
    "VALIDATION_FAILED": (422, "请求参数不合法。", False),
    "CONFLICT": (409, "请求与当前状态冲突。", False),
    "UNSUPPORTED_MEDIA_TYPE": (415, "仅支持 PDF 文件。", False),
    "PAYLOAD_TOO_LARGE": (413, "文件超过单篇大小限制。", False),
    "RATE_LIMITED": (429, "操作过于频繁，请稍后重试。", True),
    "INTERNAL_ERROR": (500, "本地服务发生内部错误，已记录日志。", True),
}


@dataclass
class CoScienceError(Exception):
    code: str
    message: str = ""
    retryable: bool | None = None
    scope: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None
    http_status: int = field(init=False, default=500)

    def __post_init__(self) -> None:
        status, default_message, default_retryable = ERROR_CATALOG.get(self.code, ERROR_CATALOG["INTERNAL_ERROR"])
        if not self.message:
            self.message = default_message
        if self.retryable is None:
            self.retryable = default_retryable
        self.http_status = status
        Exception.__init__(self, self.message)

    def to_problem(self, trace_id: str | None = None) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": bool(self.retryable),
            "scope": self.scope,
            "trace_id": trace_id or self.trace_id,
            "detail": self.detail,
        }


def catalog_for_frontend() -> dict[str, dict[str, Any]]:
    return {
        code: {"status": status, "message": message, "retryable": retryable}
        for code, (status, message, retryable) in ERROR_CATALOG.items()
    }
