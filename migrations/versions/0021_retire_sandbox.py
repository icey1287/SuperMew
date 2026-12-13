"""Remove the built-in sandbox and keep custom skills available for editing."""

import sqlalchemy as sa
from alembic import op

revision = "0021_retire_sandbox"
down_revision = "0020_retire_evaluation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    skills = sa.table(
        "capability_skill_profiles",
        sa.column("name", sa.String),
        sa.column("source", sa.String),
        sa.column("allowed_tools_json", sa.JSON),
        sa.column("enabled", sa.Boolean),
    )
    db = op.get_bind()
    db.execute(
        skills.delete().where(skills.c.name == "sandbox", skills.c.source == "builtin")
    )
    # 自定义技能可能也引用该工具。保留指令和权限声明，交由管理员编辑后重新启用。
    rows = db.execute(
        sa.select(skills.c.name, skills.c.allowed_tools_json).where(skills.c.enabled)
    )
    affected = [name for name, tools in rows if "sandbox_execute" in tools]
    if affected:
        db.execute(
            skills.update().where(skills.c.name.in_(affected)).values(enabled=False)
        )


def downgrade() -> None:
    raise RuntimeError(
        f"{revision} is forward-only. Restore the pre-upgrade backup to roll back."
    )
