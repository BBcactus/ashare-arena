"""竞技用例：创建赛事 / 报名 / 排行榜。

数字归工具：净值、收益率、奖金都由这里算好再给前端；agent 只负责交易。
缺数据写 `gap`（账户还没建、行情拿不到），不当 0。
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.competition.application.audit import AuditRegistrar
from app.competition.domain.account_name import contest_account_name
from app.competition.domain.contest_params import (
    ACCOUNT_RULES_KEY,
    RULE_FLAT_KEYS,
    apply_contest_params,
    contest_account_rules,
    validate_contest_params,
)
from app.competition.domain.contest_prompt import (
    CONTEST_PROMPT_VERSION,
    PROMPT_EDITABLE_STATUSES,
    effective_contest_prompt,
    effective_contest_prompt_version,
    prompt_editable,
    render_contest_prompt,
    rules_summary,
)
from app.competition.domain.models import (
    COMPETING_ENTRY_STATUSES,
    CONTEST_ANNOUNCED_EVENT,
    CONTEST_AUTONOMY_EVENTS,
    DEFAULT_PARAMS,
    DURATION_DAYS,
    ZERO,
    AgentRecord,
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
    canonical_stale_codes,
    quote_missing_gaps,
)
from app.competition.domain.ports import (
    AgentBrief,
    AgentDirectoryPort,
    ContestAccountRelease,
    ContestRepositoryPort,
    PoolFeeRefund,
    TradingAccountPort,
)
from app.competition.domain.ranking import contest_rank_key
from app.competition.domain.subscription import CONTEST_SUBSCRIPTION_EVENTS
from app.competition.domain.visibility import contest_visibility
from app.marketdata.domain.ports import TradingCalendarPort
from app.marketdata.domain.trading_days import (
    is_trading_day as offline_is_trading_day,
)
from app.marketdata.domain.trading_days import (
    previous_trading_day as offline_previous_trading_day,
)
from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
)
from app.shared.kernel.result import ok
from app.shared.kernel.time import CN_TZ, REFLECT_AT, now_cn, to_beijing_iso, trade_date_of

MAX_CONTESTS_PER_LIST = 200
MAX_LEADERBOARD_ROWS = 200

#: 已建户后锁定的 params 键：账户规则的快照面（旧平铺键 + 新结构整块）。
#: 取 `RULE_FLAT_KEYS` 全集而不是手写——审计 P2-03 的根因正是手写清单漏了 `forbidden`。
_LOCKED_RULE_KEYS: frozenset[str] = frozenset({*RULE_FLAT_KEYS, ACCOUNT_RULES_KEY})


def _contest_rules_spec(contest: Contest) -> dict[str, object]:
    """把赛制参数转成账户规则入参（item 275 S3 / 360）。

    `contest.params` 是唯一事实源，账户规则只是报名时的快照。映射本身在
    `competition.domain.contest_params`（与账户配置同构、同一份校验），这里只负责
    取 `AccountRules.to_payload()`——比赛账户预分配与账户自助配置落到同一结构上。
    """
    return contest_account_rules(contest.params).to_payload()


logger = logging.getLogger(__name__)


def _validated_prompt(text: str | None) -> str:
    """提示词文本校验：空/纯空白一律 422，不做「静默退回模板」的兜底。

    返回原文（不 strip）：落库的是管理员提交的那份，展示与导出不改字。
    """
    if text is None or not text.strip():
        raise InvalidArgument("提示词不能为空", code="contest.prompt_empty")
    return text


def _ensure_prompt_ready_to_start(contest: Contest) -> None:
    """开赛闸门（item 365）：没有提示词就没有赛制，agent 拿不到规则不能开赛。

    - 本功能上线前建的老场次（`prompt_text` / `prompt_version` 均为 None）会在
      开赛下发时由 `AnnounceContest` 按模板补绑，等价于「有规则」，放行；
    - 显式存了空白正文（`""` / 纯空白）的场次拒绝，422 `contest.prompt_empty`，
      与编辑入口同一错误码与文案。
    """
    if contest.prompt_text is None and contest.prompt_version is None:
        return
    if contest.prompt_text is None or not contest.prompt_text.strip():
        raise InvalidArgument("开赛前必须填写比赛提示词", code="contest.prompt_empty")


def _ensure_prompt_editable(contest: Contest) -> None:
    """提示词只在未开赛（草稿/发布/报名中）可改；否则 409。"""
    phase = contest.phase(trade_date_of(now_cn()))
    if phase in PROMPT_EDITABLE_STATUSES:
        return
    if phase in (ContestStatus.RUNNING, ContestStatus.SETTLING):
        raise Conflict("已开赛不可改", code="contest.prompt_locked", detail={"status": phase.value})
    raise Conflict(
        "赛事已结束/已取消，不可修改提示词",
        code="contest.prompt_locked",
        detail={"status": phase.value},
    )


def _validate_prize_split(prize_split: list[float], *, existing_tiers: int = 0) -> None:
    """奖金档位校验（审计 P2-09；PR #313 评审 P2-1/P2-3 口径修正）。

    **口径按真实展示与发奖面写**：排行榜接口单次最多返回 `MAX_LEADERBOARD_ROWS(200)` 行
    （`limit` 的**上限**；默认 `limit=50`、当前前端也不传 limit，所以 51~200 名要更大 limit
    才看得到，201 名之后无接口可取），而结算按**全量**排名与 `prize_split` 档位发奖。奖档超出
    接口可返回的最大名次就是「发了钱却在榜上取不到」，因此：

    - 至少 1 档（0 档在领域层不合法，这里给明确 `contest.prize_split_empty`，不静默换默认）；
    - 新增/增长不得超过 `MAX_LEADERBOARD_ROWS`；
    - **存量 >200 档赛事 grandfather**：允许维持或缩短（`tiers ≤ existing_tiers`），只有再增长才拦。
      否则历史 >200 档赛事开赛后会被「改赛 422 + 缩短又撞费用锁定」双向锁死（评审 P2-1）。
      存量 >200 档照常按全量发奖，结算侧记 `settlement.prize_tiers_beyond_board` gap 使其可见。
    """
    tiers = len(prize_split)
    if tiers == 0:
        raise InvalidArgument("奖金分配至少要 1 档", code="contest.prize_split_empty")
    # 合计校验（四轮补单 P1）：Decimal 精确求和，入口零容差。旧实现 `sum(float) > 1.0001`
    # 会放行 [0.33336]×3（合计 1.00008），而结算按逐档量化发钱就是超池真金超发
    # （池 100.00 → 33.34×3=100.02）。容差只留在领域读守卫里兼容存量行
    # （`models.Contest.__post_init__`，收紧它会让旧行读取即 500），发钱侧另有
    # 结算硬闸 `settlement.prize_split_overpays` 兜底——容差不作用于钱。
    total = sum((Decimal(str(s)) for s in prize_split), Decimal(0))
    if total > Decimal(1):
        raise InvalidArgument(
            f"奖金分配比例合计为 {total}，超过 1（Decimal 精确求和）",
            code="contest.prize_split_sum_exceeds_one",
        )
    if tiers > MAX_LEADERBOARD_ROWS and tiers > existing_tiers:
        raise InvalidArgument(
            f"奖金分配档位数（{tiers}）不能超过排行榜接口可返回的名次上限"
            f"（{MAX_LEADERBOARD_ROWS}）",
            code="contest.prize_split_too_long",
        )


# 金额列 `AMOUNT = Numeric(18,2)` 的可记账上界：整数部分 16 位（评审 P3-1）。
_MAX_ACCOUNTABLE = Decimal("1E16")


def _validated_amount(value: object, *, field: str) -> Decimal:
    """金额输入必须落进存储精度 `AMOUNT = Numeric(18,2)`（四轮补单 P2）。

    旧入口接受任意小数位（`entry_fee=100.005`），落库由数据库静默舍入，而回执拿
    的是内存 Decimal——「看到的金额」与「存下的金额」可能不是一个数。入口统一
    改精确口径：小数位超过 2 位直接 422（不静默舍入，钱不让数据库改写法），
    合格值归一到分位量化（100.1 → 100.10，值不变、形态进库即所见）。

    五轮评审 P3-1：`1e30` 这类有限大值过去在 quantize 处裸抛 `InvalidOperation`
    （33 位有效数字 > decimal 上下文精度 28）变 500；`1e20` 能量化却超出列容量，
    落库才炸 DataError——同为 500。先校记账上界再 quantize，且 quantize 也在
    try 内，两类统一按 422 `contest.amount_invalid` 拒。
    """
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidArgument(
            f"{field}不是合法数字（{value!r}）", code="contest.amount_invalid"
        ) from exc
    if not amount.is_finite():
        raise InvalidArgument(f"{field}必须是有限数字", code="contest.amount_invalid")
    # Numeric(18,2)：整数部分最多 16 位，可记账上界 10^16−0.01；界外连量化都不必做。
    if abs(amount) >= _MAX_ACCOUNTABLE:
        raise InvalidArgument(
            f"{field}超出可记账金额范围（Numeric(18,2)，< 10^16）：{amount}",
            code="contest.amount_invalid",
        )
    try:
        quantized = amount.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidArgument(
            f"{field}无法量化到分位（{amount}）", code="contest.amount_invalid"
        ) from exc
    if quantized != amount:
        # 按数值判定而非写法判定：100.500 只是尾零写法，归一放行；100.005 是真实的
        # 亚分位金额，落库必被舍入，直接拒。
        raise InvalidArgument(
            f"{field}小数位超过 2 位（{amount}）：金额按分记账（Numeric(18,2)），请改到分位",
            code="contest.amount_precision",
        )
    return quantized


class CreateContest:
    """owner 建赛事：赛制参数全字段可配，未给的取默认值。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        name: str,
        start_date: date,
        duration: Duration | str = Duration.SEASON_90,
        end_date: date | None = None,
        entry_fee: Decimal = Decimal("10000.00"),
        eligibility: Eligibility | str = Eligibility.OPEN,
        initial_capital: Decimal = Decimal("100000.00"),
        prize_pool: Decimal | None = None,
        prize_split: list[float] | None = None,
        params: dict | None = None,
        prompt_text: str | None = None,
    ) -> dict:
        dur = Duration(duration)
        end = end_date or (start_date + timedelta(days=DURATION_DAYS[dur]))
        merged = dict(DEFAULT_PARAMS)
        if params:
            # 认识的键才落库（评审 P3-5）：不认识的顶层键过去会原样存进去，
            # 读侧按 account_rules 取值 → 静默无效的配置留在库里骗后来者。
            validate_contest_params(params)
            merged.update(params)
        # 管理员传了自定义提示词（如从预设模板选一份改过）就用它，不再渲染模板；
        # 传了空串 = 明确的非法输入，不静默退回模板。
        custom_prompt = _validated_prompt(prompt_text) if prompt_text is not None else None
        # 传了空列表 = 明确的非法输入（0 档），不再静默换默认三档；未传才用默认。
        split = list(prize_split) if prize_split is not None else [0.5, 0.3, 0.2]
        _validate_prize_split(split, existing_tiers=0)
        # 金额入口精度（四轮补单 P2）：超两位小数直接 422，合格值归一到分位。
        fee = _validated_amount(entry_fee, field="报名费")
        capital = _validated_amount(initial_capital, field="初始资金")
        pool = (
            _validated_amount(prize_pool, field="奖金池")
            if prize_pool is not None
            else Decimal("0.00")
        )
        try:
            contest = Contest(
                id=None,
                name=name.strip(),
                start_date=start_date,
                end_date=end,
                duration=dur,
                status=ContestStatus.APPLYING,
                entry_fee=fee,
                eligibility=Eligibility(eligibility),
                initial_capital=capital,
                prize_pool=pool,
                prize_split=split,
                params=merged,
            )
        except ValueError as exc:  # 领域不变量（日期 / 奖金比例 / 初始资金）
            raise InvalidArgument(str(exc)) from exc
        created = await self.repo.create_contest(contest)
        # 建行拿到 id 后再渲染：提示词里要写 contest_id。渲染结果与版本一起落库，
        # 之后模板升级不会改掉本场那版（见 domain/contest_prompt.py）。
        # 管理员传了 prompt_text 时以传入原文为准（版本仍记当前模板版本）。
        created.prompt_version = CONTEST_PROMPT_VERSION
        created.prompt_text = (
            custom_prompt if custom_prompt is not None else render_contest_prompt(created)
        )
        await self.repo.save_contest(created)
        await self.repo.commit()
        # 回执 = 真读回（五轮评审 P3-2）：`get_contest` 走 `session.get`，命中身份
        # 映射就不发 SQL、返回内存对象——`expire_on_commit=False` 下只要该行还被
        # 会话强引用着，库端改写就看不见；过去「恰好读到库值」是行对象被 GC、
        # 弱引用映射条目失效的巧合，不是保证。改用 `get_contest_refreshed`
        # （新 SELECT + populate_existing，与 F-A4 `get_entry_refreshed` 同口径），
        # 「看到的 = 库里存的」才无条件成立（防入口变宽 / 库端改写）。
        stored = (
            await self.repo.get_contest_refreshed(created.id)
            if created.id is not None
            else None
        )
        return (stored or created).to_payload(trade_date_of(now_cn()))


