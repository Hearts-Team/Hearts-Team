"""같은 근거는 한 번만 고르고, 필요한 근거를 보존한 뒤 보조 자료에 토큰을 배분한다."""

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC

from app.contracts import Context, Memory, Scope

# 모델별 어휘를 내려받지 않는다. 비용 예약과 마찬가지로 UTF-8 한 바이트를 한 토큰으로 잡는다.
# 답변 모델에 보내는 세 필드뿐 아니라 만료 시각과 Scope까지 포함한 Context의 상한이다.
# 짧은 발언 두 페이지도 출처와 발언 날짜를 붙이면 75 KiB를 넘는다.
CONTEXT_MAX_TOKENS = 96 * 1024


def distinct_positions(
    records: Sequence[Memory], positions: Sequence[int], keep_own: bool
) -> list[int]:
    """같은 출처의 완전히 같은 기록만 합친다. 본인 자동 포함분은 중복도 원본 그대로 둔다."""
    seen = set()
    unique = []
    for i in positions:
        m = records[i]
        if not (keep_own and m.about_user):
            # 서머타임이 끝나는 날 같은 현지 시각이 두 번 올 수 있다.
            expires = m.expires_at.astimezone(UTC) if m.expires_at is not None else None
            key = (m.source, m.text, m.about_user, expires)
            if key in seen:
                continue
            seen.add(key)
        unique.append(i)
    return unique


def _cost(memory: Memory) -> int:
    return len(memory.model_dump_json().encode())


def ensure_fits(scope: Scope, memories: Iterable[Memory]) -> int:
    """필수 근거는 하나도 자르지 않는다. 모두 들어갈 때만 잔여 토큰을 반환한다."""
    remaining = CONTEXT_MAX_TOKENS - len(Context(scope=scope).model_dump_json().encode())
    for index, memory in enumerate(memories):
        remaining -= _cost(memory) + int(index > 0)  # JSON 배열의 쉼표
        if remaining < 0:
            raise RuntimeError("필수 기억이 Context 한도를 초과했습니다.")
    return remaining


def _family(memory: Memory) -> str:
    # 같은 종류의 자료마다 원본 식별자가 다르더라도 독립된 출처처럼 순번을 차지하지 않는다.
    return memory.source.partition(":")[0].casefold()


def allocate(
    scope: Scope,
    records: Sequence[Memory],
    positions: Sequence[int],
    keep_own: bool,
    required_ids: list[int],
    supporting_ids: list[int],
) -> list[int]:
    """필수 판정을 우선하고, 보조 자료는 출처별로 한 건씩 중요도 순으로 배분한다."""
    required = set(required_ids)
    kept = {i for i in positions if i + 1 in required or (keep_own and records[i].about_user)}
    remaining = ensure_fits(scope, (records[i] for i in kept))
    if remaining and supporting_ids:
        eligible = set(positions) - kept
        counts = Counter(_family(records[i]) for i in kept)
        ranked = []
        for rank, number in enumerate(supporting_ids):
            i = number - 1
            if i not in eligible:
                continue
            eligible.remove(i)
            family = _family(records[i])
            ranked.append((counts[family], rank, i))
            counts[family] += 1
        ranked.sort()
        for _, _, i in ranked:
            cost = _cost(records[i]) + int(bool(kept))
            if cost <= remaining:
                kept.add(i)
                remaining -= cost
                if not remaining:
                    break
    # 시간 순서를 바꾸면 예외나 정정을 반대로 해석할 수 있다.
    return [i for i in positions if i in kept]
