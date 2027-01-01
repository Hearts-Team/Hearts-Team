"""개선용 실행 기록의 관리자 집계. 요청과 답변 원문은 개별 열람 경로에서만 반환한다."""

from collections import Counter
from datetime import timedelta
from typing import Annotated, Any, Literal, Self, get_args
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .run_records import CONSENT_KEY

Stage = Literal["request", "route", "input", "action", "execute", "end"]
Verdict = Literal["passed", "missed", "unknown", "unreviewed"]
Cause = Literal["tool", "observation", "knowledge", "other"]
Label = Annotated[str, Field(min_length=1, max_length=257)]
ROUTES = ("mobile", "browser", "other")
DIMENSIONS = (
    "roles",
    "skills",
    "guides",
    "tools",
    "apps",
    "models",
    "releases",
    "reasons",
    "inputs",
    "providers",
    "by",
    "causes",
    "errors",
    "operations",
)


class DashboardFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=7, ge=1, le=30)
    route: Literal["all", "mobile", "browser", "other"] = "all"
    status: Label | None = None
    role: Label | None = None
    skill: Label | None = None
    guide: Label | None = None
    tool: Label | None = None
    app: Label | None = None
    release: Label | None = None
    model: Label | None = None
    reason: Label | None = None
    input_type: Label | None = None
    provider: Label | None = None
    by: Label | None = None
    error: Label | None = None
    operation: Label | None = None
    stage: Stage | None = None
    min_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    signal: Literal["refused", "repeated", "retry", "missing_end", "failed"] | None = None
    verdict: Verdict | None = None
    first_mismatch: Stage | None = None
    cause: Cause | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=1_000_000)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Verdict
    first_mismatch: Stage | None = None
    cause: Cause | None = None

    @model_validator(mode="after")
    def check_mismatch(self) -> Self:
        if self.verdict != "missed" and (self.first_mismatch or self.cause):
            raise ValueError("목표 미달일 때만 어긋난 단계와 원인을 기록합니다.")
        return self


async def review_record(
    conn: AsyncConnection, run_id: UUID, review: Review, *, actor: UUID
) -> bool:
    """최초 기록의 수명을 따르는 메모로 남긴다. 자유 형식 메모는 판정에 쓰지 않는다."""
    text = "검토 " + " / ".join(review.model_dump(exclude_none=True).values())
    rows = await conn.execute(
        """
        WITH first AS (
            SELECT record_id, run_id, user_id, assistant_id, at, release
              FROM runtime.run_records WHERE run_id=%s AND kind <> 'note'
             ORDER BY record_id LIMIT 1
        ), agreed AS (
            SELECT 1 FROM runtime.store, first
             WHERE prefix='record_consent.' || user_id || '.' || assistant_id AND key=%s
               AND value->'agreed'='true'::jsonb AND at > now() - interval '30 days'
               AND (value->>'decided_at')::timestamptz <= at FOR SHARE OF store
        ), added AS (
            INSERT INTO runtime.run_records (run_id,user_id,assistant_id,at,kind,release,data)
            SELECT run_id,user_id,assistant_id,at,'note',release,%s FROM first, agreed
            RETURNING record_id
        )
        INSERT INTO runtime.run_record_access (record_id,actor,operation)
        SELECT record_id,%s,'review' FROM added
        """,
        (run_id, CONSENT_KEY, Jsonb({"text": text, "review": review.model_dump()}), str(actor)),
    )
    return rows.rowcount == 1


