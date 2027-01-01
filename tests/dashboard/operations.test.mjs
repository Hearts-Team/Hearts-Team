import assert from "node:assert/strict";
import test from "node:test";
import { diagnosticList } from "../../app/web/dashboard/cloud.js";
import { diagnosticLabel } from "../../app/web/dashboard/trace.js";
import { modelCatalog, operations, workMatrix } from "../../app/web/dashboard/operations.js";

const interval = { start_date: "2026-12-31", end_date: "2027-01-02", persistent: true };
function step(name, extra = {}) {
  return {
    step: name,
    label: name,
    area: "Runtime",
    calls: 12,
    failed: 0,
    unfinished: 0,
    cancelled: 0,
    untimed: 0,
    p50_ms: 120,
    p95_ms: 780,
    share: 0.21,
    usage: null,
    statuses: { completed: 12 },
    errors: {},
    outcomes: {},
    daily: [{ day: interval.start_date, calls: 12, failed: 0, p50_ms: 120 }],
    ...extra,
  };
}
function role(name, cost, extra = {}) {
  return step(name, {
    usage: {
      sent: 12,
      retries: 2,
      held: 0,
      models: { North: 7, South: 5 },
      input_tokens: 3105,
      output_tokens: 41,
      known_cost_usd: cost,
      missing_usage: 0,
      missing_cost: 0,
      ...extra,
    },
  });
}
const report = (...steps) => ({ ...interval, steps });
const text = (html) => html.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ");

test("external waits have separate timings, diagnostic labels and work areas", () => {
  const phone = step("phone_result_wait", { label: "전화 결과 대기", self_total_ms: 300000 });
  const device = step("device_response_wait", { label: "기기 응답 대기", self_total_ms: 900 });
  const search = step("search_api_wait", { label: "웹 검색 API 응답 대기", area: "Interaction", self_total_ms: 400 });
  const lookup = step("public_api_wait", { label: "공공데이터 API 응답 대기", area: "Integration", self_total_ms: 300 });
  const calendar = step("calendar_api_wait", { label: "캘린더 API 응답 대기", area: "Integration", self_total_ms: 200 });
  const slot = step("slot_reacquire_wait", { label: "실행 슬롯 재확보 대기", self_total_ms: 100 });
  const data = report(phone, device, search, lookup, calendar, slot);
  const times = text(operations("performance", data));
  assert.match(times, /전화 결과 대기 .*5분 .*기기 응답 대기 .*900ms/);
  for (const [row, area, other] of [
    [phone, "전화·예약", device],
    [device, "기기 조작·상품 비교", phone],
    [search, "웹 탐색·검색", lookup],
    [lookup, "연동·조회", search],
    [calendar, "연동·조회", slot],
    [slot, "기타 실행 단계", calendar],
  ]) {
    assert.ok(times.includes(row.label));
    assert.ok(text(operations("tools", data)).includes(row.label));
    assert.equal(diagnosticLabel({ stage: row.step }), row.label);
    const matrix = workMatrix(data, area);
    assert.ok(matrix.includes(row.step));
    assert.ok(!matrix.includes(other.step));
  }
});

test("KST calendar keeps missing days and distinguishes unrecorded values from measured zero", () => {
  const html = workMatrix(
    report(
      step("task", {
        label: "실행 전체",
        calls: 12,
        failed: 3,
        daily: [
          { day: "2026-12-31", calls: 12, failed: 3, p50_ms: 127 },
          { day: "2027-01-02", calls: 0, failed: 0, p50_ms: null },
        ],
      }),
    ),
  );
  assert.deepEqual(
    Array.from(html.matchAll(/datetime="([^"]+)"/g), (m) => m[1]),
    ["2027-01-02", "2027-01-01", "2026-12-31"],
  );
  assert.match(html, /한국 시간/);
  assert.match(html, /scope="row"/);
  assert.match(html, /scope="col"/);
  assert.match(html, /aria-label="종료 0건, 실패 0건, 중앙값 —"/);
  assert.match(html, /class="day-pair" aria-label="기록 없음">—/);
  assert.match(html, /class="volume v5" title="종료 12건">12/);
  assert.match(html, /class="l5" title="실패 3건">3/);
  assert.match(html, /class="l0" title="실패 0건">0/);
  assert.match(text(html), /25% 780ms/);
});

test("matrix sorts by server failures after the overall row, with self share as tie-breaker", () => {
  const data = report(
    step("low"),
    step("busy", { share: 0.43 }),
    step("errors", { failed: 5 }),
    step("task"),
  );
  const copy = structuredClone(data);
  const html = workMatrix(data);
  assert.deepEqual(
    Array.from(html.matchAll(/data-diagnostic-step="([^"]+)"/g), (m) => m[1]),
    ["task", "errors", "busy", "low"],
  );
  assert.deepEqual(data, copy);
});

test("failure-only steps do not acquire a denominator, success rate or synthetic timing", () => {
  const data = report(
    step("checkpoint", {
      label: "저장",
      calls: null,
      failed: 4,
      statuses: { failed: 4 },
      p50_ms: null,
      p95_ms: null,
      share: null,
      errors: { SAVE_FAILED: 4 },
      daily: [{ day: "2027-01-02", calls: null, failed: 4, p50_ms: null }],
    }),
  );
  assert.match(workMatrix(data), /aria-label="종료 수 미확인, 실패 4건, 중앙값 —"/);
  assert.match(modelCatalog(data), /SAVE_FAILED 4건/);
  for (const html of [workMatrix(data), modelCatalog(data)])
    assert.doesNotMatch(html, /%|NaN|Infinity|undefined|0ms/);
});

