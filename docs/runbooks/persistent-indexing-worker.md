# 持久化索引 Worker 上线与恢复手册

## 前置条件

- PostgreSQL、Redis、Milvus 与 API/worker 访问同一环境。
- durable claim 依赖 PostgreSQL `FOR UPDATE SKIP LOCKED`；SQLite 只用于单元测试。
- API 与 worker 的 `UPLOAD_DIR` 指向同一个共享目录或持久卷。
- 数据库已执行 `alembic upgrade head`，且 Document、Document Version、ParentChunk 与索引数据都具有完整版本身份。
- API 与 worker 使用相同的 parser、chunker、Embedding revision 与 index version。

## 本地联合启动

```bash
./scripts/start.sh
```

启动器同时管理 API 和索引进程。任一子进程退出时会终止另一个进程。以下命令可关闭 API 自动重载。

```bash
./scripts/start.sh --no-reload
```

生产环境分别托管 API 和索引进程，共享上传目录。详见[部署手册](deployment.md)。

## 向量计算与写入

API 和索引进程都使用 [Granite 97M](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) 的同一份固定版本配置，各自加载 FP32 权重。每条向量 384 维。`MILVUS_COLLECTION` 直接指定写入的集合，默认是 `embeddings_collection_catalog_v1`。首次启动需要下载模型。缓存就绪后可做[离线检查](repository-quality-gates.md)。

- `EMBEDDING_DOCUMENT_BATCH_SIZE=4` 控制一次编码的片段数。写入器默认收集 32 个片段再提交 Milvus。编码批次大于 32 时，一批编码对应一次写入。
- `EMBEDDING_DOCUMENT_TIMEOUT_SECONDS=120` 单独限制每个编码批次。超时后仅对尚未完成的片段缩批。单个片段仍超时才触发任务重试。
- `EMBEDDING_TIMEOUT_SECONDS=15` 限制查询向量的等待时间。启动预热使用两种时限中较长的一项。

## 发布顺序

1. 暂停文档上传入口。
2. 执行迁移：

   ```bash
   uv run alembic upgrade head
   ```

3. 校验 schema：

   ```bash
   uv run python -c "from backend.infra.database import assert_schema_current; assert_schema_current()"
   ```

4. 启动 indexing worker：

   ```bash
   uv run python -m backend.workers.indexing
   ```

5. 启动 API，生产保持 `INDEX_WORKER_REQUIRED=true`。
6. 检查 `/health/ready`：`indexing_worker.ready=true`、`fresh_workers>=1`。
7. 恢复上传入口，提交测试 Document 并确认 Index Job 最终 completed。

## 必要配置

```text
INDEX_WORKER_ID=
INDEX_WORKER_REQUIRED=true
INDEX_WORKER_POLL_SECONDS=1
INDEX_WORKER_LEASE_SECONDS=90
INDEX_WORKER_HEARTBEAT_SECONDS=15
INDEX_WORKER_RETRY_BASE_SECONDS=5
INDEX_WORKER_RETRY_MAX_SECONDS=300
INDEX_WORKER_RETRY_JITTER_RATIO=0.2
INDEX_WORKER_READINESS_TTL_SECONDS=45
```

`INDEX_WORKER_HEARTBEAT_SECONDS` 必须小于 lease。readiness TTL 必须严格大于 `2 × max(INDEX_WORKER_POLL_SECONDS, INDEX_WORKER_HEARTBEAT_SECONDS)`。

`INDEX_WORKER_ID` 只是可读前缀；进程入口会追加 host、PID 与随机后缀。两个活跃进程不能共享完整 worker identity。

worker heartbeat 携带当前 Document build fingerprint。API readiness 只统计 fingerprint 匹配的 worker；不匹配的进程不能满足 readiness，也不能领取非 STAGED Index Job。

## 正常停止与恢复验证

向 worker 发送 SIGTERM。进程停止领取新任务，在当前同步阶段返回后写入安全状态并退出。同步 parser、Embedding 与 Milvus 调用无法安全硬中止，因此强制终止后，RUNNING/STAGED/cleanup RUNNING 会在 lease 到期后由其它 worker reclaim。

验证步骤：

1. 上传 Document 并等待 Index Job 进入 RUNNING。
2. 终止 worker。
3. 等待 lease 到期并启动新 worker。
4. 确认 `execution_fence` 增加，stale execution 写入被拒绝，任务最终 completed、retry 或 dead-letter。
5. 对 STAGED 任务重复此流程，确认只恢复 publish，不重新解析和向量化。

## 清理时序

- 新 Document Version 原子发布后，previous current 固定在 1 小时后才允许物理清理。这是唯一 grace。
- 用户主动删除时，Catalog scope 立即撤销，cleanup job 使用数据库当前时间作为 due time，worker 可立即 claim。
- 失败、取消、dead-letter 与候选覆盖同样立即可 claim。
- `oldest_ready_at` 只统计当前已经可 claim 的 backlog，不包含发布替换 grace 或 retry wait 内的任务。

删除 HTTP 响应只表示 scope revoke 与 durable cleanup ledger 已提交。前端必须立即展示“删除中”，并轮询 `/documents/delete/jobs/{job_id}`。状态含义：

- `running`：物理清理正在执行或等待 worker claim；
- `completed`：Milvus、ParentChunk 与版本对象均已确认清理；
- `failed`：retirement transaction 或 ledger 不完整，不能确认删除；
- `cleanup_failed`：Document 已不可检索，但物理清理进入 dead-letter，需要管理员受控重试。

## 诊断与 dead-letter 恢复

`GET /health/ready` 提供：

- `latest_heartbeat_at`：最近 capability 匹配的 worker heartbeat；
- `queue_counts`：index 与 cleanup 各状态数量；
- `oldest_ready_at`：当前可领取 backlog 的最早创建时间。

通过 `GET /documents/upload/jobs/{job_id}` 查看任务。

- `total_chunks` 是 L3 片段数。`encoded_chunks` 统计本次尝试已算出的向量，`processed_chunks` 只统计 Milvus 返回成功的条数。每个编码小批次和每次写入都会更新计数。最后一批写入确认前，向量阶段最多显示 99%。完成核验并发布后，新版本才可检索。
- `chunks_per_second` 和 `eta_seconds` 描述剩余的向量计算。跳过首批预热时间，再按后续批次每片段耗时做指数平滑（最新样本占 30%）。等待采样、缩批重试、计算结束或任务停止时，两项均为空。预计时间不含最后的索引核验与发布。
- `attempts` 和 `max_attempts` 显示任务尝试次数与上限。自动重试时可以查看带 UTC 偏移的 `next_retry_at`。新尝试会重新计算候选进度，`execution_fence` 随领取递增。失败时查看 `message` 和 `error`。已进入 `failed` 或 `dead_letter` 的候选不会复活，修复根因后重新上传会创建新版本。

cleanup dead-letter 通过受控 CLI 恢复：

```bash
uv run python -m backend.workers.indexing list-cleanup --status dead_letter
uv run python -m backend.workers.indexing requeue-cleanup --job-id cleanup_xxx

uv run python -m backend.workers.indexing requeue-cleanup \
  --job-id cleanup_xxx \
  --max-attempts 5
```

`requeue-cleanup` 只接受仍为 dead-letter、尚未 cleaned 且不属于 current/pending 的 exact Document Version scope。校验失败会拒绝操作；禁止直接修改数据库状态。

## 回退策略

候选版本发布失败时，旧的已发布版本仍可检索。先检查任务失败原因，再按上文重试。切换应用版本时，API、索引进程和存储必须配套，详见[部署手册](deployment.md#使用新存储初始化)。