# 큰 messages/reply를 포함한 JSON을 여러 번 풀지 않는다. 원문 열은 이 투영 뒤로 전달하지 않는다.
# 기간 안에서 관측된 run_id가 단위다. 별도 ID인 분류와 본 실행을 시각이나 문장으로 합치지 않는다.
_REPORT = """
WITH facts AS MATERIALIZED (
    SELECT record_id, run_id, at, kind, role, skill, guide, release,
           CASE WHEN kind='request' THEN 'request'
                WHEN kind='model' AND j.answer='RouteChoice' THEN 'route'
                WHEN kind IN ('observation','attachment') THEN 'input'
                WHEN kind IN ('model','command','refused','wait','decision')
                     OR (kind='browser' AND j.status='sent') THEN 'action'
                WHEN kind IN ('tool','api','browser','receipt') THEN 'execute'
                WHEN kind='end' THEN 'end' END AS stage,
           kind='browser' OR role='browser_plan' OR j.feature='browser'
               OR (kind='tool' AND j.name='browser_use') AS browser,
           kind IN ('command','observation','receipt') OR role='mobile_plan'
               OR j.feature='mobile' OR j.source IN ('mobile-route','shopping-step') AS mobile,
           CASE WHEN kind='tool' THEN j.name END AS tool,
           CASE WHEN kind='model' THEN j.model END AS model,
           CASE WHEN kind='api' THEN coalesce(j.name,j.provider) END AS provider,
           CASE WHEN kind='end' THEN j.status END AS status,
           CASE WHEN kind='note' THEN j.review END AS review,
           CASE WHEN kind='request' THEN j.mobile->>0 ELSE j.app END AS app,
           j.input_type, j.reason, CASE WHEN kind='end' THEN j.by END AS by,
           coalesce(j.error_code,j.failure_code) AS error_code, j.op,
           kind='refused' OR j.status='refused' AS refused,
           j.reason='repeated_action' AS repeated,
           j.status IN ('failed','error','tool_failed','interrupted','throttled','queue_timeout','blocked')
             OR (kind='tool' AND j.outcome='failed') AS failed,
           j.segment, j.seq, j.duration_ms,
           kind='model' AND j.attempt > 1 AS retry
      FROM runtime.run_records
      CROSS JOIN LATERAL jsonb_to_record(data) AS j(
          answer text, status text, feature text, name text, source text, model text, provider text,
          review jsonb, app text, mobile jsonb, input_type text, reason text, by text, error_code text,
          op text, segment text, seq bigint, duration_ms float8, attempt int, failure_code text,
          outcome text)
     WHERE at > now() - %(age)s
), summaries AS (
    SELECT run_id, min(record_id) FILTER (WHERE kind <> 'note') AS anchor,
           min(at) FILTER (WHERE kind <> 'note') AS started_at,
           min(release) FILTER (WHERE kind <> 'note') AS release,
           count(*) FILTER (WHERE kind <> 'note') AS events,
           bool_and(kind IN ('attachment', 'note')) AS upload,
           CASE WHEN bool_or(browser) THEN 'browser' WHEN bool_or(mobile) THEN 'mobile'
                ELSE 'other' END AS route,
           coalesce((array_agg(status ORDER BY record_id DESC)
               FILTER (WHERE kind='end'))[1], 'unknown') AS status,
           bool_or(kind='end') AS ended,
           bool_or(refused) AS refused, bool_or(repeated) AS repeated,
           bool_or(retry) AS retried, bool_or(failed) AS failed,
           round(1000 * extract(epoch FROM
               max(at) FILTER (WHERE kind='end') - min(at) FILTER (WHERE kind='request')
           )) AS elapsed_ms,
           (array_agg(review ORDER BY record_id DESC)
               FILTER (WHERE review IS NOT NULL))[1] AS review
      FROM facts
     GROUP BY run_id
    HAVING bool_or(kind <> 'note')
       AND (%(role)s::text IS NULL OR bool_or(role=%(role)s))
       AND (%(skill)s::text IS NULL OR bool_or(skill=%(skill)s))
       AND (%(guide)s::text IS NULL OR bool_or(guide=%(guide)s))
       AND (%(tool)s::text IS NULL OR bool_or(tool=%(tool)s))
       AND (%(app)s::text IS NULL OR bool_or(app=%(app)s))
       AND (%(release)s::text IS NULL OR bool_or(release=%(release)s AND kind <> 'note'))
       AND (%(model)s::text IS NULL OR bool_or(model=%(model)s))
       AND (%(reason)s::text IS NULL OR bool_or(reason=%(reason)s))
       AND (%(input_type)s::text IS NULL OR bool_or(input_type=%(input_type)s))
       AND (%(provider)s::text IS NULL OR bool_or(provider=%(provider)s))
       AND (%(by)s::text IS NULL OR bool_or(by=%(by)s))
       AND (%(error)s::text IS NULL OR bool_or(error_code=%(error)s))
       AND (%(operation)s::text IS NULL OR bool_or(op=%(operation)s))
       AND bool_or((%(stage)s::text IS NULL OR stage=%(stage)s) AND
           (%(min_ms)s::float8 IS NULL OR duration_ms >= %(min_ms)s) AND
           CASE %(signal)s::text WHEN 'refused' THEN refused WHEN 'repeated' THEN repeated
                WHEN 'retry' THEN retry WHEN 'failed' THEN failed ELSE true END)
       AND (%(signal)s::text IS DISTINCT FROM 'missing_end' OR NOT bool_or(kind='end'))
), selected AS (
    SELECT run_id, anchor, started_at, release, events, route, status, ended, elapsed_ms,
           refused, repeated, retried, failed,
           coalesce(review->>'verdict','unreviewed') AS verdict,
           review->>'first_mismatch' AS first_mismatch, review->>'cause' AS cause
      FROM summaries
     WHERE NOT upload AND (%(route)s='all' OR route=%(route)s)
       AND (%(status)s::text IS NULL OR status=%(status)s)
       AND (%(verdict)s::text IS NULL OR coalesce(review->>'verdict','unreviewed')=%(verdict)s)
       AND (%(first_mismatch)s::text IS NULL OR review->>'first_mismatch'=%(first_mismatch)s)
       AND (%(cause)s::text IS NULL OR review->>'cause'=%(cause)s)
), events AS (
    SELECT f.* FROM facts f JOIN selected USING (run_id) WHERE kind <> 'note'
), gaps AS (
    SELECT run_id, segment, max(seq) - min(seq) + 1 - count(*) AS missing
      FROM events WHERE segment IS NOT NULL AND seq IS NOT NULL
     GROUP BY run_id, segment
), outcomes AS (
    SELECT route,status,verdict,count(*) AS runs,sum(events) AS events
      FROM selected GROUP BY route,status,verdict
), stages AS (
    SELECT stage, count(DISTINCT run_id) AS runs, count(*) AS events,
           count(DISTINCT run_id) FILTER (WHERE refused) AS refused,
           count(DISTINCT run_id) FILTER (WHERE repeated) AS repeated,
           count(DISTINCT run_id) FILTER (WHERE failed) AS failed,
           count(*) FILTER (WHERE retry) AS retries,
           count(duration_ms) AS timed,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY duration_ms) AS p50_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms
      FROM events WHERE stage IS NOT NULL GROUP BY stage
), per_run AS (
    SELECT dimension,name,run_id,count(*) AS occurrences
      FROM events CROSS JOIN LATERAL (VALUES
            ('roles',role), ('skills',skill), ('guides',guide), ('tools',tool),
            ('apps',app), ('models',model), ('releases',release), ('reasons',reason),
            ('inputs',input_type), ('providers',provider), ('by',by), ('errors',error_code),
            ('operations',op)
      ) AS d(dimension,name)
     WHERE name IS NOT NULL AND name <> ''
     GROUP BY dimension,name,run_id
    UNION ALL
    SELECT 'causes',cause,run_id,1 FROM selected WHERE cause IS NOT NULL
), dimensions AS (
    SELECT dimension, name, count(*) AS runs, sum(occurrences) AS events,
           count(*) FILTER (WHERE status='failed') AS failed,
           count(*) FILTER (WHERE verdict='missed') AS missed,
           jsonb_build_object(
               'request',count(*) FILTER (WHERE first_mismatch='request'),
               'route',count(*) FILTER (WHERE first_mismatch='route'),
               'input',count(*) FILTER (WHERE first_mismatch='input'),
               'action',count(*) FILTER (WHERE first_mismatch='action'),
               'execute',count(*) FILTER (WHERE first_mismatch='execute'),
               'end',count(*) FILTER (WHERE first_mismatch='end')
           ) AS first_mismatch
      FROM per_run JOIN selected USING (run_id) GROUP BY dimension,name
), ranked AS (
    SELECT *,row_number() OVER (PARTITION BY dimension ORDER BY runs DESC, events DESC, name) AS rank
      FROM dimensions
), examples AS (
    SELECT * FROM selected ORDER BY started_at DESC, anchor DESC LIMIT %(limit)s OFFSET %(offset)s
), audit AS (
    INSERT INTO runtime.run_record_access(record_id,actor,operation)
    SELECT anchor,%(actor)s,'dashboard' FROM examples
)
SELECT count(*) AS runs,coalesce(sum(events),0)::bigint AS events,
       count(*) FILTER (WHERE NOT ended) AS missing_end,
       jsonb_build_object(
           'refused',count(*) FILTER (WHERE refused),
           'repeated',count(*) FILTER (WHERE repeated),
           'retry',count(*) FILTER (WHERE retried),
           'failed',count(*) FILTER (WHERE failed),
           'missing_end',count(*) FILTER (WHERE NOT ended)
       ) AS signals,
       count(elapsed_ms) AS timed,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY elapsed_ms) AS p50_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY elapsed_ms) AS p95_ms,
       (SELECT coalesce(sum(missing),0)::bigint FROM gaps) AS gaps,
       (SELECT count(*) FROM summaries WHERE upload) AS uploads,
       (SELECT jsonb_agg(outcomes) FROM outcomes) AS outcomes,
       (SELECT jsonb_agg(stages) FROM stages) AS stages,
       (SELECT jsonb_object_agg(stage,n) FROM
           (SELECT first_mismatch AS stage,count(*) AS n FROM selected
            WHERE first_mismatch IS NOT NULL GROUP BY first_mismatch) AS counts) AS mismatches,
       (SELECT jsonb_agg(ranked ORDER BY rank) FROM ranked WHERE rank <= 100) AS dimensions,
       (SELECT jsonb_agg(to_jsonb(examples) - 'anchor' ORDER BY started_at DESC,anchor DESC)
          FROM examples) AS examples
  FROM selected
"""


