"""token 口径：一次 run 到底算多少 token（item 111 / S1 成本计量）。

**CLI 自报的字段怎么归一，只在 `app/agent/listener/usage.py` 定义一次**——那是唯一
碰得到 CLI 输出的地方，而且随常驻包发布、不依赖服务端。这里只认**线格式**：

| 字段 | 含义 |
|---|---|
| `input` | 未命中缓存的提示词 token |
| `cache_read` | 从缓存读到的上下文 token |
| `cache_write` | 写缓存的 token |
| `output` | 输出 token |
| `total` | 四者之和 |

两家 CLI 的坑都在 listener 侧归一掉了，服务端因此只有一个加法：
Anthropic 的 `usage.input_tokens` **不含**缓存（实测 claude 2.1.331：`--resume` 第二轮
`input=198 / cache_read=32256`），OpenAI 的 `cached_input_tokens` 是 `input_tokens` 的
**子集**（实测 codex-cli 0.171.0：`input=18189 / cached=3712`）。前者的缓存在 input 之外、
后者的在 input 之内，直接相加或直接忽略都会错一倍——所以由 listener 统一折算成线格式。

预算口径：**计的是「这一轮真实过了一遍的 token 总量」**，缓存命中也算（它确实被读进
上下文、也确实按缓存价计费）。所以 `total` 是「全量上下文 + 输出」。

拿不到 usage 时 `measured=False`：`total` 是 0，但**不许当「消耗 0」**——预算侧另按
`budget.unmeasured_run_tokens` 记一笔估算（见 `budget.py`），展示侧显式写「未计量」。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """一轮 run 的 token 用量。`measured=False` 表示「没拿到」，不是「0」。"""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    measured: bool = False
    #: 数据来源：claude-result / codex-turn / claude-stream-cutoff / 空（未计量）
    source: str = ""
    #: ACP adapter 实报的上下文窗口快照（used/size）。None = 未提供，不是 0。
    context_used: int | None = None
    context_size: int | None = None
    context_source: str = ""
    context_updated_at: datetime | None = None

    @property
    def total(self) -> int:
        """预算分子：全量上下文 + 输出（口径见模块 docstring）。"""
        return self.input + self.output + self.cache_read + self.cache_write

    @classmethod
    def unmeasured(cls, source: str = "") -> TokenUsage:
        return cls(measured=False, source=source)

    def charge(self, unmeasured_run_tokens: int) -> int:
        """计入预算的总量：实测按实数，未计量按估算（**不是 0**，见模块 docstring）。"""
        return self.total if self.measured else max(0, unmeasured_run_tokens)

    @classmethod
    def legacy(cls, token_used: int) -> TokenUsage:
        """只给了总数的老调用方（旧 listener / 存量代码）：当实测值记，不编造拆分。"""
        if token_used > 0:
            return cls(input=token_used, measured=True, source="legacy")
        return cls.unmeasured("unmeasured")

    def grown(self, other: TokenUsage) -> TokenUsage:
        """取「到目前为止看到的最大快照」：流式 usage 是累计值，报的是快照不是增量。

        同一轮里 `message_start` 给 input、`message_delta` 给累计 output、`result` 给终值；
        直接覆盖会把已知的 input 抹成 0，直接相加又会把上下文算很多遍。逐项取大最稳。
        """
        ctx = {
            "context_used": other.context_used
            if other.context_used is not None
            else self.context_used,
            "context_size": other.context_size
            if other.context_size is not None
            else self.context_size,
            "context_source": other.context_source or self.context_source,
            "context_updated_at": other.context_updated_at
            if other.context_updated_at is not None
            else self.context_updated_at,
        }
        if other.measured and not self.measured:
            return replace(other, **ctx)
        if not other.measured:
            return replace(self, **ctx)
        return TokenUsage(
            input=max(self.input, other.input),
            output=max(self.output, other.output),
            cache_read=max(self.cache_read, other.cache_read),
            cache_write=max(self.cache_write, other.cache_write),
            measured=True,
            source=other.source or self.source,
            **ctx,
        )


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """一个时间窗内的用量汇总（成本视图 + 预算判定共用）。"""

    runs: int = 0
    measured_runs: int = 0
    #: 实测总量（各轮 measured 的 `TokenUsage.total` 之和）
    measured_tokens: int = 0
    #: 未计量轮次与其记账估算——**这部分不是 0**，是按每次估算记的账
    unmeasured_runs: int = 0
    unmeasured_tokens: int = 0

    @property
    def billed(self) -> int:
        """计入预算的总量（= 实测 + 未计量估算）。"""
        return self.measured_tokens + self.unmeasured_tokens

    def as_dict(self) -> dict[str, Any]:
        """进 API 的形态。`measured` 为 False 时调用方要显式写「未计量」。"""
        return {
            "runs": self.runs,
            "measured_runs": self.measured_runs,
            "measured_tokens": self.measured_tokens,
            "unmeasured_runs": self.unmeasured_runs,
            "unmeasured_tokens": self.unmeasured_tokens,
            "total_tokens": self.billed,
            "measured": self.runs == 0 or self.unmeasured_runs == 0,
        }
