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
- `ARK_API_KEY`、`BASE_URL`、`MODEL`、Embedding revision、Milvus 地址和文档 build version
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

以下命令均在 release 根目录执行。首次安装需要空库。主机上已有部署时先[隔离存储](#使用新存储初始化)。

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

第一次在空库初始化，重复执行不会重建已有的当前版本表。后续部署前备份生产 PostgreSQL，先在副本上测试迁移。

```bash
uv run --frozen alembic upgrade head
uv run --frozen alembic check
uv run --frozen python -c \
  "from backend.infra.database import assert_schema_current; assert_schema_current()"
uv run --frozen python -m backend.tools.registry_cli validate
```

在服务端 `.env` 填写 `MODEL`。留空的 `FAST_MODEL` 和 `GRADE_MODEL` 分别使用 `MODEL`。`SYSTEM_ONE_MODEL` 留空时关闭快速判断。结构化输出默认使用 `json_schema`，可设置 `MODEL_STRUCTURED_OUTPUT_METHOD=function_calling`。更改后重启所有服务实例，等待用户澄清的任务会按新配置继续执行。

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

## 使用新存储初始化

本版本从 [`0001_initial`](../../migrations/versions/0001_initial.py) 建库。旧的密码格式、断点和向量集合不再兼容。即使旧开发库也显示 `0001_initial`，`alembic upgrade head` 也不会重建已执行过的表。移除模型管理表和业务摘要字段后，首次部署请使用空库和新集合。不要在旧库执行 `stamp head`，也无需删除旧数据卷。

1. 保留旧配置和备份。开发和生产 Compose 都使用固定容器名和端口。在同一主机切换时先停止旧应用和依赖，或在独立主机部署。
2. 将 `DOCKER_VOLUME_DIRECTORY` 设为新的绝对路径。Compose 在其 `volumes/` 下初始化 PostgreSQL、Redis、Milvus、etcd 和 MinIO。另选空目录作为 `UPLOAD_DIR`，让 API 与索引进程共享。`cp -n` 不会覆盖已有的 `.env`，请核对实际连接地址。
3. 使用外部服务时提供空的 PostgreSQL 数据库、独立的 Redis 实例或新的 `REDIS_KEY_PREFIX` 和 `RATE_LIMIT_KEY_PREFIX`，并为 `MILVUS_COLLECTION` 指定一个新集合名（默认 `embeddings_collection_catalog_v1`）。更新 `JWT_SECRET_KEY`，避免新账号收到旧登录会话。
4. 按[首次部署](#首次部署)初始化并校验。创建管理员，配置工具，重新上传需要的文件。核对检索命中的文件、版本和段落。用同名文件换版后，确认新提问命中新版，已完成对话仍显示原文。再验证人工澄清可在重启后继续。
5. 如需恢复原服务，停止新进程，切回原发布版本及配套配置和存储。两套数据独立，不合并期间产生的写入。

## 周期清理

Refresh ledger 不在 API 热路径自动清理。至少每天由 scheduler 执行一次，并对非零退出告警：

```bash
uv run --frozen python -m backend.auth.cleanup
```

命令只删除自然过期且已超过 `AUTH_REFRESH_LEDGER_RETENTION_DAYS` 的记录。
