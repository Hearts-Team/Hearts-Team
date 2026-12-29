"""같은 소유자의 실행 미리보기와 활동 기록에서 확인 가능한 업무만 읽는다."""

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from app.contracts import ApprovalStatus, Scope, TaskStatus, ToolOutcome
from app.contracts.policy import Finding, PolicyAction, PolicyContext, Versions
from app.contracts.widget import WidgetCandidate
from app.core.policy_rules import WORK_SUMMARY, policy

from .activity import ActivityHistory, ActivityKind
from .previews import OUTCOMES

if TYPE_CHECKING:
    from .runs import Run

TOOLS = {
    kind.value for kind in ActivityKind if kind not in (ActivityKind.SCHEDULE, ActivityKind.OTHER)
}


def _can_read_summary(run_id: UUID, run: "Run", scope: Scope, now: datetime) -> bool:
    # 다른 소유자의 이벤트와 미리보기에는 접근하지 않는다.
    if run.task.scope != scope:
        return False
    action = PolicyAction(
        route=WORK_SUMMARY,
        scope=run.task.scope,
        target_id=run_id,
        versions=Versions(rule=1, contract=1, source=len(run.events) + 1),
        authority="current",
    )
    if run.expired or not run.accepted or run.result is not None or run.mode == "mock":
        active = Finding(check="active", state="blocked")
    elif run.check_unavailable:
        active = Finding(check="active", state="unknown")
    else:
        active = Finding(check="active", state="verified")
    context = PolicyContext(
        now=now,
        actor=scope,
        role="runtime.widget",
        permission="own_summary",
        checked_action=action,
        findings=(
            active,
            Finding(check="source", state="verified" if run_id == run.id else "blocked"),
        ),
    )
    return policy.authorize(context, action).outcome == "ALLOW"


async def work_items(
    history: ActivityHistory, runs: dict[UUID, "Run"], scope: Scope, now: datetime
) -> list[WidgetCandidate]:
    # 종료 기록을 읽은 뒤에는 다시 실행 객체에서 종료된 업무를 재구성하지 않는다.
    finished = []
    offset = 0
    while True:
        page = await history.page(scope, limit=50, offset=offset)
        for row in page.items:
            if row.finished_at.astimezone(now.tzinfo).date() != now.date():
                continue
            actions = [a for a in row.actions if a.kind in TOOLS]
            if not actions:
                continue
            success = (
                row.status == TaskStatus.COMPLETED
                and row.last_approval not in (ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED)
                and all(a.outcome == ToolOutcome.SUCCEEDED for a in row.actions)
            )
            if success:
                state = "완료"
            elif row.status == TaskStatus.CANCELLED:
                state = "취소"
            elif row.status in (TaskStatus.FAILED, TaskStatus.PARTIAL_FAILED):
                state = "실패" if row.status == TaskStatus.FAILED else "일부 실패"
            else:
                state = "결과 미확인"
            finished.append(
                WidgetCandidate(
                    id=f"work_{row.activity_id.hex}",
                    kind="work",
                    revision="1",
                    title=actions[-1].kind.value,
                    subtitle=f"{row.finished_at.astimezone(now.tzinfo):%H:%M} · {state}",
                    body="\n".join(f"{a.kind.value} · {OUTCOMES[a.outcome]}" for a in actions),
                    completed=success,
                    focus=False,
                )
            )
        if not page.has_more or not page.items:
            break
        if page.items[-1].finished_at.astimezone(now.tzinfo).date() < now.date():
            break
        offset += len(page.items)

    active = []
    for run_id, run in runs.items():
        if not _can_read_summary(run_id, run, scope, now):
            continue
        labels = [label for label in run.previews.labels if label in TOOLS]
        if not labels and not run.waiting:
            continue
        if run.waiting:
            state = "답변 대기" if run.pending_question else "승인 대기"
        else:
            state = "진행 중"
        title = labels[-1] if labels else "맡긴 일"
        active.append(
            WidgetCandidate(
                id=f"run_{run.id.hex}",
                kind="work",
                revision=str(len(run.events) + 1),
                title=title,
                short=f"{title} · {state}",
                subtitle=state,
                body=f"{title} · {state}",
                completed=False,
            )
        )
    return active + finished
