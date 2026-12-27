"""기억과 개인화, 데이터 정합성에 사용할 테스트 대역."""

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.contracts import (
    Action,
    Memory,
    PreferenceAnswer,
    Scope,
    ToolOutcome,
    ToolResult,
    Verdict,
    Verification,
)
from app.contracts.booking import BookingReadError
from app.contracts.interfaces import ActionConflict, ExecutionClaim, StoredOperation


@dataclass
class _Record:
    action: Action
    owner: ExecutionClaim
    expires_at: datetime | None
    state: StoredOperation = "in_progress"
    result_submitted: bool = False

    @property
    def settled(self) -> bool:
        if isinstance(self.state, ToolResult):
            return self.state.outcome != ToolOutcome.UNKNOWN
        return isinstance(self.state, Verification) and self.state.verdict == Verdict.APPLIED


class FakeOperationStore:
    """한 이벤트 루프에서만 쓰는 대역. 조회와 선점 사이에 await가 없다."""

    def __init__(
        self,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        retention: timedelta | None = None,
    ):
        if retention is not None and retention <= timedelta(0):
            raise ValueError("조회 보장 기간은 양수여야 합니다.")
        self._now = now
        self.retention = retention
        self.lose_next_claim_reply = False
        self._records: dict[UUID, _Record] = {}

    def _check_retention(self, record: _Record) -> None:
        # 조회 보장 기한이 끝난 작업은 미등록으로 돌려주지 않는다.
        if record.expires_at is not None and self._now() >= record.expires_at:
            raise BookingReadError("incomplete")

    def _find(self, action: Action) -> _Record | None:
        record = self._records.get(action.operation_id)
        # dict 비교에서는 True와 1이 같지만 외부에 보내는 JSON 값은 다르다.
        if record and (
            record.action != action
            or json.dumps(record.action.arguments, sort_keys=True)
            != json.dumps(action.arguments, sort_keys=True)
        ):
            raise ActionConflict("이미 다른 내용으로 등록된 작업입니다.")
        if record:
            self._check_retention(record)
        return record

    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation:
        if record := self._find(action):
            return deepcopy(record.state)
        owner = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        expires_at = self._now() + self.retention if self.retention else None
        self._records[action.operation_id] = _Record(
            action.model_copy(deep=True), owner, expires_at
        )
        if self.lose_next_claim_reply:
            self.lose_next_claim_reply = False
            raise TimeoutError
        return owner

    async def lookup(self, action: Action) -> StoredOperation | None:
        record = self._find(action)
        return deepcopy(record.state) if record else None

    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None:
        record = self._records.get(result.operation_id)
        if not record or record.owner != claim or record.result_submitted or record.settled:
            raise ActionConflict("유효한 실행권이 없습니다.")
        self._check_retention(record)
        # 미확정 제출도 권리를 소진하지만 이미 읽은 원본 근거를 지우지 않는다.
        if result.outcome != ToolOutcome.UNKNOWN or not isinstance(record.state, Verification):
            record.state = result.model_copy(deep=True)
        record.result_submitted = True

    async def record_verification(self, action: Action, verification: Verification) -> None:
        record = self._find(action)
        if not record or verification.operation_id != action.operation_id:
            raise ActionConflict("검증할 작업이 일치하지 않습니다.")
        if record.settled:
            raise ActionConflict("이미 결과가 확정됐습니다.")
        # 시도 순서는 Runtime이 대조한다. 대역에서도 관찰의 역행과 동시각 모순은 막는다.
        checked_at = verification.checked_at.astimezone(UTC)
        if isinstance(record.state, Verification):
            previous = record.state.checked_at.astimezone(UTC)
            if (
                checked_at == previous
                and record.state == verification
                and json.dumps(record.state.evidence, sort_keys=True)
                == json.dumps(verification.evidence, sort_keys=True)
            ):
                return
            if checked_at <= previous:
                raise ActionConflict("더 오래되거나 같은 시각의 상충하는 관찰입니다.")
        record.state = verification.model_copy(deep=True)


class FakePreferenceStore:
    """한 소유자에게 발급한 질문과 선택지에 연결된 문장만 기억한다."""

    def __init__(self, scope: Scope, *, questions: dict[UUID, dict[str, str]]):
        self._scope = scope
        self._questions = deepcopy(questions)
        self.records: dict[UUID, Memory] = {}

    async def record_preference(self, scope: Scope, answer: PreferenceAnswer) -> None:
        text = self._questions.get(answer.question_id, {}).get(answer.option_id)
        if scope != self._scope or text is None:
            raise ValueError("해당 사용자에게 발급된 질문과 선택지가 필요합니다.")
        self.records[answer.question_id] = Memory(
            source="balance_game_preference", text=text, about_user=True
        )