class UpdateContest:
    """管理员改赛事（仅开赛前、且没人报名时改钱相关字段）。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        contest_id: int,
        name: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        entry_fee: Decimal | None = None,
        eligibility: Eligibility | str | None = None,
        initial_capital: Decimal | None = None,
        prize_split: list[float] | None = None,
        params: dict | None = None,
        prompt_text: str | None = None,
    ) -> dict:
        # 行锁 + 锁内重读（G9）：与 SettleContest 共用同一把赛事行锁，避免锁外读到的
        # `settled_at=None` 在结算提交后被整行写回、把幂等锚点抹掉（roadmap #20 同类）。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        if contest.settled_at is not None:
            raise Conflict("已结算的赛事不可修改", code="contest.settled")
        current_phase = contest.phase(trade_date_of(now_cn()))
        # 赛末/终态不再允许改 end_date（PR #318 评审 F6）：否则管理员可以把赛期改到
        # 「有快照的一天」绕过末日校验，等于改写比赛结果；其他字段不受影响。
        # CANCELLED 一并锁（四轮评审 F-A12）：它是终态，且已取消赛事的榜单按
        # `trade_date <= end_date` 读冻结快照（_FROZEN_STATUSES 含 CANCELLED）——
        # 终态后再改 end_date 会改写已定格榜单能看到哪些快照，与 F6 的「终态不可改」同源。
        if (
            end_date is not None
            and end_date != contest.end_date
            and current_phase
            in (
                ContestStatus.SETTLING,
                ContestStatus.FINISHED,
                ContestStatus.ARCHIVED,
                ContestStatus.CANCELLED,
            )
        ):
            raise InvalidArgument(
                "赛末/已结束赛事不可再改结束日期",
                code="contest.end_date_locked",
                detail={
                    "contest_id": contest_id,
                    "phase": current_phase.value,
                    "start_date": contest.start_date.isoformat(),
                    "end_date": contest.end_date.isoformat(),
                    "requested_end_date": end_date.isoformat(),
                },
            )
        # 提示词只允许未开赛时改（item 358）：已开赛的场次规则已下发给 agent，
        # 再改会和已下发的那份分叉，只能开新赛事。
        if prompt_text is not None:
            _ensure_prompt_editable(contest)
            prompt_text = _validated_prompt(prompt_text)
        # 名称/赛期/赛制参数赛前赛后都能改；费用与初始资金属于开赛前条款，开赛后锁死。
        structural = any(
            value is not None
            for value in (start_date, entry_fee, eligibility, initial_capital, prize_split)
        )
        if structural and current_phase is not ContestStatus.APPLYING:
            raise Conflict(
                "开赛后只能改名称/结束日期/赛制参数（费用与初始资金已锁定）",
                code="contest.already_started",
            )

        entries = await self.repo.count_entries(contest_id)
        if entries and (entry_fee is not None or initial_capital is not None):
            raise Conflict("已有报名，不能再改报名费/初始资金", code="contest.has_entries")
        if params:
            validate_contest_params(params)
        # 账户规则走 `AccountRules` 上的局部更新：直接 `dict.update` 会被旧的
        # `account_rules` 块盖回去（块优先于平铺键），PATCH 静默无效。
        merged = apply_contest_params(contest.params, params) if params else dict(contest.params)
        if entries and params:
            # 账户规则是报名时的快照（设计 §5.3）：已建户后**任何**会改动 AccountRules
            # 的 PATCH 都会让同赛不同 agent 的规则分叉，一律拒绝。显式键只用于错误详情，
            # 规则值对比兜住未来新增的键与写法（审计 P2-03：平铺 `forbidden` 曾在锁外）。
            locked = sorted(_LOCKED_RULE_KEYS & params.keys())
            rules_changed = (
                contest_account_rules(contest.params).to_payload()
                != contest_account_rules(merged).to_payload()
            )
            if locked or rules_changed:
                raise Conflict(
                    "已有报名，不能再改赛制四档或板块/禁买/打法（账户规则是报名时的快照）",
                    code="contest.has_entries",
                    detail={"locked": locked or sorted(params.keys())},
                )

        # 金额入口精度（四轮补单 P2）：同 CreateContest，超两位小数 422、合格值归一分位。
        fee_new = (
            _validated_amount(entry_fee, field="报名费") if entry_fee is not None else None
        )
        capital_new = (
            _validated_amount(initial_capital, field="初始资金")
            if initial_capital is not None
            else None
        )
        # 只在本次确实要改奖档时校验新值（评审 P2-1：不传 prize_split 时别再拿库里的存量值拦人，
        # 否则历史 >200 档赛事开赛后连改名都被 422 锁死、缩短又被费用锁定挡回，无出口）。
        if prize_split is not None:
            _validate_prize_split(
                list(prize_split), existing_tiers=len(contest.prize_split)
            )
        try:
            # 先构造候选对象跑领域不变量，校验通过才写回，避免校验失败留下半改状态
            candidate = Contest(
                id=contest.id,
                name=(name or contest.name).strip(),
                start_date=start_date or contest.start_date,
                end_date=end_date or contest.end_date,
                duration=contest.duration,
                status=contest.status,
                entry_fee=(
                    fee_new if fee_new is not None else contest.entry_fee
                ),
                eligibility=(
                    Eligibility(eligibility) if eligibility is not None else contest.eligibility
                ),
                initial_capital=(
                    capital_new
                    if capital_new is not None
                    else contest.initial_capital
                ),
                prize_pool=contest.prize_pool,
                prize_split=(
                    list(prize_split) if prize_split is not None else list(contest.prize_split)
                ),
                params=merged,
                settled_at=contest.settled_at,
            )
        except ValueError as exc:
            raise InvalidArgument(str(exc)) from exc

        contest.name = candidate.name
        contest.start_date = candidate.start_date
        contest.end_date = candidate.end_date
        contest.entry_fee = candidate.entry_fee
        contest.eligibility = candidate.eligibility
        contest.initial_capital = candidate.initial_capital
        contest.prize_split = candidate.prize_split
        contest.params = candidate.params
        if prompt_text is not None:
            # 改了正文就是新的一版：版本 +1，agent 侧提示词签名随之变化，
            # listener 会把新文本带进下一次唤醒（见 shared/kernel/prompt_key.py）。
            contest.prompt_version = (contest.prompt_version or 0) + 1
            contest.prompt_text = prompt_text
        await self.repo.save_contest(contest)
        await self.repo.commit()
        # 回执读回持久化行（同 CreateContest，补单 P2）。
        stored = await self.repo.get_contest(contest_id)
        return (stored or contest).to_payload(trade_date_of(now_cn()))


class CancelContest:
    """管理员取消赛事：未结算才能取消；已报名的退报名费、本金全额回流并清空奖金池。

    收口对象是「所有带账户的报名」，不只 ACTIVE（item 379）：旧代码退赛/淘汰只改
    状态不归档账户，整场取消时若只处理 ACTIVE，这些账户会永远 active、本金永远
    占着池子。报名费仍只退 ACTIVE（已退赛的不退报名费），非 ACTIVE 只补账户收口。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
        extra_audits: tuple[AuditRecord, ...] = (),
    ) -> None:
        self.repo = repo
        self.trading = trading
        # 审计登记（评审 F1）：写在「终态 + 清池」那次提交之前，与不可逆状态同事务。
        self.audits = audits
        # 委托入口（`TransitionContest` 走 `/transition` 取消）另带一条自己的审计：
        # 它没有自己的提交点，只能随本事务一起落，否则又退回「业务已提交、审计二次提交」
        # 的崩溃窗口（评审返工 N2）。
        self.extra_audits = extra_audits

    async def execute(self, *, contest_id: int, reason: str = "") -> dict:
        # 与结算抢同一把行锁：取消与结算只能有一个先完成，另一个看到已变更的状态。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        # 与 TransitionContest 的取消分支同一口径：已结束/已归档/已取消都不再退钱。
        if (
            contest.settled_at is not None
            or contest.status in (ContestStatus.FINISHED, ContestStatus.ARCHIVED)
        ):
            raise Conflict("已结算/已归档的赛事不可取消", code="contest.settled")
        if contest.status is ContestStatus.CANCELLED:
            # 幂等 / 补偿（PR #312 评审 P2-1）：上次取消可能已把「终态 + 清池」提交、退费段
            # 却中途中断（崩溃 / 单笔失败被跳过）。对「取消态且带账户」的报名按业务键净额
            # 重试退费（已退的是空操作），补上未退的缺口，而不是让缺口永远悬着。
            return await self._reconcile_cancelled(contest, reason)

        entries = await self.repo.list_entries(contest_id)
        # 第一遍：先收口全部账户（可重入），一分报名费都不退。
        # 顺序的理由（审计 P2-4 / roadmap #28）：退报名费与 release 账户是两段独立提交的
        # 真事务，先收口、后统一退费才能保证「收口抛错时退费一笔都没发生」。
        # 重试取消时 release 幂等（已归档账户空操作），再进入后续阶段即可自愈。
        gaps: list[str] = []
        released: list[dict] = []
        for entry in entries:
            # 已取消/已拒绝的报名没有账户也没有可退的钱，重放没有意义。
            if entry.status in (EntryStatus.CANCELLED, EntryStatus.REJECTED):
                continue
            # item 379：不看报名状态——旧代码退赛/淘汰留下的未归档账户也在这里收口。
            if entry.account_id is not None:
                outcome = await self.trading.release_contest_account(
                    entry.account_id,
                    note=f"contest:{contest_id}:cancelled",
                    dedupe_prefix=f"contest:{contest_id}:cancelled:{entry.agent_id}",
                )
                if outcome is not None:
                    # 回执透传（评审 P3-1）：折算按陈旧快照价、行情缺失这类钱数疑点
                    # 必须在取消回执里可见，不能像过去那样把 release 回执整个丢掉。
                    released.append({"agent_id": entry.agent_id, **outcome.to_payload()})
                    gaps.extend(outcome.gaps)
        # 第二遍（状态先行，PR #312 评审 P2-1）：先把 entry 终态 + 赛事 cancelled +
        # 奖金池清零放进**同一个 repo 事务提交**。此后结算入口对已取消赛事 409，
        # 不会再出现「取消失败 → 直接结算 → 按虚高奖金池发奖 / 整体滞留到不可逆终态」；
        # 资金侧的报名费即便随后中断，缺口只表现为「已扣未退」，由流水可对账。
        refund_targets = [
            entry
            for entry in entries
            if entry.status is EntryStatus.ACTIVE and contest.entry_fee > 0
        ]
        cancelled_here = 0
        for entry in entries:
            if entry.status in (EntryStatus.CANCELLED, EntryStatus.REJECTED):
                continue
            if entry.status is EntryStatus.PENDING_APPROVAL:
                # 审批中的报名从没被接受过（没扣费、没账户）：赛事取消后不能永远停在
                # 「待审批」（审计 P2-11），置 cancelled 并写理由，不算退款成功。
                entry.status = EntryStatus.CANCELLED
                entry.reason = reason or "赛事取消"
                cancelled_here += 1
                await self.repo.save_entry(entry)
            elif entry.status is EntryStatus.ACTIVE:
                entry.status = EntryStatus.CANCELLED
                entry.reason = reason or "赛事取消"
                cancelled_here += 1
                await self.repo.save_entry(entry)
            # 已退赛/淘汰：保留原终态，只补账户收口（第一遍已做）
        contest.status = ContestStatus.CANCELLED
        contest.prize_pool = ZERO
        await self.repo.save_contest(contest)
        # 审计与「终态 + 清池」同事务（评审 F1）：这条提交一旦落库就不可逆，崩溃窗口里
        # 若没有审计，操作者身份永久丢失。退费发生在它之后的补偿事务里，因此这条审计
        # 记的是本次取消收口的报名数与应退笔数，退费结果由 contest.cancelled 事件承载。
        if self.audits is not None:
            await self.repo.record_audit(
                self.audits.cancel(
                    {
                        "reason": reason or "赛事取消",
                        "entries": len(entries),
                        "cancelled_entries": cancelled_here,
                        "refund_targets": len(refund_targets),
                    }
                )
            )
        # 委托入口（`/transition` 取消）自带的那条审计随同一事务落，不再有二次提交窗口。
        for record in self.extra_audits:
            await self.repo.record_audit(record)
        await self.repo.commit()  # 终态 + 清池先落库（不可逆的安全侧）

        # 第三遍：逐笔退费。单笔失败/无归属池不抛错——记失败并继续，避免一个坏报名把
        # 整场取消卡死在半途（缺口 = 「已扣未退」，由重试取消的补偿段与对账兜底）。
        refunded, already_refunded, refund_failed = await self._refund_entry_fees(
            contest, refund_targets
        )
        gaps.extend(f"agent:{agent_id}.refund_failed" for agent_id in refund_failed)
        await self.repo.emit(
            NewEvent(
                type="contest.cancelled",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "reason": reason or "赛事取消",
                    "refunded": refunded,
                    "already_refunded": already_refunded,
                    "refund_failed": [str(agent_id) for agent_id in refund_failed],
                },
                dedupe_key=f"contest:{contest_id}:cancelled",
                origin="rule",
                as_of=now_cn(),
            )
        )
        await self.repo.commit()
        payload = {
            **contest.to_payload(trade_date_of(now_cn())),
            "refunded": refunded,
            "released": released,
        }
        if already_refunded:
            payload["already_refunded"] = already_refunded
        if refund_failed:
            payload["refund_failed"] = [str(agent_id) for agent_id in refund_failed]
        if gaps:
            payload["gaps"] = list(dict.fromkeys(gaps))
        return payload

    async def _refund_entry_fees(
        self, contest: Contest, entries: list[ContestEntry]
    ) -> tuple[int, int, list[UUID]]:
        """逐笔按业务键净额退报名费；单笔失败跳过并返回失败的 agent，不抛错（P2-1）。

        返回 `(本次实退, 已退空操作, 失败)`——「已退空操作」单列（四轮评审 F-A10）：
        旧 bool 口径里 NOOP 也算成功，重试取消的补偿段会把没发生的退款计进
        `refunded`，回执与审计凭空多笔数，对账时「退了两次」的假象比缺口更难查。
        """
        refunded = 0
        already = 0
        failed: list[UUID] = []
        for entry in entries:
            try:
                principal_id = await self.trading.user_principal(entry.agent_id)
                if principal_id is None:
                    failed.append(entry.agent_id)
                    continue
                outcome = await self.trading.refund_pool_fee(
                    principal_id,
                    contest.entry_fee,
                    note=f"contest:{contest.id}:entry:refund",
                    # 扣费/退款共用业务键：退款后重试必须重新扣费（审计 P1-06）
                    dedupe_key=f"contest:{contest.id}:entry:{entry.agent_id}",
                )
                if outcome is PoolFeeRefund.MOVED:
                    refunded += 1
                elif outcome is PoolFeeRefund.NOOP:
                    already += 1
                else:
                    failed.append(entry.agent_id)
            except Exception:  # 单笔退费失败不盖住整场，记失败继续
                logger.exception(
                    "取消赛事退费失败 contest=%s agent=%s", contest.id, entry.agent_id
                )
                failed.append(entry.agent_id)
        return refunded, already, failed

    async def _reconcile_cancelled(self, contest: Contest, reason: str) -> dict:
        """已取消赛事的退费补偿（P2-1）：对「取消态且带账户」的报名按净额重试退费。

        `status=cancelled 且 account_id 非空` 就是「取消时曾是 ACTIVE」的报名（pending
        撤回没有账户；退赛/淘汰保留原状态、本就不退报名费）；owner 开赛前 CancelEntry
        也是取消态带账户，但它已用同一业务键退过费，净额幂等 → 空操作。
        """
        entries = await self.repo.list_entries(contest.id or 0)
        targets = [
            entry
            for entry in entries
            if entry.status is EntryStatus.CANCELLED
            and entry.account_id is not None
            and contest.entry_fee > 0
        ]
        refunded, already_refunded, failed = await self._refund_entry_fees(
            contest, targets
        )
        # 补发取消事件（PR #312 评审 P3-i）：正常路径在退费段之后才 emit `contest.cancelled`，
        # 若那次在「终态+清池已提交、emit 之前」崩溃，重试只会进到这里、事件永久缺失。
        # 与首次取消共用 dedupe_key，重复补发被事件中枢幂等拦掉——这里无条件补投，
        # 已发过的不会二次投递，漏发的会补上（钱安全，通知/审计不再留缺口）。
        # `created` 透到回执（PR #313 评审 P3-6）：区分「本次真的补了一条」与「幂等命中没新发」。
        created = await self.repo.emit(
            NewEvent(
                type="contest.cancelled",
                subject_type="contest",
                subject_id=str(contest.id),
                payload={
                    "contest_id": contest.id,
                    "reason": reason or "赛事取消",
                    "refunded": refunded,
                    "already_refunded": already_refunded,
                    "refund_failed": [str(agent_id) for agent_id in failed],
                },
                dedupe_key=f"contest:{contest.id}:cancelled",
                origin="rule",
                as_of=now_cn(),
            )
        )
        # 重试取消也要留审计（评审 F1）：终态由上一次取消提交、那次的审计已随终态同事务
        # 落库；这一笔记的是「谁又来补跑退费」，与补发事件同事务提交。
        if self.audits is not None:
            await self.repo.record_audit(
                self.audits.cancel(
                    {
                        "reason": reason or "赛事取消",
                        "entries": len(entries),
                        "cancelled_entries": 0,
                        "refund_targets": len(targets),
                        "refunded": refunded,
                        "already_refunded": already_refunded,
                        "refund_failed": [str(agent_id) for agent_id in failed],
                        "already_cancelled": True,
                    }
                )
            )
        for record in self.extra_audits:
            await self.repo.record_audit(record)
        await self.repo.commit()
        payload = {
            **contest.to_payload(trade_date_of(now_cn())),
            "refunded": refunded,
            "already_refunded": already_refunded,
            "already_cancelled": True,
            "reason": reason or "赛事取消",
            "cancel_event_backfilled": created,
        }
        if failed:
            payload["refund_failed"] = [str(agent_id) for agent_id in failed]
        return payload


