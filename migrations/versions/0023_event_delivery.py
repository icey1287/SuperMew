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
    match = f"""
        o.topic = 'run_event' AND o.aggregate_id = e.run_id
        AND o.payload_json ->> 'event_id' = e.event_id
        AND o.payload_json ->> 'run_id' = e.run_id
        AND o.payload_json ->> 'type' = e.event_type
        AND CAST(o.payload_json ->> 'sequence' AS TEXT) = CAST(e.sequence AS TEXT)
        AND {same_payload}
    """
    db.execute(
        sa.text(f"""
        UPDATE run_events AS e
        SET published_at = o.published_at, publish_attempts = o.attempts
        FROM transaction_outbox AS o WHERE {match}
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

    # 已删除会话的孤行、其他 topic、内容不一致的记录原样归档。
    db.execute(
        sa.text(f"""
        DELETE FROM transaction_outbox AS o WHERE EXISTS (
            SELECT 1 FROM run_events AS e
            WHERE {match}
              AND o.attempts = e.publish_attempts
              AND o.published_at IS NOT DISTINCT FROM e.published_at
        )
    """)
    )
    if db.scalar(sa.text("SELECT 1 FROM transaction_outbox LIMIT 1")):
        op.rename_table("transaction_outbox", "legacy_transaction_outbox")
    else:
        op.drop_table("transaction_outbox")


def downgrade() -> None:
    raise RuntimeError(
        f"{revision} is forward-only. Restore the pre-upgrade backup to roll back."
    )
