from __future__ import annotations

from backend.model_control import (
    ModelRole,
    ModelRuntimeSpec,
    build_model_catalog_snapshot,
)


TEST_MODEL_SNAPSHOT = build_model_catalog_snapshot(
    {
        role: ModelRuntimeSpec(
            profile_id=f"model_{index:032x}",
            profile_version=1,
            display_name=f"测试模型 · {role.value}",
            provider="openai",
            model_name=f"{role.value}-model",
            base_url="https://models.test/v1",
            timeout_seconds=15,
            supports_stream=True,
            supports_structured_output=True,
            structured_output_method="json_schema",
        )
        for index, role in enumerate(ModelRole, 1)
    }
)


class StaticModelControl:
    def runtime_snapshot(
        self,
        *,
        required_roles: frozenset[ModelRole] = frozenset(),
    ):
        missing = required_roles.difference(TEST_MODEL_SNAPSHOT.assignments)
        if missing:
            raise AssertionError(f"测试模型快照缺少角色: {sorted(missing)}")
        return TEST_MODEL_SNAPSHOT


static_model_control = StaticModelControl()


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
