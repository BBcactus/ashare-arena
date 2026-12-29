"""token 计量口径（listener 端，**随常驻包发布，不许 import 服务端内部模块**）。

两家 CLI 自报的 usage 字段**语义相反**，混算会差一倍，所以口径只在这里定义一次：

- **Anthropic（claude）**：`usage.input_tokens` **不含**缓存命中部分。实测
  （2026-11-24，claude 2.1.331）首轮 `input=22115 / cache_read=10240`，`--resume` 第二轮
  `input=198 / cache_read=32256`——第二轮只喂了一句新话，32k 上下文全从缓存读。
  所以一次请求的提示词总量 = `input + cache_creation + cache_read`。
- **OpenAI（codex）**：`cached_input_tokens` 是 `input_tokens` 的**子集**。实测
  （codex-cli 0.171.0，`codex exec --json`）`input=18189 / cached=3712`，再相加就重复计。

**对外的线格式（`wake.done` 的字段）统一成「input 不含缓存」**：

| 字段 | 含义 |
|---|---|
| `token_input` | 未命中缓存的提示词 token |
| `token_cache_read` | 从缓存读到的上下文 token（Anthropic 单列；OpenAI 从 input 里扣出来） |
| `token_cache_write` | 写缓存 token |
| `token_output` | 输出 token |
| 总量 | `input + cache_read + cache_write + output` |

这样服务端只有一个加法，不用知道对面是 claude 还是 codex。codex 的
`input_tokens` 含缓存，所以这里落库前减掉 `cached_input_tokens`。

拿不到 usage 时 `measured=False`：总量是 0，但**不许当「花 0 token」**——服务端会把
未计量的轮次按 `budget.unmeasured_run_tokens` 记一笔估算，而 `wake.done` 里一个计数
都不传就等于「未计量」。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: 与 `app/agent/listener/runner.py` 的 preset 名一致
CLI_CLAUDE = "claude"
CLI_CODEX = "codex"


def _int(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text.isdigit():
            return int(text)
    return None


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """一轮 run 的 token 用量（线格式口径见模块 docstring）。"""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    measured: bool = False
    #: 数据来源标记，落 `run_record.usage_source`：claude-result / claude-stream /
    #: codex-turn / dsh_session / claude-stream-cutoff / cutoff:* / acp / unmeasured / legacy
    source: str = ""
    #: ACP `usage_update` 上报的上下文窗口用量（used/size）。None = 该来源未提供，
    #: **不是 0**；只有 adapter 实际发了这两个整数才带。
    context_used: int | None = None
    context_size: int | None = None
    context_source: str = ""
    #: 上下文快照的到达时刻（Unix 秒，wall clock）；没有快照为 None。
    context_at: float | None = None

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write

    @classmethod
    def unmeasured(cls, source: str = "") -> TokenUsage:
        return cls(measured=False, source=source)

    @classmethod
    def from_raw(
        cls, cli: str, raw: dict[str, Any] | None, *, source: str = ""
    ) -> TokenUsage:
        """按 CLI 归一。`raw` 为空或计数全缺 → 未计量（不写 0 假装知道）。"""
        if not raw:
            return cls.unmeasured(source)
        input_tokens = _int(raw, "input_tokens")
        output_tokens = _int(raw, "output_tokens")
        if input_tokens is None and output_tokens is None:
            return cls.unmeasured(source)
        cache_read = _int(raw, "cache_read_input_tokens")
        cache_write = _int(raw, "cache_creation_input_tokens")
        if cache_read is None:
            cache_read = _int(raw, "cached_input_tokens")
        if cache_write is None:
            cache_write = _int(raw, "cache_write_input_tokens")
        input_tokens = input_tokens or 0
        if cli == CLI_CODEX:
            # OpenAI 的 cached 是 input 的子集：扣出来单列，避免服务端再加一遍
            cached = cache_read or 0
            input_tokens = max(0, input_tokens - cached)
        return cls(
            input=input_tokens,
            output=output_tokens or 0,
            cache_read=cache_read or 0,
            cache_write=cache_write or 0,
            measured=True,
            source=source or cli,
        )

    def grown(self, other: TokenUsage) -> TokenUsage:
        """取「到目前为止看到的最大快照」：流式 usage 报的是累计值，不是增量。

        同一轮里 `message_start` 先给 input、`message_delta` 给累计 output、`result`
        给终值；直接覆盖会把已知的 input 抹成 0，直接相加又会把上下文算很多遍。
        逐项取大最稳（缓存与输出都是单调不减的累计量）。
        """
        # 上下文窗口快照独立于 token 分项：DSH 只给 used/size、不给分项时
        # `measured=False` 也必须把快照留下（最新快照覆盖旧值，不是相加）。
        ctx = {
            "context_used": other.context_used
            if other.context_used is not None
            else self.context_used,
            "context_size": other.context_size
            if other.context_size is not None
            else self.context_size,
            "context_source": other.context_source or self.context_source,
            "context_at": other.context_at if other.context_at is not None else self.context_at,
        }
        if not other.measured:
            if not self.measured:
                return TokenUsage(
                    measured=False,
                    source=self.source or other.source,
                    **ctx,
                )
            return TokenUsage(
                input=self.input,
                output=self.output,
                cache_read=self.cache_read,
                cache_write=self.cache_write,
                measured=True,
                source=self.source,
                **ctx,
            )
        if not self.measured:
            return TokenUsage(
                input=other.input,
                output=other.output,
                cache_read=other.cache_read,
                cache_write=other.cache_write,
                measured=True,
                source=other.source or self.source,
                **ctx,
            )
        return TokenUsage(
            input=max(self.input, other.input),
            output=max(self.output, other.output),
            cache_read=max(self.cache_read, other.cache_read),
            cache_write=max(self.cache_write, other.cache_write),
            measured=True,
            source=other.source or self.source,
            **ctx,
        )

    def plus(self, other: TokenUsage) -> TokenUsage:
        """两次**独立调用**相加（一次 agent 回合里可能调好几次模型，各次 usage 互不覆盖）。

        与 `grown` 的分工：同一次调用内的多条快照取大（`grown`），跨调用才相加（这里）。
        混用会把上下文算很多遍，或者把前几次调用整个漏掉。
        """
        ctx = {
            "context_used": other.context_used
            if other.context_used is not None
            else self.context_used,
            "context_size": other.context_size
            if other.context_size is not None
            else self.context_size,
            "context_source": other.context_source or self.context_source,
            "context_at": other.context_at if other.context_at is not None else self.context_at,
        }
        if not other.measured:
            if not self.measured:
                return TokenUsage(measured=False, source=self.source or other.source, **ctx)
            return TokenUsage(
                input=self.input,
                output=self.output,
                cache_read=self.cache_read,
                cache_write=self.cache_write,
                measured=True,
                source=self.source,
                **ctx,
            )
        if not self.measured:
            return TokenUsage(
                input=other.input,
                output=other.output,
                cache_read=other.cache_read,
                cache_write=other.cache_write,
                measured=True,
                source=other.source or self.source,
                **ctx,
            )
        return TokenUsage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            measured=True,
            source=other.source or self.source,
            **ctx,
        )

    def wire(self) -> dict[str, int | str | float]:
        """进 `wake.done` 的字段（未计量时**只带标**，不带 0 计数）。

        上下文窗口 used/size 是独立的可选事实：只有 adapter 真报了才带，
        未报就不带（服务端保持 NULL / 展示「未提供」，绝不补 0）。
        """
        if not self.measured:
            wire: dict[str, int | str | float] = {
                "usage_source": self.source or "unmeasured"
            }
        else:
            wire = {
                "token_input": self.input,
                "token_output": self.output,
                "token_cache_read": self.cache_read,
                "token_cache_write": self.cache_write,
                "usage_source": self.source,
            }
        if self.context_used is not None and self.context_size is not None:
            wire["context_used"] = self.context_used
            wire["context_size"] = self.context_size
            if self.context_source:
                wire["context_source"] = self.context_source
            if self.context_at is not None:
                wire["context_updated_at"] = self.context_at
        return wire
