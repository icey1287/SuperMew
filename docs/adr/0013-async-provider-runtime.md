# ADR-0013：异步 Provider Runtime 与同步图桥接策略

- 状态：已接受
- 日期：2026-07-15

## 背景

RAG Module 以同步 LangGraph 节点运行，正式 HITL 状态由 `HitlCheckpointRepository` 持久化。持久 Run 的知识 Tool 会由 LangChain 放入 worker thread，HITL resume 也显式使用 `asyncio.to_thread()`；因此同步图本身不会直接占用 FastAPI 主 event loop。

旧 Embedding Implementation 在模块导入时加载 BGE-M3，查询错误地复用 `embed_documents()`，没有并发限制、微批或查询缓存。旧 Rerank Implementation 则在同步检索函数中逐次调用 `requests.post()`，无法复用异步连接池，也不能主动取消在途 HTTP。

直接把同步图改为 `graph.ainvoke()` 并不能解决问题：没有 async Implementation 的 LangGraph 节点会在 event loop 上直接执行同步 `invoke()`，当前 Checkpoint Repository 也没有 async Interface。只替换调用方法会把模型、Milvus、父块读取和 checkpoint I/O 一起压到主 event loop。

## 决策

建立 `ProviderRuntime` 深 Module，集中拥有 Provider 生命周期，并在内部放置以下 seam：

1. `ProviderLoopBridge` 拥有进程级专用 event loop 和后台线程。异步 Provider Adapter、查询微批任务和 `httpx.AsyncClient` 只在该 loop 创建、调用和关闭。
2. `EmbeddingRuntime` 提供 async query/document Interface。查询固定使用 `encode_query()` 语义，文档固定使用 `encode_document()`；Implementation 隐藏 lazy model load、专用有界 executor、并发 gate、10–30ms 可配置微批、LRU、同 key inflight 去重、向量形状校验、warmup 和 readiness。
3. `RerankerProvider` 由 `HttpxRerankerAdapter` 与 `DisabledRerankerAdapter` 两个真实 Adapter 实现。HTTP Adapter 复用单一 `AsyncClient`，transport retries 固定为 0；`ProviderExecutor.acall()` 继续独占 taxonomy、deadline、取消、`Retry-After` 和有限重试。
4. 同步 checkpoint 图仅通过明确的 `ProviderLoopBridge` Adapter 调用 Provider Runtime。同步调用只能来自无 running event loop 的 worker thread，并通过 `run_coroutine_threadsafe()` 投递；禁止每次调用 `asyncio.run()`，禁止跨 loop 使用 AsyncClient。
5. RAG 先合并父子块，再按候选数、单篇字数、总字数截取前缀。重排服务返回的索引对应这个前缀。HTTP 层一次校验空结果、条数、索引范围和唯一性、分数类型及有限性。检索层按原索引取回未截断正文，仅在重排成功时应用分数阈值。关闭或失败均按完整候选的召回顺序返回，追踪分别记录跳过原因或错误码。
6. FastAPI lifespan 在 Run executor 之前启动 Provider Runtime，并在所有 Run 停止后关闭它。模块导入不得加载模型、启动线程或创建 AsyncClient。
7. Document 的 Milvus、解析、文件校验、PostgreSQL/Redis 和向量写入全部由持久 indexing worker 执行；HTTP Adapter 只提交 durable Index Job。

## 不变量

- FastAPI 主 event loop 不执行本地 Embedding、同步 Milvus RPC、文档解析、文件 `fsync` 或同步 Rerank HTTP。
- `httpx.AsyncClient` 只属于 Provider loop；多次调用复用同一 client，shutdown 必须关闭且不得遗留 task。
- 每次外部调用只有一个重试所有者。HTTP transport、SDK、bridge 和 RAG caller 不得叠加重试。
- Provider deadline 包含 semaphore/queue 等待时间；取消必须主动取消在途 coroutine 或 bridge future。
- 已进入 PyTorch/CUDA 底层 encode 后无法保证硬中止。取消只停止等待与结果交付；有界 queue、executor 和并发 gate 必须限制尾部工作。
- Query cache key 至少包含 model、revision、规范化 query、namespace、tenant 和 index version。只有成功且形状合法的向量可进入缓存。
- Rerank malformed response、重复/越界 index、缺失或非有限 score 都是 typed Provider failure，不能表现为健康空检索。
- `ProviderLoopBridge` Adapter 在 running event loop 中必须 fail fast，不能通过阻塞等待制造死锁。
- 检索图同步返回。需要用户澄清时，Run 将问题、选项、令牌和恢复状态写入 PostgreSQL。重复暂停读取已保存的数据。用户补充后，执行器加载同一个 Run 的模型快照，先做针对性检索，再继续回答。

## 结果

调用者跨越一个小的 Provider Runtime Interface，即获得连接池、查询语义、微批、缓存、并发限制、deadline、取消、重试和生命周期的 Leverage。模型与 HTTP 资源集中在一个 Module，提高 Locality；同步图只跨越一个明确的 bridge seam，不再决定 Provider 的运行方式。

代价是进程内增加一个专用 loop 线程，且本地模型已经进入底层推理后仍不能硬取消。相比在每次调用创建 event loop，专用 owner loop 保持 AsyncClient 与微批状态稳定；相比当前立即迁移整张 async 图，它避免破坏持久化 HITL 的恢复语义。
