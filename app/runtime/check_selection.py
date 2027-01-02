"""확인 질문의 공개 보기와 서버에만 보관하는 계정·일정 참조를 연결한다."""

import hashlib
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from pydantic import Field, PrivateAttr

from app.contracts import Clarification, ClarificationAnswer, Scope, Task, TimeWindow
from app.contracts._base import Contract
from app.contracts.booking import AccountChoice, TargetCandidate, TargetRefs
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalEvidence

if TYPE_CHECKING:
    from .checks import ApprovalCandidate, CheckLimits


def basis_digest(basis: ProposalEvidence, limits: "CheckLimits") -> str:
    # 접수 후 보류 상태만 달라져야 한다. 문제·원인·수정 버전과 서버 조회 한도도 대조한다.
    raw = basis.model_dump_json(exclude={"hold_state"}) + "\n" + limits.model_dump_json()
    return hashlib.sha256(raw.encode()).hexdigest()


class SelectionBinding(Contract, frozen=True):
    run_id: UUID
    task_id: UUID
    owner: Scope
    digest: str
    purpose: Literal["reschedule", "book"]


class EventChoice(Contract, frozen=True):
    refs: TargetRefs
    revision: str
    window: TimeWindow
    label: str

    @classmethod
    def from_target(cls, item: TargetCandidate) -> Self:
        event = item.event
        if not event or not item.refs.account_id or not item.refs.target_ref:
            raise ResourceReadError("incomplete")
        window = event.window
        return cls(
            refs=item.refs,
            revision=event.revision,
            window=window,
            label=f"{window.start:%m/%d %H:%M}~{window.end:%H:%M} {event.title}",
        )


class CheckSelection(Contract):
    """한 실행 전용. 모델은 일회성 목록의 순번만 보고, 사용자는 서버가 만든 보기를 본다."""

    # 제안 도구의 검증 결과는 그래프에서 표시용 사본을 만들 때까지만 보유한다.
    _draft: "ApprovalCandidate | None" = PrivateAttr(default=None)
    binding: SelectionBinding | None = None
    account: AccountChoice | None = None
    target: EventChoice | None = None
    choices: tuple[AccountChoice | EventChoice, ...] = ()
    question_id: UUID | None = None
    option_ids: tuple[str, ...] = ()
    # 그래프 중단과 실행 행 저장 사이에 재시작해도 같은 후보로 대기한다.
    candidate_id: UUID | None = None
    target_key: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")

    def bind(self, task: Task, run_id: UUID, basis: ProposalEvidence, limits: "CheckLimits"):
        # 원본 알림이나 제안 문구를 그래프에 복제하지 않고 실행과 허용 조회 범위를 고정한다.
        binding = SelectionBinding(
            run_id=run_id,
            task_id=task.task_id,
            owner=task.scope,
            digest=basis_digest(basis, limits),
            purpose=limits.purpose,
        )
        if self.binding != binding and self != CheckSelection():
            raise ResourceReadError("incomplete")
        self.binding = binding

    def request_for(self, task: Task, run_id: UUID) -> str:
        binding = self.binding
        if not (
            binding
            and binding.run_id == run_id
            and binding.task_id == task.task_id
            and binding.owner == task.scope
            and task.source == "proactive"
        ):
            raise ResourceReadError("not_found")
        purpose = "기존 예약 변경" if binding.purpose == "reschedule" else "신규 예약"
        return (
            f"{purpose} 가능 여부만 확인하세요. 허용된 예약 대상과 후보 시간만 조회하고 "
            "두 근거를 확인하면 가능한 방식을 제안하세요. 전화, 예약 확정, 일정 변경, "
            "실행 완료 안내는 금지합니다. " + self.instruction
        )

    @property
    def refs(self) -> list[str]:
        return [f"choice_{i}" for i in range(1, len(self.choices) + 1)]

    @property
    def instruction(self) -> str:
        if not self.choices:
            return ""
        kind = "일정" if self.account else "계정"
        refs = ", ".join(self.refs)
        return f"{kind} 후보가 여러 개입니다. ask_user의 candidate_refs에 [{refs}] 전체를 넣으세요."

    def offer(self, choices: tuple[AccountChoice | EventChoice, ...]) -> None:
        keys = {c.account_id if isinstance(c, AccountChoice) else c.refs.event_id for c in choices}
        if not 2 <= len(choices) <= 8 or len(keys) != len(choices):
            raise ResourceReadError("incomplete")
        self.choices = choices

    @property
    def labels(self) -> list[str]:
        labels = [" ".join(c.label.split())[:160] for c in self.choices]
        if any(not label.isprintable() for label in labels):
            raise ValueError("표시할 수 없는 선택지입니다.")
        return labels

    def attach(self, question: Clarification) -> None:
        self.question_id = question.question_id
        self.option_ids = tuple(item.id for item in question.preview.options)

    def matches(self, question: Clarification) -> bool:
        """표시 문구는 무결성만 검사한다. 대상 조회 키는 항상 저장한 참조를 쓴다."""
        return (
            self.question_id == question.question_id
            and self.option_ids == tuple(item.id for item in question.preview.options)
            and self.labels == [item.label for item in question.preview.options]
        )

    def restore_pending(self, pending: Self, question: Clarification) -> None:
        # 그래프가 중단된 뒤 실행 행에 질문을 기록하기 전에 재시작했을 수 있다.
        if (
            not pending.matches(question)
            or self.binding != pending.binding
            or self.account != pending.account
            or self.target != pending.target
            or (self.account is None and set(self.choices) != set(pending.choices))
            or (self.question_id is not None and self != pending)
        ):
            raise ValueError("체크포인트의 선택 근거가 실행과 다릅니다.")
        self.choices = pending.choices
        self.attach(question)

    def answered(self, answer: ClarificationAnswer) -> Self:
        if self.question_id != answer.question_id or len(self.option_ids) != len(self.choices):
            raise ValueError("질문과 선택 근거가 일치하지 않습니다.")
        result = self.model_copy(update={"question_id": None, "option_ids": (), "choices": ()})
        if not self.choices and answer.text is not None:
            return result
        if answer.option_id not in self.option_ids:
            raise ValueError("확인한 보기 중 하나를 선택하세요.")
        chosen = self.choices[self.option_ids.index(answer.option_id)]
        if isinstance(chosen, AccountChoice) and not self.account and not self.target:
            result.account = chosen
        elif isinstance(chosen, EventChoice) and self.account and not self.target:
            if chosen.refs.account_id != self.account.account_id:
                raise ValueError("선택한 계정의 일정이 아닙니다.")
            result.target = chosen
        else:
            raise ValueError("선택한 대상이 질문과 일치하지 않습니다.")
        return result
