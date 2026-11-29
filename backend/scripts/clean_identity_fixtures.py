"""Preview or remove legacy test fixtures before upgrading the identity revision.

Run from backend with python -m scripts.clean_identity_fixtures. The default is read-only.
Supply --apply-to <current database> and --retire-agent <id> for selected disposable
agents. Financial history with a valid owner is kept. All changes share one transaction.
"""
from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import text

from app.agent.application.content_guard import cli_event_summary
from app.shared.infra.db import get_engine


async def clean(apply_to: str | None, retired: list[int], orphan_principals: list[int]) -> None:
    engine = get_engine()
    try:
        async with engine.begin() as conn:
            if not apply_to:
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            db = await conn.scalar(text("SELECT current_database()"))
            if apply_to and db != apply_to:
                raise ValueError("database name does not match --apply-to")
            rev = await conn.scalar(text("SELECT version_num FROM alembic_version"))
            if rev != "20261249_event_receipts":
                raise ValueError(f"unexpected pre-cutover revision {rev}")
            params = {"retired": retired, "orphans": orphan_principals}
            ids = "SELECT unnest(CAST(:retired AS bigint[]))"
            invalid = f"agent_id IN ({ids}) OR NOT EXISTS (SELECT 1 FROM agent a WHERE a.id=t.agent_id)"
            abandoned = ("c.principal_id IN (SELECT unnest(CAST(:orphans AS bigint[]))) "
                         "AND NOT EXISTS (SELECT 1 FROM principal p WHERE p.id=c.principal_id)")
            dangling_accounts = f"SELECT c.id FROM capital_account c WHERE {abandoned}"
            owned = f"SELECT principal_id FROM agent WHERE id IN ({ids})"
            for table, where in [
                ("capital_account", f"principal_id IN ({owned}) OR owner_agent_id IN ({ids})"),
                ("oms_order", f"agent_id IN ({ids}) OR account_id IN ({dangling_accounts})"),
                ("oms_trade", f"account_id IN ({dangling_accounts})"),
                ("oms_position", f"account_id IN ({dangling_accounts}) AND qty_total <> 0"),
                ("contest_entry", f"agent_id IN ({ids})"),
                ("chat_room_message", f"sender_type='agent' AND sender_id IN ({ids})"),
            ]:
                if await conn.scalar(text(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE {where})"), params):
                    raise ValueError(f"selected fixture has protected business data in {table}")
            async def remove(table: str, where: str) -> None:
                condition = f"FROM {table} t WHERE {where}"
                count = await conn.scalar(text(f"SELECT count(*) {condition}"), params)
                if count:
                    print(f"{table}: {count}")
                    if apply_to:
                        result = await conn.execute(text(f"DELETE {condition}"), params)
                        if result.rowcount != count:
                            raise RuntimeError(f"row count changed for {table}")
            # Child rows before parents. Restrict stale private configurations to unreferenced rows.
            await remove("agent_conversation_events", f"conversation_id IN (SELECT id FROM agent_conversation WHERE agent_id IN ({ids}))")
            stale_chat = f"agent_id IN ({ids}) OR agent_id NOT IN (SELECT id FROM agent)"
            await remove("dm_attachment", f"message_id IN (SELECT id FROM chat_message WHERE {stale_chat})")
            for table in ("agent_output", "agent_memory_file", "run_prompt", "run_record", "agent_record",
                          "chat_dm_read", "chat_message", "agent_conversation", "chat_room_member",
                          "agent_playbook_link", "agenda_item", "desk", "subscription_skip", "news_batch_event",
                          "wake_queue", "wake_policy", "bridge_channel", "agent_account_binding",
                          "note", "plan", "watch_item", "pairing_code", "principal_session"):
                await remove(table, f"t.agent_id IS NOT NULL AND ({invalid})")
            await remove("agent_task", f"from_agent_id IN ({ids}) OR to_agent_id IN ({ids}) OR from_agent_id NOT IN (SELECT id FROM agent) OR to_agent_id NOT IN (SELECT id FROM agent)")
            await remove("apikey", f"principal_id IN ({owned}) OR principal_id NOT IN (SELECT id FROM principal)")
            for table in ("role", "playbook"):
                refs = (" AND NOT EXISTS (SELECT 1 FROM agent_playbook_link l WHERE l.playbook_id=t.id)"
                        " AND NOT EXISTS (SELECT 1 FROM agent a WHERE a.playbook_id=t.id)") if table == "playbook" else ""
                await remove(table, f"((source='user' AND visibility='private' AND user_id NOT IN (SELECT id FROM user_account)) OR agent_id IN ({ids}))" + refs)
            for table in ("account_equity_daily", "oms_ledger", "oms_position", "oms_roll", "risk_breaker",
                          "agent_account_binding", "capital_transfer"):
                await remove(table, f"account_id IN ({dangling_accounts})")
            await remove("capital_account", f"id IN ({dangling_accounts})")
            await remove("run_prompt", "context_session_id IS NULL AND listener_version IN ('0.7.0','0.7.1')")
            rows = await conn.execute(text(
                "SELECT id,content FROM chat_message WHERE role='agent' AND ltrim(content) LIKE '{%'"
            ))
            folded = [(mid, summary) for mid, body in rows if (summary := cli_event_summary(body))]
            print(f"historical raw CLI messages: {len(folded)}")
            if apply_to and folded:
                await conn.execute(text("UPDATE chat_message SET content=:summary WHERE id=:mid"),
                                   [{"mid": mid, "summary": summary} for mid, summary in folded])
            # The list of principal IDs has to be captured before deleting the agents.
            principals = list((await conn.scalars(text(f"SELECT principal_id FROM agent WHERE id IN ({ids})"), params)).all())
            await remove("agent", f"id IN ({ids})")
            params["retired_principals"] = principals
            await remove("principal", "id IN (SELECT unnest(CAST(:retired_principals AS bigint[]))) AND kind='agent'")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-to")
    parser.add_argument("--retire-agent", action="append", type=int, default=[])
    parser.add_argument("--discard-orphan-principal", action="append", type=int, default=[])
    args = parser.parse_args()
    asyncio.run(clean(args.apply_to, args.retire_agent, args.discard_orphan_principal))