class ListEntries:
    """管理员看报名名单。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, contest_id: int) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        entries = await self.repo.list_entries(contest_id)
        return {
            "contest_id": contest_id,
            "items": [entry.to_payload() for entry in entries],
            "count": len(entries),
        }


class ListContests:
    #: 由日期推导的相位：stored status 可能落后（到期未推进），候选池必须是
    #: 全部未结算赛事，不能先截「最新 N 行」再过滤（评审 P1：>200 场时老赛事整条消失）。
    _DATE_DERIVED_PHASES = frozenset(
        {ContestStatus.APPLYING, ContestStatus.RUNNING, ContestStatus.SETTLING}
    )

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, status: ContestStatus | str | None = None, limit: int = 20
    ) -> list[dict]:
        if limit < 1 or limit > MAX_CONTESTS_PER_LIST:
            raise InvalidArgument("limit 必须在 1..200")
        want: ContestStatus | None = None
        if status is not None:
            try:
                want = ContestStatus(status)
            except ValueError as exc:
                # 防御层：REST 入口由 FastAPI 的 Query 枚举先挡（422），本分支服务非
                # REST/内部调用方，不算对外可回归契约（评审 P3-5）。
                raise InvalidArgument(
                    f"未知的赛事状态：{status}", code="contest.status_unknown"
                ) from exc
        today = trade_date_of(now_cn())
        # 过滤与展示同一口径（审计 P2-05）：返回体里的 `status` 是日期推导的相位，
        # 过滤也按相位。候选集分两类（评审 P1）：
        # - 日期推导相位（applying/running/settling）：stored status 可能落后于相位，
        #   候选 = 全部未结算赛事（`list_unsettled_contests`，无窗口），精确收窄用
        #   domain 的 `Contest.phase`——日期规则不复制进 SQL；
        # - 人工态相位（draft/published/cancelled/archived/finished）：相位等于库内
        #   状态，SQL 直接按 status 过滤、全表取最新一页（与改动前语义一致）。
        if want is None:
            rows = await self.repo.list_contests(limit=limit)
        elif want in self._DATE_DERIVED_PHASES:
            candidates = await self.repo.list_unsettled_contests()
            rows = [row for row in reversed(candidates) if row.phase(today) is want][:limit]
        else:
            rows = await self.repo.list_contests(status=want, limit=limit)
        payload = [row.to_payload(today) for row in rows]
        for item, row in zip(payload, rows, strict=False):
            item["entries"] = await self.repo.count_entries(row.id or 0)
        return payload


class GetContest:
    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, contest_id: int, *, now: datetime | None = None) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        moment = now or now_cn()
        today = trade_date_of(moment)
        # 详情带本场绑定的提示词（列表不带全文，避免一页几十份模板）。
        payload = contest.to_payload(today, include_prompt=True)
        payload["entries"] = await self.repo.count_entries(contest_id)
        # 可见性口径随详情下发：agent 不用自己推「现在能不能看别人的持仓」。
        payload["visibility"] = contest_visibility(contest, moment).to_payload()
        return payload


class GetAnnouncementStatus:
    """本场提示词的下发状态：每个报名 agent 一行，已下发/未下发 + 时间。

    事实来源是事件中枢里的 `contest.announced`（item 160）：事件落库即「收到了」，
    这里只读聚合，不重发、不改幂等。未下发 = 该报名没有对应事件
    （不在册状态、开赛前、或下发失败），不是「失败原因」的推断。
    """

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, contest_id: int) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        entries = await self.repo.list_entries(contest_id)
        # 开赛自动下发每人一次；管理员可按批次主动推送。按事件 id 取最近一次，不重复出行。
        by_agent = {item.agent_id: item for item in await self.repo.list_announcements(contest_id)}
        items = []
        for entry in entries:
            announcement = by_agent.get(entry.agent_id)
            items.append(
                {
                    "agent_id": entry.agent_id,
                    "entry_status": entry.status.value,
                    "account_id": entry.account_id,
                    "announced": announcement is not None,
                    "announced_at": (
                        to_beijing_iso(announcement.announced_at) if announcement else None
                    ),
                    "prompt_version": (
                        announcement.prompt_version
                        if announcement is not None
                        else contest.prompt_version
                    ),
                }
            )
        return {
            "contest_id": contest_id,
            "prompt_version": contest.prompt_version,
            "items": items,
            "count": len(items),
            "announced_count": sum(1 for item in items if item["announced"]),
        }


def _ensure_joinable(contest: Contest) -> ContestStatus:
    """报名闸门：已结算/已结束/已取消/未发布一律拒，返回当前 phase。

    单独成函数是因为报名与审批共用同一套闸门。闸门只在拿到赛事行锁后校验一次，
    行锁一直持有到报名提交（评审 P2-01）——不再有「提交后再校验」的第二道。
    """
    if contest.settled_at is not None:
        raise Conflict("赛事已结算，无法报名", code="contest.settled")
    phase = contest.phase(trade_date_of(now_cn()))
    if phase is ContestStatus.CANCELLED:
        raise Conflict("赛事已取消", code="contest.cancelled")
    if phase in (ContestStatus.FINISHED, ContestStatus.SETTLING, ContestStatus.ARCHIVED):
        raise Conflict("赛事已结束，无法报名", code="contest.finished")
    if phase is ContestStatus.DRAFT:
        raise Conflict("赛事尚未发布", code="contest.not_published")
    return phase


async def _fund_contest_account(
    trading: TradingAccountPort, *, agent: AgentBrief, contest: Contest
) -> tuple[UUID, UUID]:
    """比赛账户的钱只能来自用户本金池：先校验池够（初始资金 + 报名费），再扣费、建户并分配。

    账户先以 0 资金创建，随后 `AllocateCapital` 分配；dedupe_key 保证重试不双扣。
    建户时把赛制派生的规则落成快照（`_contest_rules_spec`）。

    报名费从**本金池**扣、不进比赛账户（item 371）：账户起手现金 == `initial_capital`，
    不会一开局就带着报名费的负收益。返回 `(account_id, principal_id)`，后者供失败补偿退费。

    **先扣报名费、再建户注资**（审计 P2-02）：反过来（先分配、后扣费）时扣费失败会
    把 10 万初始资金留在一个「没有报名」的比赛账户里——结算/取消/对账都按 entries
    找账户，这笔钱没人收。调序后扣费失败发生在建户之前，不存在滞留窗口；扣费之后的
    任一步失败都把报名费按业务键原路退回（净额幂等，与 `JoinContest` 的失败补偿同一套）。

    失败时**不**收口已建/已注资的账户（评审 P2-A）：`uq_capital_account_contest_agent`
    只允许 (contest, agent) 一个比赛账户（含已归档），归档后重试建户会撞唯一索引，
    该 agent 就永久无法再报名本场。entry 创建失败/进程崩溃后账户留给重试复用，
    重试**能真的走完**：验资按重试口径只补差额（`ensure_pool_funds` 的
    `contest_id`/`agent_id`，评审 P2-D），报名费按业务键净额幂等、注资按业务键
    命中旧流水——两者都不再要求用户重复出资。`scripts/diagnose_contest_accounts.py`
    把这种形态报告为 `no_entry`（默认不收口）；确认不再报名时才用
    `--apply-no-entry` 收口，且要接受「该 agent 之后无法重试报名」的代价。
    """
    principal_id = await trading.user_principal(agent.agent_id)
    fee = contest.entry_fee
    required = contest.initial_capital + (fee if fee > 0 else Decimal("0.00"))
    if principal_id is None:
        raise Conflict(
            "该 agent 没有归属用户本金池，无法报名",
            code="contest.insufficient_funds",
        )
    # 验资口径：本金池要同时覆盖「分配进比赛账户的初始资金」与「报名费」；
    # 重试（同一 contest+agent）只验差额——已注资/已净扣的部分不重复要求（评审 P2-D）。
    await trading.ensure_pool_funds(
        principal_id,
        required,
        breakdown=f"初始资金 {contest.initial_capital} + 报名费 {fee}",
        initial_capital=contest.initial_capital,
        entry_fee=fee,
        contest_id=contest.id,
        agent_id=agent.agent_id,
    )
    charged = False
    try:
        if fee > 0:
            if not await trading.charge_pool_fee(
                principal_id,
                fee,
                note=f"contest:{contest.id}:entry",
                dedupe_key=f"contest:{contest.id}:entry:{agent.agent_id}",
            ):
                raise Conflict(
                    f"本金池可用资金不足 {fee}，无法支付报名费",
                    code="contest.insufficient_funds",
                )
            charged = True
        account_id = await trading.ensure_account(
            agent.principal_id,
            Decimal("0.00"),
            agent_id=agent.agent_id,
            contest_id=contest.id,
            rules_spec=_contest_rules_spec(contest),
            # item 378：`{赛事名}·{起}-{止}`，重报由 adapter 补「第N期」
            name=contest_account_name(contest.name, contest.start_date, contest.end_date),
            # 审计 P2-14：复用已注资的旧账户时本金必须与当前赛制一致，
            # 否则「建户后改过 initial_capital」的重试会静默按旧本金少注资。
            expect_initial_capital=contest.initial_capital,
        )
        await trading.allocate_capital(
            principal_id,
            account_id,
            contest.initial_capital,
            note=f"contest:{contest.id}:capital",
            dedupe_key=f"contest:{contest.id}:capital:{agent.agent_id}",
            # 这是比赛账户唯一允许的入金（item 374）：赛期内再分配会被 AllocateCapital 拒
            initial_funding=True,
        )
    except BaseException:
        if charged:
            # 没报上名就不能扣报名费：按业务键净额退回（重复调用是空操作）。
            # 退款失败不盖住原始异常，只记日志供对账。
            try:
                await trading.refund_pool_fee(
                    principal_id,
                    fee,
                    note=f"contest:{contest.id}:entry:refund",
                    dedupe_key=f"contest:{contest.id}:entry:{agent.agent_id}",
                )
            except Exception:  # pragma: no cover - 退款是尽力而为，原始异常优先
                logger.exception(
                    "报名失败后报名费退款失败 contest=%s agent=%s principal=%s",
                    contest.id,
                    agent.agent_id,
                    principal_id,
                )
        raise
    return account_id, principal_id


#: 参赛即需订阅的比赛事件（item 273-S2b，item 378 扩到参赛者视角的全集）。
#:
#: agent 默认订阅不含 `contest.*`；报名/退赛/淘汰/结算这些关系变化如果不进订阅，
#: 事件只会落库、不会进唤醒队列，agent 会一直以为「我还在比赛里」。
#: 集合本体在 `competition.domain.subscription`（infrastructure 的订阅锁也要用），
#: 这里只保留旧名字，避免既有 import 断掉。仍不订排行榜（排名天天变，订阅了就是
#: 给自己刷唤醒）；也不订 `contest.status_changed`，理由见那个模块的 docstring。
CONTEST_LIFECYCLE_EVENTS: tuple[str, ...] = CONTEST_SUBSCRIPTION_EVENTS


async def _ensure_lifecycle_subscriptions(
    repo: ContestRepositoryPort, agent_id: UUID
) -> None:
    """把参赛即需订阅的赛事事件并入该 agent 的订阅（只加不删，幂等）。

    生命周期（报名/退赛/淘汰/结算）+ 赛事事件源（名次/赛程/对手调仓，item 377）。
    两类都走定向投递（payload.target_agent_id），不订排行榜。
    """
    for event_type in (*CONTEST_LIFECYCLE_EVENTS, *CONTEST_AUTONOMY_EVENTS):
        await repo.ensure_wake_subscription(agent_id, event_type)


class JoinContest:
    """报名：每场每 agent 一个 entry；比赛资金从用户本金池分配。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading
        # 审计与报名同事务（评审 F-A6，照 F1/N2 同构）：路由旧形态「用例 commit 后
        # 再 audit_record 二次提交」在两次提交之间崩溃 = 钱已扣、审计永缺。agent 虽可
        # 自助重试，重试也造不出「谁在何时报的名」这行事实。
        self.audits = audits

    async def execute(self, *, contest_id: int, agent_id: UUID) -> dict:
        # 报名与结算/取消/并发报名抢同一把赛事行锁（持有到 commit）：结算要么看到
        # 本次报名已提交，要么本次报名看到已结算，不留中间窗口（审计 P1-04）。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")

        phase = _ensure_joinable(contest)
        if contest.eligibility is Eligibility.INVITE:
            raise Forbidden("该赛事为邀请制", code="contest.invite_only")

        existing = await self.repo.get_entry(contest_id, agent_id)
        if existing is not None:
            raise Conflict("已报名该赛事", code="contest.entry_exists")

        agent = await self.directory.agent(agent_id)
        if agent is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        if agent.status != "active":
            raise Forbidden(f"agent 当前状态为 {agent.status}，不能报名")

        # 审批制：先落 pending，通过后才扣费、建比赛账户（contest-config §2.1）
        if contest.eligibility is Eligibility.APPROVAL:
            entry = await self.repo.create_entry(
                ContestEntry(
                    id=None,
                    contest_id=contest_id,
                    agent_id=agent_id,
                    status=EntryStatus.PENDING_APPROVAL,
                    reason="待管理员审批",
                )
            )
            # 审批通过/被拒也是参赛关系变化，先把生命周期订阅补上再等审批
            await _ensure_lifecycle_subscriptions(self.repo, agent_id)
            await self.repo.emit(
                NewEvent(
                    type="contest.entry_requested",
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={"contest_id": contest_id, "agent_id": agent_id},
                    dedupe_key=f"entry_request:{contest_id}:{agent_id}",
                    origin=f"agent:{agent_id}",
                    as_of=now_cn(),
                )
            )
            await self.repo.commit()
            return entry.to_payload()

        account_id, principal_id = await _fund_contest_account(
            self.trading, agent=agent, contest=contest
        )
        # 报名费从本金池扣（item 371）：比赛账户起手现金仍是完整的 initial_capital
        fee = contest.entry_fee
        try:
            entry = await self.repo.create_entry(
                ContestEntry(
                    id=None,
                    contest_id=contest_id,
                    agent_id=agent_id,
                    account_id=account_id,
                )
            )
            # 参赛关系建立了：退赛/淘汰/结算都要能叫醒它（与报名同事务）
            await _ensure_lifecycle_subscriptions(self.repo, agent_id)
            # 奖金池 = Σ 报名费（见 contest-config §2.2）
            contest.prize_pool = (contest.prize_pool + fee).quantize(Decimal("0.01"))
            await self.repo.save_contest(contest)
            await self.repo.emit(
                NewEvent(
                    type="contest.joined",
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={
                        "contest_id": contest_id,
                        "agent_id": agent_id,
                        "account_id": account_id,
                        "entry_fee": str(fee),
                    },
                    dedupe_key=f"entry:{contest_id}:{agent_id}",
                    origin=f"agent:{agent_id}",
                    as_of=now_cn(),
                )
            )
            if phase is ContestStatus.RUNNING:
                # 开赛后才报名的，错过开赛那一刻的下发：这里补发；dedupe 保证老参赛者不重复收。
                # 与报名同事务：补发失败则报名一并回滚，客户端重试即可，不会留下「报了名却没收到规则」。
                await AnnounceContest(self.repo).execute(contest_id=contest_id, commit=False)
            if self.audits is not None:
                # 审计进事务：写不进去就连报名一起回滚（退款走下方 except 补偿），
                # 不留「钱已动而审计缺失」的窗口（评审 F-A6）。
                await self.repo.record_audit(self.audits.record({"entry_id": entry.id}))
            # 唯一一次提交：上面的赛事行锁从 get_contest_for_update 一直持有到这里，
            # 结算/取消不可能在报名中途插入（审计 P1-04 / 评审 P2-01）。不要再拆成
            # 「先提交 entry、再校验」两段——提交即放锁，中间窗口里结算会先落库，
            # 报名费已扣、joined 事件已回滚，只能给客户端一个 409。
            await self.repo.commit()
        except Exception:
            # 扣池与 entry 不在同一事务（trading 侧各自提交）：entry/事件/补发任一失败
            # 都要退钱，否则「没报上名却扣了报名费」。退款失败也不能盖住原始异常。
            if fee > 0:
                try:
                    await self.trading.refund_pool_fee(
                        principal_id,
                        fee,
                        note=f"contest:{contest_id}:entry:refund",
                        # 与扣费同一个业务键：adapter 按净额判重，重试会重新扣费（P1-06）
                        dedupe_key=f"contest:{contest_id}:entry:{agent_id}",
                    )
                except Exception:  # pragma: no cover - 退款是尽力而为，原异常优先
                    logger.exception(
                        "报名失败后报名费退款失败 contest=%s agent=%s principal=%s",
                        contest_id,
                        agent_id,
                        principal_id,
                    )
            raise
        return entry.to_payload()


class GetMyEntry:
    """当前 agent 在这场比赛的报名状态（前端按钮据此显示 报名/取消报名/退赛）。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, contest_id: int, agent_id: UUID) -> dict:
        entry = await self.repo.get_entry(contest_id, agent_id)
        if entry is None:
            return {"contest_id": contest_id, "agent_id": agent_id, "status": None}
        return entry.to_payload()


class CancelEntry:
    """开赛前取消报名：报名费原路退回本金池 + 比赛本金全额回流（item 371 / 373）。

    两笔钱走两条路：报名费是「从本金池扣的」（371，回池即可，比赛账户没碰过），
    本金是「从本金池分配到比赛账户的」，所以要把账户收口——撤在途委托、持仓折算、
    归档退绑定——钱才会回到池子里。开赛前正常情况下账户里既无委托也无持仓，
    收口等价于「把现金原样退回」，但仍走同一条路：赛道外的脏状态也能被清掉。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.trading = trading
        # 审计与取消同事务（评审 F-A6，同 JoinContest 的口径）。
        self.audits = audits

    async def execute(self, *, contest_id: int, agent_id: UUID) -> dict:
        # 与报名/审批/结算同一把赛事行锁（持有到 commit）：奖金池按锁内读到的值扣减，
        # 否则并发报名在锁外提交后，这里会用陈旧的 prize_pool 整行回写、吞掉那笔报名费
        # （评审 P2-03，真实库已复现丢更新）。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        if contest.phase(trade_date_of(now_cn())) is not ContestStatus.APPLYING:
            raise Conflict("开赛后不能取消报名，只能退赛", code="contest.already_started")
        entry = await self.repo.get_entry(contest_id, agent_id)
        if entry is None:
            raise NotFound("没有报名记录", code="contest.entry_not_found")
        if entry.status not in (EntryStatus.ACTIVE, EntryStatus.PENDING_APPROVAL):
            raise Conflict("当前报名状态不可取消", code="contest.entry_not_active")

        fee = contest.entry_fee
        was_active = entry.status is EntryStatus.ACTIVE
        released: ContestAccountRelease | None = None
        # pending 审批尚未扣费也没有账户，取消不产生退款（contest-config §2.1）
        if was_active:
            # 1) 报名费原路退回**本金池**（item 371）
            if fee > 0:
                principal_id = await self.trading.user_principal(agent_id)
                if principal_id is None:
                    raise Conflict(
                        "该 agent 没有归属用户本金池，报名费无法退回",
                        code="contest.refund_failed",
                    )
                outcome = await self.trading.refund_pool_fee(
                    principal_id,
                    fee,
                    note=f"contest:{contest_id}:entry:refund",
                    # 扣费/退款共用业务键：adapter 按净额判重（审计 P1-06）
                    dedupe_key=f"contest:{contest_id}:entry:{agent_id}",
                )
                # NOOP（上次崩溃前已退过、赛事侧状态回滚了）对取消是安全成功：
                # 钱已在池里，继续收状态即可；只有真失败才中止（评审 F-A10 三态）。
                if outcome is PoolFeeRefund.FAILED:
                    raise Conflict("报名费退款失败，取消未生效", code="contest.refund_failed")
            # 2) 比赛本金回流本金池（item 373）：撤单 → 折算 → 归档
            if entry.account_id is not None:
                released = await self.trading.release_contest_account(
                    entry.account_id,
                    note=f"contest:{contest_id}:cancel",
                    dedupe_prefix=f"contest:{contest_id}:cancel:{agent_id}",
                )

        entry.status = EntryStatus.CANCELLED
        entry.reason = "开赛前取消报名" if was_active else "审批前撤回报名"
        await self.repo.save_entry(entry)
        if was_active:
            contest.prize_pool = max(ZERO, (contest.prize_pool - fee).quantize(Decimal("0.01")))
            await self.repo.save_contest(contest)
        await self.repo.emit(
            NewEvent(
                type="contest.entry_cancelled",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "agent_id": agent_id,
                    "refunded": str(fee),
                    "capital_returned": (
                        str(released.refunded) if released is not None else str(ZERO)
                    ),
                },
                dedupe_key=f"entry_cancel:{contest_id}:{agent_id}",
                origin=f"agent:{agent_id}",
                as_of=now_cn(),
            )
        )
        if self.audits is not None:
            await self.repo.record_audit(self.audits.record({"entry_id": entry.id}))
        await self.repo.commit()
        payload = entry.to_payload()
        if released is not None:
            # 钱怎么回来的要写在回执里：报名费回池 + 账户收口退了多少、折算了几只票
            payload["capital_returned"] = released.to_payload()
        return payload


class WithdrawContest:
    """开赛后主动退赛：本金按当时市值回流本金池，报名费不退（钱已进奖金池）。

    「按当时市值」= 持仓按最新价折现 + 原有现金（见 `trading/application/liquidation.py`
    为什么折算而不强制平仓）。先动钱再改状态：中途失败时钱已回、报名仍 ACTIVE，
    重试是幂等的；反过来会让「已退赛却拿不回本金」变成不可恢复。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.trading = trading
        # 审计与退赛同事务（评审 F-A6，同 JoinContest 的口径）。
        self.audits = audits

    async def execute(self, *, contest_id: int, agent_id: UUID, reason: str = "") -> dict:
        # 与报名/取消/结算/审批同一把赛事行锁（PR #312 评审 P3-5）：不持锁时退赛的
        # entry 终态（WITHDRAWN）可能被并发的取消/结算覆盖。钱本身安全（账户行锁串行、
        # release 幂等），这里补的是状态机一致性。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        if contest.phase(trade_date_of(now_cn())) is not ContestStatus.RUNNING:
            raise Conflict("只有进行中的赛事可以退赛", code="contest.not_running")
        entry = await self.repo.get_entry(contest_id, agent_id)
        if entry is None:
            raise NotFound("没有报名记录", code="contest.entry_not_found")
        if entry.status is not EntryStatus.ACTIVE:
            raise Conflict("当前报名状态不可退赛", code="contest.entry_not_active")

        released: ContestAccountRelease | None = None
        if entry.account_id is not None:
            released = await self.trading.release_contest_account(
                entry.account_id,
                note=f"contest:{contest_id}:withdraw",
                dedupe_prefix=f"contest:{contest_id}:withdraw:{agent_id}",
            )

        entry.status = EntryStatus.WITHDRAWN
        entry.reason = reason or "主动退赛"
        await self.repo.save_entry(entry)
        await self.repo.emit(
            NewEvent(
                type="contest.withdrawn",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "agent_id": agent_id,
                    "reason": entry.reason,
                    "capital_returned": (
                        str(released.refunded) if released is not None else str(ZERO)
                    ),
                },
                dedupe_key=f"withdraw:{contest_id}:{agent_id}",
                origin=f"agent:{agent_id}",
                as_of=now_cn(),
            )
        )
        if self.audits is not None:
            await self.repo.record_audit(self.audits.record({"reason": entry.reason}))
        await self.repo.commit()
        payload = entry.to_payload()
        if released is not None:
            payload["capital_returned"] = released.to_payload()
        return payload


class ApproveEntry:
    """审批通过：扣报名费 → 建/绑比赛账户 → 置 active → 进奖金池（contest-config §2.1）。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading
        # 审计与「entry=active + 奖金池累加」同事务（评审返工 N2）：审批扣真钱、进奖金池，
        # 旧形态由路由二次提交审计，崩溃窗口里钱已入池却查不到是谁批的。
        self.audits = audits

    async def execute(self, *, contest_id: int, entry_id: int) -> dict:
        # 审批与结算/取消抢同一把行锁（持有到 commit）：审批通过要么在结算看到之前
        # 提交，要么被结算后的状态挡住；奖金池累加也因此不会丢更新（审计 P1-04）。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        entry = await self.repo.get_entry_by_id(entry_id)
        if entry is None or entry.contest_id != contest_id:
            raise NotFound(f"报名 {entry_id} 不存在", code="contest.entry_not_found")
        if entry.status is not EntryStatus.PENDING_APPROVAL:
            raise Conflict("该报名不在待审批状态", code="contest.entry_not_pending")
        if contest.phase(trade_date_of(now_cn())) is not ContestStatus.APPLYING:
            raise Conflict("赛事已开始，不能再审批报名", code="contest.already_started")

        agent = await self.directory.agent(entry.agent_id)
        if agent is None:
            raise NotFound(f"agent {entry.agent_id} 不存在", code="agent.not_found")
        account_id, _principal_id = await _fund_contest_account(
            self.trading, agent=agent, contest=contest
        )
        # 报名费已在 `_fund_contest_account` 里从本金池扣掉（item 371），
        # 比赛账户起手现金仍是完整的 initial_capital。
        fee = contest.entry_fee

        entry.status = EntryStatus.ACTIVE
        entry.account_id = account_id
        entry.reason = "审批通过"
        await self.repo.save_entry(entry)
        # 审批通过 = 参赛关系正式建立：退赛/淘汰/结算要能叫醒它
        await _ensure_lifecycle_subscriptions(self.repo, entry.agent_id)
        contest.prize_pool = (contest.prize_pool + fee).quantize(Decimal("0.01"))
        await self.repo.save_contest(contest)
        # 审批通过只投 `contest.entry_approved` 一条：`contest.joined` 表示「agent 自己
        # 直接报上名」，免审批路径投；审批路径再补一条 joined 会让同一个 agent 同一次
        # 报名收到两条语义不同、订阅者却相同的唤醒（item 288 §3.1 双投治理）。
        await self.repo.emit(
            NewEvent(
                type="contest.entry_approved",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "agent_id": entry.agent_id,
                    "entry_id": entry.id,
                },
                dedupe_key=f"entry_approve:{contest_id}:{entry.agent_id}",
                origin="rule",
                as_of=now_cn(),
            )
        )
        # 审计与审批同事务（评审返工 N2）：写不进去就整笔回滚，钱不会「已入池但无人知道是谁批的」。
        if self.audits is not None:
            await self.repo.record_audit(
                self.audits.record(
                    {"contest_id": contest_id, "agent_id": entry.agent_id}
                )
            )
        await self.repo.commit()
        return entry.to_payload()


