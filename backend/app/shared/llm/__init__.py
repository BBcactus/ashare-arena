"""LLM 调用端口（角色/打法模板生成用，见 docs/glossary.md「AI 草稿」）。

只做一件事：把「一段提示词」变成「一个 JSON 对象」。业务校验在 strategy 域，
这里不认业务字段，避免第二个地方定义角色/打法的 schema。
"""
from app.shared.llm.client import (
    LlmClient,
    LlmInvalidOutput,
    LlmTimeout,
    LlmUnavailable,
    OpenAiCompatibleClient,
)

__all__ = [
    "LlmClient",
    "LlmInvalidOutput",
    "LlmTimeout",
    "LlmUnavailable",
    "OpenAiCompatibleClient",
]
