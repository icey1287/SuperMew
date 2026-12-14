# ADR-0020 工具授权与审计

## 决策

[工具注册表](../../backend/tools/registry.py)根据当前用户、技能、运行配置和授权决定模型能看到的工具。执行前，[工具策略](../../backend/guardrails/policy.py)还要对这一次调用作出判断。手写一个未公开的工具名称不能绕过权限。

| 决策 | 行为 |
| --- | --- |
| `ALLOW` | 执行已绑定的工具，遵守其超时、预算和网络范围 |
| `DENY` | 拒绝调用，记录原因码和策略版本 |
| `REQUIRE_APPROVAL` | 缺少本轮预授权，工具不执行 |

身份、租户、Thread、Run、技能和描述符必须一致。未知策略、失效的授权或缺失的执行上下文均不能放行。`shell`、`code`、`process`、`network-private` 和 `high-risk` 始终拒绝。文件写入所属的 `file-write` 组需要显式许可。补充策略只能缩小基础权限。

## 预授权的生命周期

管理员在创建 Run 前确认需要批准的工具。`approved_tools` 只包含注册表里标明 `requires_approval=true` 的工具名称，最多 32 个。相同幂等键的请求会比对已保存的用户消息、授权工具、租户和渠道。运行时根据已保存的快照和当前权限重新构造 `RunToolApprovalGrant`，并在调用前再次核对。授权绑定用户、租户、Thread 和 Run。

HITL 用于补充检索条件。回答澄清问题不会新增工具权限。审批材料不进入提示词、事件或日志。

## 各工具的边界

- [只读 SQL](0018-read-only-sql-assistant.md)使用独立的数据库角色、表白名单、只读事务和行级策略。
- [网页调研](0026-run-local-source-id-and-tavily-extract.md)用本次运行的来源编号进行定向提取，模型不能提交任意目标 URL。
- [自定义 HTTPS 工具](../../backend/tools/custom_http.py)使用管理员声明的目标地址。注册表许可不免除实际请求的地址检查。

`tool_audits` 保留成功、失败和拒绝的原因、策略身份、耗时及结果规模。参数、原始 SQL、来源正文、凭据和内部异常不进入公开事件。具体检查见[工具运维手册](../runbooks/tool-authorization.md)。