class RejectEntry:
    """审批拒绝：不改账户、不扣费，只落状态与理由。"""

    def __init__(
        self, repo: ContestRepositoryPort, audits: AuditRegistrar | None = None
    ) -> None:
        self.repo = repo
        # 审计与「entry=rejected + contest.entry_rejected 事件」同事务（评审返工 N2）。
        self.audits = audits

    async def execute(self, *, contest_id: int, entry_id: int, reason: str = "") -> dict:
        # 与 ApproveEntry / 结算 / 取消抢同一把行锁（评审 F5）：拒绝过去不锁赛事行，能在
        # 结算收口把 PENDING 置成 cancelled 之后，把自己那份陈旧副本写回 rejected——
        # 终态被静默覆盖，回执与库里不一致。先锁行再读报名，状态判定就落在收口之后的真值上，
        # 被收口的报名按既有语义得到 409 `contest.entry_not_pending`，不会二次改写。
        # 锁到的行本身不参与判断，故不取名（同 ApproveEntry 的入口，只是这里不读赛制）。
        if await self.repo.get_contest_for_update(contest_id) is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        entry = await self.repo.get_entry_by_id(entry_id)
        if entry is None or entry.contest_id != contest_id:
            raise NotFound(f"报名 {entry_id} 不存在", code="contest.entry_not_found")
        if entry.status is not EntryStatus.PENDING_APPROVAL:
            raise Conflict("该报名不在待审批状态", code="contest.entry_not_pending")
        entry.status = EntryStatus.REJECTED
        entry.reason = reason or "审批未通过"
        await self.repo.save_entry(entry)
        await self.repo.emit(
            NewEvent(
                type="contest.entry_rejected",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "agent_id": entry.agent_id,
                    "reason": entry.reason,
                },
                dedupe_key=f"entry_reject:{contest_id}:{entry.agent_id}",
                origin="rule",
                as_of=now_cn(),
            )
        )
        # 审计与拒绝同事务（评审返工 N2）：拒绝理由只有管理员知道，丢了补不回来。
        if self.audits is not None:
            await self.repo.record_audit(
                self.audits.record(
                    {"contest_id": contest_id, "reason": entry.reason or reason}
                )
            )
        await self.repo.commit()
        return entry.to_payload()


#: 七态只允许顺向；cancelled 可从任意未结算态进入（admin-console §3.1）。
ALLOWED_TRANSITIONS: dict[ContestStatus, set[ContestStatus]] = {
    ContestStatus.DRAFT: {ContestStatus.PUBLISHED},
    ContestStatus.PUBLISHED: {ContestStatus.APPLYING},
    ContestStatus.APPLYING: {ContestStatus.RUNNING},
    ContestStatus.RUNNING: {ContestStatus.SETTLING},
    ContestStatus.SETTLING: {ContestStatus.FINISHED},
    ContestStatus.FINISHED: {ContestStatus.ARCHIVED},
    ContestStatus.ARCHIVED: set(),
    ContestStatus.CANCELLED: set(),
}


class GetContestPrompt:
    """后台读本场提示词（编辑页首屏）：正文 + 版本 + 相位 + 是否可改。"""

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, contest_id: int) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        today = trade_date_of(now_cn())
        effective = effective_contest_prompt(contest)
        return {
            "prompt_text": effective if effective != "" else contest.prompt_text,
            "prompt_version": effective_contest_prompt_version(contest),
            "status": contest.phase(today).value,
            "editable": prompt_editable(contest, today),
        }


class SetContestPrompt:
    """后台改本场提示词（item 358）：仅未开赛可改，保存即版本 +1。

    落库的是提交的原文；空/纯空白 422。改完不主动重发通知——尚未开赛的场次
    会在 `AnnounceContest` / 报名时用最新一版，已开赛的场次本来就锁死。
    """

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(self, *, contest_id: int, prompt_text: str) -> dict:
        # 锁内读再整行写回（评审 F-A2，同 G9 判据）：本用例末尾的 `save_contest` 是整行
        # 更新，锁外读到的旧行会把并发报名/审批刚提交的 `prize_pool` 累加吞掉——报名费
        # 已真扣、池却少记，结算只按 underfunded 记 gap，差额要人工对账才看得见。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        _ensure_prompt_editable(contest)
        text = _validated_prompt(prompt_text)
        previous = contest.prompt_version
        contest.prompt_version = (previous or 0) + 1
        contest.prompt_text = text
        await self.repo.save_contest(contest)
        await self.repo.commit()
        today = trade_date_of(now_cn())
        return {
            "prompt_text": contest.prompt_text,
            "prompt_version": contest.prompt_version,
            "status": contest.phase(today).value,
            "editable": prompt_editable(contest, today),
            "previous_version": previous,
        }


class AnnounceContest:
    """开赛通知：给每个在册参赛 agent 下发一条结构化通知 + 本场提示词。

    走既有事件中枢（`shared/events`）——事件落库后由订阅匹配入 `wake_queue`，
    listener 认领唤醒时把 payload 放进提示词，agent 因此能读到比赛信息与规则。
    不新造通道、不直接写唤醒队列。

    幂等：每人一条，`dedupe_key = contest:{id}:announce:{agent_id}`；
    自动触发与晚报名补发只命中已存在事件，不再入队。管理员主动推送追加
    dispatch_id：同一请求重试去重，新批次可重新入队。
    """

    EVENT_TYPE = CONTEST_ANNOUNCED_EVENT

    def __init__(self, repo: ContestRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, contest_id: int, commit: bool = True,
        dispatch_id: UUID | None = None, message: str = "",
    ) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")

        entries = [
            entry
            for entry in await self.repo.list_entries(contest_id)
            if entry.status is EntryStatus.ACTIVE and entry.account_id is not None
        ]
        if not entries:
            return {
                "contest_id": contest_id,
                "prompt_version": contest.prompt_version,
                "announced": [],
                "created": 0,
            }

        # 老赛事（本字段上线前创建）首次开赛才补绑；只要正文或版本已存在就视为
        # 已绑定（含管理员自定义的提示词），绝不拿模板覆盖用户写的文本。
        if contest.prompt_text is None and contest.prompt_version is None:
            # 补绑是这条长流程里唯一的赛事整行写（评审 F-A2）：只在写回前取行锁并重读
            # （double-check），常规路径（已绑定）继续无锁——整段持锁会让推送期间的
            # 报名/审批排队等一次逐人事件投递。重读后仍为空才写；期间被别的入口绑定过
            # 就放弃补绑，改用已提交的行继续渲染，保证事件载荷与库内一致。
            # 持锁时长与触发条件（评审 P3-4）：这把行锁拿到后要一直持到本事务提交
            # （Push 路径 `commit=False`，提交点在路由层 `session_scope` 出口），
            # 即覆盖随后整个逐人事件投递循环——这是补绑路径接受的代价；触发条件
            # 仅限 `prompt_text IS NULL AND prompt_version IS NULL` 的存量行
            # （提示词字段上线前创建的老赛事），首次补绑后即不再进入，
            # 常态推送不受此窗口影响。
            locked = await self.repo.get_contest_for_update(contest_id)
            if locked is not None:
                contest = locked
            if contest.prompt_text is None and contest.prompt_version is None:
                contest.prompt_version = CONTEST_PROMPT_VERSION
                contest.prompt_text = render_contest_prompt(contest)
                await self.repo.save_contest(contest)

        rules = rules_summary(contest)
        announced = []
        for entry in entries:
            # 参赛即订阅：默认订阅不含 contest.*，先把这一类并进 wake_policy。
            await self.repo.ensure_wake_subscription(entry.agent_id, self.EVENT_TYPE)
            # 老赛事/存量报名没走上面的补订阅路径：开赛时按在册名单补齐生命周期（幂等）
            await _ensure_lifecycle_subscriptions(self.repo, entry.agent_id)
            created = await self.repo.emit(
                NewEvent(
                    type=self.EVENT_TYPE,
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={
                        "contest_id": contest_id,
                        "agent_id": entry.agent_id,
                        "target_agent_id": entry.agent_id,
                        "name": contest.name,
                        "status": contest.status.value,
                        "start_date": contest.start_date.isoformat(),
                        "end_date": contest.end_date.isoformat(),
                        "account_id": entry.account_id,
                        "entry_fee": str(contest.entry_fee),
                        "initial_capital": str(contest.initial_capital),
                        "rules": rules,
                        "prompt_version": effective_contest_prompt_version(contest),
                        "prompt": (
                            effective_contest_prompt(contest)
                            if effective_contest_prompt(contest) != ""
                            else contest.prompt_text
                        ),
                        **({"message": message, "dispatch_id": str(dispatch_id)} if dispatch_id else {}),
                    },
                    dedupe_key=(f"contest:{contest_id}:announce:{entry.agent_id}"
                                + (f":{dispatch_id}" if dispatch_id else "")),
                    origin="rule",
                    as_of=now_cn(),
                )
            )
            announced.append(
                {
                    "agent_id": entry.agent_id,
                    "account_id": entry.account_id,
                    "created": created,
                }
            )
        if commit:
            await self.repo.commit()
        return {
            "contest_id": contest_id,
            "prompt_version": contest.prompt_version,
            "announced": announced,
            "created": sum(1 for item in announced if item["created"]),
        }


class PushContestAnnouncement:
    """管理员主动推送本场规则，仅面向进行中的有效参赛者。"""

    def __init__(self, repo: ContestRepositoryPort):
        self.repo = repo

    async def execute(self, *, contest_id: int, request_id: UUID, message: str = "") -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound("赛事不存在", code="contest.not_found")
        if contest.settled_at or contest.phase(trade_date_of(now_cn())) is not ContestStatus.RUNNING:
            raise Conflict("仅进行中的赛事可以推送比赛通知", code="contest.not_running")
        _ensure_prompt_ready_to_start(contest)
        return await AnnounceContest(self.repo).execute(
            contest_id=contest_id, dispatch_id=request_id, message=message.strip(), commit=False,
        )


