"""消息内的引文快照。只复用相同正文，保留各阶段独立的分数、顺序和来源。"""

from collections.abc import Callable

from sqlalchemy import JSON, TypeDecorator
from sqlalchemy.engine import Dialect

from backend.schemas.rag import TRACE_CHUNK_FIELDS


def _map_texts(
    trace: dict, transform: Callable[[str], int] | Callable[[int], str]
) -> dict:
    result = trace.copy()
    for field in TRACE_CHUNK_FIELDS:
        if isinstance(trace.get(field), list):
            result[field] = [
                {**item, "text": transform(item["text"])}
                if isinstance(item, dict) and item.get("text") is not None
                else item
                for item in trace[field]
            ]
    if isinstance(trace.get("sub_traces"), list):
        result["sub_traces"] = [
            _map_texts(child, transform) for child in trace["sub_traces"]
        ]
    return result


class RagTraceJSON(TypeDecorator[dict]):
    """同一条消息内正文有重复时才提取文本表，无重复时直接存原始 JSON。"""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value: dict | None, dialect: Dialect) -> dict | None:
        if not value:
            return value
        positions: dict[str, int] = {}
        repeated = False

        def intern(text: str) -> int:
            nonlocal repeated
            if text in positions:
                repeated = True
            return positions.setdefault(text, len(positions))

        trace = _map_texts(value, intern)
        if not repeated:
            return value
        return {"texts_v1": list(positions), "trace": trace}

    def process_result_value(self, value: dict | None, dialect: Dialect) -> dict | None:
        if not value or "texts_v1" not in value:
            return value
        texts = value["texts_v1"]

        def restore(position: int) -> str:
            if not 0 <= position < len(texts):
                raise ValueError("历史引文快照中的段落引用无效")
            return texts[position]

        return _map_texts(value["trace"], restore)
