"""Memory 원본과 판단 원장을 소유자에게 둔 채 참조만 대조하는 로컬 연결."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from .commands import Candidate, ModelPause, Rejected
from .features import _SELECT, Choice, Command, ReadResult, Result, Service, _decode, consume
from .model_wait import Adapter, Admission, Completion, Origin, Selection
from .store import one


def _command(origin: Origin, key):
    return Command(
        key=key,
        ticket=origin.ticket,
        scope=origin.scope,
        task_id=origin.task_id,
        handler=origin.handler,
        producer=origin.producer,
        input_id=origin.input_id,
        goal_version=origin.goal_version,
        request=origin.pause,
    )


def _selection(admission, result):
    return Selection(
        completion=Completion(
            admission=admission,
            status="finished",
            availability="ready",
            attempt_id=result.attempt_id,
            result_version=result.result_version,
            state_version=result.state_version,
        ),
        output_guard_id=result.output_guard_id,
        result_id=result.result_id,
        required=result.required,
        supporting=result.supporting,
    )


@dataclass(frozen=True, eq=False)
class MemoryService(Service, Adapter):
    accepts_feature = True

    # 둘 다 동기화된 원본을 읽는 등록 함수다. 네트워크나 모델 호출을 하지 않는다.
    candidates: Callable[[Command], tuple[Candidate, ...] | None]
    original: Callable[[Command, UUID], Result | None]

    def require(self, cmd):
        super().require(cmd)
        if isinstance(cmd.request, ModelPause) and self.candidates(cmd) != cmd.request.candidates:
            raise Rejected(403, "FORBIDDEN")

    def validate(self, cmd, receipt, result):
        if isinstance(cmd.request, ModelPause):
            if not isinstance(result, Choice):
                raise Rejected(403, "FORBIDDEN")
            numbers = result.required + result.supporting
            if len(set(numbers)) != len(numbers) or not set(numbers) <= {
                item.number for item in cmd.request.candidates
            }:
                raise Rejected(403, "FORBIDDEN")
        elif not isinstance(result, ReadResult):
            raise Rejected(403, "FORBIDDEN")
        if self.original(cmd, receipt) != result:
            raise Rejected(403, "FORBIDDEN")

    def validate_binding(self, admission, selection=None):
        if not admission.feature:
            raise Rejected(403, "FORBIDDEN")
        cmd = _command(admission.origin, admission.feature)
        self.require(cmd)
        if selection:
            result = self.original(cmd, admission.receipt_id)
            if not isinstance(result, Choice) or _selection(admission, result) != selection:
                raise Rejected(403, "FORBIDDEN")
            self.validate(cmd, admission.receipt_id, result)

    async def admit(self, cur, origin):
        """이미 접수한 C2·M1과 대기만 연결한다. 응답을 잃어도 여기서 다시 보내지 않는다."""
        row = await one(
            cur,
            """SELECT f.*,p.receipt_id,p.started_at
            FROM runtime.rt_feature f JOIN runtime.rt_feature_reply p USING(command_id)
            WHERE f.model_call_id=%s AND f.run_id=%s FOR UPDATE OF f""",
            (origin.pause.model_call_id, origin.ticket.run_id),
        )
        cmd = _decode(row)
        if (
            cmd != _command(origin, cmd.key)
            or row["consumed"]
            or row["cancelled"]
            or row["conflicted"]
            or not row["started_at"]
            or not row["used_at"]
        ):
            raise Rejected(409, "FEATURE_MISMATCH")
        return Admission(origin=origin, receipt_id=row["receipt_id"], feature=cmd.key)

    async def _read(self, cur, admission):
        cmd = _command(admission.origin, admission.feature)
        row = await one(cur, _SELECT, (cmd.key.command_id, cmd.ticket.run_id))
        if (
            not row
            or _decode(row) != cmd
            or row["receipt_id"] != admission.receipt_id
            or row["consumed"]
            or row["cancelled"]
            or row["conflicted"]
        ):
            raise Rejected(403, "FORBIDDEN")
        if not row["result"]:
            return None
        return _selection(admission, self.result(cmd, row))

    async def inspect(self, cur, admission):
        selected = await self._read(cur, admission)
        return selected.completion if selected else None

    async def receive(self, cur, admission):
        return await self._read(cur, admission)

    async def consume(self, cur, admission):
        await consume(cur, _command(admission.origin, admission.feature))
