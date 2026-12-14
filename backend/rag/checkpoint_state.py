"""HITL 快照只在恢复所需的时间内独立保留检索正文。"""

from collections.abc import Iterator
from copy import deepcopy

from sqlalchemy.orm import Session

from backend.core.errors import AppError, ErrorCode
from backend.db.models import Message, Run, RunCheckpoint
from backend.schemas.rag import TRACE_CHUNK_FIELDS


_RAG_TRACE_BULK_FIELDS = {*TRACE_CHUNK_FIELDS, "sub_traces"}


def compact_hitl_state(state: dict) -> dict:
    compact = dict(state)
    for key in ("docs", "sub_results"):
        compact.pop(key, None)
    trace = state.get("rag_trace")
    if isinstance(trace, dict):
        compact["rag_trace"] = {
            key: value
            for key, value in trace.items()
            if key not in _RAG_TRACE_BULK_FIELDS
        }
    return compact


def compact_resume_result(state: dict) -> dict:
    """只合并完全相同的列表。澄清后若发生改写，两次召回必须可以分别查看。"""
    compact = compact_hitl_state(state)
    docs = state["docs"]
    compact["docs"] = docs
    shared = []
    trace = state["rag_trace"]
    for field in TRACE_CHUNK_FIELDS:
        if field not in trace:
            continue
        if trace[field] == docs:
            shared.append(field)
        else:
            compact["rag_trace"][field] = trace[field]
    compact["shared_chunk_fields"] = shared
    return compact


def restore_resume_result(state: dict) -> dict:
    result = dict(state)
    trace = dict(result["rag_trace"])
    for field in result.pop("shared_chunk_fields"):
        trace[field] = result["docs"]
    result["rag_trace"] = trace
    return result


def _evidence_pairs(
    state: dict, trace: dict
) -> Iterator[tuple[list[dict], list[dict]]]:
    """按检索阶段配对断点和最终消息中的引文，保持各自的排名。"""
    yield state["docs"], trace.get("retrieved_chunks", [])
    for field in TRACE_CHUNK_FIELDS:
        if field in state["rag_trace"]:
            yield state["rag_trace"][field], trace.get(field, [])


def link_final_evidence(db: Session, message: Message) -> None:
    """回答提交时才复用完全相同的正文。其他轮次和不同的证据保留原始快照。"""
    trace = message.rag_trace or {}
    chunks = trace.get("retrieved_chunks")
    if not trace.get("hitl_resumed") or not chunks:
        return
    checkpoint = (
        db.query(RunCheckpoint)
        .filter(
            RunCheckpoint.run_id == message.run_id,
            RunCheckpoint.consumed_at.is_not(None),
        )
        .order_by(RunCheckpoint.id.desc())
        .with_for_update()
        .first()
    )
    if not checkpoint or not checkpoint.state_json.get("docs"):
        return
    state = checkpoint.state_json
    linked = deepcopy(state)
    for docs, published in _evidence_pairs(linked, trace):
        if len(docs) != len(published):
            return
        for doc, chunk in zip(docs, published, strict=True):
            if not doc.get("text") or any(
                doc[k] != chunk.get(k)
                for k in ("document_version_id", "chunk_id", "text")
            ):
                return
            del doc["text"]
    linked["evidence_message_id"] = message.id
    checkpoint.state_json = linked


def read_resume_state(db: Session, run: Run, checkpoint: RunCheckpoint) -> dict:
    state = deepcopy(checkpoint.state_json)
    message_id = state.pop("evidence_message_id", None)
    if message_id is None:
        return state
    trace = (
        db.query(Message.rag_trace)
        .filter(
            Message.id == message_id,
            Message.id == run.assistant_message_id,
            Message.run_id == run.id,
            Message.thread_ref_id == run.thread_ref_id,
        )
        .scalar()
    )
    for docs, published in _evidence_pairs(state, trace or {}):
        if len(docs) != len(published):
            raise AppError(
                ErrorCode.RUN_STATE_CONFLICT, "HITL 引文快照缺失", status_code=409
            )
        for doc, chunk in zip(docs, published, strict=True):
            if (
                doc["chunk_id"] != chunk["chunk_id"]
                or doc["document_version_id"] != chunk["document_version_id"]
                or not chunk.get("text")
            ):
                raise AppError(
                    ErrorCode.RUN_STATE_CONFLICT, "HITL 引文版本不一致", status_code=409
                )
            doc["text"] = chunk["text"]
    return state
