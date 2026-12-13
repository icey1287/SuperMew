# 生产部署 Runbook

本文描述当前 canonical 部署流程。`docker-compose.prod.yml` 只管理基础依赖，不包含应用镜像或
应用进程。部署平台分别托管 API 和索引进程。

## 运行拓扑

| 进程 | 命令 | 必要共享资源 |
| --- | --- | --- |
| API | `uvicorn backend.app:app` | PostgreSQL、Redis、Milvus、`frontend/dist`、`UPLOAD_DIR` |
| 索引 worker | `python -m backend.workers.indexing` | PostgreSQL、Redis、Milvus、与 API 相同的 `UPLOAD_DIR` |
| Auth ledger cleanup | `python -m backend.auth.cleanup` | PostgreSQL；由 scheduler 周期执行 |

两个常驻进程必须使用同一 release、同一 `.env` 或 Secret 集合。不要把 `scripts/start.sh` 当作
多主机生产 supervisor；它适合本地和单机验收。

## 生产配置

至少确认：

- `APP_ENV=production`。
- `DATABASE_URL` 使用 PostgreSQL 独立应用账号，不使用 `postgres/postgres`。
- `REDIS_URL` 携带与生产 Compose 相同的 Redis Secret。
- `JWT_SECRET_KEY` 与 `RATE_LIMIT_HMAC_KEY` 均为至少 32 字符的独立随机 Secret。
- `AUTH_REFRESH_COOKIE_SECURE=true`、`RATE_LIMIT_ENABLED=true`、
  `RATE_LIMIT_BACKEND=redis`、`INDEX_WORKER_REQUIRED=true`。
- `ARK_API_KEY`、模型控制面首次种子、Embedding revision、Milvus 地址和文档 build version
  已按目标环境设置。
- API 与索引 worker 的 `UPLOAD_DIR` 指向同一个持久卷；多主机部署不能使用各自的本地目录。
- 生产前端优先与 API 同源部署。跨源时只配置一个明确的 HTTPS `CORS_ORIGINS`。

`docker-compose.prod.yml` 还要求部署环境注入：

```text
POSTGRES_DB
POSTGRES_USER
POSTGRES_PASSWORD
REDIS_PASSWORD
MINIO_ROOT_USER
MINIO_ROOT_PASSWORD
```

DSN 中包含 `@:/#%` 等保留字符时必须 percent-encode。不要把真实 Secret 提交到仓库。

## 首次部署

以下命令均在 release 根目录执行。

### 1. 校验并启动基础依赖

```bash
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
```

如果 PostgreSQL、Redis 或 Milvus 由外部平台提供，可跳过对应 Compose 服务，但应用环境必须指向
同一套实际 Adapter。

### 2. 安装依赖并构建前端

```bash
uv sync --frozen --no-dev

cd frontend
npm ci --include=dev
npm run build
cd ..
```

API 只会在 `frontend/dist` 存在时挂载正式前端，因此构建失败时不要继续发布。

### 3. 迁移与启动前校验

执行迁移前先备份生产 PostgreSQL。迁移是前向流程，不依赖运行时双读或旧 schema fallback。

```bash
uv run --frozen alembic upgrade head
uv run --frozen python -c \
  "from backend.infra.database import assert_schema_current; assert_schema_current()"
uv run --frozen python -m backend.tools.registry_cli validate
```

管理员在模型中心选用 JSON Schema 或 Function Calling。已有配置和运行快照沿用原模式。修改环境变量不会覆盖数据库中的角色分配。

### 4. 启动常驻进程

由 systemd、Kubernetes 或等价 supervisor 分别运行：

```bash
uv run --frozen python -m backend.workers.indexing
uv run --frozen uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

两个进程都应配置自动重启、SIGTERM 优雅退出和足够的 termination grace。反向代理负责 TLS，
并只允许受控代理写 forwarded headers。容器或 Pod 内需要接受外部 Service 流量时，将 API host
改为 `0.0.0.0`；单机反向代理部署保持 `127.0.0.1`。

### 5. 健康检查与烟雾测试

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/health/live
curl --fail --silent --show-error http://127.0.0.1:8000/health/ready
```

检查 `/health/ready` 返回的数据库、Redis、Milvus、Embedding 和索引进程状态。用管理员账号上传一份测试文件，等到发布完成，提问并在回复中打开原文。刷新对话后核对引用和检索过程。

## 从旧版升级

1. 暂停新的对话和上传，让执行中与等待重试的索引任务完成。旧任务绑定解析器与模型版本，新进程只领取与自己构建指纹匹配的任务。
2. 停止旧 API 及全部旧 worker，取消部署平台上已经退役的任务进程。备份 PostgreSQL、上传目录、Milvus 及其元数据和对象存储，在隔离环境先验证恢复。
3. 开发与生产 Compose 中的 [Milvus 和客户端](https://milvus.io/docs/v2.5.x/release_notes.md)分别为 2.5.27 和 2.5.18。使用本仓库的 2.5.14 单机部署时，先确认还在用原来的卷路径和项目名，再按第一节更新基础依赖。不要删除卷、重建集合或清空索引。外部托管实例遵循对应的升级流程。
4. 准备新版本，按上述步骤安装锁定依赖、构建前端。在 API 和索引进程统一设置 `DOCUMENT_PARSER_VERSION=document-loader-v3` 和 `DOCUMENT_CHUNKER_VERSION=three-level-800-100-v3`。保留原有自定义版本命名时也需递增。旧版文档可继续检索，需重新解析时逐份重新上传。
5. 为离线迁移预留维护窗口。`0020` 到 `0023` 会锁定事件和待投递记录，检查退役表是否有数据，清除重复索引，合并投递状态。数据保留规则见[存储决策](../adr/0027-storage-and-replay.md)。执行第三节的迁移及检查命令。
6. 先启动索引进程，再启动 API。验证健康状态、登录和旧对话。先执行一次旧文档混合检索，核对版本和原文，再测试新文档发布。确认旧的等待澄清对话可以继续，事件从指定序号恢复。若存在 `legacy_transaction_outbox`，检查归档的来源与数量，避免盲目重发。
7. 确认无误后重新开放入口。迁移只支持前向升级。需要回退时暂停所有写入，恢复升级前同一时间点的备份、应用与配置，核对版本指针后再恢复服务。

## 周期清理

Refresh ledger 不在 API 热路径自动清理。至少每天由 scheduler 执行一次，并对非零退出告警：

```bash
uv run --frozen python -m backend.auth.cleanup
```

命令只删除自然过期且已超过 `AUTH_REFRESH_LEDGER_RETENTION_DAYS` 的记录。

## 旧密码哈希迁移检查

新注册和新密码始终写入 PBKDF2-SHA256。为保留既有账号，登录边界目前仍只读验证历史 bcrypt /
bcrypt-sha256 哈希，并在成功签发凭据的同一事务中改写为 PBKDF2。这是一次性数据迁移，不是第二
套认证或会话 Interface。

发布后可只统计格式，不读取或导出具体哈希：

```sql
SELECT
  count(*) FILTER (WHERE password_hash LIKE 'pbkdf2_sha256$%') AS current_count,
  count(*) FILTER (WHERE password_hash NOT LIKE 'pbkdf2_sha256$%') AS legacy_count
FROM users;
```

在所有环境 `legacy_count=0` 或遗留账号已完成受控密码重置之前，不要删除该迁移读取器。
