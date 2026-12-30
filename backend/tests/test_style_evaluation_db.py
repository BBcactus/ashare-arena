"""风格评估应用服务真库往返（自主成长 Phase 3）。

隔离 schema（随机后缀，跑完 DROP）：连不上测试库自动 skip。覆盖：

- 无交易 → 低置信（sample=0, confidence=0）且状态 insufficient_sample；
- 孵化/未声明角色 → incubating 且不自洽打分；
- 声明与行为一致 → self_consistency=1.0；导师低置信映射 → 不输出数值相似度；
- apprentice 高置信映射 → 输出数值相似度；self_created 不作为主指标；
- ROLE.md 覆盖角色契约模式；无映射 → unmapped；
- 幂等 upsert、稳定性（与上一窗口比较）、差异化、报告与汇总分布。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text

pytestmark = pytest.mark.asyncio(loop_scope="session")

TRADE_DATE = date(2026, 12, 18)


class LiveSchema:
    """真库 + 隔离 schema（连不上就跳过）。"""

    def __init__(self) -> None:
        self.schema = f"test_style_eval_{uuid.uuid4().hex[:8]}"
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.agent.infrastructure.models import (
            AgentMemoryFile,
            AgentStyleSnapshot,
            MentorBenchmarkProfile,
        )
        from app.core.config import settings
        from app.identity.infrastructure.models import Agent as AgentRow
        from app.marketdata.infrastructure.models import (
            DtPool,
            KlineDaily,
            SectorMember,
            SectorMeta,
            ZbPool,
            ZtPool,
        )
        from app.shared.infra.db import Base
        from app.strategy.infrastructure.models import RoleRow
        from app.trading.infrastructure.models import (
            AccountEquityDaily,
            AgentAccountBinding,
            CapitalAccount,
            OmsOrder,
            OmsPosition,
            OmsTrade,
        )

        self.engine = create_async_engine(settings.database_url)
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            await self.engine.dispose()
            pytest.skip(f"需要真库（ARENA_TEST_DATABASE_URL）：{exc}")
        tables = [
            CapitalAccount.__table__,
            AgentRow.__table__,
            RoleRow.__table__,
            AgentMemoryFile.__table__,
            AgentStyleSnapshot.__table__,
            MentorBenchmarkProfile.__table__,
            AgentAccountBinding.__table__,
            OmsOrder.__table__,
            OmsTrade.__table__,
            OmsPosition.__table__,
            AccountEquityDaily.__table__,
            KlineDaily.__table__,
            ZtPool.__table__,
            ZbPool.__table__,
            DtPool.__table__,
            SectorMeta.__table__,
            SectorMember.__table__,
        ]
        async with self.engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {self.schema}"))
            await conn.execute(text(f"SET search_path TO {self.schema}"))
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables)
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {self.schema}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE"))
        await self.engine.dispose()


def _day_utc(day: date) -> datetime:
    """交易日 10:00 UTC（= 北京时间 18:00，仍属同一交易日）。"""
    return datetime.combine(day, time(10, 0), tzinfo=UTC)


async def _seed_role(session: Any, **kwargs: Any) -> Any:
    from app.strategy.infrastructure.models import RoleRow

    defaults: dict[str, Any] = {
        "mandate": {},
        "source": "user",
        "style": "短线",
        "tags": [],
        "evaluation_contract": {
            "mode": "apprentice",
            "min_sample": 5,
            "window": 5,
            "style_similarity_enabled": True,
        },
        "mentor_benchmark": {},
    }
    defaults.update(kwargs)
    role = RoleRow(**defaults)
    session.add(role)
    await session.flush()
    return role


async def _seed_agent(
    session: Any, *, name: str, role_name: str, with_account: bool = False
) -> tuple[uuid.UUID, uuid.UUID | None]:
    from app.identity.infrastructure.models import Agent as AgentRow
    from app.trading.infrastructure.models import (
        AccountEquityDaily,
        AgentAccountBinding,
        CapitalAccount,
    )

    agent = AgentRow(
        principal_id=uuid.uuid4(),
        name=name,
        role=role_name,
        memory_namespace=f"ns/{name}",
    )
    session.add(agent)
    await session.flush()
    if not with_account:
        return agent.id, None

    account = CapitalAccount(
        principal_id=uuid.uuid4(),
        name=f"{name}账户",
        initial_capital=Decimal("100000.00"),
        cash=Decimal("100000.00"),
        owner_agent_id=agent.id,
    )
    session.add(account)
    await session.flush()
    session.add(
        AgentAccountBinding(
            agent_id=agent.id,
            account_id=account.id,
            is_default=True,
            source="user",
        )
    )
    for offset in range(6):
        day = TRADE_DATE - timedelta(days=offset)
        session.add(
            AccountEquityDaily(
                account_id=account.id,
                trade_date=day,
                equity_close=Decimal("100000.00"),
                cash_close=Decimal("100000.00"),
            )
        )
    await session.flush()
    return agent.id, account.id


async def _seed_trades(session: Any, *, agent_id: uuid.UUID, account_id: uuid.UUID) -> None:
    from app.trading.infrastructure.models import OmsOrder, OmsTrade

    buy_days = [TRADE_DATE - timedelta(days=4), TRADE_DATE - timedelta(days=3), TRADE_DATE - timedelta(days=2)]
    for index, buy_day in enumerate(buy_days):
        code = f"00000{index + 1}"
        sell_day = buy_day + timedelta(days=1)
        buy_order = OmsOrder(
            account_id=account_id,
            agent_id=agent_id,
            code=code,
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            status="filled",
        )
        sell_order = OmsOrder(
            account_id=account_id,
            agent_id=agent_id,
            code=code,
            side="sell",
            price=Decimal("11.00"),
            qty=100,
            status="filled",
        )
        session.add_all([buy_order, sell_order])
        await session.flush()
        session.add_all(
            [
                OmsTrade(
                    order_id=buy_order.id,
                    account_id=account_id,
                    code=code,
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                    amount=Decimal("1000.00"),
                    fee=Decimal("0.00"),
                    commission=Decimal("0.00"),
                    stamp_tax=Decimal("0.00"),
                    transfer_fee=Decimal("0.00"),
                    traded_at=_day_utc(buy_day),
                    realized_pnl=Decimal("0.00"),
                ),
                OmsTrade(
                    order_id=sell_order.id,
                    account_id=account_id,
                    code=code,
                    side="sell",
                    price=Decimal("11.00"),
                    qty=100,
                    amount=Decimal("1100.00"),
                    fee=Decimal("0.00"),
                    commission=Decimal("0.00"),
                    stamp_tax=Decimal("0.00"),
                    transfer_fee=Decimal("0.00"),
                    traded_at=_day_utc(sell_day),
                    realized_pnl=Decimal("100.00"),
                ),
            ]
        )
    await session.flush()


async def test_style_evaluation_service_end_to_end() -> None:
    from app.agent.application.style_evaluation import (
        ComputeStyleSnapshots,
        get_agent_style_report,
        get_style_evaluation_overview,
    )
    from app.agent.infrastructure.models import (
        AgentMemoryFile,
        AgentStyleSnapshot,
        MentorBenchmarkProfile,
    )

    async with LiveSchema() as live:
        session = live.session

        # 导师基准：低置信示例映射 + 高置信映射 + 另一条不匹配的席位
        session.add_all(
            [
                MentorBenchmarkProfile(
                    seat_code="LOW-SEAT",
                    seat_name="示例低置信席位",
                    mentor_alias="低置信导师",
                    style_tags=["打板"],
                    feature_distribution={"turnover": 0.2, "short_holding": 0.8},
                    source="龙虎榜示例",
                    confidence=0.30,
                    coverage_start=date(2026, 1, 1),
                    coverage_end=date(2026, 12, 31),
                    version=1,
                    notes="示例映射，待数据团队校准",
                    is_active=True,
                ),
                MentorBenchmarkProfile(
                    seat_code="HIGH-SEAT",
                    seat_name="示例高置信席位",
                    mentor_alias="高置信导师",
                    style_tags=["打板"],
                    feature_distribution={
                        "turnover": 0.2,
                        "short_holding": 0.8,
                        "position_concentration": 0.5,
                    },
                    source="龙虎榜示例",
                    confidence=0.85,
                    coverage_start=date(2026, 1, 1),
                    coverage_end=date(2026, 12, 31),
                    version=1,
                    notes="示例映射",
                    is_active=True,
                ),
            ]
        )

        await _seed_role(
            session,
            name="学徒低置信",
            style="短线",
            mentor_benchmark={"mentor_alias": "低置信导师"},
            # 契约写 self_created，但 ROLE.md 写学徒 → ROLE.md 优先
            evaluation_contract={
                "mode": "self_created",
                "min_sample": 5,
                "style_similarity_enabled": True,
            },
        )
        await _seed_role(
            session,
            name="自创短线",
            style="短线",
            mentor_benchmark={"mentor_alias": "高置信导师"},
            evaluation_contract={
                "mode": "self_created",
                "min_sample": 5,
                "style_similarity_enabled": True,
            },
        )
        await _seed_role(
            session,
            name="学徒高置信",
            style="短线",
            mentor_benchmark={"mentor_alias": "高置信导师"},
            evaluation_contract={
                "mode": "apprentice",
                "min_sample": 5,
                "style_similarity_enabled": True,
            },
        )
        await _seed_role(
            session,
            name="学徒无映射",
            style="短线",
            mentor_benchmark={"mentor_alias": "不存在的导师"},
            evaluation_contract={
                "mode": "apprentice",
                "min_sample": 5,
                "style_similarity_enabled": True,
            },
        )
        await _seed_role(
            session,
            name="学徒无交易",
            style="短线",
            mentor_benchmark={"mentor_alias": "高置信导师"},
            evaluation_contract={
                "mode": "apprentice",
                "min_sample": 5,
                "style_similarity_enabled": True,
            },
        )

        ids: dict[str, uuid.UUID] = {}
        accounts: dict[str, uuid.UUID | None] = {}
        for name, role_name, with_account in (
            ("低置信学徒", "学徒低置信", True),
            ("自创角色", "自创短线", True),
            ("孵化角色", "未注册角色", False),
            ("高置信学徒", "学徒高置信", True),
            ("无映射学徒", "学徒无映射", True),
            ("空仓学徒", "学徒无交易", False),
        ):
            ids[name], accounts[name] = await _seed_agent(
                session, name=name, role_name=role_name, with_account=with_account
            )

        for name in ("低置信学徒", "自创角色", "高置信学徒", "无映射学徒"):
            await _seed_trades(session, agent_id=ids[name], account_id=accounts[name])

        role_md = "## 角色定义\n游资短线。\n## 评估\n模式：学徒\n"
        session.add(
            AgentMemoryFile(
                agent_id=ids["低置信学徒"],
                path="ROLE.md",
                content=role_md,
                sha256=hashlib.sha256(role_md.encode()).hexdigest(),
                version=1,
                size=len(role_md.encode()),
            )
        )
        await session.commit()

        computed = await ComputeStyleSnapshots(session).run(
            trade_date=TRADE_DATE, window_days=5
        )
        await session.commit()

        assert computed["computed"] == 6
        rows = list((await session.execute(select(AgentStyleSnapshot))).scalars().all())
        assert len(rows) == 6
        by_agent = {row.agent_id: row for row in rows}

        # 1) 孵化角色：无交易、无角色（role 未注册）→ incubating，低置信
        incubating = by_agent[ids["孵化角色"]]
        assert incubating.mode == "incubating"
        assert incubating.evaluation_status == "incubating"
        assert incubating.sample_size == 0
        assert incubating.confidence == 0.0
        assert incubating.self_consistency is None
        assert incubating.similarity_status == "not_applicable"
        assert incubating.mentor_similarity is None

        # 2) 低置信学徒：ROLE.md 覆盖契约模式；声明与行为一致；导师映射低置信 → 无相似度
        low = by_agent[ids["低置信学徒"]]
        assert low.mode == "apprentice"
        assert low.evaluation_status == "evaluated"
        assert low.sample_size == 6
        assert low.self_consistency == 1.0
        assert 0 < low.confidence < 1.0
        assert low.mentor_alias == "低置信导师"
        assert low.similarity_status == "low_confidence"
        assert low.mentor_similarity is None
        assert low.metrics["trade_count"] == 6
        assert low.metrics["avg_holding_days"] == 1.0

        # 3) 自创角色：即使导师映射高置信，也不作为导师相似度主指标
        self_row = by_agent[ids["自创角色"]]
        assert self_row.mode == "self_created"
        assert self_row.evaluation_status == "evaluated"
        assert self_row.similarity_status == "not_applicable"
        assert self_row.mentor_similarity is None

        # 4) 高置信学徒：有可靠映射且样本达标 → 数值相似度
        high = by_agent[ids["高置信学徒"]]
        assert high.mode == "apprentice"
        assert high.similarity_status == "computed"
        assert high.mentor_similarity is not None
        assert 0.0 <= high.mentor_similarity <= 1.0

        # 5) 无映射学徒：不伪造相似度
        unmapped = by_agent[ids["无映射学徒"]]
        assert unmapped.similarity_status == "unmapped"
        assert unmapped.mentor_similarity is None

        # 6) 空仓学徒：无成交 → 低置信、样本不足
        flat = by_agent[ids["空仓学徒"]]
        assert flat.sample_size == 0
        assert flat.confidence == 0.0
        assert flat.evaluation_status == "insufficient_sample"
        assert flat.self_consistency is None
        assert flat.similarity_status == "insufficient_sample"
        assert flat.mentor_similarity is None

        # 差异化：同向量 peer 存在时不为 None（此处行为相同 → 0）
        assert low.differentiation == 0.0

        # 幂等 upsert：重跑不新增行，且上一窗口稳定性可计算
        await ComputeStyleSnapshots(session).run(trade_date=TRADE_DATE, window_days=5)
        await session.commit()
        count_same = await session.scalar(
            select(func.count()).select_from(AgentStyleSnapshot)
        )
        assert count_same == 6

        later = TRADE_DATE + timedelta(days=1)
        await ComputeStyleSnapshots(session).run(trade_date=later, window_days=5)
        await session.commit()
        later_row = await session.scalar(
            select(AgentStyleSnapshot).where(
                AgentStyleSnapshot.agent_id == ids["低置信学徒"],
                AgentStyleSnapshot.trade_date == later,
                AgentStyleSnapshot.window_days == 5,
            )
        )
        assert later_row is not None
        assert later_row.stability is not None
        assert later_row.stability > 0.9

        # 报告：最新快照 + 历史 + 声明/置信度/导师说明
        report = await get_agent_style_report(session, ids["低置信学徒"])
        assert report["agent_id"] == ids["低置信学徒"]
        assert report["mode"] == "apprentice"
        assert report["mode_source"] == "ROLE.md"
        assert report["evaluation_status"] == "evaluated"
        assert report["sample_size"] == 6
        assert report["mentor"]["status"] in {"low_confidence", "computed"}
        assert report["mentor"]["profile"]["confidence"] == pytest.approx(0.30)
        assert len(report["history"]) == 2  # 两个 trade_date，重跑同键仍一行
        assert report["declared_style"]["labels"]

        # 汇总分布
        overview = await get_style_evaluation_overview(session, trade_date=TRADE_DATE)
        assert overview["total"] == 6
        assert len(overview["items"]) == 6
        assert overview["distributions"]["mode"]["apprentice"] == 4
        assert overview["distributions"]["mode"]["self_created"] == 1
        assert overview["distributions"]["mode"]["incubating"] == 1
        assert overview["distributions"]["confidence"]["low"] == 6
        assert overview["distributions"]["mentor_similarity_count"] == 1
        assert overview["distributions"]["strategy_entropy"] >= 0
        assert overview["distributions"]["style_entropy"] >= 0


async def test_style_report_unknown_agent_and_missing_role_incubating() -> None:
    from app.agent.application.style_evaluation import (
        ComputeStyleSnapshots,
        get_agent_style_report,
    )
    from app.shared.kernel.errors import NotFound

    async with LiveSchema() as live:
        session = live.session
        agent_id, _ = await _seed_agent(
            session, name="无角色代理", role_name="完全没有的角色", with_account=False
        )
        await session.commit()

        report = await get_agent_style_report(session, agent_id)
        assert report["mode"] == "incubating"
        assert report["evaluation_status"] == "incubating"
        assert report["self_consistency"] is None

        result = await ComputeStyleSnapshots(session).run(agent_id=agent_id, trade_date=TRADE_DATE)
        await session.commit()
        assert result["computed"] == 1
        report = await get_agent_style_report(session, agent_id)
        assert report["evaluation_status"] == "incubating"
        assert report["sample_size"] == 0
        assert report["mentor"]["status"] == "not_applicable"

        with pytest.raises(NotFound):
            await get_agent_style_report(session, uuid.uuid4())
