# ADR-0011：Agent Runtime 与中间件顺序

- 状态：已接受
- 日期：2026-07-14

## 背景

Agent 构造、动态上下文、工具策略、预算、记忆、HITL、流式输出和消息持久化具有严格顺序。若这些知识散落在 HTTP handler 与调用者中，Runtime Interface 会与 Implementation 同样复杂，缺少 Locality。

Run、Event、Checkpoint 是持久化事实来源，由执行器协调事件、断点、工具授权和审计。

## 决策

建立两个相邻 seam：

1. `AgentRuntimeFactory.create()` 是 Agent 构造 Interface。它负责模型选择、工具装配、稳定基础提示词、预算和固定中间件链。
2. `RunAgentExecutor.spawn_once()` 是持久化 Run 执行 Interface。它负责领取 Run、加载执行快照、续租、驱动 Runtime、追加 Event、响应取消并原子终结消息与 Run。

公开执行 Interface 固定为持久化 Run/Event 路径：

- `POST /v1/threads/{thread_id}/runs` 创建或幂等复用 Run；
- `GET /v1/runs/{run_id}/stream` 通过 Event v1 与 `Last-Event-ID` 重放；
- `POST /v1/runs/{run_id}/resume` 恢复同一 checkpoint；
- `POST /v1/runs/{run_id}/cancel` 请求取消同一 Run。

固定中间件顺序如下：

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

