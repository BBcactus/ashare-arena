from datetime import timedelta

from app.agent.application.watchlist import (
    DEFAULT_WATCH_EXPIRY_DAYS,
    AddWatch,
    WatchAlreadyExpired,
    _conditions,
    _expires_at,
    _on_trigger,
    _target,
)
from app.agent.domain.watch import WatchTargetKind
from app.shared.kernel.time import now_cn


class AddPersonalWatch:
    def __init__(self, repo, quotes):
        self.repo, self.quotes = repo, quotes

    async def execute(self, body):
        kind, code = _target(body.code)
        deadline = _expires_at(body.expires_at) or now_cn() + timedelta(
            days=DEFAULT_WATCH_EXPIRY_DAYS
        )
        if deadline <= now_cn():
            raise WatchAlreadyExpired("到期时间须晚于当前时间")
        quote = (
            await AddWatch(None, self.quotes)._quote(code)
            if kind is WatchTargetKind.STOCK
            else None
        )
        return await self.repo.add(
            {
                "code": code,
                "name": body.name or (quote.name if quote else ""),
                "note": body.note.strip(),
                "conditions": _conditions(body.conditions, kind),
                "on_trigger": str(_on_trigger(body.on_trigger)),
                "expires_at": deadline,
                "add_price": quote.price if quote else None,
                "add_change_pct": quote.change_pct if quote else None,
                "add_quote_at": quote.as_of if quote else None,
            }
        )