test("roles, tools and workflow steps remain distinct, complete and navigable", () => {
  const data = report(
    role("llm.chat", 1.22),
    step("task"),
    step("tool.web_search", {
      label: "웹 검색",
      failed: 2,
      statuses: { completed: 10, failed: 2 },
      outcomes: { succeeded: 7, partial: 2, unknown: 1 },
      errors: { TIMEOUT: 2 },
    }),
    role("llm.mobile_use", 4.77, { missing_usage: 1, missing_cost: 3 }),
  );
  const before = structuredClone(data);
  const html = modelCatalog(data);
  assert.deepEqual(
    Array.from(html.matchAll(/data-diagnostic-step="([^"]+)"/g), (m) => m[1]),
    ["llm.mobile_use", "llm.chat", "tool.web_search", "task"],
  );
  assert.match(html, /North 7건 · South 5건/);
  assert.match(html, /성공 7건 · 부분 성공 2건 · 미확인 1건/);
  assert.match(html, /TIMEOUT 2건/);
  assert.match(html, /3,105 \/ 41/);
  assert.match(html, /재시도 2/);
  assert.match(html, /미확인 3건/);
  assert.match(html, /\$4\.77/);
  assert.deepEqual(data, before);
});

test("per-model spend uses its own period, scope and region and never reads individual key identities", () => {
  const usage = {
    ...interval,
    start_date: "2027-01-01",
    keys: [{ developer: "not-displayed", id: "not-displayed" }],
    models: [
      {
        region: "test-zone",
        model_id: "West",
        requests: 8,
        retries: 2,
        input_tokens: 112,
        output_tokens: 42,
        known_cost_usd: 0,
        unpriced_requests: 3,
        cache_savings_usd: null,
        missing_usage_requests: 1,
      },
    ],
  };
  const html = modelCatalog(report(role("llm.chat", 4.17)), usage);
  assert.match(html, /개인 키 사용분/);
  assert.match(html, /2027-01-01 – 2027-01-02/);
  assert.match(html, /test-zone/);
  assert.match(html, /West/);
  assert.doesNotMatch(html, /not-displayed|\$0\.00/);
  assert.equal((html.match(/\$4\.17/g) ?? []).length, 1);
  assert.match(modelCatalog(null, usage), /West/);
  assert.doesNotMatch(modelCatalog(report(role("llm.chat", 4.17))), /개인 키 사용분/);
});

test("metric labels, control attributes, outcome keys and billing dimensions are escaped", () => {
  const value = 'bad"><img src=x>';
  const data = report(
    step("tool." + value, { label: value, outcomes: { [value]: 1 }, errors: { [value]: 1 } }),
  );
  const usage = { ...interval, models: [{ model_id: value, region: value }] };
  for (const html of [workMatrix(data), modelCatalog(data, usage)]) {
    assert.match(html, /data-diagnostic-step="tool.bad&quot;&gt;&lt;img src=x&gt;"/);
    assert.doesNotMatch(html, /<img|undefined|\[object Object\]/);
  }
});

test("missing metrics differ from a valid empty report, neither fabricates data", () => {
  for (const view of [workMatrix, modelCatalog]) {
    assert.match(view(null), /불러오지 못했습니다/);
    assert.match(view(report()), /기록된 서버 단계가 없습니다/);
    assert.doesNotMatch(view(report()), /<table|data-diagnostic-step|0건/);
  }
});

test("업무 필터는 전체 실행 행을 유지하고 해당 업무의 관측 단계만 표시한다", () => {
  const html = workMatrix(
    report(step("task"), step("llm.mobile_use"), step("llm.shopping"), step("tool.web_search")),
    "기기 조작·상품 비교",
  );
  assert.deepEqual(
    Array.from(html.matchAll(/data-diagnostic-step="([^"]+)"/g), (m) => m[1]),
    ["task", "llm.mobile_use", "llm.shopping"],
  );
});

test("diagnostic coverage keeps server counts distinct from partial, filtered and missing logs", () => {
  const steps = [step("llm.mobile_use", { label: "<mobile>", p95_ms: null, failed: 2 })];
  const view = (extra = {}, errors = false) =>
    diagnosticList(
      { logs: { status: "ok", events: [], step: "llm.mobile_plan", ...extra } },
      { step: "llm.mobile_use", errors, limit: 50 },
      steps,
    );
  assert.match(view(), /&lt;mobile&gt;.*종료 12건.*실패 2건.*P95 —/);
  assert.match(view(), /모의 실행을 제외/);
  assert.match(view(), /실행별 순서를 확인할 수 없습니다/);
  assert.match(view({ cursor: "next", truncated: true }), /이전 이벤트를 더 불러오세요/);
  for (const html of [view({ status: "denied" }), view({}, true), view({ truncated: true })]) {
    assert.match(html, /종료 12건/);
    assert.doesNotMatch(html, /실행별 순서를 확인할 수 없습니다|<mobile>/);
  }
});
