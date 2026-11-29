"""Switch business identities to UUID, retaining the previous account selection order."""
from __future__ import annotations

import re

from sqlalchemy import text

from alembic import op

revision = "20261250_identity_uuid"
down_revision = "20261249_event_receipts"
branch_labels = None
depends_on = None

# Frozen allowlist for this revision. No market relation belongs here.
REFERENCES = {
    "principal": {
        "principal_id": "user_account agent apikey principal_session pairing_code capital_account "
                        "capital_transfer user_capital risk_breaker chat_dm_read",
    },
    "user_account": {
        "owner_user_id": "agent agent_account_binding chat_room",
        "user_id": "role playbook",
        "recipient_user_id": "notification",
    },
    "agent": {
        "agent_id": "agenda_item agent_account_binding agent_conversation agent_memory_file agent_output "
                    "agent_playbook_link agent_record bridge_channel chat_dm_read chat_message chat_room_member "
                    "contest_entry desk news_batch_event note oms_order pairing_code plan playbook "
                    "principal_session risk_breaker role run_prompt run_record subscription_skip "
                    "wake_policy wake_queue watch_item",
        "from_agent_id": "agent_task",
        "to_agent_id": "agent_task",
        "owner_agent_id": "capital_account",
    },
    "capital_account": {
        "account_id": "account_equity_daily agent_account_binding capital_transfer contest_entry "
                      "oms_ledger oms_order oms_position oms_roll oms_trade risk_breaker",
    },
}


def _update_dedupe_keys(conn) -> None:
    mapping = {(kind, str(old)): str(value) for kind, old, value in conn.execute(
        text("SELECT kind, legacy_id, value FROM identity_uuid_map")
    )}
    # Capture the identity component only. In capital:<transfer> the number is a ledger reference.
    formats = (
        ("agent", r"^(?:schedule\.[\w.]+|system\.listener_lost|agent\.self_trigger|agent\.deleted|agent\.unbound|agentcfg|market-minute):(\d+)(?=:|$)"),
        ("agent", r"^(?:entry(?:_request|_cancel|_approve|_reject)?|withdraw|elim|room-directive|room-digest|room-noop-note):\d+:(\d+)(?=:|$)"),
        ("agent", r"^contest:\d+:(?:entry(?::refund)?|announce|prize|capital):(\d+)$"),
        ("agent", r"^(?:watch_hit|dailyloss|anomaly):(\d+):"),
        ("principal", r"^(?:dailyloss|anomaly):p(\d+):"),
        ("capital_account", r"^(?:dailyloss|anomaly):a(\d+):"),
        ("capital_account", r"^reject:(\d+):"),
        ("agent", r"^capital:(\d+):[^:]+:"),
        ("capital_account", r"^capital:[^:]+:(\d+):"),
    )
    patterns = [(kind, re.compile(pattern)) for kind, pattern in formats]
    for table in ("event", "oms_ledger", "capital_transfer", "notification"):
        changes = []
        for row_id, old in conn.execute(text(f"SELECT id,dedupe_key FROM {table} WHERE dedupe_key IS NOT NULL")):
            new = old
            for kind, pattern in patterns:
                match = pattern.search(new)
                if match and (value := mapping.get((kind, match[1]))):
                    new = new[:match.start(1)] + value + new[match.end(1):]
            if new != old:
                changes.append({"key": new, "id": row_id})
        if changes:
            conn.execute(text(f"UPDATE {table} SET dedupe_key=:key WHERE id=:id"), changes)