async def aggregate(
    conn: AsyncConnection[dict[str, Any]], wanted: DashboardFilter, *, actor: UUID
) -> dict[str, Any]:
    params = wanted.model_dump() | {"age": timedelta(days=wanted.days), "actor": str(actor)}
    rows = await conn.execute(_REPORT, params)
    report = await rows.fetchone()
    assert report is not None

    report["statuses"] = Counter()
    report["reviews"] = Counter(dict.fromkeys(get_args(Verdict), 0))
    routes = {
        name: dict(
            route=name, runs=0, events=0, statuses=Counter(), reviews=report["reviews"].copy()
        )
        for name in ROUTES
    }
    for row in report.pop("outcomes") or []:
        route = routes[row["route"]]
        route["runs"] += row["runs"]
        route["events"] += row["events"]
        for target in (report, route):
            target["statuses"][row["status"]] += row["runs"]
            target["reviews"][row["verdict"]] += row["runs"]
    report["routes"] = list(routes.values())

    counts = report.pop("mismatches") or {}
    stages = {row["stage"]: row for row in report["stages"] or []}
    empty = dict(
        runs=0,
        events=0,
        refused=0,
        failed=0,
        repeated=0,
        retries=0,
        timed=0,
        p50_ms=None,
        p95_ms=None,
    )
    report["stages"] = [
        dict(stages.get(stage, empty), stage=stage, first_mismatch=counts.get(stage, 0))
        for stage in get_args(Stage)
    ]
    dimensions = {key: [] for key in DIMENSIONS}
    for row in report["dimensions"] or []:
        row.pop("rank")
        dimensions[row.pop("dimension")].append(row)
    report["dimensions"] = dimensions
    report["examples"] = report["examples"] or []
    return report
