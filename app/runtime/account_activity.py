"""관리자 계정 화면용 상태 요약. 본인용 활동과 대화·화면·도구 인자는 조회하지 않는다."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict

from fastapi import Request
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from app.contracts import Scope, TaskStatus

from .activity import ActivityKind
from .run_records import CONSENT_KEY

if TYPE_CHECKING:
    from .runs import Run


class _Task(TypedDict):
    channel: str
    status: str
    action: str
    at: datetime | None


class _Snapshot(TypedDict):
    current: list[_Task]
    recent: list[_Task]
    history_available: bool


def _progress(run: "Run") -> tuple[str, str]:
    # 승인·질문 대기와 외부 결과 대기는 실행 자리를 반환한다. active만으로 판정하지 않는다.
    if run.waiting:
        if run.pending_question:
            return "waiting_answer", "추가 질문"
        if run.approval and run.approval.action.tool_name == "make_phone_call":
            return "waiting_approval", "전화 발신"
        return "waiting_approval", "승인 요청"
    if run._waiting_result:
        if run.approval and run.approval.action.tool_name == "make_phone_call":
            return "running", "전화 발신"
        return "running", "결과 확인"
    if run.check and run.check.execution:
        return "running", "제안 확인"
    if run._queued_wait or not run.active:
        return "queued", "요청 처리"
    if run.mobile:
        return "running", "기기 작업"
    if run.check:
        return "running", "제안 확인"
    progress = run.previews.progress(status=TaskStatus.RUNNING, active=True, resuming=False)
    if progress.stage == "tool" and progress.fields:
        label = progress.fields[-1].value
        if label in {"주변 장소 찾기", "지도에 보여 주기", "현재 위치 보여 주기"}:
            return "running", "지도 조회"
        try:
            return "running", ActivityKind(label).value
        except ValueError:
            return "running", "도구"
    return "running", "답변 생성" if progress.stage == "model" else "요청 처리"


# 개선용 기록은 account_id 없이 사용자와 비서 쌍으로 동의를 관리한다.
# 분류 전용 호출·첨부 거절은 별도 ID를 쓰므로 실제 실행의 요청과 종료가 모두 있어야 한다.
# 기록별 검토 메모는 시각과 업무 종류에 영향을 주지 않는다.
_RECENT = """
WITH wanted(user_id, assistant_id, channel) AS (
    VALUES (%s::uuid, %s::uuid, 'app'), (%s::uuid, %s::uuid, 'web')
), agreed AS (
    SELECT w.*, greatest((c.value->>'decided_at')::timestamptz,
                         now() - interval '30 days') AS since
      FROM wanted w JOIN runtime.store c
        ON c.prefix='record_consent.' || w.user_id || '.' || w.assistant_id
     WHERE c.key=%s AND c.value->'agreed'='true'::jsonb AND c.value->>'decided_at' IS NOT NULL
       AND (c.expires_at IS NULL OR c.expires_at > now())
       FOR SHARE OF c
), ended AS (
    SELECT DISTINCT ON (e.run_id)
           e.run_id, e.user_id, e.assistant_id, w.channel, e.at, e.record_id,
           q.record_id AS anchor, e.data->>'status' AS status,
           q.data->>'source'='proposal' AS proposal, q.data->>'feature'='mobile' AS mobile
      FROM agreed w JOIN runtime.run_records e USING (user_id,assistant_id)
      JOIN runtime.run_records q USING (user_id,assistant_id,run_id)
     WHERE e.kind='end' AND e.at > w.since AND q.kind='request' AND q.at >= w.since
       AND q.record_id < e.record_id AND q.data->>'source' IN ('user','proposal')
       AND e.data->>'status' IN ('completed','partial_failed','failed','cancelled')
     ORDER BY e.run_id, e.record_id DESC, q.record_id
), recent AS (
    SELECT * FROM ended ORDER BY at DESC, record_id DESC LIMIT 5
), audit AS (
    INSERT INTO runtime.run_record_access(record_id,actor,operation)
    SELECT anchor, %s, 'dashboard' FROM recent
)
SELECT channel, status, at,
       CASE WHEN mobile THEN '기기 작업' WHEN proposal THEN '제안 확인'
            WHEN tool.name='web_search' THEN '웹 검색'
            WHEN tool.name='browser_use' THEN '브라우저 탐색'
            WHEN tool.name='make_phone_call' THEN '전화 발신'
            WHEN tool.name='get_schedule' THEN '일정 조회'
            WHEN tool.name IN ('find_nearby_places','show_current_location','show_on_map')
              THEN '지도 조회'
            WHEN starts_with(tool.name,'kr_') THEN '공공데이터 조회'
            WHEN tool.name IS NOT NULL THEN '도구' ELSE '요청 처리' END AS action
  FROM recent r LEFT JOIN LATERAL (
      SELECT data->>'name' AS name FROM runtime.run_records t
       WHERE t.run_id=r.run_id AND t.user_id=r.user_id AND t.assistant_id=r.assistant_id
         AND t.kind='tool' AND t.record_id BETWEEN r.anchor AND r.record_id
       ORDER BY t.record_id DESC LIMIT 1
  ) tool ON true
 ORDER BY at DESC, record_id DESC
"""


async def account_activity(
    request: Request,
    scopes: dict[str, tuple[Scope, Scope]],
    *,
    history_owner: str | None = None,
) -> dict[str, _Snapshot]:
    """대시보드 권한을 확인한 라우터에서 호출한다. 선택한 한 계정만 종료 기록을 조회한다."""
    storage = request.state.storage
    result = {
        owner: _Snapshot(current=[], recent=[], history_available=storage.records is not None)
        for owner in scopes
    }
    if history_owner in scopes and storage.records is not None:
        app, web = scopes[history_owner]
        params = (
            app.user_id,
            app.assistant_id,
            web.user_id,
            web.assistant_id,
            CONSENT_KEY,
            str(request.state.scope.user_id),
        )
        try:
            async with storage.store.conn.connection() as conn:
                rows = await conn.execute(_RECENT, params)
                result[history_owner]["recent"] = [
                    _Task(
                        channel=row["channel"],
                        status=row["status"],
                        action=row["action"],
                        at=row["at"].astimezone(UTC),
                    )
                    for row in await rows.fetchall()
                ]
        except (DatabaseError, PoolTimeout, TimeoutError):
            result[history_owner]["history_available"] = False

    # 일반 실행·제안 확인이 같은 등록부를 쓴다. 큐의 각 턴은 원래 실행에 이미 포함된다.
    by_scope = {
        scope: (owner, channel)
        for owner, pair in scopes.items()
        for channel, scope in zip(("app", "web"), pair, strict=True)
    }
    for run in request.state.runs.values():
        target = by_scope.get(run.task.scope)
        if not target or run.expired or run.result is not None:
            continue
        owner, channel = target
        status, action = _progress(run)
        result[owner]["current"].append(
            _Task(
                channel=channel,
                status=status,
                action=action,
                at=run.received_at.astimezone(UTC) if run.received_at else None,
            )
        )
    for scope, action, started in storage.live_conversations.values():
        if target := by_scope.get(scope):
            owner, channel = target
            result[owner]["current"].append(
                _Task(channel=channel, status="running", action=action, at=started)
            )
    return result
