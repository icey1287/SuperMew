"""Remove duplicate indexes and empty retired storage, preserving populated groups."""

import sqlalchemy as sa
from alembic import op

revision = "0022_prune_unused_storage"
down_revision = "0021_retire_sandbox"
branch_labels = None
depends_on = None


def _drop_empty_group(*tables: str) -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.execute(sa.text(f"LOCK TABLE {', '.join(tables)} IN ACCESS EXCLUSIVE MODE"))
    for name in tables:
        # 0006 在空库也会写入 v=9。其他迁移版本表明有人启用过原生存储。
        condition = " WHERE v <> 9" if name == "checkpoint_migrations" else ""
        if db.scalar(sa.text(f"SELECT 1 FROM {name}{condition} LIMIT 1")):
            return
    for name in tables:
        op.drop_table(name)


def upgrade() -> None:
    # 四个索引都与主键或唯一约束的所有列相同。复合索引的前缀不作此推断。
    for table in ("users", "threads", "messages"):
        op.drop_index(f"ix_{table}_id", table_name=table)
    op.drop_index("ix_index_jobs_document_version_id", table_name="index_jobs")
    _drop_empty_group(
        "rag_evaluation_cases", "rag_evaluation_jobs", "rag_evaluation_datasets"
    )
    _drop_empty_group(
        "checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations"
    )


def downgrade() -> None:
    raise RuntimeError(
        f"{revision} is forward-only. Restore the pre-upgrade backup to roll back."
    )
