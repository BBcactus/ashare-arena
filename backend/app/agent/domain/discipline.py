"""纪律与习惯的纯领域模型（`docs/design/agent-proactive-memory.md` §5/§7.5）。

存储复用 `agent_memory_file` 主题文件 `memory/disciplines/<id>.md`，不新增记忆表：

- frontmatter 与正文固定五节（结论 / 来源 / 适用范围 / 反例 / 修订记录）给人读；
- 正文末尾的 ```` ```arena-discipline ```` JSON 块是机器可读的唯一权威版本。

四类记录职责不同（§7.7）：

- `review_suggestion` 复盘建议：待验证提醒，**不能直接执行**，也不能携带规则；
- `core_reminder` 核心提醒：用户/owner 确认过的常驻原则，同样不是硬约束；
- `check_habit` 检查习惯：带确定性检查（当前仅 `limit_up_seal_within`），在场景前实际执行并记录；
- `active_constraint` 有效约束：只是 `trade_rule` 的版本引用（`rule_id`），执行始终由交易域规则闸门负责，
  本域不复制参数、不执行。

撤销 = 写一条同 `id`、更高 `version` 的 `withdrawn` 记录；读取时只认 `memory/disciplines/` 下
服务端规范文件，普通笔记/旧摘要/相似记忆不参与生效判断，因此无法让已撤销节点复活。
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from app.agent.domain.memory_files import RESERVED_MEMORY_DIR
from app.shared.kernel.errors import InvalidArgument

#: 保留命名空间常量唯一来源在 `domain/memory_files.py`（普通写入守卫共用同一份）。
DISCIPLINE_DIR = RESERVED_MEMORY_DIR

KIND_REVIEW_SUGGESTION = "review_suggestion"
KIND_CORE_REMINDER = "core_reminder"
KIND_CHECK_HABIT = "check_habit"
KIND_ACTIVE_CONSTRAINT = "active_constraint"
DISCIPLINE_KINDS = (
    KIND_REVIEW_SUGGESTION,
    KIND_CORE_REMINDER,
    KIND_CHECK_HABIT,
    KIND_ACTIVE_CONSTRAINT,
)
KIND_LABELS = {
    KIND_REVIEW_SUGGESTION: "复盘建议（待验证）",
    KIND_CORE_REMINDER: "核心提醒",
    KIND_CHECK_HABIT: "检查习惯",
    KIND_ACTIVE_CONSTRAINT: "有效约束",
}

STATUS_ACTIVE = "active"
STATUS_WITHDRAWN = "withdrawn"
DISCIPLINE_STATUSES = (STATUS_ACTIVE, STATUS_WITHDRAWN)

SCENE_SCREEN = "screen"
SCENE_BUY = "buy"
SCENE_REVIEW = "review"
DISCIPLINE_SCENES = (SCENE_SCREEN, SCENE_BUY, SCENE_REVIEW)
SCENE_LABELS = {SCENE_SCREEN: "选股", SCENE_BUY: "买入", SCENE_REVIEW: "复盘"}

CHECK_LIMIT_UP_SEAL_WITHIN = "limit_up_seal_within"
SUPPORTED_CHECKS = (CHECK_LIMIT_UP_SEAL_WITHIN,)

MAX_DISCIPLINES = 100
MAX_TEXT_CHARS = 2000
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_BLOCK_RE = re.compile(r"```arena-discipline\s*\n(.*?)\n```", re.DOTALL)


def discipline_path(item_id: str) -> str:
    return f"{DISCIPLINE_DIR}{item_id}.md"


def _clean_text(value: Any, *, field_name: str, required: bool) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise InvalidArgument(f"{field_name} 不能为空", code="discipline.invalid")
    if len(text) > MAX_TEXT_CHARS:
        raise InvalidArgument(
            f"{field_name} 超过 {MAX_TEXT_CHARS} 字", code="discipline.invalid"
        )
    return text


def _normalize_scenes(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise InvalidArgument("scenes 必须是数组", code="discipline.invalid")
    out: list[str] = []
    for scene in raw:
        name = str(scene).strip()
        if name not in DISCIPLINE_SCENES:
            raise InvalidArgument(
                f"未知场景 {name!r}；可选 {', '.join(DISCIPLINE_SCENES)}",
                code="discipline.invalid",
            )
        if name not in out:
            out.append(name)
    return tuple(out)


def _normalize_evidence(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise InvalidArgument("evidence 必须是字符串数组", code="discipline.invalid")
    out = [str(x).strip() for x in raw if str(x).strip()]
    return tuple(x[:MAX_TEXT_CHARS] for x in out[:20])


def normalize_check_params(
    check: str, params: Mapping[str, Any] | None
) -> dict[str, int]:
    """检查参数与交易规则 `require_limit_up_within` 共用 days/min_times 口径。"""
    if check != CHECK_LIMIT_UP_SEAL_WITHIN:
        raise InvalidArgument(
            f"未知检查 {check!r}；可选 {', '.join(SUPPORTED_CHECKS)}",
            code="discipline.invalid",
        )
    raw = dict(params or {})
    unknown = set(raw) - {"days", "min_times"}
    if unknown:
        raise InvalidArgument(
            f"检查参数含未知键：{', '.join(sorted(unknown))}",
            code="discipline.invalid",
        )
    days = raw.get("days", 60)
    min_times = raw.get("min_times", 1)
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 250):
        raise InvalidArgument("days 必须是 1–250 的整数", code="discipline.invalid")
    if (
        isinstance(min_times, bool)
        or not isinstance(min_times, int)
        or not (1 <= min_times <= 20)
    ):
        raise InvalidArgument("min_times 必须是 1–20 的整数", code="discipline.invalid")
    if min_times > days:
        raise InvalidArgument("min_times 不能大于 days", code="discipline.invalid")
    return {"days": days, "min_times": min_times}


@dataclass(frozen=True, slots=True)
class DisciplineItem:
    id: str
    version: int
    kind: str
    title: str
    status: str = STATUS_ACTIVE
    source: str = "owner"
    source_ref: str = ""
    scenes: tuple[str, ...] = ()
    reason: str = ""
    counterexample: str = ""
    evidence: tuple[str, ...] = ()
    check: str | None = None
    check_params: dict[str, int] = field(default_factory=dict)
    rule_id: str | None = None
    supersedes: tuple[str, ...] = ()
    expires_on: date | None = None
    confirmed_by: str | None = None
    updated_at: str | None = None

    def with_updates(self, **changes: Any) -> DisciplineItem:
        return replace(self, **changes)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "source": self.source,
            "source_ref": self.source_ref,
            "scenes": list(self.scenes),
            "reason": self.reason,
            "counterexample": self.counterexample,
            "evidence": list(self.evidence),
            "check": self.check,
            "check_params": dict(self.check_params),
            "rule_id": self.rule_id,
            "supersedes": list(self.supersedes),
            "expires_on": self.expires_on.isoformat() if self.expires_on else None,
            "confirmed_by": self.confirmed_by,
            "updated_at": self.updated_at,
        }

    def to_payload(self) -> dict[str, Any]:
        payload = self.to_json()
        payload["kind_label"] = KIND_LABELS[self.kind]
        payload["scene_labels"] = [SCENE_LABELS[scene] for scene in self.scenes]
        return payload


def normalize_evidence(raw: Any) -> tuple[str, ...]:
    return _normalize_evidence(raw)


def build_discipline(
    *,
    item_id: str,
    kind: str,
    title: str,
    source: str,
    source_ref: str = "",
    scenes: Sequence[str] | None = None,
    reason: str = "",
    counterexample: str = "",
    evidence: Sequence[str] | None = None,
    check: str | None = None,
    check_params: Mapping[str, Any] | None = None,
    rule_id: str | None = None,
    supersedes: Sequence[str] | None = None,
    expires_on: date | None = None,
    confirmed_by: str | None = None,
    version: int = 1,
    updated_at: str | None = None,
) -> DisciplineItem:
    """构造并校验一条记录；复盘来源不允许直接产出有效约束/规则引用。"""
    if not _ID_RE.match(item_id or ""):
        raise InvalidArgument(
            "id 只能用 1–64 位小写字母、数字、下划线和连字符",
            code="discipline.invalid",
        )
    if kind not in DISCIPLINE_KINDS:
        raise InvalidArgument(
            f"未知记录类型 {kind!r}；可选 {', '.join(DISCIPLINE_KINDS)}",
            code="discipline.invalid",
        )
    if source not in {"review", "owner", "user", "agent"}:
        raise InvalidArgument("source 非法", code="discipline.invalid")
    confirmed = bool(confirmed_by)
    if (
        source == "review"
        and not confirmed
        and kind not in (KIND_REVIEW_SUGGESTION, KIND_CHECK_HABIT)
    ):
        raise InvalidArgument(
            "复盘只能形成待验证提醒或检查习惯，不能直接形成核心提醒或有效约束",
            code="discipline.review_cannot_constrain",
        )
    if source == "review" and not confirmed and rule_id:
        raise InvalidArgument(
            "复盘建议不能携带交易规则，升级约束需用户确认",
            code="discipline.review_cannot_constrain",
        )
    if kind == KIND_ACTIVE_CONSTRAINT and not rule_id:
        raise InvalidArgument(
            "有效约束必须引用一条服务端 trade_rule（rule_id）",
            code="discipline.invalid",
        )
    if kind != KIND_ACTIVE_CONSTRAINT and rule_id:
        raise InvalidArgument(
            "只有有效约束可以引用 rule_id；提醒/习惯只做提示或检查",
            code="discipline.invalid",
        )
    if check is not None:
        if kind not in (KIND_CHECK_HABIT, KIND_REVIEW_SUGGESTION):
            raise InvalidArgument(
                "只有检查习惯或复盘建议可以声明检查", code="discipline.invalid"
            )
        if kind == KIND_REVIEW_SUGGESTION and check:
            # 复盘建议可以带“建议检查什么”，但不自动执行；保留字段便于 owner 确认时沿用
            pass
        params = normalize_check_params(check, check_params)
    else:
        params = {}
        if check_params:
            raise InvalidArgument("未声明 check 时不能带 check_params", code="discipline.invalid")
    scenes_t = _normalize_scenes(list(scenes) if scenes is not None else [])
    if not scenes_t:
        raise InvalidArgument("scenes 至少选一个场景", code="discipline.invalid")
    sc = [str(x).strip() for x in (supersedes or []) if str(x).strip()]
    if item_id in sc:
        raise InvalidArgument("不能 supersedes 自己", code="discipline.invalid")
    return DisciplineItem(
        id=item_id,
        version=max(1, int(version)),
        kind=kind,
        title=_clean_text(title, field_name="title", required=True),
        status=STATUS_ACTIVE,
        source=source,
        source_ref=_clean_text(source_ref, field_name="source_ref", required=False),
        scenes=scenes_t,
        reason=_clean_text(reason, field_name="reason", required=False),
        counterexample=_clean_text(counterexample, field_name="counterexample", required=False),
        evidence=normalize_evidence(list(evidence) if evidence is not None else []),
        check=check,
        check_params=params,
        rule_id=rule_id,
        supersedes=tuple(dict.fromkeys(sc)),
        expires_on=expires_on,
        confirmed_by=confirmed_by,
        updated_at=updated_at,
    )


def render_discipline_file(item: DisciplineItem) -> str:
    """渲染为记忆主题文件：frontmatter + 五节正文 + 机器块。"""
    updated = item.updated_at or ""
    updated_day = updated[:10] if updated else ""
    status = "active" if item.status == STATUS_ACTIVE else "outdated"
    lines = [
        "---",
        f"title: {item.title}",
        f"description: {KIND_LABELS[item.kind]} · {'、'.join(SCENE_LABELS[scene] for scene in item.scenes)}",
        f"status: {status}",
        f"updated: {updated_day}",
        f"tags: [discipline, {item.kind}]",
        "related: []",
        "---",
        "",
        "## 结论",
        item.title,
        "",
        "## 来源",
        f"{item.source} {item.source_ref}".strip(),
        "",
        "## 适用范围",
        f"场景：{', '.join(item.scenes)}" if item.scenes else "未指定",
    ]
    if item.check:
        lines.append(
            f"检查：{item.check} days={item.check_params.get('days')} "
            f"min_times={item.check_params.get('min_times')}"
        )
    if item.rule_id:
        lines.append(f"规则：{item.rule_id}（执行以交易域规则闸门为准）")
    if item.reason:
        lines.append(f"原因：{item.reason}")
    if item.expires_on:
        lines.append(f"有效期至：{item.expires_on.isoformat()}")
    lines += ["", "## 反例", item.counterexample or "暂无", "", "## 修订记录", ""]
    lines.append(
        f"- v{item.version} {updated_day} {item.status}（{item.source}"
        f"{'，' + item.confirmed_by if item.confirmed_by else ''}）"
    )
    if item.status == STATUS_WITHDRAWN:
        lines.append("  - 已明确撤销；旧版本不再生效，需重新授权才能恢复。")
    body = "\n".join(lines)
    payload = json.dumps(item.to_json(), ensure_ascii=False, sort_keys=True, indent=2)
    return f"{body}\n\n```arena-discipline\n{payload}\n```\n"


def parse_discipline_file(content: str) -> DisciplineItem | None:
    """解析规范目录下的记忆文件；非规范文件返回 None（不猜测、不复活）。"""
    match = _BLOCK_RE.search(content or "")
    if match is None:
        return None
    try:
        raw = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    item_id = raw.get("id")
    if not isinstance(item_id, str):
        return None
    try:
        item = build_discipline(
            item_id=item_id,
            kind=str(raw.get("kind") or ""),
            title=str(raw.get("title") or ""),
            source=str(raw.get("source") or ""),
            scenes=list(raw.get("scenes") or []),
            reason=str(raw.get("reason") or ""),
            counterexample=str(raw.get("counterexample") or ""),
            evidence=list(raw.get("evidence") or []),
            check=raw.get("check"),
            check_params=raw.get("check_params") or {},
            rule_id=raw.get("rule_id"),
            supersedes=list(raw.get("supersedes") or []),
            expires_on=_parse_day(raw.get("expires_on")),
            confirmed_by=raw.get("confirmed_by"),
            version=int(raw.get("version") or 1),
            updated_at=raw.get("updated_at"),
        )
    except (InvalidArgument, TypeError, ValueError):
        return None
    status = raw.get("status")
    if status == STATUS_WITHDRAWN:
        item = replace(item, status=STATUS_WITHDRAWN)
    elif status != STATUS_ACTIVE:
        return None
    return replace(item, source_ref=str(raw.get("source_ref") or ""))


def _parse_day(raw: Any) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def load_discipline_items(files: Sequence[Any]) -> list[DisciplineItem]:
    """从记忆文件快照（含 path/content 属性或 dict）解析规范目录中的记录。"""
    found: dict[str, DisciplineItem] = {}
    for file in files:
        if isinstance(file, Mapping):
            path = str(file.get("path") or "")
            content = str(file.get("content") or "")
        else:
            path = str(getattr(file, "path", ""))
            content = str(getattr(file, "content", ""))
        if not path.startswith(DISCIPLINE_DIR) or not path.endswith(".md"):
            continue
        item = parse_discipline_file(content)
        if item is None:
            continue
        if path != discipline_path(item.id):
            continue
        existing = found.get(item.id)
        if existing is None or item.version >= existing.version:
            found[item.id] = item
    return sorted(found.values(), key=lambda x: x.id)


def is_expired(item: DisciplineItem, today: date) -> bool:
    return item.expires_on is not None and item.expires_on < today


def effective_disciplines(
    items: Sequence[DisciplineItem], *, scene: str, today: date
) -> list[DisciplineItem]:
    """场景直取有效项：不依赖向量/历史相似度/跨会话恢复。

    生效条件：status=active、scene 命中、未过期、未被另一条 active 记录 supersedes。
    已撤销的旧版本即便还被别的笔记引用也不在规范目录/生效集合里。
    """
    if scene not in DISCIPLINE_SCENES:
        raise InvalidArgument(
            f"未知场景 {scene!r}；可选 {', '.join(DISCIPLINE_SCENES)}",
            code="discipline.invalid",
        )
    active = [
        it for it in items if it.status == STATUS_ACTIVE and not is_expired(it, today)
    ]
    superseded = {sid for it in active for sid in it.supersedes}
    out = [
        it
        for it in active
        if it.id not in superseded and (not it.scenes or scene in it.scenes)
    ]
    return sorted(out, key=lambda x: (x.kind, x.id))


def split_by_kind(items: Sequence[DisciplineItem]) -> dict[str, list[DisciplineItem]]:
    grouped: dict[str, list[DisciplineItem]] = {kind: [] for kind in DISCIPLINE_KINDS}
    for item in items:
        grouped[item.kind].append(item)
    return grouped
