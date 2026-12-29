"""서버가 활성화한 경로만 등록한다. 미등록 업체나 도구는 새 엔진에서 허용하지 않는다."""

from app.contracts.policy import Route

from .policy import PolicyEngine, PolicyRule

WORK_SUMMARY = Route(
    action="run.summary",
    phase="read",
    purpose="active_work",
    destination="widget",
)

policy = PolicyEngine(
    (
        PolicyRule(
            rule_id="widget.active_work",
            version=1,
            contract=1,
            route=WORK_SUMMARY,
            role="runtime.widget",
            permission="own_summary",
            authority="current",
            requires_approval=False,
            checks=frozenset(),
        ),
    )
)
