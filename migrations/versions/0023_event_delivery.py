"""Keep the transactional outbox on its journal row, without a second payload."""

import sqlalchemy as sa
from alembic import op

revision = "0023_event_delivery"
down_revision = "0022_prune_unused_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    postgres = db.dialect.name == "postgresql"
    if postgres:
        db.execute(
            sa.text(
                "LOCK TABLE run_events, transaction_outbox IN ACCESS EXCLUSIVE MODE"
            )
        )
    op.add_column("run_events", sa.Column("published_at", sa.DateTime()))
    op.add_column("run_events", sa.Column("publish_attempts", sa.Integer()))

    # 旧 journal 里没有投递记录的事件只用于回放。不能在升级时重新向 Redis 广播。
    same_payload = (
        "(o.payload_json -> 'data')::jsonb = e.payload_json::jsonb"
        if postgres
        else "o.payload_json -> 'data' = json(e.payload_json)"
    )
    # 原发件箱没有 event_id 唯一约束。每个事件只迁移一行，已发布优先，
    # 否则保留尝试次数最多的一行。临时表只记录 ID，避免重复解析大段 JSON。
    db.execute(
        sa.text(f"""
        CREATE TEMPORARY TABLE sm_0023_delivery AS
        SELECT event_row, outbox_row FROM (
            SELECT e.id AS event_row, o.id AS outbox_row,
                ROW_NUMBER() OVER (
                    PARTITION BY e.id
                    ORDER BY (o.published_at IS NULL), o.attempts DESC, o.id
                ) AS priority
            FROM transaction_outbox AS o
            JOIN run_events AS e ON e.event_id = o.payload_json ->> 'event_id'
            JOIN runs AS r ON r.id = e.run_id
            JOIN threads AS t ON t.id = r.thread_ref_id AND t.user_id = r.user_id
            WHERE o.topic = 'run_event' AND o.aggregate_id = e.run_id
              AND o.payload_json ->> 'run_id' = e.run_id
              AND o.payload_json ->> 'thread_id' = t.thread_id
              AND o.payload_json ->> 'type' = e.event_type
              AND CAST(o.payload_json ->> 'sequence' AS TEXT) = CAST(e.sequence AS TEXT)
              AND CAST(o.payload_json ->> 'schema_version' AS TEXT) = CAST(e.schema_version AS TEXT)
              AND {same_payload}
        ) AS candidates WHERE priority = 1
    """)
    )
    db.execute(
        sa.text("""
        UPDATE run_events AS e
        SET published_at = o.published_at, publish_attempts = o.attempts
        FROM sm_0023_delivery AS d JOIN transaction_outbox AS o ON o.id = d.outbox_row
        WHERE e.id = d.event_row
    """)
    )
    pending = sa.text("published_at IS NULL AND publish_attempts IS NOT NULL")
    op.create_index(
        "ix_run_events_pending",
        "run_events",
        ["id"],
        postgresql_where=pending,
        sqlite_where=pending,
    )

    # 孤行、重复记录、其他主题与不一致的事件原样归档。
    db.execute(
        sa.text("""
        DELETE FROM transaction_outbox WHERE id IN (SELECT outbox_row FROM sm_0023_delivery)
    """)
    )
    op.drop_table("sm_0023_delivery")
    if db.scalar(sa.text("SELECT 1 FROM transaction_outbox LIMIT 1")):
        op.rename_table("transaction_outbox", "legacy_transaction_outbox")
    else:
        op.drop_table("transaction_outbox")


def downgrade() -> None:
    raise RuntimeError(
        f"{revision} is forward-only. Restore the pre-upgrade backup to roll back."
    )