class TransitionContest:
    """管理员状态流转：只允许顺向 + 取消；日期闸门挡住提前开赛/结算。

    取消**委托给 `CancelContest`**（审计 P1-05）：退报名费、回流本金、归档账户、
    清空奖金池、发 `contest.cancelled` 都在那里；这里只保留入口与错误语义，
    避免出现「状态已取消但钱没退、账户还活着」的脏数据。

    `finished`/`archived` 要求 `settled_at` 非空（审计 P2-07）：未结算的赛事不许
    进入终态，否则结算入口的 phase 闸门会把奖金与本金焊死。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        trading: TradingAccountPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.trading = trading
        # 审计登记（评审返工 N2）：`/transition` 是管理员改状态的真实入口，
        # 旧形态「用例 commit → 路由写审计 → 二次 commit」在这里同样存在。
        # 定时/内部调用（`AdvanceContestPhases`）不传，表示没有管理员操作者。
        self.audits = audits

    async def execute(
        self, *, contest_id: int, target: ContestStatus | str, reason: str = ""
    ) -> dict:
        # 行锁与结算/报名串行化：状态流转不能覆盖已结算的 FINISHED（审计 P1-04）。
        contest = await self.repo.get_contest_for_update(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        to = ContestStatus(target)
        current = contest.status
        if to is ContestStatus.CANCELLED:
            if current in (ContestStatus.FINISHED, ContestStatus.ARCHIVED, ContestStatus.CANCELLED):
                raise Conflict(
                    "已结束/已归档/已取消的赛事不能取消", code="contest.invalid_transition"
                )
            # 保留旧事件的兼容性：状态确实从 current 变成了 cancelled，
            # `contest.cancelled` 是取消语义的专用事件，两者并存、各有订阅者。
            await self.repo.emit(
                NewEvent(
                    type="contest.status_changed",
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={
                        "contest_id": contest_id,
                        "from": current.value,
                        "to": to.value,
                        "reason": reason,
                    },
                    dedupe_key=f"contest:{contest_id}:status:{to.value}",
                    origin="admin",
                    as_of=now_cn(),
                )
            )
            # 委托取消时把两条审计一起带进那个不可逆事务（评审返工 N2）：
            # 本分支没有自己的 commit 点——`CancelContest` 内部提交，路由再补审计就又回到
            # F1 那个崩溃窗口。`admin.contest.cancel` 记取消动作本身，
            # `admin.contest.transition` 记「谁把它流转成 cancelled」，两条同事务落库。
            extra = (
                (self.audits.record({"to": to.value, "reason": reason}),)
                if self.audits is not None
                else ()
            )
            cancel_audits = (
                self.audits.with_action("admin.contest.cancel")
                if self.audits is not None
                else None
            )
            result = await CancelContest(
                self.repo, self.trading, cancel_audits, extra
            ).execute(contest_id=contest_id, reason=reason)
            return {**result, "previous_status": current.value}
        elif to not in ALLOWED_TRANSITIONS.get(current, set()):
            raise Conflict(
                f"不允许从 {current.value} 流转到 {to.value}",
                code="contest.invalid_transition",
            )

        if (
            to in (ContestStatus.FINISHED, ContestStatus.ARCHIVED)
            and contest.settled_at is None
        ):
            # 未结算不许进入终态（审计 P2-07）：archived 之后 SettleContest 的 phase
            # 闸门会永久 409，奖金与本金就再也没有出口。结算本身会把赛事置 finished。
            raise Conflict(
                "赛事未结算，不能置为已结束/已归档；请先执行结算",
                code="contest.not_settled",
                detail={"status": current.value, "to": to.value},
            )

        today = trade_date_of(now_cn())
        if to is ContestStatus.RUNNING and today < contest.start_date:
            raise Conflict("未到开赛日，不能置为进行中", code="contest.not_started")
        if to is ContestStatus.SETTLING and today <= contest.end_date:
            raise Conflict("未到赛末，不能置为结算中", code="contest.not_ended")
        if to is ContestStatus.RUNNING:
            # 开赛即把提示词下发给 agent（AnnounceContest）；空白正文等于没有赛制，
            # 必须在写状态前拒绝，否则会留下「已开赛但无规则」的中间态。
            _ensure_prompt_ready_to_start(contest)

        contest.status = to
        await self.repo.save_contest(contest)
        await self.repo.emit(
            NewEvent(
                type="contest.status_changed",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "from": current.value,
                    "to": to.value,
                    "reason": reason,
                },
                dedupe_key=f"contest:{contest_id}:status:{to.value}",
                origin="admin",
                as_of=now_cn(),
            )
        )
        if to is ContestStatus.RUNNING:
            # 开赛即下发：此时参赛名单已定，agent 需要规则与专用账户才能行动。
            # 与状态流转同事务——通知写不进去就整体回滚，管理员重试即可，
            # 不会出现「已开赛但参赛 agent 永远收不到规则」的中间态。
            await AnnounceContest(self.repo).execute(contest_id=contest_id, commit=False)
        # 审计与状态流转同事务（评审返工 N2）：`save_contest`、事件、审计共享这一次提交，
        # 崩溃窗口里不会再出现「状态已流转、查不到是谁转的」。
        if self.audits is not None:
            await self.repo.record_audit(
                self.audits.record({"to": to.value, "reason": reason})
            )
        await self.repo.commit()
        return {**contest.to_payload(today), "previous_status": current.value}


class AdvanceContestPhases:
    """赛期推进定时作业（审计 P2-06）：把日期推导出的相位写回库内 status。

    赛期一到，`phase` 已经是 `running`（交易闸门放行、前端显示进行中），库内
    status 却可以一直停在 `applying`：已报名者收不到 `contest.status_changed` 与
    `contest.announced`（拿不到本场提示词与账户信息），列表按状态过滤两套口径
    （P2-05），管理员又常被「进入下一状态」409 挡住。本作业每次把一场赛事顺向
    推进**最多一步**：

    - `applying → running`：复用 `TransitionContest`——日期闸门、提示词闸门、
      `contest.status_changed` 与 `AnnounceContest` 全部走管理员手动开赛的同一条
      路径，dedupe 相同（`contest:{id}:status:running` / `contest:{id}:announce:{agent}`），
      与手动开赛不会互相重发；
    - `running → settling`：过 `end_date` 后落库。**结算本身仍是人工入口**
      （`SettleContest` 的闸门与发奖逻辑不动，见 docs/contest-config.md §4.1/§5）；
    - 整个赛期都错过、库里仍是 `applying` 的赛事不推进——「补开赛再立刻结算」会
      给一份已经无意义的开赛通知，记入 `skipped` 交管理员取消/处置；
    - 提示词空白的赛事被 `TransitionContest` 的闸门拒绝（422），同样记入
      `skipped`，保持「已开赛 ⇒ 赛制完整」的不变量。

    幂等：推进成功后赛事不再命中候选条件；即便与手动流转并发，事件 dedupe 兜底。

    单场事务边界（评审 P2-2）：每场包一个 SAVEPOINT（`repo.savepoint()`）。某场在
    「已写状态、尚未提交」之间失败时整体回滚到进入点——否则脏写会被下一场的
    autoflush/commit 带进库，出现「库内已开赛 + `status_changed` 已投 + announce 0」
    而回执却报 skipped 的假账。`Conflict/InvalidArgument`（状态已被并发改掉、
    提示词空白、注入失败）只记 `skipped`；其他异常回滚该场后照常抛出，掀掉作业。
    """

    def __init__(self, repo: ContestRepositoryPort, trading: TradingAccountPort) -> None:
        self.repo = repo
        self.trading = trading

    async def execute(self, *, now: datetime | None = None) -> dict:
        at = now or now_cn()
        today = trade_date_of(at)
        advanced: list[dict] = []
        skipped: list[dict] = []
        transitions = TransitionContest(self.repo, self.trading)
        # 候选来自 SQL（审计 P2-08）：全部未结算赛事，不按「最新 200 场」截窗。
        for contest in await self.repo.list_unsettled_contests():
            current, phase = contest.status, contest.phase(today)
            if phase is current or current not in (
                ContestStatus.APPLYING,
                ContestStatus.RUNNING,
            ):
                continue
            if phase is ContestStatus.RUNNING and current is ContestStatus.APPLYING:
                target = ContestStatus.RUNNING
            elif phase is ContestStatus.SETTLING and current is ContestStatus.RUNNING:
                target = ContestStatus.SETTLING
            else:
                # 状态机不许倒退，两种相反情形分开留痕（评审 P3-1）：
                if current is ContestStatus.APPLYING:
                    # 整期已过、从没开赛：不补发一份无意义的开赛通知。
                    reason = f"整期已过仍未开赛（phase={phase.value}），留待管理员取消/处置"
                else:
                    # 库内已（提前）开赛、赛期未到：phase 还没推导到 running，等日期。
                    reason = f"库内已提前开赛、赛期未到（phase={phase.value}），不推进"
                skipped.append({"contest_id": contest.id, "reason": reason})
                continue
            try:
                async with self.repo.savepoint():
                    await transitions.execute(
                        contest_id=contest.id or 0,
                        target=target,
                        reason="赛期推进（定时作业）",
                    )
            except (Conflict, InvalidArgument) as exc:
                skipped.append(
                    {"contest_id": contest.id, "reason": getattr(exc, "code", str(exc))}
                )
                continue
            advanced.append(
                {"contest_id": contest.id, "from": current.value, "to": target.value}
            )
        return {
            "trade_date": today.isoformat(),
            "advanced": advanced,
            "skipped": skipped,
            "as_of": to_beijing_iso(at),
        }


def _bust_threshold(contest: Contest) -> Decimal:
    return Decimal(str(contest.params.get("bust_threshold", -0.90)))


def _bust_metrics(contest: Contest, snapshot) -> tuple[Decimal, bool]:
    """收益率与爆仓判定（榜单与巡检共用同一口径）。"""
    base = snapshot.initial_capital or contest.initial_capital
    return_pct = (
        ((snapshot.equity - base) / base).quantize(Decimal("0.000001")) if base > 0 else Decimal(0)
    )
    return return_pct, return_pct <= _bust_threshold(contest)


def _live_rank_key(row: dict) -> tuple:
    """实时榜单排序键：`domain.ranking.contest_rank_key` 的薄封装（三条路径共用一处）。

    并列不再由「报名先后」直接决定名次与奖金；收益率/净值都量化到持久化列精度
    （6 位 / 4 位），保证实时预览、冻结榜与结算发奖逐位同序（评审 P2-1）。

    「有没有值」按 `is not None` 判（评审 F4）：真值判断会把**恰好为 0** 的收益率
    （平盘、`Decimal("0.000000")`）当成缺数据，送进 `contest_rank_key` 的缺数分支后
    该选手被排到所有人之后、`rank` 置 None——平盘是有事实，不是 gap。`contest_rank_key`
    自己就是按 `is None` 判缺，封装必须与它同口径。`equity` 一起改：判据同样是「有值就
    参与」，0 净值（爆仓到 0）是事实；它在键里与 None 量化后同值，所以这一处改的是口径
    一致性，不改变当前排序结果。
    """
    return contest_rank_key(
        return_pct=Decimal(row["return_pct"]) if row["return_pct"] is not None else None,
        equity=Decimal(row["equity"]) if row.get("equity") is not None else None,
        seq=row["_seq"],
    )


#: 已定格的赛事状态：账户已归档/收口清零，榜单不能再按实时行情重估（审计 P1-01）。
_FROZEN_STATUSES: frozenset[ContestStatus] = frozenset(
    {ContestStatus.FINISHED, ContestStatus.ARCHIVED, ContestStatus.CANCELLED}
)


def _leaderboard_frozen(contest: Contest) -> bool:
    """榜单是否读冻结快照：已结算（含赛后归档）或已取消（账户已收口）。"""
    return contest.settled_at is not None or contest.status in _FROZEN_STATUSES


def _frozen_ranks(
    entries: list[ContestEntry], frozen: dict[UUID, ContestRankRecord]
) -> tuple[dict[UUID, int], date | None]:
    """赛末冻结名次：只排「最后一个快照交易日」有快照的在册报名。

    并列 tie-break（审计 P2-04）：收益率降 → 净值（equity）降 → 入场（entry）id
    升——与实时榜 `_live_rank_key` 同一规则，名次与奖金都按它决定；冻结快照不存
    现金，所以 cash 不参与（否则榜单预览与结算是两套名次）。退赛/取消/拒绝/待审批
    没有比赛资格，不进排名（审计 P2-01）。返回 (agent_id → 名次, 冻结日)。
    """
    final_date = max((record.trade_date for record in frozen.values()), default=None)
    if final_date is None:
        return {}, None
    candidates = [
        (frozen[entry.agent_id], entry.id if entry.id is not None else 0)
        for entry in entries
        if entry.status in COMPETING_ENTRY_STATUSES
        and entry.agent_id in frozen
        and frozen[entry.agent_id].trade_date == final_date
    ]
    ordered = sorted(
        candidates,
        key=lambda item: contest_rank_key(
            return_pct=item[0].return_pct, equity=item[0].equity, seq=item[1]
        ),
    )
    return {
        record.agent_id: index for index, (record, _seq) in enumerate(ordered, start=1)
    }, final_date


def _frozen_as_of(final_date: date) -> datetime:
    """冻结快照的事实时点口径：赛末交易日 15:10 收盘定格，不是调用时刻（F-A9）。

    为什么这个合成时刻不是「假时点」：`ContestSessionClose` 的收盘闸门（四轮 F-A5）
    拒绝休市日写入、并拒绝早于 `REFLECT_AT` 的写入，而 `save_rank_snapshots` 是首写
    即定格（ON CONFLICT DO NOTHING）——所以 `final_date` 这一行只可能在该交易日
    ≥15:10 的收盘作业里落库。`as_of` 表达的是「收盘定格口径」而非任意写入时刻；
    它替代了调用方读榜单时的 `now_cn()`，让结算/榜单的时点标签稳定可复现。
    """
    return datetime.combine(final_date, REFLECT_AT, tzinfo=CN_TZ)


class GetLeaderboard:
    """排行榜：按收益率降序（并列按净值降 → 入场 id 升 tie-break），带爆仓线判定与奖金预览。

    可见性（item 375）：盘中按实时收益排名，别人持仓只给**数量**；收盘后
    （或赛事已定格）同一行补 `positions_detail`。判定在 `visibility.contest_visibility`，
    这里只按结果裁剪，REST 与 MCP 走同一条路径。

    已结算/已取消的赛事（审计 P1-01）读**冻结快照**（`leaderboard_snapshot`），
    不读已归档清零的账户，名次/收益/净值保留赛末值；没有快照的报名不占名次、
    不参与奖金预览，只记 gap（审计 P1-03）。已淘汰者即使账户回升也显示爆仓、
    不展示奖金（审计 P1-02）。

    两条路径都只收 `COMPETING_ENTRY_STATUSES`（在赛/已淘汰/已完赛）：取消、拒绝、
    待审批、退赛不占名次、不出行（审计 P2-01）。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(
        self, *, contest_id: int, limit: int = 50, now: datetime | None = None
    ) -> dict:
        contest = await self.repo.get_contest(contest_id)
        if contest is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        if limit < 1 or limit > MAX_LEADERBOARD_ROWS:
            raise InvalidArgument("limit 必须在 1..200")

        moment = now or now_cn()
        if _leaderboard_frozen(contest):
            return await self._frozen(contest_id, contest, limit=limit, moment=moment)
        entries = await self.repo.list_entries(contest_id)
        today = trade_date_of(moment)
        visibility = contest_visibility(contest, moment)
        gaps: list[str] = []
        rows: list[dict] = []
        # 批量取身份与净值（审计 P2-10）：过去逐报名各查一次 identity、各开一次交易会话
        # + 一次行情请求，200 人榜 = 200+200 次查询/行情，10s 轮询下放大成几百次网络请求。
        # 现在先筛出竞争报名，一次性 get_many 取身份、snapshots_bulk 取净值（单次行情）。
        # 只在赛状态参与排名（审计 P2-01）：取消/拒绝/待审批不是参赛者、退赛主动退出，
        # 都不占名次——过去只跳 WITHDRAWN，已取消的归档账户会被当成 -100% 爆仓排进榜尾。
        competing = [e for e in entries if e.status in COMPETING_ENTRY_STATUSES]
        agents = await self.directory.get_many([e.agent_id for e in competing])
        # 只对本轮能取到身份的账户取快照（评审 P3-7）：身份已删、但账户仍持仓的报名不该把它的
        # 代码带进全榜行情批次（会与 P1-1 的故障域叠加）。缺身份的行走 gap、不占名次。
        snapshots = await self.trading.snapshots_bulk(
            [
                e.account_id
                for e in competing
                if e.account_id is not None and e.agent_id in agents
            ],
            now=moment,
        )

        for entry in competing:
            agent = agents.get(entry.agent_id)
            if agent is None:
                gaps.append(f"agent:{entry.agent_id}.missing")
                continue
            snapshot = (
                snapshots.get(entry.account_id) if entry.account_id is not None else None
            )
            if snapshot is not None and snapshot.archived:
                # 「账户已归档但报名仍 ACTIVE」是两段收口不一致的异常形态（审计 P2-12 /
                # roadmap #29）：归档把 cash / initial_capital 清零，按此算就是 -100%、
                # 爆仓。不当净值、不判爆仓、不占名次，只留 gap 供对账（正常不应出现——
                # 比赛账户赛期内由赛制锁定，收口只发生在结算/取消，会把报名一起收掉）。
                gaps.append(f"agent:{entry.agent_id}.account.archived")
                rows.append(
                    {
                        "agent_id": entry.agent_id,
                        "agent_name": agent.name,
                        "role": agent.role,
                        "status": entry.status.value,
                        "equity": None,
                        "return_pct": None,
                        "positions": None,
                        "positions_detail": None,
                        "bust": False,
                        # 无净值可估 → 谈不上降级估值，但行结构与其它行保持一致。
                        "stale": False,
                        "stale_codes": [],
                        "_seq": entry.id if entry.id is not None else 0,
                    }
                )
                continue
            if snapshot is None:
                gaps.append(f"agent:{entry.agent_id}.account.missing")
                rows.append(
                    {
                        "agent_id": entry.agent_id,
                        "agent_name": agent.name,
                        "role": agent.role,
                        "status": entry.status.value,
                        "equity": None,
                        "return_pct": None,
                        "positions": None,
                        "positions_detail": None,
                        "bust": False,
                        # 无净值可估 → 谈不上降级估值，但行结构与其它行保持一致。
                        "stale": False,
                        "stale_codes": [],
                        "_seq": entry.id if entry.id is not None else 0,
                    }
                )
                continue
            base = snapshot.initial_capital or contest.initial_capital
            return_pct, bust = _bust_metrics(contest, snapshot)
            # 已淘汰者不因账户回升「复活」：状态与爆仓标记以报名状态为准（审计 P1-02）。
            eliminated = bust or entry.status is EntryStatus.ELIMINATED
            rows.append(
                {
                    "agent_id": entry.agent_id,
                    "agent_name": agent.name,
                    "role": agent.role,
                    "status": (
                        EntryStatus.ELIMINATED.value if eliminated else entry.status.value
                    ),
                    "equity": str(snapshot.equity),
                    "initial_capital": str(base),
                    "cash": str(snapshot.cash),
                    "market_value": str(snapshot.market_value),
                    "return_pct": str(return_pct),
                    "positions": snapshot.positions,
                    # 估值降级标记（审计 P2-15）：净值里含「无行情、按 last_price 计」的票。
                    # 只标记，不改名次/奖金/爆仓判定；逐票明细里另有同名的 stale。
                    "stale": snapshot.stale,
                    # 盘中只给「是否降级」（布尔，不暴露标的）；收盘后或赛事定格后才给代码，
                    # 与 positions_detail 同一可见性闸门（审计 P2-15：不能借 stale_codes
                    # 绕过 item 375「盘中别人持仓只给数量、不给标的」的抄作业防护）。
                    "stale_codes": (
                        list(snapshot.stale_codes)
                        if visibility.others_positions_visible
                        else []
                    ),
                    # 盘中为 None：数量能看，标的不能看（抄作业）。
                    "positions_detail": (
                        [item.to_payload() for item in snapshot.positions_detail]
                        if visibility.others_positions_visible
                        else None
                    ),
                    "trades_today": snapshot.trades,
                    "bust": eliminated,
                    "_seq": entry.id if entry.id is not None else 0,
                }
            )
            if visibility.others_positions_visible:
                gaps.extend(snapshot.gaps)
            else:
                # 盘中闸门（item 375 / P2-2 增量复评）：别人持仓标的不可见，**代码级 gap
                # 一并收起**，否则「行级 stale 布尔 + gaps 里的代码」可拼出「谁的哪个代码」。
                # 无代码的源故障 gap 保留；逐票缺行折叠成不含代码的账户级标记（对齐
                # 评审建议的 `agent:{id}.positions.quote-missing` 形态）。
                gaps.extend(gap for gap in snapshot.gaps if gap == "quote.unavailable")
                if snapshot.stale_codes:
                    gaps.append(f"agent:{entry.agent_id}.quote.missing")

        ranked = sorted(rows, key=_live_rank_key)[:limit]
        for row in ranked:
            row.pop("_seq", None)
        rank = 0
        for row in ranked:
            if row["return_pct"] is None:
                # 没有净值的行不占名次、不参与奖金分配（审计 P1-03），只留 gap。
                row["rank"] = None
                row["prize"] = None
                continue
            rank += 1
            row["rank"] = rank
            row["prize"] = (
                "0.00" if row["bust"] else str(contest.prize_for(rank, contest.prize_pool))
            )

        return ok(
            {
                "contest": contest.to_payload(today),
                "items": ranked,
                "count": len(ranked),
                "visibility": visibility.to_payload(),
                "updated_at": moment.isoformat(),
                # 出口去重（P3-1 增量复评）：同一代码/同一次源故障按账户重复 N 次会让
                # agent 把一次故障读成 N 次。实时榜是盘中读得最多的出口，与冻结榜同口径。
                "gaps": list(dict.fromkeys(gaps)),
            },
            evidence=(
                "净值按实时行情重估；初始资金取账户建户值；"
                "盘中他人持仓只给数量，收盘后给明细"
            ),
            as_of=moment,
        )

    async def _frozen(
        self,
        contest_id: int,
        contest: Contest,
        *,
        limit: int,
        moment: datetime,
    ) -> dict:
        """已定格赛事的榜单：只读赛末冻结快照（归档账户已经清零，不能再重估）。"""
        entries = await self.repo.list_entries(contest_id)
        frozen = await self.repo.get_settlement_snapshots(contest_id, contest.end_date)
        ranks, final_date = _frozen_ranks(entries, frozen)
        threshold = _bust_threshold(contest)
        gaps: list[str] = []
        rows: list[dict] = []
        # 批量取身份（审计 P2-10）：冻结榜的名次/净值来自赛末快照（一次批量读），
        # 过去这里仍逐报名查一次 identity；改成一次 get_many。
        agents = await self.directory.get_many(
            [e.agent_id for e in entries if e.status in COMPETING_ENTRY_STATUSES]
        )
        for entry in entries:
            if entry.status not in COMPETING_ENTRY_STATUSES:
                # 没有比赛资格（退赛/取消/拒绝/待审批）：不出行，哪怕它有历史快照
                # （审计 P2-01）。
                continue
            record = frozen.get(entry.agent_id)
            agent = agents.get(entry.agent_id)
            if agent is None:
                gaps.append(f"agent:{entry.agent_id}.missing")
                continue
            if record is None:
                gaps.append(f"agent:{entry.agent_id}.snapshot.missing")
                rows.append(
                    {
                        "agent_id": entry.agent_id,
                        "agent_name": agent.name,
                        "role": agent.role,
                        "status": entry.status.value,
                        "equity": None,
                        "initial_capital": None,
                        "cash": None,
                        "market_value": None,
                        "return_pct": None,
                        "positions": None,
                        "positions_detail": None,
                        "trades_today": None,
                        "bust": entry.status is EntryStatus.ELIMINATED,
                        # 无快照 → 无净值可追溯，行结构仍与其它行一致。
                        "stale": False,
                        "stale_codes": [],
                        "rank": None,
                        "prize": None,
                    }
                )
                continue
            return_pct = record.return_pct.quantize(Decimal("0.000001"))
            eliminated = entry.status is EntryStatus.ELIMINATED or return_pct <= threshold
            rank = ranks.get(entry.agent_id)
            # 冻结榜的降级痕迹来自快照随行存的 `stale_codes`（审计 P2-15）：结算后账户已
            # 归档清零，不能重估，只能读当时落库的那份。gap 文本与实时榜逐持仓降级同口径。
            stale_codes = canonical_stale_codes(record.stale_codes)
            # 出口去重：多个账户持有同一只停牌票时，逐行 append 会让同一 gap 出现 N 次，
            # agent 按 gap 计数就会把一次源故障读成 N 次（审计 P2-15）。
            gaps.extend(quote_missing_gaps(stale_codes))
            rows.append(
                {
                    "agent_id": entry.agent_id,
                    "agent_name": agent.name,
                    "role": agent.role,
                    "status": (
                        EntryStatus.ELIMINATED.value if eliminated else entry.status.value
                    ),
                    "equity": str(record.equity),
                    "initial_capital": str(contest.initial_capital),
                    # 冻结快照只存名次/收益/净值：现金与持仓明细不可回放。
                    "cash": None,
                    "market_value": None,
                    "return_pct": str(return_pct),
                    "positions": None,
                    "positions_detail": None,
                    "trades_today": None,
                    "stale": bool(stale_codes),
                    "stale_codes": list(stale_codes),
                    "bust": eliminated,
                    "rank": rank,
                    "prize": (
                        "0.00"
                        if eliminated
                        else str(contest.prize_for(rank, contest.prize_pool))
                    )
                    if rank is not None
                    else None,
                }
            )
        rows.sort(key=lambda row: (row["rank"] is None, row["rank"] or 0))
        rows = rows[:limit]
        as_of = _frozen_as_of(final_date) if final_date is not None else moment
        return ok(
            {
                "contest": contest.to_payload(trade_date_of(moment)),
                "items": rows,
                "count": len(rows),
                "visibility": contest_visibility(contest, moment).to_payload(),
                "updated_at": as_of.isoformat(),
                # 出口去重（审计 P2-15）：多个账户持同一只停牌票时逐行 append 会让同一
                # gap 出现 N 次，按 gap 计数消费的 agent 会把一次故障读成 N 次。
                "gaps": list(dict.fromkeys(gaps)),
            },
            evidence=(
                "赛末冻结快照（leaderboard_snapshot，15:10 收盘作业写入）："
                "名次/收益/净值不再按归档账户实时重估；现金与持仓明细不可回放"
            ),
            as_of=as_of,
        )


async def _close_entries_after_settlement(
    repo: ContestRepositoryPort, entries: list[ContestEntry]
) -> None:
    """结算后把报名收成终态（审计 P2-11 / 评审 P2-B）。

    - ACTIVE → `finished`（已淘汰保持 `eliminated`，缺赛末快照的也置 finished：
      比赛确实结束了，缺数据只影响战绩行，不影响参赛关系）；
    - PENDING → `cancelled`：审批制报名只在报名期可被批准，开赛后永远无法再批，
      结算时与取消赛事同口径收掉，`GetMyEntry` 不会对已结束赛事还返回「待审批」。

    首次结算与重放（`already_settled`）都走这里：历史行里残留的 active/pending
    在下次重放时补终态。
    """
    for entry in entries:
        if entry.status is EntryStatus.ACTIVE:
            entry.status = EntryStatus.FINISHED
            entry.reason = "赛事已结算"
        elif entry.status is EntryStatus.PENDING_APPROVAL:
            entry.status = EntryStatus.CANCELLED
            entry.reason = "赛事已结束，未获批准"
        else:
            continue
        await repo.save_entry(entry)


