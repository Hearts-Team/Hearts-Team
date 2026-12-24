"""기억과 개인화, 데이터 정합성에 사용할 테스트 대역."""

from copy import deepcopy
from dataclasses import dataclass
from uuid import UUID, uuid4

from app.contracts import Action, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import ActionConflict, ExecutionClaim, StoredOperation


@dataclass
class _Record:
    action: Action
    owner: ExecutionClaim
    state: StoredOperation = "in_progress"


class FakeOperationStore:
    """한 이벤트 루프에서만 쓰는 대역. 조회와 선점 사이에 await가 없다."""

    def __init__(self):
        self._records: dict[UUID, _Record] = {}

    def _find(self, action: Action) -> _Record | None:
        record = self._records.get(action.operation_id)
        if record and record.action != action:
            raise ActionConflict("이미 다른 내용으로 등록된 작업입니다.")
        return record

    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation:
        if record := self._find(action):
            return deepcopy(record.state)
        owner = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        self._records[action.operation_id] = _Record(action.model_copy(deep=True), owner)
        return owner

    async def lookup(self, action: Action) -> StoredOperation | None:
        record = self._find(action)
        return deepcopy(record.state) if record else None

    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None:
        record = self._records.get(result.operation_id)
        if not record or record.owner != claim or record.state != "in_progress":
            raise ActionConflict("유효한 실행권이 없습니다.")
        record.state = result.model_copy(deep=True)

    async def record_verification(self, action: Action, verification: Verification) -> None:
        record = self._find(action)
        if not record or verification.operation_id != action.operation_id:
            raise ActionConflict("검증할 작업이 일치하지 않습니다.")
        state = record.state
        if (isinstance(state, ToolResult) and state.outcome != ToolOutcome.UNKNOWN) or (
            isinstance(state, Verification) and state.verdict == Verdict.APPLIED
        ):
            raise ActionConflict("이미 결과가 확정됐습니다.")
        record.state = verification.model_copy(deep=True)
