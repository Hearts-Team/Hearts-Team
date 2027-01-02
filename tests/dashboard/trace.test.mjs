import assert from "node:assert/strict";
import test from "node:test";
import { diagnosticDetail, diagnosticLabel, diagnosticRuns } from "../../app/web/dashboard/trace.js";

const sample = (sequence, stage, status, fields = {}) => ({
  run_id: "run-1",
  segment_id: "segment-a",
  sequence,
  stage,
  status,
  at: "2026-12-31T15:00:0" + sequence + ".000123+00:00",
  ...fields,
});

test("중복된 페이지를 합치며 구간별 순번, 최근 관측 시각, 실행 상태를 분리한다", () => {
  const first = sample(1, "task", "started");
  const last = sample(4, "task", "completed", { duration_ms: 725, segment_id: "segment-b" });
  const other = sample(6, "task", "cancelled", { run_id: "run-2" });
  const resumed = sample(1, "task", "restored", { segment_id: "segment-b", at: sample(2).at });
  const rows = Object.freeze([other, resumed, last, first, last]);
  const [newest, run] = diagnosticRuns(rows);
  assert.equal(newest.id, "run-2");
  assert.equal(newest.status, "cancelled");
  assert.equal(newest.duration, null);
  assert.equal(newest.partial, true);
  assert.deepEqual(run.events, [first, resumed, last]);
  assert.equal(run.first, first.at);
  assert.equal(run.last, last.at);
  assert.equal(run.status, "completed");
  assert.equal(run.duration, 725);
  assert.equal(run.slow, null);
  assert.equal(run.gaps, 2);
  assert.equal(run.partial, true);
  assert.match(diagnosticDetail(run), /순번 2개 누락/);
});

test("서버의 마이크로초 순서를 지키고 구간 전환 자체를 누락으로 세지 않는다", () => {
  const rows = [
    sample(1, "task", "failed", {
      segment_id: "segment-b",
      at: "2026-12-31T15:00:01.000125+00:00",
      duration_ms: 0,
    }),
    sample(2, "llm", "completed", { at: "2026-12-31T15:00:01.000124+00:00", cost_nano_usd: 0 }),
    sample(1, "task", "started"),
  ];
  const [run] = diagnosticRuns(rows);
  assert.deepEqual(run.events, rows.toReversed());
  assert.equal(run.status, "failed");
  assert.equal(run.issues, 1);
  assert.equal(run.cost, 0);
  assert.equal(run.duration, 0);
  assert.equal(run.gaps, 0);
  assert.match(diagnosticDetail(run), /구간 전환/);
});

test("서버 완료, 도구 결과, 모델 재시도, 관측한 비용은 독립적이다", () => {
  const slow = sample(3, "llm", "throttled", {
    role: "mobile_plan",
    attempt: 1,
    error_code: "OPENAI_THROTTLED",
    duration_ms: 800,
    call_id: "child",
    parent_call_id: "parent",
    model_id: "other",
  });
  const retry = sample(4, "llm", "completed", {
    role: "mobile_plan",
    attempt: 2,
    duration_ms: 200,
    cost_nano_usd: 125000,
    wait_ms: 0,
    sdk_ms: 180,
    input_tokens: 40,
    output_tokens: 0,
    call_id: "child",
    parent_call_id: "parent",
  });
  const [run] = diagnosticRuns([
    sample(1, "task", "started"),
    sample(2, "model", "started", { call_id: "parent" }),
    slow,
    retry,
    retry,
    sample(5, "tool", "completed", { tool_name: "web_search", tool_outcome: "partial" }),
    sample(6, "settlement", "deferred", { attempt: 2, error_code: "ledger_unavailable" }),
    sample(7, "task", "completed", { duration_ms: 1200, cost_nano_usd: 999999 }),
  ]);
  assert.deepEqual(run.steps, ["task", "model", "llm.mobile_plan", "tool.web_search", "settlement"]);
  assert.equal(run.status, "completed");
  assert.equal(run.partial, false);
  assert.equal(run.issues, 3);
  assert.equal(run.retries, 1);
  assert.equal(run.cost, 0.000125);
  assert.equal(run.slow, slow);
  assert.equal(diagnosticLabel(slow), "모델 요청 · 기기 동작 판단");
  assert.match(diagnosticLabel(run.events[4]), /웹 검색/);
  const html = diagnosticDetail(run);
  for (const detail of [
    "최장",
    "800ms",
    "상위 호출 #2",
    "OPENAI_THROTTLED",
    "재시도 · 2차 전송",
    "부분 성공",
    "구간 1",
    "$0.000125",
    "출력 토큰",
    "→",
    "diag-timeline",
  ]) {
    assert.ok(html.includes(detail), detail);
  }
  assert.match(diagnosticDetail({ ...run, partial: true }), /일부 기록만 표시/);
});

test("단독 관측과 실행 중 일부인 기록은 실행 실패·완료 또는 추정 실행 시간으로 보이지 않는다", () => {
  const lone = sample(5, "llm", "completed", { role: "chat", duration_ms: 17, attempt: 0 });
  const [run] = diagnosticRuns([lone]);
  assert.equal(run.standalone, true);
  assert.equal(run.duration, null);
  assert.equal(run.status, "unknown");
  assert.equal(run.cost, null);
  assert.equal(run.gaps, 0);
  assert.match(diagnosticDetail(run), /단독 관측/);
  assert.match(diagnosticDetail(run), /실행 경계 미관측/);
  assert.match(diagnosticDetail(run), /<details open>/);
  assert.doesNotMatch(diagnosticDetail(run), /최장|→/);
  assert.doesNotMatch(diagnosticDetail(run), /종료 미확인|\$0/);
  const [partial] = diagnosticRuns([sample(4, "task", "restored"), lone, sample(6, "tool", "failed")]);
  assert.equal(partial.standalone, false);
  assert.equal(partial.duration, null);
  assert.equal(partial.status, "unknown");
  assert.equal(partial.issues, 1);
  assert.match(diagnosticDetail(partial), /종료 미확인/);
});

test("긴 기록은 요약에서만 생략하며 오류와 전체 시간순 행을 유지한다", () => {
  const rows = Array.from({ length: 20 }, (_, i) =>
    sample(i + 1, "tool", "completed", {
      at: sample(1).at,
      tool_name: "browser_use",
      duration_ms: i,
    }),
  );
  rows[11].status = "failed";
  const [run] = diagnosticRuns(rows.reverse());
  const html = diagnosticDetail(run);
  assert.equal(run.events[0].sequence, 1);
  assert.equal(run.slow.sequence, 20);
  assert.match(html, /건 생략/);
  assert.match(html, /첫 이상<\/strong> · #12/);
  assert.equal(html.match(/<details>/g).length, 20);
});

test("입력을 이스케이프하고 진단 필드 외 원문을 노출하지 않는다", () => {
  const injection = '<img src=x onerror="&">';
  const [run] = diagnosticRuns([
    sample(1, "llm", "failed", {
      role: injection,
      error_code: injection,
      call_id: injection,
      model_id: injection,
      message: "private-sentinel",
    }),
  ]);
  assert.ok(diagnosticLabel(run.events[0]).includes(injection));
  const html = diagnosticDetail(run);
  assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<img|<script|private-sentinel|style=|onclick=|data-trace/);
  assert.deepEqual(diagnosticRuns([null, {}, sample(0, "tool", "completed")]), []);
  assert.match(diagnosticDetail(null), /진단 이벤트가 없습니다/);
});
