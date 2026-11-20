"""自选用例（`docs/frontend-pages.md` §二）。

自选 = **观察池**（关注的票，还没买），区别于「我的 → 持仓」（已买的票）：
- `source=agent`：agent 的关注清单（`desk.watchlist` 的展开形式），用户只读；
- `source=user`：用户自己加的，可增删。

页面把两者合并成一个列表展示（分组 Tab），行情通过 `GET /market/quotes` 批量补。
"""
from __future__ import annotations

from app.agent.domain.models import MAX_WATCH_ITEMS, WatchItem, WatchSource
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.trading_rules import normalize_code


def _item(item: WatchItem) -> dict:
    return {
        "id": item.id,
        "code": item.code,
        "name": item.name,
        "source": item.source.value,
        "note": item.note,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


class ListWatch:
    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: int, source: WatchSource | str | None = None
    ) -> list[dict]:
        items = await self.repo.list_watch_items(agent_id=agent_id, source=source)
        return [_item(i) for i in items]


class AddWatch:
    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: int,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
    ) -> dict:
        c = normalize_code(code)
        if not c:
            raise InvalidArgument("code 必填")
        if len(note) > 200:
            raise InvalidArgument("备注最多 200 字")

        existing = await self.repo.get_watch_item(agent_id=agent_id, code=c, source=source)
        if existing is not None:
            raise Conflict(f"{c} 已在自选里（{source}）")

        used = await self.repo.count_watch_items(agent_id=agent_id)
        if used >= MAX_WATCH_ITEMS:
            raise Conflict(f"自选已满 {MAX_WATCH_ITEMS} 只，先删一些")

        item = await self.repo.create_watch_item(
            agent_id=agent_id, code=c, name=name.strip(), source=source, note=note.strip()
        )
        return _item(item)


class RemoveWatch:
    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self, *, agent_id: int, code: str, source: WatchSource | str | None = None
    ) -> dict:
        c = normalize_code(code)
        removed = await self.repo.delete_watch_item(
            agent_id=agent_id, code=c, source=source
        )
        if removed == 0:
            raise NotFound(f"{c} 不在自选里")
        return {"code": c, "removed": removed}
