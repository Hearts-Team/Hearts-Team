import test from "node:test";
import assert from "node:assert/strict";
import { inspectRecords } from "../../app/web/dashboard/trace.js";

const id = "10000000-0000-4000-8000-000000000001";
const parent = "20000000-0000-4000-8000-000000000002";
const row = (kind, data, meta = {}) => ({ at: "2027-01-02T00:00:00Z", kind, data, ...meta });
const model = (attempt, data = {}) =>
  row(
    "model",
    {
      call_id: id,
      parent_call_id: parent,
      model: "TestModel",
      attempt,
      duration_ms: 50,
      ...data,
    },
    { role: "mobile_plan", skill: "synthetic-skill", guide: "synthetic-guide" },
  );
const exact = /<details class="inspect-row is-match" data-kind="(\w+)" data-inspect-focus open>/g;
const openKinds = (html) =>
  [...html.matchAll(/<details class="inspect-row[^"]*" data-kind="(\w+)"[^>]* open>/g)].map((m) => m[1]);
const focusedKinds = (html) => [...html.matchAll(exact)].map((m) => m[1]);

test("동일한 모델 호출의 재시도 중 선택한 전송 하나만 펼친다", () => {
  const rows = [
    row("request", { source: "user", message: "이번 요청" }),
    model(1, { status: "throttled", error_code: "QUEUE_TIMEOUT" }),
    model(2, {
      status: "completed",
      messages: [
        { type: "system", content: "테스트 지시" },
        {
          type: "human",
          content: [
            { type: "text", text: "선택 화면" },
            { type: "image_url", omitted: true },
          ],
        },
      ],
      tools: ["web_search"],
      answer: "Choice",
      reply: {
        type: "ai",
        content: "",
        tool_calls: [{ id: "call_test", name: "Choice", args: { op: "tap", target: "4" } }],
      },
    }),
    row("end", { status: "completed", message: "최종 응답" }),
  ];
  const html = inspectRecords(rows, { stage: "llm", call_id: id, attempt: 2 });
  assert.match(html, /data-match="exact"/);
  assert.deepEqual(openKinds(html), ["model"]);
  assert.deepEqual(focusedKinds(html), ["model"]);
  assert.ok(html.indexOf("QUEUE_TIMEOUT") < html.indexOf("data-inspect-focus"));
  for (const text of [
    "2차 전송",
    "테스트 지시",
    "선택 화면",
    "[첨부 생략]",
    "모델 입력",
    "모델 응답",
    "synthetic-skill",
    "synthetic-guide",
    "Choice",
    "tap",
    "call_test",
  ])
    assert.ok(html.includes(text), text);
  assert.deepEqual(focusedKinds(inspectRecords([model(0)], { stage: "llm", call_id: id, attempt: 0 })), [
    "model",
  ]);
});

test("가려진 ID, 종류·시도 불일치, 순번·시간 일치, 중복 전송은 직접 연결하지 않는다", () => {
  const event = {
    stage: "llm",
    call_id: id,
    attempt: 1,
    sequence: 2,
    at: "2027-01-02T00:00:00Z",
    duration_ms: 50,
  };
  for (const [rows, changed] of [
    [[model(1, { call_id: null })], { call_id: null }],
    [[model(1, { call_id: "[가림]" })], { call_id: "[가림]" }],
    [[model(1, { call_id: parent, seq: 2 })], {}],
    [[model(1)], { stage: "tool" }],
    [[model(1)], { stage: "model" }],
    [[model(1)], { attempt: "1" }],
    [[model(1)], { attempt: undefined }],
    [[model(2)], {}],
    [[model(1), model(1)], {}],
    [[row("browser", { op: "follow", step: 3 })], { stage: "action", step: 3 }],
  ]) {
    const html = inspectRecords(rows, { ...event, ...changed });
    assert.match(html, /data-match="run"/);
    assert.doesNotMatch(html, /is-match|data-inspect-focus/);
  }
});

test("도구 호출 본문과 응답을 표시하고 웹 단계의 상위 도구와 모델의 하위 전송을 구분한다", () => {
  const rows = [
    row("browser", { status: "sent", op: "follow", step: 3, index: 0, by: "model" }),
    row("browser", {
      status: "observed",
      op: "follow",
      step: 3,
      state: "ready",
      links: 0,
      controls: 8,
      frames: 2,
    }),
    row("tool", {
      call_id: parent,
      name: "browser_use",
      status: "tool_completed",
      args: { query: "테스트 검색" },
      result: { content: '{"reason":"not_found"}' },
      outcome: "failed",
    }),
  ];
  const html = inspectRecords(rows, { stage: "tool", call_id: parent });
  assert.deepEqual(focusedKinds(html), ["tool"]);
  assert.deepEqual(openKinds(html), ["tool"]);
  for (const text of [
    "명령 인자",
    "테스트 검색",
    "도구 응답",
    "not_found",
    "웹 대상 번호",
    "<dd>0</dd>",
    "조작 항목 수",
    "ready",
    "follow",
  ])
    assert.ok(html.includes(text), text);
  const related = inspectRecords(rows, { stage: "verify", parent_call_id: parent, call_id: id, step: 3 });
  assert.match(related, /data-match="parent"/);
  assert.deepEqual(openKinds(related), ["tool"]);
  assert.deepEqual(focusedKinds(related), []);
  const children = inspectRecords([model(1), model(2)], { stage: "model", call_id: parent });
  assert.match(children, /data-match="children"/);
  assert.match(children, /하위 호출 기록 2건/);
  assert.doesNotMatch(children, /data-inspect-focus/);
});

test("앞 대화, 모바일 명령과 결과, 거절 및 승인, 최종 결과를 저장 순서대로 한 번 표시한다", () => {
  const rows = [
    row("request", {
      source: "user",
      previous: {
        messages: [
          { role: "user", text: "처음 질문" },
          { role: "assistant", text: "이전 답변" },
        ],
        memory_keys: ["private-key"],
      },
      message: "다음 질문",
    }),
    row("observation", { screen_rev: 17, items: 3, actions_removed: 1 }),
    row("command", {
      op: "type",
      app: "example.app",
      target_index: 1,
      command_id: id,
      args: { text: "합성 검색어", item: { label: "테스트 입력란" } },
    }),
    row("receipt", { command_id: id, status: "applied" }),
    row("refused", { op: "tap", reason: "repeated_action" }),
    row("wait", { approval: { action: { tool_name: "test_action" } } }),
    row("decision", { answer: { text: "승인 답변" } }),
    row("api", { name: "test_lookup", op: "search", http_status: 504, status: "failed", reason: "timeout" }),
    row("end", { by: "system", status: "failed", failure_code: "TEST_FAILURE", message: "최종 안내" }),
  ];
  const html = inspectRecords(rows);
  assert.deepEqual(openKinds(html), ["request", "end"]);
  assert.doesNotMatch(html, /private-key/);
  let offset = -1;
  for (const text of [
    "처음 질문",
    "이전 답변",
    "다음 질문",
    "화면 버전",
    "합성 검색어",
    "적용",
    "repeated_action",
    "test_action",
    "승인 답변",
    "504",
    "최종 안내",
    "TEST_FAILURE",
  ]) {
    assert.ok(html.indexOf(text) > offset, text);
    assert.equal(html.split(text).length, 2, text);
    offset = html.indexOf(text);
  }
});

test("긴 입력은 접고 비밀값과 첨부를 제외하며 원문을 실행 가능한 HTML로 해석하지 않는다", () => {
  const text = "합성".repeat(1200);
  const attack = '"><script>alert(1)</script><a href="https://example.invalid">이미지</a>';
  const html = inspectRecords([
    model(1, { messages: [{ type: "human", content: text }], reply: [{ type: "ai", content: attack }] }),
    row("tool", {
      name: attack,
      args: { authorization: "secret-sentinel", encrypted_content: "cipher-sentinel" },
      result: { type: "image", url: "binary-sentinel" },
    }),
    row("end", { message: { route: "browser", reason: attack } }),
  ]);
  assert.match(html, /<details class="inspect-fold"><summary>본문 · 2,400자/);
  assert.ok(html.includes(text));
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /\[가림\]/);
  assert.doesNotMatch(
    html,
    /<script|<img|<a |<iframe|secret-sentinel|cipher-sentinel|binary-sentinel|\[object Object\]/,
  );
  assert.match(inspectRecords([]), /조회할 수 있는 상세 기록이 없습니다/);
});
