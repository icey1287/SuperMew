"""Retire the offline evaluator assignment, retaining profiles and historical runs."""

from alembic import op

revision = "0020_retire_evaluation"
down_revision = "0019_structured_output_method"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 历史任务、报告与 Run 快照留在原处。在线 Grader 可能和旧评测共用同一 Profile。
    op.execute("DELETE FROM model_assignments WHERE role = 'evaluator'")


def downgrade() -> None:
    raise RuntimeError(
        f"{revision} is forward-only. Restore the pre-upgrade backup to roll back."
    )
