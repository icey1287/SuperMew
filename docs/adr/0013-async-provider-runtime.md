# ADR-0013：向量编码和重排如何复用异步资源

- 状态：已接受
- 日期：2026-07-15

## 请求路径

- [首次提问](../../backend/tools/knowledge.py)通过 `ToolRuntime` 获得请求上下文。同步知识库工具在工作线程里执行检索图，进度由 LangGraph 传给外层 Agent。
- [澄清续跑](../../backend/rag/pipeline.py)由执行器直接消费同一张图的 `astream`。图通过 `Runtime.context` 读取原 Run 的租户和检索快照。同步检索节点仍会调用 Milvus、Redis 和 PostgreSQL。
- [上传和换版](../../backend/workers/indexing.py)由单独的索引进程完成。它需要批量编码文档，不能依赖 FastAPI 的主循环。

## 谁负责启动和关闭

[ProviderRuntime](../../backend/providers/runtime.py) 持有自己的 [ProviderLoopBridge](../../backend/providers/loop_bridge.py)。API 和索引进程各自复用一个运行实例。导入模块不会启动后台线程、加载模型或建立 HTTP 连接。FastAPI 在执行 Run 前启动资源，等所有 Run 停止后再释放。测试中启动的独立实例可以分别关闭。

每个后台线程只调用一次 `asyncio.run`。同步节点用 `run_coroutine_threadsafe` 投递工作，异步启停用 `wrap_future` 等待。调用方取消时停止等待，关闭线程时由 asyncio 取消剩余任务并等待清理。重复取消可能中断 `finally` 中的异步资源释放，[回归测试](../../tests/test_provider_loop_bridge.py)覆盖了这个场景。运行事件循环的线程禁止调用阻塞入口。

将外层图换成 `astream` 仍需服务同步索引进程和并行检索线程。保留这一个跨线程入口，可以让每个进程的编码队列、合并请求和 HTTP 连接池始终属于同一个事件循环。

## 编码与取消

[Granite 97M](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) 输出 384 维向量。API、索引进程和离线检查通过同一份 [EmbeddingSettings](../../backend/core/settings.py) 选择模型、权重版本和设备。Sentence Transformers 加载时指定 FP32。在 Apple M5 上对固定的 48 个中文片段做过对照，每组 4 个，交替两种精度的先后次序。BF16 编码合计 19.35 秒，FP32 合计 1.93 秒。这个对照只代表本机 CPU。

[EmbeddingRuntime](../../backend/providers/embedding.py) 区分问题和文档的编码方式。每个实例只加载一份权重并独立持有缓存。查询按规范化问题、命名空间和租户复用向量。向量只表示问题。即使命中缓存，检索仍按本轮已发布版本和租户过滤，文档编码按构建 ID 隔离。同一键的并发请求共用计算，短时间内的多个查询可组成微批。只有成功且维数正确的向量进入 LRU 缓存。

查询默认最多等待 15 秒，并且受本轮对话剩余时间约束。索引进程按 `EMBEDDING_DOCUMENT_BATCH_SIZE` 分批编码，默认每批 4 个 L3 片段，每批独立使用 `EMBEDDING_DOCUMENT_TIMEOUT_SECONDS`，默认 120 秒。启动时模型预热取两个时限中较长的一个。查询的微批等待窗口不影响文档。

[向量写入器](../../backend/indexing/milvus_writer.py)默认收集 32 个片段再写入 Milvus。编码批上限大于 32 时，写入批次随之增大。在每次写入的范围内按文本长度分组，减少同批短文本需要补齐的位置。向量按唯一的 `chunk_id` 配回原文，写入时沿用原始顺序。

编码超时只缩小本次还没算完的范围，保留先前的向量。单个片段仍超时才报告 `EMBEDDING_TIMEOUT`，由索引任务按尝试上限退避重试。任务重启时按候选版本清理之前的写入，再重新构建。写库前后都核对执行权，父块和叶子块的实际 ID 核对通过后才发布。

等待队列、并发名额和实际请求共享截止时间。已经进入 PyTorch 底层推理的任务可能继续运行。通过有界队列、专用线程池和并发上限限制这些任务，避免占住 API 主循环。

## 本机编码与检索对照

