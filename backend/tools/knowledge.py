import json
import re
from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from backend.agent.context import AgentRuntimeContext
from backend.rag.evidence import agent_evidence_character_budget, pack_evidence
from backend.rag.outcomes import needs_human_input
from backend.runs.request_context import RunRequestContext


def _render_rag_result(
    ctx: RunRequestContext,
    rag_result: dict,
) -> str:
    docs = rag_result.get("docs", [])
    rag_trace = dict(rag_result.get("rag_trace") or {})
    ctx.store_rag_trace(rag_trace)

    status = rag_trace.get("retrieval_status")
    route = rag_trace.get("route")
    outcome = rag_trace.get("retrieval_outcome")
    coverage_gap_codes = [
        str(code)
        for code in (rag_trace.get("coverage_gap_codes") or [])
        if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", str(code))
    ][:8]
    coverage_gap_questions = [
        " ".join(str(question).split())[:240]
        for question in (rag_trace.get("coverage_gap_questions") or [])
        if " ".join(str(question).split())
    ][:8]
    if status == "needs_clarification" or route == "clarify":
        prompt = rag_trace.get("hitl_prompt") or (
            "I found related knowledge, but need one more detail before answering."
        )
        return f"NEEDS_CLARIFICATION: {prompt}"

    if status == "needs_scope_selection" or route == "scope_select":
        prompt = rag_trace.get("hitl_prompt") or (
            "I found multiple related knowledge-base directions. "
            "Ask the user to choose one."
        )
        options = rag_trace.get("hitl_options") or []
        if options:
            prompt = f"{prompt}\nOptions: " + "; ".join(str(item) for item in options)
        return f"NEEDS_SCOPE_SELECTION: {prompt}"

    if status == "no_knowledge" or route == "no_knowledge":
        return (
            "NO_KNOWLEDGE: No reliable relevant documents were found "
            "in the knowledge base."
        )

    if not docs and (
        outcome == "INSUFFICIENT_EVIDENCE"
        or status == "insufficient_evidence"
        or route == "insufficient_evidence"
    ):
        return (
            "INSUFFICIENT_EVIDENCE: Retrieval completed only partially because one or "
            "more provider branches failed. Do not claim the knowledge base has no answer."
        )

    if not docs:
        return "No relevant documents found in the knowledge base."

    evidence = pack_evidence(
        docs,
        maximum_characters=agent_evidence_character_budget(),
    )
    budget_notice = ""
    if evidence.omitted_count or evidence.truncated_count:
        budget_notice = (
            "\nEVIDENCE_CONTEXT_NOTICE: Only the shown highest-ranked chunks fit the "
            "answer context. Cite only the shown numbers and preserve any gaps."
        )
    chunks = "Retrieved Chunks:\n" + evidence.text + budget_notice
    if (
        outcome == "INSUFFICIENT_EVIDENCE"
        or status in {"partial", "insufficient_evidence"}
        or route == "insufficient_evidence"
        or coverage_gap_codes
        or coverage_gap_questions
    ):
        gap_line = (
            "\nCOVERAGE_GAPS: " + ", ".join(coverage_gap_codes)
            if coverage_gap_codes
            else ""
        )
        question_line = (
            "\nCOVERAGE_GAP_QUESTIONS: "
            + json.dumps(coverage_gap_questions, ensure_ascii=False)
            if coverage_gap_questions
            else ""
        )
        return (
            "PARTIAL_EVIDENCE: The chunks below cover only part of the question. "
            "Answer only supported parts and explicitly disclose the missing coverage."
            f"{gap_line}{question_line}\n{chunks}"
        )
    return chunks


@tool("search_knowledge_base")
def search_knowledge_base(query: str, runtime: ToolRuntime[Any]) -> str:
    """Search the current document versions and return cited evidence."""
    from backend.rag.pipeline import run_rag_graph

    context: AgentRuntimeContext = runtime.context
    ctx = context.request_context
    result = run_rag_graph(query, ctx)
    if needs_human_input(result):
        # 调用方先提交进度和工具审计，再用持有的 worker 与 fencing token 落盘暂停。
        ctx.store_pending_clarification(result)
    return _render_rag_result(ctx, result)