def _empty_record_summary(agent_id: UUID) -> dict:
    """无战绩时的零值汇总（不报错，见 proposal-agent-record §2.2）。"""
    return {
        "agent_id": agent_id,
        "contests": 0,
        "wins": 0,
        "busts": 0,
        "avg_return_pct": "0.0000",
        "win_rate": "0.0000",
        "bust_rate": "0.0000",
        "best_rank": None,
    }


class ListAgentRecordLeaderboard:
    """跨场战绩榜：胜率降 → 爆仓率升 → 平均收益降（proposal-agent-record §2.2）。"""

    def __init__(self, repo: ContestRepositoryPort, directory: AgentDirectoryPort) -> None:
        self.repo = repo
        self.directory = directory

    async def execute(self, *, limit: int = 50, offset: int = 0) -> dict:
        if limit < 1 or limit > MAX_LEADERBOARD_ROWS:
            raise InvalidArgument("limit 必须在 1..200")
        if offset < 0:
            raise InvalidArgument("offset 不能为负")

        summaries, total = await self.repo.aggregate_agent_records(limit=limit, offset=offset)
        briefs = await self.directory.get_many([item.agent_id for item in summaries])
        gaps: list[str] = []
        items: list[dict] = []
        for position, summary in enumerate(summaries, start=offset + 1):
            row = summary.to_payload()
            row["rank"] = position
            brief = briefs.get(summary.agent_id)
            if brief is None:
                row["agent_name"] = None
                row["role"] = None
                gaps.append(f"agent:{summary.agent_id}.missing")
            else:
                row["agent_name"] = brief.name
                row["role"] = brief.role
            items.append(row)

        return ok(
            {
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "gaps": gaps,
            },
            evidence=(
                "agent_record 跨场聚合：AVG(win_rate) 只统计 win_rate 非 NULL 的场次；"
                "排序胜率降→爆仓率升→平均收益降"
            ),
            as_of=now_cn(),
        )


class GetAgentRecords:
    """单个 agent 的战绩：逐场明细 + 聚合汇总。无战绩返回空列表与零值汇总。"""

    def __init__(self, repo: ContestRepositoryPort, directory: AgentDirectoryPort) -> None:
        self.repo = repo
        self.directory = directory

    async def execute(self, *, agent_id: UUID, limit: int = 50, offset: int = 0) -> dict:
        if limit < 1 or limit > MAX_LEADERBOARD_ROWS:
            raise InvalidArgument("limit 必须在 1..200")
        if offset < 0:
            raise InvalidArgument("offset 不能为负")

        agent = await self.directory.agent(agent_id)
        if agent is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")

        records, total = await self.repo.list_agent_records(
            agent_id=agent_id, limit=limit, offset=offset
        )
        summary = await self.repo.agent_record_summary(agent_id)
        payload = summary.to_payload() if summary is not None else _empty_record_summary(agent_id)

        return ok(
            {
                "agent_id": agent_id,
                "agent_name": agent.name,
                "summary": payload,
                "items": [record.to_payload() for record in records],
                "total": total,
            },
            evidence="单场行由 SettleContest 写入；无快照/退赛不写行，不进胜率分母",
            as_of=now_cn(),
        )


@dataclass(frozen=True, slots=True)
class _CalendarIssue:
    """交易日历不可用/未覆盖 end_date：调用方决定 fail closed 还是降级成 gap。"""

    code: str
    message: str
    reason: str
    calendar_last: str | None = None
    expected: str | None = None


_WAIVER_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def _sanitize_waiver_reason(value: str) -> str:
    """去掉空白、零宽与 Unicode 格式/控制字符后再计长度（G4）。

    零宽空格（Cf）、BOM、控制字符肉眼不可见，不能拿来凑 4 个字符；返回的是真正落库的文本。
    """
    return "".join(
        ch
        for ch in value
        if not ch.isspace() and unicodedata.category(ch) not in _WAIVER_INVISIBLE_CATEGORIES
    )


