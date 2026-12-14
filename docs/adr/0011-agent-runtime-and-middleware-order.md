# ADR-0011：Agent Runtime 与中间件顺序

- 状态：已接受
- 日期：2026-07-14

## 从哪个入口读

- [`AgentRuntimeFactory.create()`](../../backend/agent/factory.py) 选择模型、装配工具、生成基础提示并注册中间件。
- [`RunAgentExecutor.spawn_once()`](../../backend/runs/agent_executor.py) 领取 Run、加载快照、续租和消费图事件。执行器负责响应取消，并在同一个事务中完成助手消息与 Run。

[桌面端](../../frontend/src/runs/runClient.ts)用下面的接口发起请求、接收回复和控制一轮对话。

- `POST /v1/threads/{thread_id}/runs` 创建或幂等复用 Run。
- `GET /v1/runs/{run_id}/stream` 通过 Event v1 与 `Last-Event-ID` 重放。还可用 `GET /v1/runs/{run_id}` 和 `GET /v1/runs/{run_id}/events` 读取当前状态和事件。
- `POST /v1/runs/{run_id}/resume` 从同一断点恢复。
- `POST /v1/runs/{run_id}/cancel` 请求取消同一 Run。

## 中间件顺序

1. `RequestContextMiddleware`
2. `RuntimeTracingMiddleware`
3. `ToolPolicyMiddleware`
4. `DynamicContextMiddleware`
5. `ContextBudgetMiddleware`
6. `AuditedToolCallLimitMiddleware`（全局额度）
7. `AuditedToolCallLimitMiddleware[search_knowledge_base]`（每轮一次）
8. `RunModelCallLimitMiddleware`
9. `LoopDetectionMiddleware`
10. `TerminalResponseMiddleware`

每次调用先按当前技能和权限筛选工具，再把同一份工具描述用于动态上下文、预算计算和模型请求。执行工具时仍独立核对当前权限和审批。该顺序由测试锁定。修改顺序必须同时更新本 ADR，并说明新顺序如何保持下列不变量。