`AgentRuntime.astream` 消费 [LangGraph v2 流](https://docs.langchain.com/oss/python/langgraph/streaming)，启用 `subgraphs=True`。LangGraph 的[迁移指南](https://docs.langchain.com/oss/python/migrate/event-streaming)已将 `astream_events(version="v3")` 标为弃用。

| 图事件 | 执行器处理方式 |
| --- | --- |
| `custom` | 中间件写入工具轨迹。检索节点用 `Runtime.stream_writer` 发送进度与降级告警，`Send` 分支保留子问题和分组。执行器按接收顺序持久化公开事件和私有审计。 |
| `messages` | 只显示外层 `model` 节点的正文增量。网页研究等引用渲染完成再显示。子图消息与工具参数保持内部可见。 |
| `values` | 从外层最终状态取得回答。内层检索状态不覆盖它。 |

HITL 续跑先由执行器消费检索图的 `custom` 和 `values`，再把证据交给禁用工具的回答模型。正常结束、取消或写入失败时都关闭图流。待写入的正文批次在终态事务前排空。客户端仍从 [PostgreSQL 事件日志](0027-storage-and-replay.md)按序恢复，Redis 负责唤醒读者。

## 明确指定知识库的首轮请求

内置 `/knowledge-base` 已指定首步检索。请求激活后，工厂核对 Skill 版本与内容哈希。只有使用默认定义、工具可用、没有历史或长期备注，且原问题能在预算内同时作为提问与工具参数时，`RequestContextMiddleware` 才直接返回标准的 LangChain 工具调用消息。管理员修改过的 Skill、续问和自动模式保留原有选工具流程。

首轮调用消息照常计入 LangChain 的轮次与工具额度，工具执行经过相同的权限、取消、追踪和断点流程。`model.completed` 只记录真实模型调用。证据返回后仍需由回答模型生成最终回复。

## 上下文预算

每次只向 LangChain 的 `count_tokens_approximately` 提交一次固定提示、工具描述和每轮历史。按保守的中英文混合估算逐轮相加。先保留本轮，再从近到远放入完整对话。遇到过长的一轮可以跳过它，继续保留更早的短轮次。当前问题连同工具输出仍过长时才压缩可裁剪正文。

直接使用 [`trim_messages`](https://reference.langchain.com/python/langchain-core/messages/utils/trim_messages) 的 `last` 策略只保留连续后缀。在“短轮、超长轮、当前问题”的样例中，原生策略只剩当前问题。当前轮含超长工具结果时要求从用户消息开始还可能返回空列表。[ContextEditingMiddleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in) 可以清除旧工具结果。这里需要将调用和结果配对处理，优先保留仍含证据的整组网页来源。动态记忆与已激活技能也有不同的裁剪规则。因此保留这些选择规则，通过 `ModelRequest.override` 只改变本次输入。整个过程不请求摘要模型。

## 不变量

- 基础 System Prompt 保持稳定；日期、用户、Thread、Run 和长期记忆通过独立动态消息注入。
- 动态记忆是“不可信数据”，不能成为系统指令；预算紧张时先裁记忆和 Skill
  summary catalog，并保持 XML 包装完整。
- active Skill instructions 是不可分割的可信块，必须完整计入输入硬预算；若连同
  必需请求上下文都无法容纳，模型调用前 fail-closed，禁止通用字符截断。
- 上下文按 token 预算裁剪，并保持 AI tool call 与对应 `ToolMessage` 成组。
- 工具权限先过滤暴露给模型的 schema，执行前再次 fail-closed 检查。
- deadline、模型调用、工具调用和循环预算都必须能稳定终止执行。
- 模型预算的最后一轮只用于回答；工具调用额度耗尽时，下一轮也只用于回答。
  ToolPolicy 在计算预算前移除工具描述，通过 `model_settings` 显式传递 `tool_choice="none"`。
  DynamicContext 补充基于现有结果总结和披露证据缺口的指令。两者共用 LangChain 的调用计数。
- 无工具 schema 时，LangChain 的普通模型绑定不转发 `ModelRequest.tool_choice`；因此必须
  在最终 HTTP 请求验证 `tool_choice="none"`，不能只用假模型或工具可见性断言证明收尾生效。
- 最后一轮模型若仍返回工具调用，ToolPolicy 在执行前以模型预算错误拒绝；不执行该工具，
  不追加额外模型调用。既有模型硬上限、deadline、取消和权威终态事务保持不变。
- 外层 Agent 只有 `astream` 一个执行入口，从图的最终状态读取助手正文。增量只用于显示和回放。缺少最终回答或仅有空白时，Run 以 `MODEL_UNAVAILABLE` 失败。已持久化的 HITL 暂停可以没有正文，继续等待用户补充。
- `message.completed` 与 Run terminal Event 只能由持久化事务产生，不能由 SSE producer 单独发布。
- `RunAgentExecutor` 必须使用数据库 owner、lease 和 fencing token；delta、progress 和 trace 也必须携带 owner/fence，terminal 后拒绝旧 writer。
- `waiting_input` 只有在 checkpoint、Run 状态和 `hitl.required` 已同事务落盘后才成立。
- HITL 通过 `HitlCheckpointRepository` 恢复同一个 Run，直接针对用户补充检索。检索图在澄清时返回问题和选项，断点只由 Run 持久化。首次提问和续跑共用一张图。续跑从检索开始，跳过问题规划。图的 `Runtime.context` 提供本轮模型、租户、检索快照、截止时间和取消信号，`Send` 的并行分支共用这些信息。持久化状态不包含运行时对象。
- shutdown、用户取消和 ownership 丢失是三种不同终止原因；部署关闭不得记录成用户取消。
- 进程启动和周期 dispatcher 必须回收过期 owner，并唤醒持久化的 pending Run 与已接受的 checkpoint resume。
- Runtime 执行受进程级并发上限约束；配置的 worker 前缀必须附加 host、pid 和 boot UUID，不能作为跨实例身份本身。
- Skill 激活在进入 graph 前或 control tool round 中完成；动态上下文、上下文预算与 ToolPolicy 必须读取当前执行中的同一个 Skill session 与授权 Tool 集合。
- Runtime Context 的工具权限必须是显式集合；缺失策略时 fail-closed，不得以 `None` 表示全部放行。
- 所有公开工具执行必须从 durable Run 进入同一套工具授权和审计流程。

## 结果

调用者只需跨越一个小的执行 Interface，即可获得模型选择、上下文、工具策略、预算、追踪、取消、事件和原子终结的 Leverage。相关变更集中在 Runtime 与 Executor 两个 Module，提高 Locality，并为 Provider、Tool Registry、Skill、Guardrail 和 Worker Adapter 保留稳定 seam。

代价是中间件顺序成为兼容性约束；新增中间件不能仅在列表中随意插入，必须验证它对上下文、工具执行和终态语义的影响。Skill/Tool Registry 的详细不变量见 ADR-0017。
