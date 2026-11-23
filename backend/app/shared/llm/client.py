"""OpenAI 兼容的 JSON 补全客户端。

为什么不用 OpenAI SDK：只需要一个 POST，多一个依赖不值得；httpx 项目里已有。
为什么只认 JSON：模型输出直接进表单，非结构化文本没法可靠回填，也校验不了。
"""
from __future__ import annotations

import json
from typing import Protocol

import httpx

from app.core.config import settings


class LlmError(Exception):
    """LLM 通道错误基类；api 层按子类映射 HTTP 状态码。"""


class LlmUnavailable(LlmError):
    """未配置 / 网络失败 / 上游 4xx-5xx。"""


class LlmTimeout(LlmError):
    """上游超时。"""


class LlmInvalidOutput(LlmError):
    """返回内容不是合法 JSON 对象。"""


class LlmClient(Protocol):
    async def complete_json(self, *, system: str, user: str) -> dict[str, object]:
        """返回一个 JSON 对象；不合法时抛 `LlmInvalidOutput`。"""


def _load_json_object(content: str) -> dict[str, object]:
    text = content.strip()
    # 模型常把 JSON 包在 ```json ... ``` 里；只剥围栏，不做宽松修补。
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```")
        text = text.removesuffix("```").strip()
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise LlmInvalidOutput(f"模型返回的不是 JSON：{text[:200]}") from exc
    if not isinstance(payload, dict):
        raise LlmInvalidOutput("模型返回的 JSON 必须是对象")
    return payload


class OpenAiCompatibleClient:
    """`{base_url}/chat/completions` 的最小实现。

    配置来自 `Settings`（`llm_base_url` / `llm_api_key` / `llm_model`），
    留空即视为未启用——调用方拿到 `LlmUnavailable` 后给用户明确提示。
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self._base_url = (base_url if base_url is not None else settings.llm_base_url).rstrip("/")
        self._api_key = api_key if api_key is not None else settings.llm_api_key
        self._model = model if model is not None else settings.llm_model
        self._timeout = timeout if timeout is not None else settings.llm_timeout_seconds

    async def complete_json(self, *, system: str, user: str) -> dict[str, object]:
        if not self._base_url or not self._model:
            raise LlmUnavailable(
                "未配置 LLM（llm_base_url / llm_model），暂时不能用 AI 生成"
            )
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
        }
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise LlmTimeout(f"LLM 超过 {self._timeout:g}s 未返回") from exc
        except httpx.HTTPError as exc:
            raise LlmUnavailable(f"LLM 请求失败：{exc}") from exc
        if response.status_code >= 400:
            # 不把上游响应体原样抛给前端：可能含账号/额度信息。
            raise LlmUnavailable(f"LLM 返回 HTTP {response.status_code}")
        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmInvalidOutput("LLM 响应缺少 choices[0].message.content") from exc
        if not isinstance(content, str):
            raise LlmInvalidOutput("LLM 返回的 content 不是文本")
        return _load_json_object(content)
