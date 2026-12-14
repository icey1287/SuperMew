# 工具授权与故障排查

先在管理员的「Skill / Tool」核对当前账号、激活的技能、允许的工具和运行配置。运行 `uv run --locked python -m backend.tools.registry_cli validate` 检查注册表。控制面初始化和自定义工具的配置见[技能与工具](skill-tool-registry.md)。

1. 工具未出现时，核对技能是否启用、角色是否允许以及服务是否已经配置。延迟披露的工具由 `tool_search` 在本次授权范围内发现。
2. 返回 `REQUIRE_APPROVAL` 时，由管理员在新建对话轮次前确认。当前轮次中途不会增加执行权限。
3. 返回 `DENY` 时，用运行 ID 检查审计记录和[策略规则](../adr/0020-tool-authorization.md)。升级后引用已退役工具的自定义技能会被停用，移除失效的声明后再启用。
4. 联网工具的来源编号只在本次运行有效。网页提取失败时先检查搜索是否成功以及工具预算，详见[网页调研](web-research.md)。

```sql
SELECT run_id, tool_name, tool_call_id, decision, reason_code,
       policy_version, success, error_code, duration_ms, result_size
FROM tool_audits
ORDER BY id DESC
LIMIT 20;
```

排查时只使用必要的审计字段，不把原始调用参数、网址、凭据、SQL 或完整的 `metadata_json` 复制到工单。
