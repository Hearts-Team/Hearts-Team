"""푸시가 접수되지 않은 이유. 전송처의 응답 원문은 담지 않는다."""


class SendFailed(Exception):
    """전송처가 접수하지 않았다. code에는 known을 거쳤거나 서버가 정한 값만 넣는다."""

    outcome = "retry"

    def __init__(self, status: int | None = None, code: str = "other"):
        super().__init__(status, code)
        self.status, self.code = status, code


class InvalidDevice(SendFailed):
    """현재 토큰이 해당 앱과 전송 환경에서 유효하지 않다."""

    outcome = "invalid"


def known(value: object, codes: frozenset[str]) -> str:
    """문서에 있는 오류 코드만 통과시킨다. 응답에 섞인 토큰이나 문구가 로그로 가지 않게 한다."""
    return value if isinstance(value, str) and value in codes else "other"
