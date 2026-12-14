"""发布前以同一规则核对 PostgreSQL 父块和 Milvus 叶子。"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass


def expected_chunk_set(chunk_ids: Iterable[str]) -> set[str]:
    expected = set()
    for key in chunk_ids:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("expected_chunk_ids must contain non-empty strings")
        if key in expected:
            raise ValueError("expected_chunk_ids must be unique")
        expected.add(key)
    return expected


@dataclass(frozen=True)
class IndexVersionVerification:
    expected_count: int
    actual_count: int
    missing_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    duplicate_ids: tuple[str, ...]
    metadata_mismatch_ids: tuple[str, ...]

    @property
    def exact(self) -> bool:
        return (
            self.expected_count == self.actual_count
            and not self.missing_ids
            and not self.unexpected_ids
            and not self.duplicate_ids
            and not self.metadata_mismatch_ids
        )

    @classmethod
    def compare(
        cls,
        expected: set[str],
        actual: Iterable[str],
        metadata_mismatches: Iterable[str] = (),
    ) -> "IndexVersionVerification":
        counts = Counter(actual)
        return cls(
            expected_count=len(expected),
            actual_count=counts.total(),
            missing_ids=tuple(sorted(expected - counts.keys())),
            unexpected_ids=tuple(sorted(counts.keys() - expected)),
            duplicate_ids=tuple(sorted(key for key, n in counts.items() if n > 1)),
            metadata_mismatch_ids=tuple(sorted(metadata_mismatches)),
        )
