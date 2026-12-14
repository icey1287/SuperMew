from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


TRACE_CHUNK_FIELDS = (
    "retrieved_chunks",
    "initial_retrieved_chunks",
    "rewrite_retrieved_chunks",
    "hitl_targeted_retrieved_chunks",
)


class StrictSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RetrievedChunk(StrictSchema):
    filename: str = Field(min_length=1)
    file_type: Optional[str] = None
    page_number: Optional[str | int] = None
    text: Optional[str] = None
    score: Optional[float] = None
    rrf_rank: Optional[int] = None
    rerank_score: Optional[float] = None
    chunk_id: str = Field(min_length=1)
    parent_chunk_id: Optional[str] = None
    root_chunk_id: Optional[str] = None
    chunk_level: Optional[int] = None
    chunk_idx: Optional[int] = None
    document_id: str = Field(min_length=1)
    document_version_id: str = Field(min_length=1)
    section_id: str = Field(min_length=1)
    index_version: str = Field(min_length=1)
    content_hash: str = Field(
        pattern=r"^[0-9a-fA-F]{64}$",
    )
    merged_from_children: Optional[bool] = None
    merged_child_count: Optional[int] = Field(default=None, ge=0)


class RetrievalTargetTrace(StrictSchema):
    collection_name: str = Field(
        min_length=1,
        max_length=160,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,159}$",
    )
    required: bool
    mode: Literal["hybrid", "dense_fallback", "missing_optional"]
    hit_count: int = Field(ge=0)


class RagSubTrace(StrictSchema):
    tool_used: Optional[bool] = None
    tool_name: Optional[str] = None
    query: Optional[str] = None
    rewrite_method: Optional[Literal["step_back", "hyde"]] = None
    rewritten_query: Optional[str] = None
    step_back_question: Optional[str] = None
    hyde_document: Optional[str] = None
    retrieval_stage: Optional[str] = None
    route: Optional[str] = None
    retrieval_status: Optional[str] = None
    retrieval_outcome: Optional[
        Literal["ANSWERABLE", "NO_KNOWLEDGE", "INSUFFICIENT_EVIDENCE"]
    ] = None
    evidence_relevance: Optional[str] = None
    evidence_answerability: Optional[str] = None
    evidence_ambiguity: Optional[str] = None
    evidence_confidence: Optional[float] = None
    evidence_reason: Optional[str] = None
    grader_evidence_characters: Optional[int] = Field(default=None, ge=0)
    grader_evidence_omitted_count: Optional[int] = Field(default=None, ge=0)
    grader_evidence_truncated_count: Optional[int] = Field(default=None, ge=0)
    missing_slots: Optional[List[str]] = None
    hitl_prompt: Optional[str] = None
    hitl_options: Optional[List[str]] = None
    hitl_resumed: Optional[bool] = None
    hitl_answer: Optional[str] = None
    hitl_resume_strategy: Optional[str] = None
    hitl_resume_from_status: Optional[str] = None
    hitl_resume_from_route: Optional[str] = None
    hitl_targeted_retrieved_chunks: Optional[List[RetrievedChunk]] = None
    rerank_enabled: Optional[bool] = None
    rerank_applied: Optional[bool] = None
    rerank_model: Optional[str] = None
    rerank_error_code: Optional[str] = None
    rerank_retryable: Optional[bool] = None
    rerank_attempts: Optional[int] = None
    rerank_fallback_applied: Optional[bool] = None
    rerank_timeout_seconds: Optional[float] = None
    rerank_min_score: Optional[float] = None
    rerank_threshold_applied: Optional[bool] = None
    rerank_skip_reason: Optional[str] = None
    rerank_candidate_count: Optional[int] = None
    rerank_candidate_limit: Optional[int] = None
    rerank_candidate_limit_applied: Optional[bool] = None
    rerank_payload_characters: Optional[int] = None
    rerank_document_character_limit: Optional[int] = None
    rerank_total_character_limit: Optional[int] = None
    rerank_truncated_document_count: Optional[int] = None
    post_rerank_count: Optional[int] = None
    post_threshold_count: Optional[int] = None
    retrieval_empty: Optional[bool] = None
    retrieval_degraded_code: Optional[str] = None
    provider_error_code: Optional[str] = None
    provider_error_stage: Optional[str] = None
    coverage_gap_codes: Optional[List[str]] = None
    coverage_gap_questions: Optional[List[str]] = None
    retrieval_mode: Optional[str] = None
    retrieval_pipeline: Optional[str] = None
    candidate_k: Optional[int] = None
    candidate_k_source: Optional[str] = None
    candidate_k_config_error: Optional[str] = None
    retrieval_candidate_multiplier: Optional[int] = None
    retrieval_top_k: Optional[int] = None
    recall_count: Optional[int] = None
    deduplicated_recall_count: Optional[int] = None
    retrieval_index_id: Optional[str] = Field(
        default=None, min_length=1, max_length=128
    )
    retrieval_target_count: Optional[int] = Field(default=None, ge=0)
    retrieval_required_target_count: Optional[int] = Field(default=None, ge=0)
    retrieval_optional_target_count: Optional[int] = Field(default=None, ge=0)
    retrieval_optional_missing_count: Optional[int] = Field(default=None, ge=0)
    retrieval_target_results: Optional[List[RetrievalTargetTrace]] = None
    post_merge_candidate_count: Optional[int] = None
    candidate_count: Optional[int] = None
    leaf_retrieve_level: Optional[int] = None
    auto_merge_enabled: Optional[bool] = None
    auto_merge_applied: Optional[bool] = None
    auto_merge_threshold: Optional[int] = None
    auto_merge_replaced_chunks: Optional[int] = None
    auto_merge_steps: Optional[int] = None
    retrieved_chunks: Optional[List[RetrievedChunk]] = None
    initial_retrieved_chunks: Optional[List[RetrievedChunk]] = None
    rewrite_retrieved_chunks: Optional[List[RetrievedChunk]] = None
    # 复杂度路由新增字段
    complexity: Optional[str] = None
    complexity_reason: Optional[str] = None
    sub_questions: Optional[List[str]] = None
    sub_agent_count: Optional[int] = None
    synthesis_merged_count: Optional[int] = None


class RagTrace(RagSubTrace):
    sub_traces: Optional[List[RagSubTrace]] = None


def normalize_rag_sub_trace(trace: dict | None) -> Optional[dict]:
    if not trace:
        return None
    return RagSubTrace.model_validate(trace, extra="ignore").model_dump(
        exclude_none=True
    )


def normalize_rag_trace(trace: dict | None) -> Optional[dict]:
    """只保留公开字段，引用的格式和文档版本由同一份契约校验。"""
    if not trace:
        return None
    return RagTrace.model_validate(trace, extra="ignore").model_dump(exclude_none=True)