def upgrade() -> None:
    conn = op.get_bind()
    # Reconstitute the actual FK actions/names, including installs migrated through old naming conventions.
    foreign_keys = conn.execute(text("""
        SELECT conrelid::regclass::text AS child, conname, pg_get_constraintdef(oid) AS definition
        FROM pg_constraint WHERE contype='f' AND confrelid IN
        ('principal'::regclass, 'user_account'::regclass, 'agent'::regclass, 'capital_account'::regclass)
        AND connamespace=(SELECT oid FROM pg_namespace WHERE nspname=current_schema())
    """)).all()
    for child, name, _ in foreign_keys:
        op.execute(f'ALTER TABLE {child} DROP CONSTRAINT "{name}"')
    op.execute("""
        CREATE TABLE identity_uuid_map (
            kind text NOT NULL, legacy_id bigint NOT NULL, value uuid NOT NULL UNIQUE,
            PRIMARY KEY (kind, legacy_id)
        )
    """)
    for kind in REFERENCES:
        op.execute(f"INSERT INTO identity_uuid_map SELECT '{kind}', id, gen_random_uuid() FROM {kind}")
    op.execute("""
        CREATE FUNCTION pg_temp.identity_for(k text, n bigint) RETURNS uuid
        LANGUAGE plpgsql STABLE STRICT AS $$
        DECLARE result uuid;
        BEGIN
            SELECT value INTO STRICT result FROM identity_uuid_map WHERE (kind, legacy_id)=(k,n);
            RETURN result;
        EXCEPTION WHEN no_data_found THEN
            RAISE EXCEPTION 'unresolved %.% during UUID conversion', k, n;
        END $$
    """)
    op.execute("ALTER TABLE capital_account ADD COLUMN creation_order bigint")
    op.execute("UPDATE capital_account SET creation_order=id")
    op.execute("ALTER TABLE capital_account ALTER creation_order SET NOT NULL")
    op.execute("ALTER TABLE capital_account ALTER creation_order ADD GENERATED BY DEFAULT AS IDENTITY")
    op.execute("ALTER TABLE capital_account ADD CONSTRAINT uq_capital_account_creation_order UNIQUE (creation_order)")
    op.execute("""SELECT setval(pg_get_serial_sequence('capital_account','creation_order'),
        COALESCE(max(creation_order),0)+1,false) FROM capital_account""")
    alterations: dict[str, list[str]] = {}
    for kind, references in REFERENCES.items():
        columns = [(kind, "id")]
        columns.extend((table, column) for column, tables in references.items() for table in tables.split())
        for table, column in columns:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
            alterations.setdefault(table, []).append(f"ALTER COLUMN {column} TYPE uuid "
                                                      f"USING pg_temp.identity_for('{kind}', {column})")
    # Convert both ends of intra-row checks (e.g. from_agent_id <> to_agent_id) together.
    for table, clauses in alterations.items():
        op.execute(f"ALTER TABLE {table} " + ", ".join(clauses))
    for kind in REFERENCES:
        op.execute(f"ALTER TABLE {kind} ALTER COLUMN id SET DEFAULT gen_random_uuid()")
    op.execute("ALTER TABLE chat_room_message ALTER COLUMN sender_id DROP NOT NULL")
    op.execute("""ALTER TABLE chat_room_message ALTER COLUMN sender_id TYPE uuid USING CASE
        WHEN sender_type='system' THEN NULL
        ELSE pg_temp.identity_for(CASE WHEN sender_type='user' THEN 'user_account'
                                      WHEN sender_type='agent' THEN 'agent' ELSE sender_type END,sender_id) END""")
    for child, name, definition in foreign_keys:
        op.execute(f'ALTER TABLE {child} ADD CONSTRAINT "{name}" {definition}')

    # Payloads may include nested participants and arrays. Only documented identity keys are rewritten.
    # Deleted historical subjects keep their original value, since they have no active destination.
    op.execute("""
        CREATE FUNCTION pg_temp.identity_json(doc jsonb, field text) RETURNS jsonb
        LANGUAGE plpgsql STABLE AS $$
        DECLARE target text; result jsonb;
        BEGIN
          IF jsonb_typeof(doc)='object' THEN
            SELECT jsonb_object_agg(key, pg_temp.identity_json(value, key)) INTO result FROM jsonb_each(doc);
            RETURN coalesce(result,'{}'::jsonb);
          ELSIF jsonb_typeof(doc)='array' THEN
            SELECT jsonb_agg(pg_temp.identity_json(v, field) ORDER BY n) INTO result
              FROM jsonb_array_elements(doc) WITH ORDINALITY AS arr(v,n);
            RETURN coalesce(result,'[]'::jsonb);
          END IF;
          target := CASE
              WHEN field='uid' OR field ~ '(^|_)user_ids?$' THEN 'user_account'
              WHEN field ~ '(^|_)principal_ids?$' THEN 'principal'
              WHEN field IN ('mentions','woken_agents') OR field ~ '(^|_)agent_ids?$' THEN 'agent'
              WHEN field ~ '(^|_)account_ids?$' THEN 'capital_account' END;
          IF target IS NOT NULL AND (doc #>> '{}') ~ '^[0-9]{1,18}$' THEN
            SELECT to_jsonb(value::text) INTO result FROM identity_uuid_map
                WHERE kind=target AND legacy_id=(doc #>> '{}')::bigint;
            RETURN coalesce(result,doc);
          END IF;
          RETURN doc;
        END $$
    """)
    for table, columns in {
        "event": ["payload"], "chat_room_message": ["mentions", "meta"], "chat_message": ["meta"],
        "agent_conversation_events": ["payload"], "notification": ["payload"],
        "run_prompt": ["session"], "wake_policy": ['"where"'],
    }.items():
        for c in columns:
            key = c.strip('"')
            op.execute(f"UPDATE {table} SET {c}=pg_temp.identity_json({c},'{key}') "
                       f"WHERE {c} IS DISTINCT FROM pg_temp.identity_json({c},'{key}')")
    op.execute("""UPDATE event e SET subject_id=m.value::text FROM identity_uuid_map m
        WHERE e.subject_type=CASE m.kind WHEN 'capital_account' THEN 'account'
            WHEN 'user_account' THEN 'user' ELSE m.kind END AND e.subject_id=m.legacy_id::text""")
    # human:<agent> is the owner addressing that agent. human:room has no numeric suffix.
    for table in ("event", "principal_session", "run_prompt", "run_record"):
        op.execute(f"""UPDATE {table} t SET origin=split_part(t.origin,':',1)||':'||m.value::text
            FROM identity_uuid_map m WHERE t.origin IN
            ('agent:'||m.legacy_id,'human:'||m.legacy_id) AND m.kind='agent'""")
    op.execute("""UPDATE event e SET origin='user:'||m.value::text FROM identity_uuid_map m
        WHERE e.origin='user:'||m.legacy_id AND m.kind='user_account'""")
    _update_dedupe_keys(conn)
    for table, column, prefix, kind in [
        ("agenda_item", "created_by", "owner", "user_account"),
        ("agenda_item", "created_by", "agent", "agent"),
        ("chat_room_message", "recalled_by", "human", "user_account"),
        ("chat_room_message", "recalled_by", "agent", "agent"),
        ("chat_message", "recalled_by", "human", "user_account"),
        ("chat_message", "recalled_by", "agent", "agent"),
    ]:
        op.execute(f"""UPDATE {table} t SET {column}=
            replace({column}, '{prefix}:'||m.legacy_id, '{prefix}:'||m.value::text)
            FROM identity_uuid_map m WHERE m.kind='{kind}'
            AND split_part(t.{column},';',1)='{prefix}:'||m.legacy_id""")


def downgrade() -> None:
    raise RuntimeError("Restore the pre-cutover snapshot and matching application release to roll back.")