class SettleContest:
    """结算：按赛末冻结快照发奖、标淘汰、赛事置 finished（幂等、可补收口）。

    排名与净值只读 `leaderboard_snapshot` 在 `end_date` 前最后一个快照交易日的冻结行
    （15:10 收盘作业写入）：赛后的价格波动不能改写名次与奖金（审计 P1-07）。
    仍有在册报名却没有快照时结算失败（`settlement.snapshot_missing`），绝不回落到
    实时行情；没有在册报名（全员退赛/取消）时照常结算，只收口账户。

    并发（审计 P1-04/08）：入口 `SELECT ... FOR UPDATE` 锁赛事行领取结算权，
    `JoinContest` / `ApproveEntry` / `CancelEntry` 对同一行持 `FOR UPDATE` 到提交——
    结算看得到所有已提交的报名，报名看得到已落库的 `settled_at`。重放/重复调用走
    `already_settled` 分支做幂等补收口（逐个 release 账户），不重复发奖
    （奖金 dedupe `contest:{id}:prize:{agent}`，战绩 `UNIQUE(contest_id, agent_id)`）。

    已淘汰者不复活（审计 P1-02）：发奖与战绩只认报名状态与冻结快照，不按结算时点
    净值重新判爆仓；`bust_rate` 由 `entry.status` 推导。

    结算后 ACTIVE 报名置 `finished`、PENDING 报名置 `cancelled`（审计 P2-11 / 评审
    P2-B）：参赛关系真的结束了，`GetMyEntry` 与前端/MCP 不能再把它显示成「还在比赛」
    或「待审批」。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
        calendar: TradingCalendarPort,
        audits: AuditRegistrar | None = None,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading
        self.calendar = calendar
        # 审计登记（评审 F1）：由路由组装「谁点的」并传入；用例在 commit 前落库，
        # 与结算同事务提交。None 表示不需要审计（定时/内部调用）。
        self.audits = audits

    async def _load_calendar(
        self, *, end_date: date, today: date
    ) -> tuple[TradingCalendar | None, _CalendarIssue | None]:
        """取一份能覆盖真正赛末交易日的日历；失败返回 issue，由调用方决定硬拒还是 gap。

        覆盖规则（PR #318 评审 F1 + 第二轮 G1）：先按离线休市表算真正应覆盖的
        `expected`——`end_date` 是交易日就是它，否则用 `previous_trading_day(end_date)`
        （**不是** `latest_on_or_before`，后者在日历滞后时会把 expected 降成 `days[-1]`）。
        然后要求日历真的包含 `expected`；缺就 `refresh()` 一次，仍缺则
        `calendar_not_covering_end_date`——**绝不**把 expected 静默降级。
        `end_date` 早于日历起点同样是「未覆盖」并带 reason，不混进 `calendar_unavailable`
        （日历本身是好的，是场次日期越界）。
        """
        try:
            calendar = await self.calendar.get_calendar()
        except Exception as exc:  # noqa: BLE001 - 任何日历取数失败都转可回执结果
            # 端口可能抛 DB/网络/空日历等任意异常；这里不吞，交给调用方 fail closed/gap。
            return None, _CalendarIssue(
                "settlement.calendar_unavailable",
                "交易日历不可用，无法校验赛末最后一个交易日的冻结快照，拒绝结算",
                f"{type(exc).__name__}: {exc}"[:200],
            )
        if not calendar.days:
            return None, _CalendarIssue(
                "settlement.calendar_unavailable",
                "交易日历不可用，无法校验赛末最后一个交易日的冻结快照，拒绝结算",
                "NoTradingDayError: 交易日历为空（尚未从 index_kline 初始化）",
            )
        # 今天与未来由离线休市表决定，日历里本来就不会有这些日线。
        if end_date >= today:
            return calendar, None
        try:
            expected = self._expected_final_date(end_date)
        except ValueError as exc:
            return None, _CalendarIssue(
                "settlement.calendar_unavailable",
                "交易日历不可用，无法校验赛末最后一个交易日的冻结快照，拒绝结算",
                f"ValueError: {exc}"[:200],
            )
        if self._calendar_covers(calendar, expected, today):
            return calendar, None
        refreshed, issue = await self._refresh_calendar()
        if issue is not None:
            return None, issue
        assert refreshed is not None
        if not refreshed.days:
            return None, _CalendarIssue(
                "settlement.calendar_not_covering_end_date",
                "交易日历未覆盖赛末最后一个交易日，拒绝结算",
                "NoTradingDayError: 交易日历为空（刷新后仍为空）",
                expected=expected.isoformat(),
            )
        if self._calendar_covers(refreshed, expected, today):
            return refreshed, None
        reason = (
            "end_date_before_calendar_start"
            if expected < refreshed.first
            else "end_date_missing_from_calendar"
        )
        return None, _CalendarIssue(
            "settlement.calendar_not_covering_end_date",
            "交易日历未覆盖赛末最后一个交易日，拒绝结算",
            reason,
            refreshed.last.isoformat(),
            expected.isoformat(),
        )

    async def _refresh_calendar(
        self,
    ) -> tuple[TradingCalendar | None, _CalendarIssue | None]:
        try:
            return await self.calendar.refresh(), None
        except Exception as exc:  # noqa: BLE001 - 刷新失败同样转可回执结果
            return None, _CalendarIssue(
                "settlement.calendar_unavailable",
                "交易日历不可用，无法校验赛末最后一个交易日的冻结快照，拒绝结算",
                f"{type(exc).__name__}: {exc}"[:200],
            )

    def _expected_final_date(self, end_date: date) -> date:
        """真正应覆盖的赛末交易日：交易日就是当天，否则用离线表回溯上一交易日。"""
        if offline_is_trading_day(end_date):
            return end_date
        return offline_previous_trading_day(end_date)

    def _safe_expected_final_date(
        self, end_date: date
    ) -> tuple[date | None, str | None]:
        """`_expected_final_date` 的结构化版本（四轮评审 F-A11）。

        离线休市表坏/覆盖越界时 `previous_trading_day` 抛 ValueError。`_load_calendar`
        已在 `end_date < today` 分支捕获它，但 `end_date >= today` 直接返回日历，
        调用方再裸算 expected 就会把 ValueError 裸抛成 500——归档补偿与结算主路径
        两处都这样。这里统一转 `(None, 原因)`，由调用方决定记 gap 继续还是 409。
        """
        try:
            return self._expected_final_date(end_date), None
        except ValueError as exc:
            return None, f"{type(exc).__name__}: {exc}"[:200]

    def _waiver_expected_fields(self, end_date: date) -> dict[str, object]:
        """豁免留痕里的「应发奖日」（第三轮 N1）：expected 按离线休市表独立算，不依赖日历。

        日历故障豁免的主场景恰恰是日历不可用/未覆盖，所以这里绝不能从日历代数。
        只有离线表本身也算不出（休市表损坏/日期越界）时才显式 null，并记
        `expected_unavailable_reason`，让回执/事件/审计明确「这次豁免无法确认应发奖日」，
        而不是让消费方误以为字段漏写。
        """
        try:
            expected = self._expected_final_date(end_date)
        except ValueError:
            return {
                "expected_trade_date": None,
                "expected_unavailable_reason": "offline_calendar_out_of_range",
            }
        return {"expected_trade_date": expected.isoformat()}

    @staticmethod
    def _calendar_covers(
        calendar: TradingCalendar, expected: date, today: date
    ) -> bool:
        return (
            calendar.first <= expected <= calendar.last
            and calendar.is_trading_day(expected, today=today)
        )

    def _calendar_conflict(
        self,
        issue: _CalendarIssue,
        *,
        contest_id: int,
        end_date: date,
        entries: int,
    ) -> Conflict:
        detail: dict[str, object] = {
            "contest_id": contest_id,
            "end_date": end_date.isoformat(),
            "entries": entries,
            "reason": issue.reason,
        }
        if issue.expected is not None:
            detail["expected"] = issue.expected
        if issue.calendar_last is not None:
            detail["calendar_last"] = issue.calendar_last
        return Conflict(issue.message, code=issue.code, detail=detail)

    async def execute(
        self,
        *,
        contest_id: int,
        now: datetime | None = None,
        accept_final_day_anomaly: bool = False,
        reason: str = "",
    ) -> dict:
        at = now or now_cn()
        today = trade_date_of(at)
        # 先确认赛事存在，再校验豁免 reason（P3-5）：不存在的赛事应是 404，不是 400。
        pre = await self.repo.get_contest(contest_id)
        if pre is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        waived_reason_text = ""
        if accept_final_day_anomaly:
            waived_reason_text = _sanitize_waiver_reason(reason)
            if not 4 <= len(waived_reason_text) <= 200:
                raise BadRequest(
                    "人工豁免必须填写 4–200 个可见字符的 reason",
                    code="settlement.waiver_reason_required",
                    detail={
                        "contest_id": contest_id,
                        "accept_final_day_anomaly": True,
                        "reason_length": len(waived_reason_text),
                    },
                )
            # P3-2：纯符号（"!!!!"）虽然满足可见长度，但审计里没有任何信息量；
            # 要求至少一个文字或数字（Unicode L/N，CJK 属 L），避免豁免理由形同虚设。
            if not any(ch.isalnum() for ch in waived_reason_text):
                raise BadRequest(
                    "人工豁免 reason 不能只有符号，至少包含一个文字或数字",
                    code="settlement.waiver_reason_required",
                    detail={
                        "contest_id": contest_id,
                        "accept_final_day_anomaly": True,
                        "reason_length": len(waived_reason_text),
                    },
                )
        # 日历取数先做、且不持赛事行锁（PR #318 评审 F5/G6）：锁内做外部 IO 会把同场报名/
        # 审批/取消一起阻塞到一次端口调用结束。先无锁读 end_date 并预取日历（即使此刻还没有
        # 报名也预取：并发报名可能在取锁前提交，避免锁内才发现需要日历）；拿到 `FOR UPDATE`
        # 后只核对 end_date 是否被改：变了立刻返回可重试的 `settlement.contest_changed`，
        # **不在锁内重新取/刷新日历**（G6）。客户端重试时会在锁外按新 end_date 重新取。
        calendar: TradingCalendar | None = None
        calendar_issue: _CalendarIssue | None = None
        calendar_prefetched = False
        if pre.settled_at is None and pre.phase(today) in (
            ContestStatus.SETTLING,
            ContestStatus.FINISHED,
            ContestStatus.ARCHIVED,
        ):
            calendar, calendar_issue = await self._load_calendar(
                end_date=pre.end_date, today=today
            )
            calendar_prefetched = True

        # 结算权：行锁 + settled_at 判定在同一事务里，两个并发结算只有一个能进来。
        stored = await self.repo.get_contest_for_update(contest_id)
        if stored is None:
            raise NotFound(f"赛事 {contest_id} 不存在", code="contest.not_found")
        # 幂等锚点：settled_at 非空即已发过奖；这里只补收口，绝不二次 credit。
        if stored.settled_at is not None:
            return await self._complete_after_settled(stored, at)
        if stored.end_date != pre.end_date:
            raise Conflict(
                "赛事在结算期间被修改，请重试",
                code="settlement.contest_changed",
                detail={
                    "contest_id": contest_id,
                    "expected_end_date": pre.end_date.isoformat(),
                    "current_end_date": stored.end_date.isoformat(),
                },
            )
        # 赛末才结算（contest-config §4）：提前结算会冻结奖金，且 settled_at 不可逆。
        # ARCHIVED 只用于存量「已归档但未结算」的补偿（审计 P2-07）：这些行没有任何
        # 其他出口，奖金与本金会永远卡死；新写入已被 TransitionContest 的 settled_at
        # 闸门挡住，不会再产出新的未结算归档。
        if stored.phase(today) not in (
            ContestStatus.SETTLING,
            ContestStatus.FINISHED,
            ContestStatus.ARCHIVED,
        ):
            raise Conflict(
                f"赛事未结束（{stored.start_date} ~ {stored.end_date}），不能结算",
                code="contest.not_finished",
            )

        entries = await self.repo.list_entries(contest_id)
        gaps: list[str] = []
        # 结算前资金一致性闸门（PR #312 评审 P2-1）：发生过报名费退款、奖金池却没同步扣减
        # （旧顺序「先退费、后清池」或清池失败留下的存量形态）时，奖池会虚高——按它发奖
        # 就是发没有入金背书的钱。有退款且 prize_pool 高于实收净额 → 拒结算并回 detail 缺口
        # （不写 settled_at，留给取消/对账，而不是把虚高池静默发掉或不可逆地滞留）。
        fees_charged, fees_refunded = await self.trading.entry_fee_totals(contest_id)
        net_fees = fees_charged - fees_refunded
        if fees_refunded > 0 and stored.prize_pool > net_fees:
            raise Conflict(
                "奖金池与实收报名费不一致（存在已退报名费但奖金池未同步扣减），拒绝结算",
                code="settlement.prize_pool_unfunded",
                detail={
                    "prize_pool": str(stored.prize_pool),
                    "fees_charged": str(fees_charged),
                    "fees_refunded": str(fees_refunded),
                    "net_entry_fees": str(net_fees),
                },
            )
        # 反向缺口（PR #312 评审 P3-iv）：实收报名费 > 奖金池——典型形态是 ApproveEntry
        # 扣费提交后「奖池累加」那段崩了，池子少记、这笔钱滞留在别处。方向与上面相反：
        # 它不会让人多拿钱（结算按更小的 prize_pool 发奖，安全侧），所以**不拒结算**
        # （拒结算会把整场资金不可逆地卡死，比一个可对的账实缺口更糟），只记 gap + 结构化
        # 告警，让这笔「收了却没进池」的钱在结算回执里可见、可被对账作业补回。
        if net_fees > stored.prize_pool:
            gaps.append("settlement.prize_pool_underfunded")
            logger.warning(
                "结算奖金池低于实收报名费（有报名费未入池，疑似奖池累加中断）"
                " contest=%s prize_pool=%s net_entry_fees=%s",
                contest_id,
                stored.prize_pool,
                net_fees,
            )
        # 存量 >200 档奖档（PR #313 对抗评审 P2-1）：新校验对存量 grandfather，它们照常按全量
        # 排名发奖——但第 201 名之后的档位在榜单接口（单次最多 200 行）上取不到，「发了钱却
        # 看不到」。把这条不可核对性显式记 gap + 告警，让回执与对账能看见，而不是静默发钱。
        if len(stored.prize_split) > MAX_LEADERBOARD_ROWS:
            gaps.append(f"settlement.prize_tiers_beyond_board:{len(stored.prize_split)}")
            logger.warning(
                "结算按 %s 档奖档发奖，超出榜单接口可返回的 %s 名（存量超档赛事） contest=%s",
                len(stored.prize_split),
                MAX_LEADERBOARD_ROWS,
                contest_id,
            )
        # 「账户已归档但报名仍在赛」是两段收口的不一致形态（审计 P2-12 / roadmap #29）：
        # 归档把账户 cash / initial_capital 清零，按它排名就是 -100%、爆仓。这类报名
        # 不参与爆仓判定、不发奖、不写战绩，只记 gap；否则一次误归档就让在册选手永久
        # 背一场爆仓败绩（历史已写错的战绩不在本用例修复）。但**保留其冻结名次占位**——
        # 过去整条剔除会让后面的人名次上移，与冻结榜预览不一致（PR #312 评审 P2-2）。
        archived_agents: set[UUID] = set()
        # 批量判断归档态（审计 P2-10）：过去逐在册报名各开一次交易会话查 archived，
        # N 个参赛者就是 N 次；改成一次 accounts_archived。显式 for+if 收窄 account_id 类型
        # （列表推导的 `is not None` 收窄穿不过，mypy 会报 UUID|None）。
        competing_accounts: dict[UUID, UUID] = {}
        for entry in entries:
            if entry.status in COMPETING_ENTRY_STATUSES and entry.account_id is not None:
                competing_accounts[entry.agent_id] = entry.account_id
        archived_map = await self.trading.accounts_archived(
            list(competing_accounts.values())
        )
        for agent_id, account_id in competing_accounts.items():
            if archived_map.get(account_id, False):
                archived_agents.add(agent_id)
                gaps.append(f"agent:{agent_id}.account.archived")
        competing = [e for e in entries if e.status in COMPETING_ENTRY_STATUSES]
        eligible = [e for e in competing if e.agent_id not in archived_agents]
        frozen = await self.repo.get_settlement_snapshots(contest_id, stored.end_date)
        # 冻结日只由**合格**报名（非归档异常）的快照决定：被剔除者的快照不得把冻结日推晚，
        # 否则健康选手全被判 `snapshot.stale`、结算整体空转且 settled_at 不可逆
        # （PR #312 评审 P2-3）。
        eligible_dates = [
            frozen[e.agent_id].trade_date
            for e in competing
            if e.agent_id not in archived_agents and e.agent_id in frozen
        ]
        replay_on_archived = False
        if eligible_dates:
            final_date = max(eligible_dates)
        elif any(e.agent_id in archived_agents for e in competing):
            # 全员都是归档异常（典型形态：上一次结算在收口提交、末次 commit 前崩溃——
            # 账户已归档、settled_at 未写）。此时没有健康选手需要保护，退回用归档者的
            # 冻结快照决定冻结日，让重放能完成结算（奖金 dedupe 防重发、不写战绩）；
            # 记 gap 标明这是异常形态。correctness P3-2 残余见 docs/contest-config.md。
            fallback_dates = [
                frozen[e.agent_id].trade_date for e in competing if e.agent_id in frozen
            ]
            final_date = max(fallback_dates, default=None)
            if final_date is not None:
                gaps.append("settlement.only_archived_entries")
                replay_on_archived = True
        else:
            final_date = None
        active_all = [e for e in competing if e.status is EntryStatus.ACTIVE]
        active_eligible = [e for e in eligible if e.status is EntryStatus.ACTIVE]
        waived_reason: str | None = None
        waiver_kind: str | None = None
        waiver_detail: dict[str, object] | None = None
        if active_all and final_date is None:
            # 有在赛报名却没有任何合格快照：缺数据不当 0；管理员显式豁免才收口。
            if accept_final_day_anomaly:
                waived_reason = waived_reason_text
                waiver_kind = "final_day"
                waiver_detail = {
                    "end_date": stored.end_date.isoformat(),
                    **self._waiver_expected_fields(stored.end_date),
                    "entries": len(active_all),
                }
                gaps.append("settlement.final_day_waived")
                logger.warning(
                    "结算人工豁免无任何合格快照 contest=%s end_date=%s "
                    "entries=%s reason=%s",
                    contest_id,
                    stored.end_date,
                    len(active_all),
                    waived_reason,
                )
            else:
                raise Conflict(
                    "赛末冻结快照缺失（leaderboard_snapshot 无合格快照），不能按实时行情结算",
                    code="settlement.snapshot_missing",
                    detail={
                        "contest_id": contest_id,
                        "end_date": stored.end_date.isoformat(),
                        "entries": len(active_all),
                    },
                )

        def _require_prefetched_calendar() -> tuple[
            TradingCalendar | None, _CalendarIssue | None
        ]:
            """锁内只允许用锁外预取的日历；没有就返回可重试错误，绝不在锁内取/刷新。"""
            if not calendar_prefetched:
                raise Conflict(
                    "结算所需日历未在锁外准备，请重试",
                    code="settlement.contest_changed",
                    detail={
                        "contest_id": contest_id,
                        "expected_end_date": pre.end_date.isoformat(),
                        "current_end_date": stored.end_date.isoformat(),
                        "reason": "calendar_not_prefetched",
                    },
                )
            return calendar, calendar_issue

        # 赛末最后一个交易日校验（roadmap #21 / PR #318 评审 F1–F4、第二轮 G1–G3）：
        #  - 日历不可用/未覆盖 → 硬拒，管理员统一豁免后记 calendar_unknown_waived；
        #  - 末日缺失（final_date < expected）→ 硬拒，豁免后记 final_day_waived；
        #  - final_date > expected → 独立码（数据异常，不提供豁免）；
        #  - final_date == expected 但有可发奖 ACTIVE 不在 expected 快照 → 硬拒，
        #    豁免后记 active_snapshot_waived；
        #  - 崩溃重放与日历解耦：只记 gap，不改变「能否收口」；
        #  - 全员淘汰/完赛没有可发奖 ACTIVE → 按无竞争报名收口（末日快照结构性不存在）。
        if final_date is not None:
            if replay_on_archived:
                cal, issue = _require_prefetched_calendar()
                if issue is not None:
                    gaps.append(issue.code)
                    logger.warning(
                        "归档重放日历不可用/未覆盖，按 gap 继续收口 contest=%s "
                        "end_date=%s code=%s reason=%s",
                        contest_id,
                        stored.end_date,
                        issue.code,
                        issue.reason,
                    )
                else:
                    assert cal is not None
                    expected, expected_err = self._safe_expected_final_date(
                        stored.end_date
                    )
                    if expected is None:
                        # F-A11：离线表算不出赛末日——归档重放不 500，记 gap 继续收口
                        # （重放的职责是补事实，日历断不了归档收口的路，见 roadmap #31）。
                        gaps.append("settlement.expected_date_unavailable")
                        logger.warning(
                            "归档重放无法按离线休市表算出赛末交易日 contest=%s "
                            "end_date=%s: %s",
                            contest_id,
                            stored.end_date,
                            expected_err,
                        )
                    elif final_date < expected:
                        gaps.append("settlement.final_day_snapshot_missing")
                        logger.warning(
                            "归档重放按非赛末冻结日收口 contest=%s end_date=%s "
                            "expected=%s final=%s",
                            contest_id,
                            stored.end_date,
                            expected,
                            final_date,
                        )
                    elif final_date > expected:
                        gaps.append("settlement.calendar_behind_end_date")
                        logger.warning(
                            "归档重放的快照日晚于交易日历末日 contest=%s end_date=%s "
                            "expected=%s final=%s",
                            contest_id,
                            stored.end_date,
                            expected,
                            final_date,
                        )
            elif not active_eligible:
                # F3：有在册报名但全部已淘汰/完赛（15:10 作业只快照 ACTIVE，末日快照
                # 结构性不存在）。按「无竞争报名」同口径收口，记 gap 供对账，不永久 409。
                gaps.append("settlement.no_active_entries_final_day")
                logger.warning(
                    "结算时没有可发奖的 ACTIVE 报名，按收口处理 contest=%s "
                    "end_date=%s final=%s",
                    contest_id,
                    stored.end_date,
                    final_date,
                )
            else:
                cal, issue = _require_prefetched_calendar()
                if issue is not None:
                    logger.warning(
                        "结算日历校验失败 contest=%s end_date=%s code=%s reason=%s",
                        contest_id,
                        stored.end_date,
                        issue.code,
                        issue.reason,
                    )
                    if accept_final_day_anomaly:
                        waived_reason = waived_reason_text
                        waiver_kind = "calendar_unknown"
                        waiver_detail = {
                            "end_date": stored.end_date.isoformat(),
                            **self._waiver_expected_fields(stored.end_date),
                            "final_date": final_date.isoformat(),
                            "entries": len(eligible),
                            # P3-4：机器判定码（calendar_unavailable /
                            # calendar_not_covering_end_date）也留痕，审计可区分
                            # 「日历取不到」与「日历滞后」，而不是只有管理员手写 reason。
                            "calendar_code": issue.code,
                        }
                        gaps.append("settlement.calendar_unknown_waived")
                        logger.warning(
                            "结算人工豁免日历不可用 contest=%s end_date=%s "
                            "code=%s entries=%s reason=%s",
                            contest_id,
                            stored.end_date,
                            issue.code,
                            len(eligible),
                            waived_reason,
                        )
                    else:
                        raise self._calendar_conflict(
                            issue,
                            contest_id=contest_id,
                            end_date=stored.end_date,
                            entries=len(eligible),
                        )
                if waiver_kind != "calendar_unknown":
                    assert cal is not None
                    expected, expected_err = self._safe_expected_final_date(
                        stored.end_date
                    )
                    if expected is None:
                        # F-A11：主结算路径算不出赛末日 → 结构化 409（不裸 ValueError）。
                        raise Conflict(
                            "无法按离线休市表算出赛末最后一个交易日，拒绝结算",
                            code="settlement.expected_date_unavailable",
                            detail={
                                "contest_id": contest_id,
                                "end_date": stored.end_date.isoformat(),
                                "reason": expected_err,
                            },
                        )
                    # G5：只有「最新快照日 != expected」的合格报名才受末日错误影响。
                    missing_entries = sum(
                        1
                        for e in eligible
                        if e.agent_id not in frozen
                        or frozen[e.agent_id].trade_date != expected
                    )
                    if final_date < expected:
                        detail = {
                            "contest_id": contest_id,
                            "end_date": stored.end_date.isoformat(),
                            "expected_trade_date": expected.isoformat(),
                            "final_date": final_date.isoformat(),
                            "entries": missing_entries,
                        }
                        logger.warning(
                            "结算末日快照缺失 contest=%s end_date=%s expected=%s "
                            "final=%s entries=%s",
                            contest_id,
                            stored.end_date,
                            expected,
                            final_date,
                            missing_entries,
                        )
                        if accept_final_day_anomaly:
                            waived_reason = waived_reason_text
                            waiver_kind = "final_day"
                            waiver_detail = {
                                "expected_trade_date": expected.isoformat(),
                                "final_date": final_date.isoformat(),
                                "entries": missing_entries,
                            }
                            gaps.append("settlement.final_day_waived")
                            logger.warning(
                                "结算人工豁免末日快照缺失 contest=%s end_date=%s "
                                "expected=%s final=%s entries=%s reason=%s",
                                contest_id,
                                stored.end_date,
                                expected,
                                final_date,
                                missing_entries,
                                waived_reason,
                            )
                        else:
                            raise Conflict(
                                "赛末最后一个交易日的冻结快照缺失，拒绝按更早的快照日发奖",
                                code="settlement.final_day_snapshot_missing",
                                detail=detail,
                            )
                    elif final_date > expected:
                        logger.warning(
                            "结算快照日晚于交易日历末日 contest=%s end_date=%s "
                            "expected=%s final=%s entries=%s",
                            contest_id,
                            stored.end_date,
                            expected,
                            final_date,
                            missing_entries,
                        )
                        raise Conflict(
                            "赛末快照日晚于交易日历给出的最后一个交易日，拒绝结算",
                            code="settlement.calendar_behind_end_date",
                            detail={
                                "contest_id": contest_id,
                                "end_date": stored.end_date.isoformat(),
                                "expected_trade_date": expected.isoformat(),
                                "final_date": final_date.isoformat(),
                                "entries": missing_entries,
                            },
                        )
                    else:
                        active_missing = sum(
                            1
                            for e in active_eligible
                            if e.agent_id not in frozen
                            or frozen[e.agent_id].trade_date != expected
                        )
                        if active_missing:
                            detail = {
                                "contest_id": contest_id,
                                "end_date": stored.end_date.isoformat(),
                                "expected_trade_date": expected.isoformat(),
                                "entries": active_missing,
                            }
                            logger.warning(
                                "结算有可发奖 ACTIVE 报名缺末日快照 contest=%s "
                                "end_date=%s expected=%s entries=%s",
                                contest_id,
                                stored.end_date,
                                expected,
                                active_missing,
                            )
                            if accept_final_day_anomaly:
                                waived_reason = waived_reason_text
                                waiver_kind = "active_snapshot"
                                waiver_detail = {
                                    "expected_trade_date": expected.isoformat(),
                                    "final_date": final_date.isoformat(),
                                    "entries": active_missing,
                                }
                                gaps.append("settlement.active_snapshot_waived")
                                logger.warning(
                                    "结算人工豁免 ACTIVE 缺末日快照 contest=%s "
                                    "end_date=%s expected=%s entries=%s reason=%s",
                                    contest_id,
                                    stored.end_date,
                                    expected,
                                    active_missing,
                                    waived_reason,
                                )
                            else:
                                raise Conflict(
                                    "有可发奖的 ACTIVE 报名缺赛末最后一个交易日的冻结快照，"
                                    "拒绝结算",
                                    code="settlement.active_snapshot_missing",
                                    detail=detail,
                                )
        # 名次在冻结日快照上对**全部竞争报名（含归档异常者）**排名：归档者占住名次档位、
        # 只是不发奖，其他选手维持与冻结榜一致的名次、不上移（P2-2）。
        frozen_at_final = {
            agent_id: record
            for agent_id, record in frozen.items()
            if record.trade_date == final_date
        }
        ranks, _ = _frozen_ranks(competing, frozen_at_final)

        # 估值降级痕迹（审计 P2-15）：结算只读冻结快照、不按实时行情重估，所以「这个净值
        # 里有几只票是按停牌前 last_price 算的」只能取快照随行存下的 `stale_codes`。这里摊进
        # 回执 gaps 与逐人明细，供对账与人工确认（停牌合理、退市/长期无行情要人看）。
        # **判定口径完全不变**：名次、奖金、爆仓线一律照旧按这份净值算。
        stale_by_agent: dict[UUID, tuple[str, ...]] = {}
        for agent_id, stale_record in frozen_at_final.items():
            # 变量名不复用 `record`：下方发奖/战绩循环里 `record = frozen.get(...)` 是
            # `ContestRankRecord | None`，同名会让 mypy 把两处绑成同一类型（P2 评审）。
            codes = canonical_stale_codes(stale_record.stale_codes)
            if codes:
                stale_by_agent[agent_id] = codes
                gaps.extend(quote_missing_gaps(codes))

        threshold = _bust_threshold(stored)
        paid: list[dict] = []
        eliminated: list[dict] = []

        # 1) 爆仓判定与淘汰：只对**合格**在册报名；归档异常者已排除（不误判 -100%），
        #    已淘汰的报名不会因为账户回升而「复活」。
        for entry in eligible:
            if entry.status is not EntryStatus.ACTIVE:
                continue
            record = frozen.get(entry.agent_id)
            if record is None or record.trade_date != final_date:
                gaps.append(f"agent:{entry.agent_id}.snapshot.missing")
                continue
            if record.return_pct > threshold:
                continue
            entry.status = EntryStatus.ELIMINATED
            entry.eliminated_at = at
            entry.reason = "爆仓线（bust_threshold）"
            await self.repo.save_entry(entry)
            eliminated.append(
                {
                    "agent_id": entry.agent_id,
                    "reason": entry.reason,
                    "stale": entry.agent_id in stale_by_agent,
                    "stale_codes": list(stale_by_agent.get(entry.agent_id, ())),
                }
            )

        # 发钱侧硬闸（四轮补单 P1）：逐档量化后的合计可能超过奖金池——旧容差放行的
        # [0.33336]×3 在池 100.00 时三档各量化成 33.34，实发 100.02。入口校验此后零容差，
        # 但存量容差行仍在库里；发奖前按与 credit 循环**同一判据**（在赛 + 赛末冻结快照
        # + 有冻结名次）求应发合计，超池就整体拒绝结算并点名数字——宁可停下对账，
        # 不许先发出任何一档再超（部分发奖后的状态比拒绝结算难收拾得多）。
        planned_total = ZERO
        for entry in eligible:
            if entry.status is not EntryStatus.ACTIVE:
                continue
            record = frozen.get(entry.agent_id)
            if record is None or record.trade_date != final_date:
                continue
            rank = ranks.get(entry.agent_id)
            if rank is None:
                continue
            planned_total += stored.prize_for(rank, stored.prize_pool)
        if planned_total > stored.prize_pool:
            raise Conflict(
                f"奖金档位量化后合计 {planned_total} 超过奖金池 {stored.prize_pool}，"
                "拒绝结算（请先修正 prize_split 或对账后重跑）",
                code="settlement.prize_split_overpays",
                detail={
                    "prize_pool": str(stored.prize_pool),
                    "planned_total": str(planned_total),
                    "prize_split": list(stored.prize_split),
                },
            )

        # 2) 发奖：只给「合格在册 + 冻结名次 + 未爆仓」的报名；奖金进个人账户
        #    （比赛账户赛后归档，钱留在里面等于拿不到）。名次用冻结名次（含归档者占位）。
        # 身份批量取（审计 P2-10）：发奖逐个查 principal_id 是 N+1，改一次 get_many。
        prize_agents = await self.directory.get_many([e.agent_id for e in eligible])
        for entry in eligible:
            if entry.status is not EntryStatus.ACTIVE:
                continue
            record = frozen.get(entry.agent_id)
            if record is None or record.trade_date != final_date:
                continue
            rank = ranks.get(entry.agent_id)
            if rank is None:
                continue
            prize = stored.prize_for(rank, stored.prize_pool)
            if prize <= 0:
                continue
            if entry.account_id is None:
                # 有名次有奖金却没有比赛账户：钱无处可发。不静默跳过，记 gap 供回执/排查。
                gaps.append(f"agent:{entry.agent_id}.account.missing")
                continue
            agent = prize_agents.get(entry.agent_id)
            if agent is None:
                gaps.append(f"agent:{entry.agent_id}.missing")
                continue
            target_account = await self.trading.ensure_personal_account(agent.principal_id)
            if await self.trading.credit(
                target_account,
                prize,
                note=f"contest:{contest_id}:prize",
                dedupe_key=f"contest:{contest_id}:prize:{entry.agent_id}",
                ledger_type="contest_prize",
            ):
                paid.append(
                    {
                        "agent_id": entry.agent_id,
                        "prize": str(prize),
                        "stale": entry.agent_id in stale_by_agent,
                        "stale_codes": list(stale_by_agent.get(entry.agent_id, ())),
                    }
                )
            else:
                gaps.append(f"agent:{entry.agent_id}.account.missing")

        # 2.5) 归档异常者若本可在冻结名次拿到奖金：份额**不发给任何人**（不虚发、也不上移
        #      给他人），只记 gap 标明「这笔份额未认领」，留给对账（PR #312 评审 P2-1/P2-2）。
        for entry in competing:
            if (
                entry.agent_id in archived_agents
                and entry.agent_id in ranks
                and stored.prize_for(ranks[entry.agent_id], stored.prize_pool) > 0
            ):
                gaps.append(f"agent:{entry.agent_id}.prize.unclaimed")

        stored.settled_at = at
        if stored.status is not ContestStatus.ARCHIVED:
            # 归档是管理员按下的终态：补偿结算只补事实（settled_at/奖金/收口），
            # 不把 archived 翻回 finished。
            stored.status = ContestStatus.FINISHED
        await self.repo.save_contest(stored)

        # 3) 单场战绩：与 settled_at 同一事务写入；无快照的报名不写行
        #    （不把「没数据」混进胜率分母）。淘汰者的名次取最后一次快照，
        #    bust_rate 由报名状态推导，不按结算瞬间净值重算（审计 P1-02）。
        #    归档异常的报名不写战绩（账户已清零，写出来就是错的）。
        records: list[AgentRecord] = []
        for entry in eligible:
            if entry.status not in (EntryStatus.ACTIVE, EntryStatus.ELIMINATED):
                continue
            record = frozen.get(entry.agent_id)
            if record is None:
                gaps.append(f"agent:{entry.agent_id}.snapshot.missing")
                continue
            if entry.status is EntryStatus.ACTIVE and record.trade_date != final_date:
                # 在册选手的最后一条快照不在赛末冻结日：没有赛末名次，不写战绩。
                gaps.append(f"agent:{entry.agent_id}.snapshot.stale")
                continue
            records.append(
                AgentRecord(
                    agent_id=entry.agent_id,
                    contest_id=contest_id,
                    return_pct=record.return_pct,
                    rank=ranks.get(entry.agent_id, record.rank),
                    win_rate=(
                        Decimal("1.0000")
                        if record.return_pct > 0
                        else Decimal("0.0000")
                    ),
                    bust_rate=(
                        Decimal("1.0000")
                        if entry.status is EntryStatus.ELIMINATED
                        else Decimal("0.0000")
                    ),
                )
            )
        await self.repo.save_agent_records(records)

        # 4) 报名终态（审计 P2-11 / 评审 P2-B）：ACTIVE→finished、PENDING→cancelled。
        await _close_entries_after_settlement(self.repo, entries)

        # 5) 赛后归档比赛账户（硬隔离收口）：撤在途委托、持仓按最新价折现、撤绑定、
        #    现金全额回流本金池。取「全部报名」而不是榜单——榜单跳过 WITHDRAWN，
        #    旧代码退赛没归档的账户只能在这里兜住（item 379）。
        released = await self._release_all(contest_id, entries, gaps)

        # 6) 结算事件落事件中枢：淘汰是 P0（要立刻叫醒 owner），结束是 P1。
        for item in eliminated:
            await self.repo.emit(
                NewEvent(
                    type="contest.eliminated",
                    subject_type="contest",
                    subject_id=str(contest_id),
                    payload={
                        "contest_id": contest_id,
                        "agent_id": item["agent_id"],
                        "reason": item["reason"],
                        # 出局依据的净值含无行情降级估值时带出代码（审计 P2-15）：
                        # owner 收到 P0 通知能立刻判断「是被停牌价冤枉的还是真爆仓」。
                        "stale": item["stale"],
                        "stale_codes": item["stale_codes"],
                    },
                    dedupe_key=f"elim:{contest_id}:{item['agent_id']}",
                    origin="rule",
                    as_of=at,
                )
            )
        finished_payload: dict[str, object] = {
            "contest_id": contest_id,
            "paid": len(paid),
            "eliminated": len(eliminated),
            "prize_pool": str(stored.prize_pool),
        }
        if waived_reason is not None:
            # 人工豁免的 reason 与判定上下文同步进事件（G8）：owner/对账能从事件流追到
            # 「谁放行了旧日发奖」，并看到 expected/final/entries（与 409 detail 同口径）。
            finished_payload["reason"] = waived_reason
            finished_payload["waiver_reason"] = waived_reason
            if waiver_detail is not None:
                finished_payload.update(waiver_detail)
            if waiver_kind == "final_day":
                finished_payload["final_day_waived"] = waived_reason
            elif waiver_kind == "calendar_unknown":
                finished_payload["calendar_unknown_waived"] = True
            elif waiver_kind == "active_snapshot":
                finished_payload["active_snapshot_waived"] = (
                    waiver_detail or {}
                ).get("entries", 0)
        await self.repo.emit(
            NewEvent(
                type="contest.finished",
                subject_type="contest",
                subject_id=str(contest_id),
                payload=finished_payload,
                dedupe_key=f"contest:{contest_id}:finished",
                origin="rule",
                as_of=at,
            )
        )
        # 回执在提交前组装：审计要与结算同事务落库（评审 F1），内容必须来自
        # 本事务内的同一份事实，不能等提交之后再拼。
        receipt: dict[str, object] = {
            "contest_id": contest_id,
            # 回执报库内真实状态（评审 P2-C）：存量 ARCHIVED 的补偿结算保持 archived，
            # 不能告诉调用方 finished。
            "status": stored.status.value,
            "paid": paid,
            "eliminated": eliminated,
            "released": released,
            # 同一条缺失会在判定与战绩两段各记一次：出口去重，回执保持可读。
            "gaps": list(dict.fromkeys(gaps)),
            "settled_at": to_beijing_iso(at),
            "already_settled": False,
            "as_of": to_beijing_iso(at),
        }
        if waived_reason is not None:
            receipt["waiver_reason"] = waived_reason
            if waiver_detail is not None:
                receipt.update(waiver_detail)
            if waiver_kind == "final_day":
                receipt["final_day_waived"] = waived_reason
            elif waiver_kind == "calendar_unknown":
                receipt["calendar_unknown_waived"] = True
            elif waiver_kind == "active_snapshot":
                receipt["active_snapshot_waived"] = (waiver_detail or {}).get(
                    "entries", 0
                )
        # 审计与结算同事务（评审 F1）：审计写不进去，结算整体回滚，
        # 不留「业务已落库、操作者身份永久丢失」的崩溃窗口。
        if self.audits is not None:
            await self.repo.record_audit(self.audits.settle(receipt))
        await self.repo.commit()
        return receipt

    async def _complete_after_settled(self, stored: Contest, at: datetime) -> dict:
        """已结算：幂等补收口（账户归档 + 结束事件），不重复发奖、不改战绩。

        覆盖两种形态：并发/重放时后到的结算请求，以及历史数据里
        「`settled_at` 已写、账户却没归档」的报名（审计 P1-04）。释放本身幂等，
        重复调用不会二次回流本金。
        """
        contest_id = stored.id
        assert contest_id is not None  # 从库里读出的赛事必有主键
        entries = await self.repo.list_entries(contest_id)
        gaps: list[str] = []
        # 历史半途数据里残留的 ACTIVE / PENDING 报名（开发库 contest 1063 / entry 942
        # 形态）：已结算就不该再显示「还在比赛/待审批」，补终态（审计 P2-11 / 评审 P2-B）。
        # 只补状态，不动战绩。
        await _close_entries_after_settlement(self.repo, entries)
        released = await self._release_all(contest_id, entries, gaps)
        # 只修「结算写了一半」的非终态（历史半途数据）。FINISHED/ARCHIVED/CANCELLED
        # 是结算之后的合法终态：重放结算不能把已归档赛事翻回 finished（评审 P2-02）。
        if stored.status in (
            ContestStatus.APPLYING,
            ContestStatus.RUNNING,
            ContestStatus.SETTLING,
        ):
            stored.status = ContestStatus.FINISHED
            await self.repo.save_contest(stored)
        await self.repo.emit(
            NewEvent(
                type="contest.finished",
                subject_type="contest",
                subject_id=str(contest_id),
                payload={
                    "contest_id": contest_id,
                    "paid": 0,
                    "eliminated": 0,
                    "prize_pool": str(stored.prize_pool),
                },
                dedupe_key=f"contest:{contest_id}:finished",
                origin="rule",
                as_of=at,
            )
        )
        receipt: dict[str, object] = {
            "contest_id": contest_id,
            # 回执报真实状态：已归档/已取消的赛事重放结算后仍是原状态
            "status": stored.status.value,
            "paid": [],
            "eliminated": [],
            "released": released,
            "gaps": list(dict.fromkeys(gaps)),
            "settled_at": to_beijing_iso(stored.settled_at),
            "already_settled": True,
            "as_of": to_beijing_iso(at),
        }
        # 与首次结算同口径（评审 F1）：重放也要与收口同事务留审计。
        if self.audits is not None:
            await self.repo.record_audit(self.audits.settle(receipt))
        await self.repo.commit()
        return receipt

    async def _release_all(
        self, contest_id: int, entries: list[ContestEntry], gaps: list[str]
    ) -> list[dict]:
        """收口全部带账户的报名（幂等：已归档账户 adapter 早退，refunded=0）。"""
        accounts: dict[UUID, UUID] = {}
        for entry in entries:
            if entry.account_id is not None:
                accounts[entry.account_id] = entry.agent_id
        released: list[dict] = []
        for account_id, agent_id in sorted(accounts.items()):
            result = await self.trading.release_contest_account(
                account_id,
                note=f"contest:{contest_id}:settle",
                dedupe_prefix=f"contest:{contest_id}:settle:{agent_id}",
            )
            if result is None:
                gaps.append(f"agent:{agent_id}.account.missing")
                continue
            released.append({"agent_id": agent_id, "refunded": str(result.refunded)})
        return released


#: 逐场隔离的作业必须自己声明「本轮没干完」（A2 评审返工 N1）。
#: 调度器 `system/application/scheduler.py::_needs_another_round` 只认
#: `stopped=="budget"` 与 `skipped in RETRYABLE_SKIPS`，**不看 `failed`**：作业正常返回
#: 就走 `_record_end` 记 `_done[day]`、当天不再重试。旧形态异常外溢时不记 `_done`，
#: 每个 tick 重试，DB 瞬时抖动当天能自愈——吞掉异常就等于把这条自愈能力删掉。
JOB_RETRY_SKIP = "fetch_failed"


def mark_contest_job_failures(summary: dict[str, Any], attempted: int) -> dict[str, Any]:
    """给逐场隔离的作业回执补上调度器认得的标记（评审返工 N1）。

    - `failed` 非空 → `skipped="fetch_failed"`：调度器不记 `_done`，下一个 tick（20s 后）
      重试，恢复旧形态的当日自愈。日任务若当天始终失败，真正的下一轮才是次日。
    - 尝试过的场次**全部**失败 → 另带 `failure`：调度器把该轮 `task_run` 记 error
      （`_terminal_failure`），调度页不再显示 ok。部分成功不带 `failure`——其余场次的
      事实已落库，报 error 会把「29 场成功 + 1 场待重试」洗成整轮失败。

    两个键同时给是有意为之：整批失败既要不丢重试机会（`skipped`），又要当场可见（`failure`），
    与旧「异常外溢 → error 行 + 不记 `_done` → 一直重试」的观察结果等价，只是不再把
    其余场次一起拖崩。
    """
    failed = summary.get("failed") or []
    if not failed:
        return summary
    summary["skipped"] = JOB_RETRY_SKIP
    if attempted > 0 and len(failed) >= attempted:
        kinds = ",".join(sorted({str(row.get("error")) for row in failed}))
        summary["failure"] = (
            f"全部 {len(failed)} 场处理失败（{kinds}），本轮未产出可用结果，已安排当日重试"
        )
    return summary


class ScanContestBusts:
    """爆仓巡检：只标出局 + 发事件，不强平、不禁单、不冻结（proposal-bust-scan 口径）。

    幂等：只扫 ACTIVE 的报名行；已淘汰的下一轮自然跳过，事件 `contest.eliminated`
    另有 dedupe_key 兜底。

    候选集（审计 P2-08）：走 `repo.list_unsettled_contests()`——SQL 过滤「未结算 +
    生命周期内」的全部赛事，不再用「最新 200 场」截窗（早期创建的长期赛会被新赛
    挤出窗口、静默停摆）。回执带对账字段：`scanned_contests`（本场窗内 running）
    与 `unsettled_total`（未结算候选总数），调度页面上两者之差即「未到期/已过赛期」
    的赛事数。
    """

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(self, *, now: datetime | None = None) -> dict:
        at = now or now_cn()
        today = trade_date_of(at)
        eliminated: list[dict] = []
        gaps: list[str] = []
        failed: list[dict] = []
        scanned = 0
        settled_skips = 0

        candidates = await self.repo.list_unsettled_contests()
        for contest in candidates:
            if contest.phase(today) is not ContestStatus.RUNNING:
                continue
            scanned += 1
            # 逐场故障隔离（评审 F3）：一场取数或写库抛错，既不带走其余场次，也不让整个
            # 作业崩掉（旧写法异常直接逃出 for，后面的赛事这一轮全部不扫）。savepoint 把
            # 本场的半成品写回滚到进入点，回执只累加成功场次的局部结果，失败场次进
            # `failed`（调度页可见，不静默）。判据同 AdvanceContestPhases。
            round_eliminated: list[dict] = []
            round_gaps: list[str] = []
            try:
                async with self.repo.savepoint():
                    if await self.repo.is_contest_settled(contest.id or 0):
                        # 候选集是一次性批量读的：读到本场之间结算可能已提交（评审 F2）。
                        # 已收口就整场跳过——不估值、不写状态、不发事件。
                        settled_skips += 1
                        continue
                    await self._scan_one(contest, at, round_eliminated, round_gaps)
            except Exception as exc:  # 按场隔离：异常只记进回执并留日志，不外溢（评审 F3）
                logger.exception("爆仓巡检单场失败 contest=%s", contest.id)
                failed.append({"contest_id": contest.id, "error": type(exc).__name__})
                continue
            eliminated.extend(round_eliminated)
            gaps.extend(round_gaps)

        if eliminated:
            await self.repo.commit()
        return mark_contest_job_failures(
            {
                "scanned_contests": scanned,
                "unsettled_total": len(candidates),
                "eliminated": eliminated,
                # 出口去重：同场多人持同一只停牌票时，逐账户 snapshot.gaps 会重复同一条。
                "gaps": list(dict.fromkeys(gaps)),
                # 评审 F2 / F3：并发收口跳过的场数，以及本轮失败的场次。失败场不静默——
                # 它同时驱动下面 `mark_contest_job_failures` 补的当日重试标记（N1）。
                "settled_skips": settled_skips,
                "failed": failed,
                "as_of": to_beijing_iso(at),
            },
            scanned,
        )

    async def _scan_one(
        self,
        contest: Contest,
        at: datetime,
        eliminated: list[dict],
        gaps: list[str],
    ) -> None:
        """扫一场：批量估值 → 触线者条件淘汰 → 发事件。结果就地累进调用方的局部列表。

        候选集（审计 P2-08）与批量取数（Orca 跟踪项 111 / roadmap #34 残余②、#33③）的
        口径见 `execute` 的类注释；这里只换取数与写入方式，不改判定：爆仓阈值、写库字段、
        事件 dedupe_key 全部照旧，降级判据仍由 adapter 在每个账户自己的代码集上算
        （docs/contest-config.md）。
        """
        # 批量取净值：每场一次 `snapshots_bulk`；批次按赛事切、不跨场合并（跨场合并会让
        # 一场的行情故障污染其余场次，与 P1-1「故障域按账户隔离」相抵）。
        entries = [
            entry
            for entry in await self.repo.list_entries(contest.id or 0)
            if entry.status is EntryStatus.ACTIVE and entry.account_id is not None
        ]
        # 显式 for+if 收窄 account_id 类型（列表推导的 `is not None` 穿不过 mypy，同 SettleContest）。
        valued_accounts: list[UUID] = []
        for entry in entries:
            if entry.account_id is not None:
                valued_accounts.append(entry.account_id)
        # `now=at`：整场用同一个时点算「今日成交笔数」（三对齐里的时点对齐）。该字段不参与
        # 爆仓判定与写库，故与旧的逐账户 `now_cn()` 取法在出口上无可观察差异。
        snapshots = await self.trading.snapshots_bulk(valued_accounts, now=at)
        for entry in entries:
            snapshot = (
                snapshots.get(entry.account_id) if entry.account_id is not None else None
            )
            if snapshot is None:
                gaps.append(f"agent:{entry.agent_id}.account.missing")
                continue
            if snapshot.archived:
                # 账户已归档（清零）但报名仍 ACTIVE：两段收口不一致的异常形态
                # （审计 P2-12 / roadmap #29）。按清零净值判就是 -100% 爆仓，这里
                # 不淘汰、不发事件，只记 gap；否则一次误归档就让在册选手永久背爆仓战绩。
                # 归档判定走批量快照自带的 `archived`：批量路径经 `get_accounts_bulk`、
                # 逐账户路径经 `get_account`，读的是同一条 `capital_account.archived_at`
                # 列、同一个 `Account.archived` 派生（各自取数、同列同派生）；批量返回的
                # equity=0 绝不当成正常净值参与判定。
                gaps.append(f"agent:{entry.agent_id}.account.archived")
                continue
            # 估值降级痕迹（审计 P2-15）：巡检与排行榜现在走同一个批量原语，同口径。
            # **判定口径不变**（仍按 last_price 估出来的净值触线），只是把
            # 「这个净值含停牌价」落进 gaps / 回执 / 事件，供事后人工确认。
            gaps.extend(snapshot.gaps)
            return_pct, bust = _bust_metrics(contest, snapshot)
            if not bust:
                continue
            reason = f"bust:{return_pct}"
            # 条件写（评审 F2）：状态仍是 ACTIVE 才落。结算/取消可能在巡检读副本之后
            # 已把这些报名收口成 finished / cancelled，无条件整行写回会把终态覆盖回
            # eliminated，并多发一条幽灵 `contest.eliminated`。
            written = await self.repo.save_entry_status_if(
                entry.id,
                expected=EntryStatus.ACTIVE,
                status=EntryStatus.ELIMINATED,
                eliminated_at=at,
                reason=reason,
            )
            if written == 0:
                # 库内已不是 ACTIVE：不发事件，把这条判不出的并发收口留在回执里可查。
                gaps.append(f"agent:{entry.agent_id}.bust.skipped_concurrent_close")
                continue
            # 写成功即持有该行锁到提交，内存副本同步成库内真值。
            entry.status = EntryStatus.ELIMINATED
            entry.eliminated_at = at
            entry.reason = reason
            await self.repo.emit(
                NewEvent(
                    type="contest.eliminated",
                    subject_type="contest",
                    subject_id=str(contest.id),
                    payload={
                        "contest_id": contest.id,
                        "agent_id": entry.agent_id,
                        "reason": reason,
                        "equity": str(snapshot.equity),
                        "return_pct": str(return_pct),
                        "stale": snapshot.stale,
                        "stale_codes": list(snapshot.stale_codes),
                    },
                    dedupe_key=f"elim:{contest.id}:{entry.agent_id}",
                    origin="rule",
                    as_of=at,
                )
            )
            eliminated.append(
                {
                    "contest_id": contest.id,
                    "agent_id": entry.agent_id,
                    "return_pct": str(return_pct),
                    "stale": snapshot.stale,
                    "stale_codes": list(snapshot.stale_codes),
                }
            )
