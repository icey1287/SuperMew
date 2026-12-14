from __future__ import annotations


def registry_with_approval_tool():
    """需要审批的自定义 HTTP 工具，测试只验证授权，不发出请求。"""
    from datetime import datetime, UTC
    from unittest.mock import Mock

    from backend.capabilities.control_contracts import ManagedHttpToolRecord
    from backend.tools.catalog import build_default_tool_registry
    from backend.tools.custom_http import register_custom_http_tools

    registry = build_default_tool_registry(freeze=False)
    profile = ManagedHttpToolRecord(
        name="export_report",
        version="1.0.0",
        description="Export a report.",
        group="reports",
        endpoint="https://reports.example.test/export",
        method="POST",
        input_schema={
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "additionalProperties": False,
        },
        requires_approval=True,
        required_roles=("admin",),
        idempotent=False,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    register_custom_http_tools(registry, (profile,), Mock())
    registry.freeze()
    return registry


async def stream_result(runtime, request):
    """Exercise the production stream and require one terminal result."""
    results = [
        event.result
        async for event in runtime.astream(request)
        if event.type == "completed"
    ]
    (result,) = results
    assert result is not None
    return result
