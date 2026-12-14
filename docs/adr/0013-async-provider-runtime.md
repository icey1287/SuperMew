# ADR-0013：向量编码和重排如何复用异步资源

- 状态：已接受
- 日期：2026-07-15

## 请求路径

- [首次提问](../../backend/tools/knowledge.py)通过 `ToolRuntime` 获得请求上下文。同步知识库工具在工作线程里执行检索图，进度由 LangGraph 传给外层 Agent。
- [澄清续跑](../../backend/rag/pipeline.py)由执行器直接消费同一张图的 `astream`。图通过 `Runtime.context` 读取原 Run 的租户、模型和检索快照。同步检索节点仍会调用 Milvus、Redis 和 PostgreSQL。
- [上传和换版](../../backend/workers/indexing.py)由单独的索引进程完成。它需要批量编码文档，不能依赖 FastAPI 的主循环。

## 谁负责启动和关闭

[ProviderRuntime](../../backend/providers/runtime.py) 持有自己的 [ProviderLoopBridge](../../backend/providers/loop_bridge.py)。API 和索引进程各自复用一个运行实例。导入模块不会启动后台线程、加载模型或建立 HTTP 连接。FastAPI 在执行 Run 前启动资源，等所有 Run 停止后再释放。测试中启动的独立实例可以分别关闭。

每个后台线程只调用一次 `asyncio.run`。同步节点用 `run_coroutine_threadsafe` 投递工作，异步启停用 `wrap_future` 等待。调用方取消时停止等待，关闭线程时由 asyncio 取消剩余任务并等待清理。重复取消可能中断 `finally` 中的异步资源释放，[回归测试](../../tests/test_provider_loop_bridge.py)覆盖了这个场景。运行事件循环的线程禁止调用阻塞入口。

将外层图换成 `astream` 仍需服务同步索引进程和并行检索线程。保留这一个跨线程入口，可以让每个进程的编码队列、合并请求和 HTTP 连接池始终属于同一个事件循环。

## 编码与取消

[Granite 97M](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) 输出 384 维向量。API、索引进程和离线检查通过同一份 [EmbeddingSettings](../../backend/core/settings.py) 选择模型、权重版本和设备。Sentence Transformers 加载时指定 FP32。在 Apple M5 上对固定的 48 个中文片段做过对照，每组 4 个，交替两种精度的先后次序。BF16 编码合计 19.35 秒，FP32 合计 1.93 秒。这个对照只代表本机 CPU。

[EmbeddingRuntime](../../backend/providers/embedding.py) 区分问题和文档的编码方式。每个实例只加载一份权重并独立持有缓存。查询按规范化问题、命名空间、租户和索引标识复用向量。同一键的并发请求共用计算，短时间内的多个查询可组成微批。只有成功且维数正确的向量进入 LRU 缓存。

查询默认最多等待 15 秒，并且受本轮对话剩余时间约束。索引进程按 `EMBEDDING_DOCUMENT_BATCH_SIZE` 分批编码，默认每批 4 个 L3 片段，每批独立使用 `EMBEDDING_DOCUMENT_TIMEOUT_SECONDS`，默认 120 秒。启动时模型预热取两个时限中较长的一个。查询的微批等待窗口不影响文档。

[向量写入器](../../backend/indexing/milvus_writer.py)默认收集 32 个片段再写入 Milvus。编码批上限大于 32 时，写入批次随之增大。在每次写入的范围内按文本长度分组，减少同批短文本需要补齐的位置。向量按唯一的 `chunk_id` 配回原文，写入顺序和版本清单沿用原始顺序。

编码超时只缩小本次还没算完的范围，保留先前的向量。单个片段仍超时才报告 `EMBEDDING_TIMEOUT`，由索引任务按尝试上限退避重试。任务重启时按候选版本清理之前的写入，再重新构建。写库前后都核对执行权，整份清单验证通过后才发布。

等待队列、并发名额和实际请求共享截止时间。已经进入 PyTorch 底层推理的任务可能继续运行。通过有界队列、专用线程池和并发上限限制这些任务，避免占住 API 主循环。

## 重排在合并后进行

[检索器](../../backend/rag/utils.py)先召回 L3 叶子。达到命中数阈值的兄弟块才替换成 L2，再按同一规则尝试合并到 L1。用 Milvus 在搜索时直接重排只会看到 L3，无法比较合并后的父块。

[重排阶段](../../backend/rag/reranking.py)按候选数、单篇字数和总字数截取候选前缀。[HTTP 客户端](../../backend/providers/rerank.py)用 Pydantic 一次检查结果非空、条数、索引范围和唯一性以及分数是否为有限数。按索引取回完整原文，成功时才应用重排阈值。空候选和关闭重排直接返回，服务异常保留合并后的顺序并记录降级原因。

接口使用 `index` 和 `relevance_score`，与 [Cohere 重排](https://docs.langchain.com/oss/python/integrations/retrievers/cohere-reranker)的结果相似。这里还需把同一个 Run 的截止时间、主动取消、有限重试和失败冷却传给自定义服务。保留直接的 HTTP 调用，避免再引入一套 SDK 和重试设置。具体的错误和重试规则见 [ADR-0012](0012-provider-error-and-retry-semantics.md)。
