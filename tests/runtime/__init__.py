"""한 업무의 실행 흐름과 장애 복구 테스트."""

import pytest

# 공통 함수로 옮긴 검증도 실패할 때 비교한 값을 보여 준다.
pytest.register_assert_rewrite(
    f"{__name__}.api_helpers",
    f"{__name__}.crash_server",
    f"{__name__}.openai_helpers",
    f"{__name__}.run_helpers",
)
