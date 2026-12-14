from typing import Any


from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from backend.agent.context import AgentRuntimeContext
from backend.skills import SkillRegistryError
from backend.tools.contracts import ToolResultV1, new_tool_failure, new_tool_success


@tool("describe_skill")
def describe_skill(name: str, runtime: ToolRuntime[Any]) -> ToolResultV1:
    """Activate one available Skill for subsequent model calls."""

    context: AgentRuntimeContext = runtime.context
    skill_session = context.skill_session
    tool_session = context.tool_session
    if skill_session is None or tool_session is None:
        raise RuntimeError("Skill and tool sessions are required")
    try:
        activated = skill_session.describe(name)
        allowed = sorted(
            activated.allowed_tools.intersection(tool_session.authorized_names)
        )
        return new_tool_success(
            data={
                "name": activated.name,
                "version": activated.version,
                "content_hash": activated.pin.content_hash,
                "activated": True,
                "allowed_tools": allowed,
            },
            observability_metadata={
                "skill_name": activated.name,
                "skill_version": activated.version,
                "activation_source": activated.source,
            },
        )
    except SkillRegistryError:
        return new_tool_failure(
            error_code="SKILL_NOT_AVAILABLE",
            retryable=False,
            data={"message": "该 Skill 不存在、不可用或本 Run 已激活其他 Skill。"},
        )


@tool("tool_search")
def tool_search(query: str, runtime: ToolRuntime[Any], limit: int = 5) -> ToolResultV1:
    """Reveal authorized deferred tools for subsequent model calls."""

    context: AgentRuntimeContext = runtime.context
    tool_session = context.tool_session
    if tool_session is None:
        raise RuntimeError("Tool session is required")
    safe_limit = max(1, min(int(limit), 8))
    descriptors = tool_session.search(query, limit=safe_limit)
    return new_tool_success(
        data={
            "revealed_tools": [item.name for item in descriptors],
            "count": len(descriptors),
            "schemas_available": True,
        },
        observability_metadata={"revealed_count": len(descriptors)},
    )
