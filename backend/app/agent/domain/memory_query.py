"""查询归一化与极小同义短语扩展（跨会话检索质量的最小低成本增强）。

只解决「中文口语问法 vs 记忆文件/原话里的书面说法」这一层确定性差异：

- 归一化：NFKC + 折叠空白 + 去掉时间/人称/语气类虚词（「上次说的那个」「之前你答应我的」）；
- 扩展：一个**很小的**同义短语表（情绪好↔赚钱效应、连板高度↔空间高度、仓位上限↔最大仓位 等），
  命中某组里的某个说法时，把同组短语一起作为候选子串。

刻意**不做**分词、语义向量、同义词词典或模型调用：候选数量有上限（`MAX_QUERY_TERMS`），
匹配仍是大小写不敏感的确定性字面匹配，权限/范围/撤回/状态过滤全部由调用方原样执行。
候选只增加召回面，不参与权限判定；表小且可读，后续要换成 pg_trgm/向量时应以
`tests/test_retrieval_quality_eval.py` 的同一套问题集做对照。
"""
from __future__ import annotations

import re
import unicodedata

MAX_QUERY_TERMS = 6

#: 口语/时间/人称类虚词：只用于抽「核心检索词」，不改变原始查询本身。
_FILLER_PHRASES: tuple[str, ...] = tuple(
    sorted(
        {
            "上次说的那个",
            "上次说的",
            "上次提到过的",
            "上次提到的",
            "上次说",
            "上次提到",
            "上回说的",
            "上回说的那个",
            "上回说",
            "上回提到",
            "之前说的",
            "之前说的那个",
            "之前提到过的",
            "之前提到的",
            "之前你答应我的",
            "之前你答应过我的",
            "之前答应我的",
            "你答应我的",
            "你答应过我的",
            "你答应过",
            "答应过我的",
            "答应我的",
            "前面说过的",
            "前面说过",
            "前面提到的",
            "前面提到",
            "前面说的",
            "前面说",
            "前面你",
            "你之前说的",
            "你之前提到的",
            "你之前",
            "你自己说过",
            "你说过的",
            "你说过",
            "我说过的",
            "我说过",
            "我上次说的",
            "说过的",
            "说过",
            "说好的",
            "说好",
            "当初",
            "那会儿",
            "那个",
            "这个",
            "那些",
            "这些",
            "是什么",
            "有哪些",
            "怎么样",
            "怎么",
            "如何",
            "请问",
            "帮我",
            "告诉我",
            "关于",
            "上次",
            "上回",
            "之前",
            "以前",
            "先前",
            "当时",
            "那次",
            "曾经",
            "前几天",
            "昨天",
            "前天",
            "刚才",
            "一下",
            "还有",
            "现在",
            "到底",
            "我们",
            "你们",
            "他们",
            "自己",
            "的",
            "了",
            "吗",
            "呢",
            "吧",
            "啊",
            "呀",
            "嘛",
        },
        key=len,
        reverse=True,
    )
)

#: 同义说法分组：组内任一说法的命中会把同组其余说法加入候选（受 MAX_QUERY_TERMS 限制）。
#: 只用具体短语，不收录「情绪」「盘前」「止损」这类过宽词，避免误召回放大。
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("情绪好", "赚钱效应", "市场情绪", "情绪温度"),
    ("连板高度", "空间高度", "最高板", "空间板"),
    ("仓位上限", "最大仓位", "总仓位", "风控上限"),
    ("止损线", "止损位", "止损价"),
    ("盘前检查", "盘前清单", "开盘前检查"),
    ("封板率", "封单率"),
    ("炸板率", "开板率"),
    ("涨停池", "涨停板池"),
)

_WHITESPACE_RE = re.compile(r"\s+")
_EDGE_PUNCT = " \t\r\n,，.。!！?？:：;；、\"'“”‘’《》()（）[]【】"


def normalize_query(text: str) -> str:
    """NFKC + 折叠空白；不删词，调用方仍用它作为首个候选保留原样命中。"""
    value = unicodedata.normalize("NFKC", text or "")
    return _WHITESPACE_RE.sub(" ", value).strip()


def _strip_fillers(value: str) -> str:
    core = value
    for phrase in _FILLER_PHRASES:
        if phrase and phrase in core:
            core = core.replace(phrase, " ")
    core = _WHITESPACE_RE.sub(" ", core).strip(_EDGE_PUNCT)
    return core.strip()


def query_terms(text: str) -> tuple[str, ...]:
    """查询候选（去重、有界）：原查询归一化 → 去虚词核心 → 同义组短语。

    空查询返回空元组。候选保留原大小写（匹配方用 IGNORECASE），长度下限：
    原查询允许单字（兼容 `memory_search(q="仓")`），派生候选至少 2 字。
    """
    whole = normalize_query(text)
    if not whole:
        return ()
    ordered: list[str] = [whole]
    core = _strip_fillers(whole)
    if len(core) >= 2:
        ordered.append(core)
    folded_sources = tuple({whole.casefold(), core.casefold()})
    for group in _SYNONYM_GROUPS:
        matched = [
            alias
            for alias in group
            if any(alias.casefold() in source for source in folded_sources)
        ]
        if not matched:
            continue
        # 命中的说法本身先加（可能是去虚词后剩出的干净短语），再扩展同组其余说法。
        candidates = [*matched, *(alias for alias in group if alias not in matched)]
        ordered.extend(candidates)
    result: list[str] = []
    seen: set[str] = set()
    for term in ordered:
        key = term.casefold()
        if not term or key in seen:
            continue
        if len(term) < 2 and term != whole:
            continue
        seen.add(key)
        result.append(term)
        if len(result) >= MAX_QUERY_TERMS:
            break
    return tuple(result)
