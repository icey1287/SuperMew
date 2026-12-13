"""HITL 快照只在恢复所需的时间内独立保留检索正文。"""

import json

from sqlalchemy.orm import Session

from backend.core.errors import AppError, ErrorCode
from backend.db.models import Message, Run, RunCheckpoint
from backend.schemas.rag import TRACE_CHUNK_FIELDS


_RAG_TRACE_BULK_FIELDS = {*TRACE_CHUNK_FIELDS, "sub_traces"}


def jsonable(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def compact_hitl_state(state: dict) -> dict:
    compact = dict(state)
    for key in ("docs", "context", "sub_results"):
        compact.pop(key, None)
    trace = state.get("rag_trace")
    if isinstance(trace, dict):
        compact["rag_trace"] = {
            key: value
            for key, value in trace.items()
            if key not in _RAG_TRACE_BULK_FIELDS
        }
    return jsonable(compact)


def compact_resume_result(state: dict) -> dict:
    compact = compact_hitl_state(state)
    compact["docs"] = jsonable(state.get("docs") or [])
    return compact


def restore_resume_result(state: dict) -> dict:
    restored = dict(state)
    docs = list(restored.get("docs") or [])
    if docs:
        trace = dict(restored.get("rag_trace") or {})
        trace.setdefault("retrieved_chunks", docs)
        if trace.get("hitl_resumed"):
            trace.setdefault("hitl_targeted_retrieved_chunks", docs)
        restored["rag_trace"] = trace
    return restored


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
    if not checkpoint or checkpoint.next_nodes_json:
        return
    state = checkpoint.state_json
    docs = state.get("docs") or []
    if len(docs) != len(chunks):
        return
    for doc, chunk in zip(docs, chunks, strict=True):
        if not doc.get("text") or any(
            doc.get(k) != chunk.get(k)
            for k in ("document_version_id", "chunk_id", "text")
        ):
            return
    checkpoint.state_json = {
        **state,
        "evidence_message_id": message.id,
        "docs": [{key: v for key, v in doc.items() if key != "text"} for doc in docs],
    }


def read_resume_state(db: Session, run: Run, checkpoint: RunCheckpoint) -> dict:
    state = jsonable(checkpoint.state_json)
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
    chunks = (trace or {}).get("retrieved_chunks") or []
    docs = state["docs"]
    if len(chunks) != len(docs):
        raise AppError(
            ErrorCode.RUN_STATE_CONFLICT, "HITL 引文快照缺失", status_code=409
        )
    for doc, chunk in zip(docs, chunks, strict=True):
        if (
            doc["chunk_id"] != chunk["chunk_id"]
            or doc["document_version_id"] != chunk["document_version_id"]
        ):
            raise AppError(
                ErrorCode.RUN_STATE_CONFLICT, "HITL 引文版本不一致", status_code=409
            )
        doc["text"] = chunk["text"]
    return state
