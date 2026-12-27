"""승인한 약속별 판정만 대조한다. 실행할 도구를 고르거나 모델 문장을 해석하지 않는다."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Fact = Literal["met", "excluded", "missing", "failed", "unknown"]


@dataclass(frozen=True, kw_only=True)
class CompletionReview:
    version: int
    met: tuple[str, ...]
    excluded: tuple[str, ...]
    missing: tuple[str, ...]
    failed: tuple[str, ...]
    unknown: tuple[str, ...]
    waiting: bool
    repair: bool
    hint: str

    @property
    def unmet(self) -> tuple[str, ...]:
        return self.missing + self.failed + self.unknown


def review_completion(
    *,
    version: int,
    facts: Mapping[str, Fact],
    can_repair: bool = False,
    waiting: bool = False,
    hint: str = "",
) -> CompletionReview:
    """미제안과 실패·미확인을 구분한다. 대기·실패·전송 불명 중에는 재요청하지 않는다."""
    if type(version) is not int or version < 1 or not facts:
        raise ValueError("대조할 근거 버전과 확인 목적이 필요합니다.")
    groups = {kind: [] for kind in ("met", "excluded", "missing", "failed", "unknown")}
    for item, fact in facts.items():
        if not item or fact not in groups:
            raise ValueError("알 수 없는 약속이나 판정입니다.")
        groups[fact].append(item)
    repair = bool(
        can_repair
        and not waiting
        and groups["missing"]
        and not groups["failed"]
        and not groups["unknown"]
        and hint.strip()
    )
    return CompletionReview(
        version=version,
        met=tuple(groups["met"]),
        excluded=tuple(groups["excluded"]),
        missing=tuple(groups["missing"]),
        failed=tuple(groups["failed"]),
        unknown=tuple(groups["unknown"]),
        waiting=waiting,
        repair=repair,
        hint=hint if repair else "",
    )