2026-12-14，在 Apple M5 上用《民法典》PDF 的 238 个 L3 片段和 30 个中文问题做了对照。每题指定一段原文，命中表示前 K 条中至少有一条包含该段文字。真实 Milvus 先用稠密向量、中文 BM25 和 RRF 取 30 个叶子，再用 PostgreSQL 和 Redis 中的父块按阈值 2 逐级合并。为了观察编码模型的影响，关闭了可选的外部重排。

| CPU 编码方案 | 编码耗时 | 进程峰值 RSS | 截断片段数 | 叶子命中数 Top 1 / 3 / 8 | 合并后命中数 Top 1 / 3 / 8 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [BGE-M3](https://huggingface.co/BAAI/bge-m3) | 441.9 秒 | 2,559 MiB | 0 | 21 / 26 / 30 | 25 / 27 / 30 |
| [BGE-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5) | 11.5 秒 | 875 MiB | 153 | 20 / 27 / 30 | 24 / 28 / 30 |
| [Granite 97M FP32](https://huggingface.co/ibm-granite/granite-embedding-97m-multilingual-r2) | 10.4 秒 | 1,287 MiB | 0 | 20 / 25 / 30 | 24 / 29 / 30 |

Granite 的最长输入为 710 个词元，查询编码中位数为 5.94 毫秒。与 BGE-M3 相比，合并后首位少命中 1 题，前三位多命中 2 题，前八位均全部命中。这个样本衡量能否找回目标原文，无法直接推断回答质量。

上表是预热后的单次编码记录。BGE 两组每次提交 50 条、内部每批最多 16 条。Granite 在 32 条内按长度分组，每批 4 条。观察 BGE-M3 完整耗时用的是放宽的超时，原批次最慢 219.5 秒。系统负载和批次不同，时间比值不能视为通用提速倍数。

### 浏览器实测

使用 Chromium、FastAPI、PostgreSQL、Redis 和 Milvus 2.5.27 完成上传。API 和索引任务循环在同一测试进程中运行，使用本地 FP32 权重。从点击上传到浏览器显示发布完成，不含服务启动，高负载下用时 221.6 秒。低负载下，[简化租约查询](0016-persistent-indexing-worker.md)前后分别为 19.6 秒和 17.5 秒。

最后一次测量中，4.1 秒看到首批计算进度，6.1 秒看到首批写入。60 批编码、8 批写入，核对到 238 个不同的叶子、180 个父块和当时额外写入的 418 条清单（现已移除）。30 个问题的合并检索耗时中位数为 11.9 毫秒，P95 为 18.2 毫秒。四次上传中，30 题各自返回的前八条片段顺序一致。

故障测试沿用真实浏览器和存储，替换编码器来控制超时。写入 32 / 72 后触发超时，第二次尝试成功发布，最终只有 72 条向量。随后上传同名文件并连续超时三次，刷新后能看到错误，先前发布的内容完整保留。主动删除后，文件、向量、父块、缓存和清单全部清除。

在[投影仪手册示例](../../README.md#用一份手册看懂检索)中，使用真实 Granite、混合检索、对话存储和 SSE，模型规划、评分及回答使用本机可控响应。替换成功并清除旧索引后，新回答引用 150 分钟，已完成的回答仍能回放 135 分钟原文。若在等待澄清期间替换文件，补充条件后会按当前内容重新检索。同一个补充请求提交两次，只产生一个完成事件。

## 重排在合并后进行

[检索器](../../backend/rag/utils.py)先召回 L3 叶子。达到命中数阈值的兄弟块才替换成 L2，再按同一规则尝试合并到 L1。用 Milvus 在搜索时直接重排只会看到 L3，无法比较合并后的父块。

[重排阶段](../../backend/rag/reranking.py)按候选数、单篇字数和总字数截取候选前缀。[HTTP 客户端](../../backend/providers/rerank.py)用 Pydantic 一次检查结果非空、条数、索引范围和唯一性以及分数是否为有限数。按索引取回完整原文，成功时才应用重排阈值。空候选和关闭重排直接返回，服务异常保留合并后的顺序并记录降级原因。

接口使用 `index` 和 `relevance_score`，与 [Cohere 重排](https://docs.langchain.com/oss/python/integrations/retrievers/cohere-reranker)的结果相似。这里还需把同一个 Run 的截止时间、主动取消、有限重试和失败冷却传给自定义服务。保留直接的 HTTP 调用，避免再引入一套 SDK 和重试设置。具体的错误和重试规则见 [ADR-0012](0012-provider-error-and-retry-semantics.md)。
