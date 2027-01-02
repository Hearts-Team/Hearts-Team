-- 최대 미종료 128건의 대기 순서를 사용자별로 묶는다. 잠긴 행과 막힌 도구는
-- 같은 사용자의 다음 후보로 넘어가며, 페이지 크기로 적격 범위를 자르지 않는다.
WITH occupied AS MATERIALIZED (
    SELECT user_id, lane FROM runtime.rt_ticket WHERE NOT released
), resources AS MATERIALIZED (
    SELECT tool, owner->>'user_id' AS user_id FROM runtime.rt_resource WHERE closed_at IS NULL
), limits(tool, shared, personal) AS (
    VALUES ('phone',2,1),('browser',1,1),('search',4,2)
)
SELECT r.*,t.user_id,t.owner
FROM runtime.rt_run r
JOIN runtime.rt_task t USING(task_id)
LEFT JOIN runtime.rt_turn p ON p.lane=r.lane AND p.user_id=t.user_id
LEFT JOIN limits l ON l.tool=r.tool
WHERE r.state='ready' AND r.lane=%s AND t.handler=ANY(%s::text[])
  AND NOT (r.run_id=ANY(%s::uuid[]))
  AND COALESCE(r.run_id=ANY(%s::uuid[]), TRUE)
  AND r.ready_at<=statement_timestamp() AND (r.start_before IS NULL OR r.start_before>statement_timestamp())
  AND NOT EXISTS (SELECT FROM runtime.rt_ticket h WHERE h.run_id=r.run_id AND NOT h.released)
  AND (r.origin IS NULL OR NOT EXISTS (
    SELECT FROM runtime.rt_run prior JOIN runtime.rt_ticket h USING(run_id)
    LEFT JOIN runtime.rt_resource s USING(claim_id)
    WHERE COALESCE(prior.origin,prior.run_id)=r.origin AND prior.run_id<>r.run_id
      AND (NOT h.released OR (s.started AND s.closed_at IS NULL))
  ))
  AND NOT EXISTS (
    SELECT FROM runtime.rt_dependency d JOIN runtime.rt_run parent ON parent.task_id=d.parent
    WHERE d.task_id=r.task_id AND parent.outcome IS DISTINCT FROM 'succeeded'
  )
  AND (SELECT count(*) FROM occupied) < 8
  AND (SELECT count(*) FROM occupied WHERE user_id=t.user_id) < 4
  AND (r.lane='user' OR (
    (SELECT count(*) FROM occupied WHERE lane='background') < 6
    AND (SELECT count(*) FROM occupied WHERE lane='background' AND user_id=t.user_id) < 2
  ))
  AND (r.tool IS NULL OR (
    (SELECT count(*) FROM resources WHERE tool=r.tool) < l.shared
    AND (SELECT count(*) FROM resources WHERE tool=r.tool AND user_id=t.user_id) < l.personal
  ))
-- 마지막 배정보다 먼저 준비된 잔여 작업은 그 배정 시각부터 다시 기다린다.
-- 같은 사람은 ready_at, job_id 순이다. 부적격·잠긴 행은 다른 후보의 순서에 영향이 없다.
ORDER BY GREATEST(r.ready_at,p.last_dispatch),r.ready_at,r.job_id
LIMIT 1 FOR UPDATE OF r SKIP LOCKED
