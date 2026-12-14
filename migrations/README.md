# 数据库迁移

首次在空的 PostgreSQL 数据库执行以下命令。应用启动只核对修订号。

```bash
uv run --locked alembic upgrade head
uv run --locked alembic check
```

[`0001_initial`](versions/0001_initial.py) 定义初始表与约束。重复执行 `upgrade head` 不会重建当前版本。已有其他迁移链时，按[部署手册](../docs/runbooks/deployment.md#使用新存储初始化)准备独立存储，不要改写旧库修订号。

后续表结构变化应新增 revision。用[迁移测试](../tests/test_migrations.py)在 SQLite 和独立 PostgreSQL schema 中核对空库初始化、实际读写与回滚再建。`downgrade base` 会删除业务表，只在一次性测试库中执行。
