"""기존 공개 카탈로그의 오프라인 벡터만 읽는다. 사용자 질의 송신 경로는 열지 않는다."""

from app.contracts.tool_embedding import DIMENSIONS as DIMENSIONS
from app.contracts.tool_embedding import catalog_vector


def validate(vector: list[float]) -> tuple[float, ...]:
    if not isinstance(vector, list) or not catalog_vector(vector):
        raise ValueError("정규화된 Titan 512차원 벡터가 필요합니다.")
    return tuple(vector)