模型返回工具调用后，[LangChain 限次中间件](https://docs.langchain.com/oss/python/langchain/middleware/built-in)在并行分发前检查整批调用，计数保存在当前图执行中。两个限制同时命中时，同一个调用 ID 只保留一条拒绝结果和一条审计。实际执行的工具继续经过授权与循环检测。

默认 5 次模型调用最多包含 4 轮工具。末轮留给回答模型，禁止新工具。按锁定版本编译图实测，首尾和最终回答需要 8 步，每轮工具增加 6 步，合计 32 步。调整节点时要复测最长路径。

知识库工具通过 LangChain 的 `ToolRuntime` 取得当前请求。需要澄清时，它将问题与检索状态暂存在请求内，模型限次中间件在下一次调用前通过 `jump_to="end"` 结束图。运行时屏蔽回答片段。执行器持有写权限时先提交检索进度和工具审计，再由 `CheckpointedRagRunner` 写入断点并释放执行权。只有 Run 事务可以宣布进入等待。

## 从图到桌面

[`AgentRuntime.astream`](../../backend/agent/runtime.py) 消费 [LangGraph v2 流](https://docs.langchain.com/oss/python/langgraph/streaming)，启用 `subgraphs=True`。LangGraph 的[迁移指南](https://docs.langchain.com/oss/python/migrate/event-streaming)已将 `astream_events(version="v3")` 标为弃用。

| 图事件 | 执行器处理方式 |
| --- | --- |
| `custom` | 中间件写入工具轨迹。检索节点用 `Runtime.stream_writer` 发送进度与降级告警，`Send` 分支保留子问题和分组。执行器按接收顺序持久化公开事件和私有审计。 |
| `messages` | 只显示外层 `model` 节点的正文增量。网页研究等引用渲染完成再显示。子图消息与工具参数保持内部可见。 |
| `values` | 从外层最终状态取得回答。内层检索状态不覆盖它。 |

HITL 续跑先由执行器消费检索图的 `custom` 和 `values`，再把证据交给禁用工具的回答模型。正常结束、取消或写入失败时都关闭图流。待写入的正文批次在终态事务前排空。客户端仍从 [PostgreSQL 事件日志](0027-storage-and-replay.md)按序恢复，Redis 负责唤醒读者。

### 流式开销的对照

用 SQLite 内存库和脚本化的两个汉字回答，预热 3 次后每组测 20 次。计时从执行器领取 Run 开始，首批正文以第一条 `message.delta` 写入事件日志为准，结束以执行器任务完成为准。移除额外的两个队列和定时等待后得到以下中位数。实验没有调用模型、真实工具或浏览器，不能直接换算成线上首字耗时。

| 输出 | 首批正文 | 完成 |
| --- | ---: | ---: |
| 仅正文 | 60.18 → 1.57 ms | 115.17 → 3.03 ms |
| 先发模拟工具轨迹 | 60.17 → 3.34 ms | 122.92 → 4.79 ms |

### 为什么保留 Run 断点

[LangGraph 的 `interrupt`](https://docs.langchain.com/oss/python/langgraph/interrupts) 依赖检查点，`Command(resume=...)` 恢复时会从节点开头重新执行。SuperMew 已有带租户、执行权、幂等令牌和等待预算的 Run 事务，需让问题、选项、断点和 `hitl.required` 事件同时生效。再接一份图状态会产生两个可能不同步的恢复位置。这里将澄清结果交给 Run 保存，收到回复后用原快照从定向检索节点继续，避免重新规划、执行工具或重复记账。工具审批仍由工具策略在执行前判断。

## 明确指定知识库的首轮请求

内置 `/knowledge-base` 已指定首步检索。请求激活后，工厂直接对比已加载的 Skill 定义与内置定义。只有使用默认定义、工具可用、没有历史或长期备注，且原问题能在预算内同时作为提问与工具参数时，`RequestContextMiddleware` 才直接返回标准的 LangChain 工具调用消息。管理员修改过的 Skill、续问和自动模式保留原有选工具流程。

首轮调用消息照常计入 LangChain 的轮次与工具额度，工具执行经过相同的权限、取消、追踪和断点流程。`model.completed` 只记录真实模型调用。证据返回后仍需由回答模型生成最终回复。

## 上下文预算

每次只向 LangChain 的 `count_tokens_approximately` 提交一次固定提示、工具描述和每轮历史。按保守的中英文混合估算逐轮相加。先保留本轮，再从近到远放入完整对话。遇到过长的一轮可以跳过它，继续保留更早的短轮次。当前问题连同工具输出仍过长时才压缩可裁剪正文。

直接使用 [`trim_messages`](https://reference.langchain.com/python/langchain-core/messages/utils/trim_messages) 的 `last` 策略只保留连续后缀。在“短轮、超长轮、当前问题”的样例中，原生策略只剩当前问题。当前轮含超长工具结果时要求从用户消息开始还可能返回空列表。[ContextEditingMiddleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in) 可以清除旧工具结果。这里需要将调用和结果配对处理，优先保留仍含证据的整组网页来源。动态记忆与已激活技能也有不同的裁剪规则。因此保留这些选择规则，通过 `ModelRequest.override` 只改变本次输入。整个过程不请求摘要模型。

同一随机种子的 800 组中英文历史、工具调用和输入预算与改动前对照，保留消息、删除及截断数量、估算用量或预算错误都相同。在 200 轮问答、8 个工具、30,000 token 预算的合成样例里，仅裁剪计算的中位耗时从 11.86 ms 降至 0.28 ms。该结果不含历史查询和模型调用。

## 修改中间件时需要保留的行为

- 基础提示模板保持稳定。日期、用户、会话、Run 和长期记忆放在动态上下文中。每次请求用 LangChain 的 `merge_message_runs` 仅合并基础提示、动态上下文与已有系统消息，通过 `ModelRequest.override` 生成首条且唯一的 `system` 消息。这样只接受首条系统提示的服务也能处理。工具调用和结果各自保留，合并内容不会写回模板或历史。记忆只提供数据，不能改变系统指令。优先裁剪记忆和技能目录，保留完整的 XML 包装。已激活的技能指令必须完整放入请求，超出硬预算就在调用模型前报告错误。
- 激活技能后，动态上下文、裁剪和权限检查都读取同一份技能会话与已授权工具。缺少策略时禁止调用。授权通过后还要检查重复参数和两组调用交替出现的循环。这些检查针对调用内容，次数限制只约束总量。
- 末轮或工具额度用尽时，`ToolPolicyMiddleware` 在计算预算前移除工具描述，通过 `model_settings` 设置 `tool_choice="none"`。`DynamicContextMiddleware` 提醒模型总结已有结果和证据缺口。没有工具定义时，当前 LangChain 绑定不会转发单独的 `ModelRequest.tool_choice`，测试需检查实际 HTTP 请求。模型仍返回工具调用时拒绝执行，报告预算错误。
- [检索图](../../backend/rag/pipeline.py)通过 `Runtime.context` 读取租户、模型和检索快照、截止时间及取消信号。`Send` 的每个分支分别处理子问题。持久化断点只保存可恢复的业务状态。
- 外层 Agent 只用 `astream` 驱动。最终状态里的正文才是助手回答，增量用于展示和回放。除了已持久化的澄清等待，空白回答以 `MODEL_UNAVAILABLE` 失败。`message.completed` 和 Run 终态事件由同一笔事务写入。
- [执行器](../../backend/runs/agent_executor.py)写入增量、进度或工具记录都要核对数据库中的执行者、租约与 fencing token。执行权丢失、用户取消和应用关闭分别处理。终态拒绝旧执行者写入。启动及定时调度会回收过期租约，接手待处理的 Run 和已接受的回复。每个进程限制并发，执行者标识除配置前缀外还包含主机、进程 ID 和启动 UUID。

工具注册和技能的装配过程见 [ADR-0017](0017-skill-tool-registry.md)。
