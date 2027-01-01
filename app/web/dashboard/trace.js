import { esc, ms, date, stages, verdicts, causes, label, options, stageOf } from "./shared.js";
import { number, statusNames, time } from "./operations.js";
const eventLabel = {
  request: "사용자 요청",
  observation: "화면 관찰",
  model: "모델 판단",
  tool: "도구 실행",
  api: "API 요청",
  browser: "브라우저",
  command: "기기 명령",
  receipt: "처리 결과",
  refused: "동작 거절",
  attachment: "첨부",
  wait: "응답 대기",
  decision: "사용자 결정",
  end: "최종 답변",
  note: "검토 메모",
};
const blocked = (e) =>
  ["refused"].includes(e.kind) ||
  e.data.error_code ||
  [
    "failed",
    "error",
    "timeout",
    "rejected",
    "blocked",
    "tool_failed",
    "interrupted",
    "throttled",
    "queue_timeout",
    "refused",
  ].includes(e.data.status) ||
  e.data.outcome === "failed" ||
  e.data.failure_code ||
  e.data.reason === "repeated_action" ||
  e.data.ok === false;
function clue(e) {
  const d = e.data;
  return [d.reason, d.error_code, d.name, d.op, d.status, e.role].filter(Boolean).map(esc).join(" · ");
}
function sequence(rows) {
  const last = new Map();
  return rows.map((e) => {
    const { segment, seq } = e.data;
    const prev = last.get(segment);
    if (segment && seq) last.set(segment, seq);
    return Math.max(0, seq - (prev ?? seq) - 1 || 0);
  });
}
function traceGraph(rows, review, active) {
  const groups = Object.fromEntries(Object.keys(stages).map((s) => [s, []]));
  const back = [],
    edges = new Map();
  let prior = -1,
    priorStage;
  const index = Object.keys(stages);
  rows.forEach((e, i) => {
    const s = stageOf(e);
    if (!s) return;
    const next = index.indexOf(s);
    if (next < prior && s !== "request") back.push(i);
    if (prior !== -1 && next !== prior) {
      const key = prior + "-" + next;
      if (!edges.has(key)) edges.set(key, { from: prior, to: next, count: 0 });
      edges.get(key).count++;
    }
    prior = index.indexOf(s);
    groups[s].push(i);
    priorStage = s;
  });
  const end = rows.findLast((e) => e.kind === "end");
  const nodes = Object.entries(groups).map(([s, ids], i) => {
    const alerts = ids.filter((id) => blocked(rows[id]));
    const mismatch = review?.first_mismatch === s;
    const text = mismatch
      ? "첫 이탈"
      : alerts.length
        ? `이상 ${alerts.length}건`
        : ids.length
          ? `${ids.length}건`
          : "기록 없음";
    return `<button class="station ${edges.has(i + "-" + (i + 1)) ? "linked" : ""} ${alerts.length || mismatch ? "warn" : ""}" data-event="${alerts[0] ?? ids[0] ?? ""}" ${ids.length ? "" : "disabled"} aria-pressed="${ids.includes(active)}"><span>${i + 1}</span>${stages[s]}<small>${text}</small></button>`;
  });
  const arcs = [...edges.values()].filter((edge) => edge.to !== edge.from + 1);
  const loops = arcs.length
    ? `<svg viewBox="0 0 960 42" role="img" aria-label="다른 단계로 건너뛰거나 돌아간 경로">${arcs
        .map(({ from, to, count }) => {
          const a = 80 + 160 * from,
            b = 80 + 160 * to,
            depth = 5 + 4 * Math.abs(to - from) + (to < from ? 12 : 0),
            color = to < from ? "#c45445" : "#6485bf";
          return `<path d="M${a} 0 V${depth - 4}q0 4 ${to > from ? 4 : -4} 4 H${b + (to > from ? -4 : 4)}Q${b} ${depth} ${b} ${depth - 4}V2 m-4 5 4-6 4 6" fill="none" stroke="${color}" stroke-width="1.6"><title>${stages[index[from]]} → ${stages[index[to]]} · ${count}회</title></path>`;
        })
        .join("")}</svg>`
    : "";
  return `<div class="rail-wrap"><div class="rail">${nodes.join("")}${loops}</div></div>
    <div class="row under"><span>${back.length ? `<button class="text" data-event="${back[0]}">↶ 앞 단계로 ${back.length}회 이동</button>` : "앞 단계로 돌아간 기록 없음"}</span>
    <span>${end ? `종료 주체 ${esc(end.data.by)} · ${esc(end.data.reason || end.data.status)}` : `<b class="bad">${priorStage ? label(stages, priorStage) + " 이후 " : ""}종료 기록 없음</b>`}</span></div>`;
}
function reviewForm(review) {
  const pending = review?.verdict ?? "unreviewed";
  return `<form id="review" class="tools">
    <label>목표 검토<select name="verdict">${options(verdicts, pending)}</select></label>
    <label>첫 이탈<select name="first_mismatch" ${pending === "missed" ? "" : "disabled"}>${options(stages, review?.first_mismatch, "미지정")}</select></label>
    <label>원인<select name="cause" ${pending === "missed" ? "" : "disabled"}>${options(causes, review?.cause, "미지정")}</select></label>
    <button class="primary">검토 저장</button></form>
    <form id="note" class="tools" autocomplete="off"><input spellcheck="false" aria-label="검토 메모" name="text" placeholder="예상 동작, 실제 결과, 확인한 원인 또는 수정 PR" maxlength="2000" required><button>메모 추가</button></form>`;
}
function overviewLine(key, val) {
  return `<div><small>${key}</small><p>${esc(val)}</p></div>`;
}
function describe(rows, i) {
  const e = rows[i],
    d = e.data;
  const visible = Object.entries({
    시각: date(e.at),
    단계: stages[stageOf(e)],
    모델: d.model,
    역할: e.role,
    Skill: e.skill,
    Playbook: e.guide,
    동작: d.op || d.name,
    "처리 시간": d.duration_ms == null ? null : ms(d.duration_ms),
    상태: d.status,
    사유: d.reason || d.error_code,
    배포: e.release,
    순번: d.seq,
  }).filter(([, v]) => v != null);
  const neighbors = rows.flatMap((n, j) =>
    j !== i &&
    ((d.command_id && n.data.command_id === d.command_id) ||
      (d.call_id && (d.call_id === n.data.call_id || d.call_id === n.data.parent_call_id)) ||
      (d.parent_call_id && d.parent_call_id === n.data.call_id))
      ? [`<button class="text" data-event="${j}">#${j + 1} ${label(eventLabel, n.kind)}</button>`]
      : [],
  );
  const summary = [
    ["메시지", d.message],
    ["앞 대화", d.previous?.messages ?? d.history],
    ["모델 입력", d.messages],
    ["화면", d.screen],
    ["허용 동작", d.allowed_actions],
    ["모델 응답", d.reply],
    ["결과", d.result],
    ["명령 인자", d.args],
    ["메모", d.text],
  ].filter(([, v]) => v != null);
  return `<h3>#${i + 1} ${label(eventLabel, e.kind)}</h3>
    <dl class="props">${visible.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
    ${neighbors.length ? `<p>연결된 호출 ${neighbors.join(" · ")}</p>` : ""}
    ${summary.map(([k, v]) => overviewLine(k, typeof v === "string" ? v : JSON.stringify(v, null, 2))).join("")}
    <details ${summary.length ? "" : "open"}><summary>저장된 이벤트 원문</summary><pre>${esc(JSON.stringify(d, null, 2))}</pre></details>`;
}
function traceBody(id, rows, active, query = "", scope = "") {
  const request = rows.find((e) => e.kind === "request"),
    end = rows.findLast((e) => e.kind === "end");
  const review = rows.findLast((e) => e.kind === "note" && e.data.review)?.data.review;
  const missing = sequence(rows);
  const notes = rows.filter((e) => e.kind === "note");
  const requestKey = rows.find((e) => e.data.request_key)?.data.request_key;
  const filters = { alert: "거절·실패·누락", ...stages, note: "검토 메모" };
  const included = rows.flatMap((e, i) => {
    const ok =
      !scope ||
      (scope === "alert"
        ? blocked(e) || missing[i]
        : scope === "note"
          ? e.kind === "note"
          : stageOf(e) === scope);
    return ok && (!query || JSON.stringify(e).toLowerCase().includes(query.toLowerCase())) ? [i] : [];
  });
  if (!included.includes(active)) active = included[0] ?? -1;
  return `<div class="pair">${overviewLine("요청", request?.data.message ?? "기록 없음")}${overviewLine("최종 답변", end?.data.message ?? "기록 없음")}</div>
    ${traceGraph(rows, review, active)}
    <div class="trace-grid">
      <div class="timeline"><div class="controls"><select id="event-scope" aria-label="이벤트 필터">${options(filters, scope, `전체 ${rows.length}건`)}</select>
        <input type="search" autocomplete="off" spellcheck="false" id="event-search" placeholder="이 실행에서 찾기" aria-label="이 실행에서 찾기" value="${esc(query)}"></div>
        <div class="events">${
          included
            .map((i) => {
              const e = rows[i];
              return `${missing[i] ? `<div class="bad">순번 ${missing[i]}개 누락</div>` : ""}<button data-event="${i}" aria-pressed="${active === i}" class="${blocked(e) ? "warn" : ""}"><span>${String(i + 1).padStart(2, "0")}</span>
            <span>${label(eventLabel, e.kind)}<small>${clue(e)}</small></span><small>${e.data.duration_ms != null ? ms(e.data.duration_ms) : date(e.at).slice(-8)}</small></button>`;
            })
            .join("") || '<p class="muted">해당 이벤트 없음</p>'
        }</div></div>
      <div class="evidence">${active === -1 ? "" : describe(rows, active)}</div>
    </div>
    <div class="review"><div class="row"><h2>검토 기록</h2><div class="controls">${requestKey ? `<button class="text" data-related="${esc(requestKey)}">같은 요청 키로 찾기</button>` : ""}<button class="text" data-cloud="${esc(id)}">CloudWatch에서 찾기 →</button></div></div><div id="related"></div>
    ${reviewForm(review)}
    ${
      notes.length
        ? `<details><summary>이전 검토와 메모 ${notes.length}건</summary>${notes
            .reverse()
            .map((n, i) => overviewLine("기록 " + (notes.length - i), n.data.text))
            .join("")}</details>`
        : ""
    }
    </div>`;
}
function initialEvent(rows) {
  const review = rows.findLast((e) => e.kind === "note" && e.data.review)?.data.review;
  const index = review?.first_mismatch;
  const start = rows.findIndex((e) => stageOf(e) === index && blocked(e));
  if (start !== -1) return start;
  const match = rows.findIndex((e) => stageOf(e) === index);
  return match !== -1 ? match : Math.max(0, rows.findIndex(blocked));
}
export { traceBody, initialEvent };

// CloudWatch 진단 표본은 동의 기반 원문과 따로 다룬다. 로그 순번은 구간 안에서만 고유하다.
const diagnosticNames = {
  task: "실행",
  model: "행동 판단",
  tool: "도구 실행",
  llm: "모델 요청",
  approval: "사용자 승인",
  clarification: "추가 질문",
  plan: "웹 동작 판단",
  action: "웹 동작",
  verify: "결과 확인",
  checkpoint: "상태 저장",
  cleanup: "정리",
  activity: "활동 저장",
  settlement: "비용 정산",
  budget: "예산",
  memory: "기억 처리",
  memory_load: "기억 조회",
  memory_write: "기억 저장",
  public_select: "공공데이터 선택",
  speech: "음성 합성",
  phone_dial: "전화 발신",
  phone_result_wait: "전화 결과 대기",
  device_response_wait: "기기 응답 대기",
  search_api_wait: "웹 검색 API 응답 대기",
  public_api_wait: "공공데이터 API 응답 대기",
  calendar_api_wait: "캘린더 API 응답 대기",
  slot_reacquire_wait: "실행 슬롯 재확보 대기",
  scheduler: "정기 확인",
  collect: "수집",
  mail_classify: "메일 분류",
  mail_group: "메일 묶기",
  mail_compare: "메일 비교",
  check_time: "기한 확인",
  decision_7c: "채팅 조회 판단",
};
const roleNames = {
  mobile_plan: "기기 동작 판단",
  browser_plan: "웹 탐색 판단",
  tool_select: "도구 선택",
  agent: "대화 판단",
  chat: "일반 대화",
  answer: "답변 작성",
  reason: "추론",
  synthesize: "결과 종합",
  memory_select: "기억 선택",
  memory_extract: "기억 추출",
  phone_draft: "전화 초안",
  notice_read: "알림 읽기",
  mail_classify: "메일 분류",
  mail_group: "메일 묶기",
  mail_compare: "메일 비교",
  mail_summary: "메일 요약",
  propose: "제안 생성",
};
const toolNames = {
  browser_use: "웹 탐색",
  get_schedule: "일정 조회",
  make_phone_call: "전화 걸기",
  public_data: "공공데이터",
  update_calendar_event: "일정 변경",
  web_search: "웹 검색",
  other: "기타 도구",
};
const nameOf = (map, key) => (Object.hasOwn(map, key) ? map[key] : key);
export function diagnosticLabel(e) {
  return [nameOf(diagnosticNames, e.stage), nameOf(roleNames, e.role), nameOf(toolNames, e.tool_name)]
    .filter(Boolean)
    .join(" · ");
}
const problemStates = new Set([
  "failed",
  "warning",
  "deferred",
  "exhausted",
  "throttled",
  "queue_timeout",
  "interrupted",
]);
export const issue = (e) =>
  !!e.error_code || problemStates.has(e.status) || ["partial", "failed"].includes(e.tool_outcome);
const retry = (e) => e.stage === "llm" && e.attempt > 1;
const measured = (n) => Number.isFinite(n) && n >= 0;
const hasStart = (e) => e.stage === "task" && e.status === "started";
const terminal = (e) => e.stage === "task" && ["completed", "failed", "cancelled"].includes(e.status);
function stepKey(e) {
  // 서버 지표의 세부 역할 분기에 쓰이는 응답 형식은 진단 로그에 없다.
  if (e.stage === "llm") return e.role ? "llm." + e.role : null;
  if (e.stage === "tool") return "tool." + (e.tool_name || "other");
  return e.stage;
}
function gapsBefore(events) {
  const previous = new Map();
  return events.map(({ segment_id, sequence }) => {
    const last = previous.get(segment_id);
    previous.set(segment_id, sequence);
    return last === undefined ? 0 : Math.max(0, sequence - last - 1);
  });
}
// 서버는 UTC ISO 문자열을 내려 준다. Date.parse가 잘라낸 밀리초 미만도 정렬에 반영한다.
function chronological(a, b) {
  return Date.parse(a) - Date.parse(b) || (a < b ? -1 : a > b ? 1 : 0);
}
function summarizeRun(id, rows) {
  const events = [...rows.values()].sort((a, b) => chronological(a.at, b.at) || a.sequence - b.sequence);
  const end = events.findLast(terminal);
  const standalone = !events.some((e) => e.stage === "task");
  const gaps = gapsBefore(events).reduce((total, n) => total + n, 0);
  const slow = events.reduce(
    (winner, e) =>
      e.stage !== "task" && measured(e.duration_ms) && (!winner || e.duration_ms > winner.duration_ms)
        ? e
        : winner,
    null,
  );
  const priced = events.filter((e) => e.stage === "llm" && measured(e.cost_nano_usd));
  return {
    id,
    events,
    first: events[0].at,
    last: events.at(-1).at,
    status: end?.status ?? "unknown",
    duration: measured(end?.duration_ms) ? end.duration_ms : null,
    slow,
    issues: events.filter(issue).length,
    steps: [...new Set(events.map(stepKey).filter(Boolean))],
    gaps,
    standalone,
    partial: !end || !events.some(hasStart) || gaps > 0,
    retries: events.filter(retry).length,
    cost: priced.length ? priced.reduce((sum, e) => sum + e.cost_nano_usd, 0) / 1e9 : null,
  };
}
export function diagnosticRuns(events) {
  const groups = new Map();
  for (const e of events ?? []) {
    if (
      !e?.run_id ||
      !e.segment_id ||
      !Number.isSafeInteger(e.sequence) ||
      e.sequence < 1 ||
      !Number.isFinite(Date.parse(e.at))
    )
      continue;
    if (!groups.has(e.run_id)) groups.set(e.run_id, new Map());
    const rows = groups.get(e.run_id);
    const key = e.segment_id + "/" + e.sequence;
    if (!rows.has(key)) rows.set(key, e);
  }
  return Array.from(groups, ([id, rows]) => summarizeRun(id, rows)).sort((a, b) =>
    chronological(b.last, a.last),
  );
}

const stageName = (e) => esc(diagnosticLabel(e));
const eventState = (e) =>
  [e.status, e.tool_outcome]
    .filter(Boolean)
    .map((s) => label(statusNames, s))
    .join(" · ");
const highlight = (run, e) => (issue(e) ? " warn" : "") + (e === run.slow ? " slow" : "");
const dollars = (n) => (measured(n) ? "$" + number(n, 9) : "미확인");
function diagnosticFlow(run, gaps) {
  // 긴 실행의 중간을 생략할 때 서로 이어진 단계로 보이지 않게 한다.
  const { events, slow } = run;
  const indices = new Set([0, events.length - 1]);
  for (const i of [events.findIndex(issue), events.indexOf(slow), events.findIndex(retry)]) {
    if (i < 0) continue;
    for (const j of [i - 1, i, i + 1]) if (events[j]) indices.add(j);
  }
  for (let i = 1; i < events.length && indices.size < 8; i++) indices.add(i);
  const nodes = [...indices]
    .sort((a, b) => a - b)
    .map((i, position, order) => {
      const e = events[i],
        prior = order[position - 1];
      const arrow = !position
        ? ""
        : i > prior + 1
          ? `<i>… ${i - prior - 1}건 생략</i>`
          : gaps[i]
            ? `<i class="bad">순번 ${number(gaps[i])}개 누락</i>`
            : e.segment_id !== events[prior].segment_id
              ? "<i>구간 전환</i>"
              : '<i aria-hidden="true">→</i>';
      return `${arrow}<button type="button" data-jump="${i}" class="diag-node${highlight(run, e)}">#${i + 1} ${stageName(e)}
      <small>${eventState(e)}${retry(e) ? " · 재시도" : ""}${e === slow ? " · 최장" : ""}</small></button>`;
    });
  return `<div class="diag-flow" role="group" aria-label="주요 이벤트 관측 순서">${nodes.join("")}</div>`;
}

function diagnosticTimeline(run, gaps) {
  const segments = new Map(),
    calls = new Map();
  run.events.forEach((e, i) => {
    if (!segments.has(e.segment_id)) segments.set(e.segment_id, segments.size + 1);
    if (e.call_id && !calls.has(e.call_id)) calls.set(e.call_id, i + 1);
  });
  const prop = (k, v) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`;
  const lines = run.events.map((e, i) => {
    const segment = segments.get(e.segment_id);
    const parent = calls.get(e.parent_call_id);
    const attempt =
      e.stage !== "llm" || e.attempt == null
        ? null
        : e.attempt === 0
          ? "전송 전 중단"
          : `${retry(e) ? "재시도 · " : ""}${number(e.attempt)}차 전송`;
    const context = [
      `구간 ${segment} · 순번 ${number(e.sequence)}`,
      e.tool_name,
      e.model_id,
      e.role,
      attempt,
      parent ? `상위 호출 #${parent}` : e.parent_call_id ? "상위 호출 미관측" : null,
      e.error_code,
      e === run.slow && run.events.length > 1 ? "최장" : null,
    ]
      .filter(Boolean)
      .map(esc)
      .join(" · ");
    const fields = [
      ["기록 시각 · 한국 시간", date(e.at)],
      ["단계", e.stage],
      ["상태", e.status],
      ["모델", e.model_id],
      ["역할", e.role],
      ["도구", e.tool_name],
      ["도구 결과", e.tool_outcome],
      ["오류 코드", e.error_code],
      ["호출 순서", e.call_index],
      ["단계 번호", e.step],
      ["전송", attempt],
      ["대기", measured(e.wait_ms) ? time(e.wait_ms) : null],
      ["모델 응답", measured(e.sdk_ms) ? time(e.sdk_ms) : null],
      ["입력 토큰", e.input_tokens],
      ["출력 토큰", e.output_tokens],
      ["추정 비용", measured(e.cost_nano_usd) ? dollars(e.cost_nano_usd / 1e9) : null],
      ["구간 ID", e.segment_id],
      ["호출 ID", e.call_id],
      ["상위 호출 ID", e.parent_call_id],
    ];
    const gap = gaps[i] ? `<p class="diag-gap">구간 ${segment}에서 순번 ${number(gaps[i])}개 누락</p>` : "";
    const duration = measured(e.duration_ms) ? time(e.duration_ms) : "—";
    const maxTime = run.slow?.duration_ms;
    const bar =
      e.stage !== "task" && measured(e.duration_ms) && maxTime > 0
        ? `<svg class="duration" viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true"><rect width="100" height="6"/><rect width="${(e.duration_ms * 100) / maxTime}" height="6"/></svg>`
        : "";
    return `<li class="${highlight(run, e).trim()}">${gap}<details${run.events.length === 1 ? " open" : ""}>
      <summary><time datetime="${esc(e.at)}">${esc(date(e.at).slice(-8))}</time>
        <span><strong>#${i + 1} ${stageName(e)}</strong><small>${context}</small></span>
        <b>${eventState(e)}</b><em>${duration}${bar}</em></summary>
      <dl class="props">${fields
        .filter(([, v]) => v != null)
        .map(([k, v]) => prop(k, v))
        .join("")}</dl>
      <button type="button" class="text inspect-event" data-inspect="${i}">이 단계의 메시지·명령어 보기</button>
    </details></li>`;
  });
  return `<ol class="diag-timeline" aria-label="진단 이벤트 시간순">${lines.join("")}</ol>`;
}

export function diagnosticDetail(run) {
  if (!run?.events?.length) return '<p class="server-note">조회한 범위에 진단 이벤트가 없습니다.</p>';
  const { events, slow } = run;
  const gaps = gapsBefore(events);
  const firstIssue = events.find(issue);
  const position = (e) => `#${events.indexOf(e) + 1} ${stageName(e)}`;
  const caution = [
    !run.standalone && !events.some(hasStart) && "시작 미확인",
    !run.standalone && !events.some(terminal) && "종료 미확인",
    run.gaps > 0 && `구간 내 순번 ${number(run.gaps)}개 누락`,
  ].filter(Boolean);
  const state = run.standalone
    ? events.length === 1
      ? "단독 관측"
      : "실행 경계 미관측"
    : run.status === "unknown"
      ? "종료 미확인"
      : label(statusNames, run.status);
  const notice = run.standalone
    ? "실행 경계 미관측 · 사용자 요청이나 실행 결과는 확인할 수 없습니다."
    : "일부 기록만 표시";
  const kpi = (name, value) => `<div><dt>${name}</dt><dd>${value}</dd></div>`;
  return `<section class="diag-detail">
    <dl class="kpis">${kpi("서버 상태", state)}${kpi("실행 시간", time(run.duration))}
      ${kpi("이상 이벤트", number(run.issues) + "건")}${kpi("모델 재시도", number(run.retries) + "회")}
      ${kpi("관측 비용 · 추정", run.cost > 0 && run.cost < 0.0001 ? "$0.0001 미만" : dollars(run.cost))}</dl>
    ${run.partial || caution.length ? `<p class="server-note">${notice}${caution.length ? " · " + caution.join(" · ") : ""}</p>` : ""}
    <div class="diag-summary">
      ${firstIssue ? `<p class="bad"><strong>첫 이상</strong> · ${position(firstIssue)} · ${eventState(firstIssue)} ${esc(firstIssue.error_code ?? "")} <button class="text" data-inspect="${events.indexOf(firstIssue)}">첫 이상 원문</button></p>` : ""}
      ${slow ? `<p><strong>${events.length === 1 ? "관측 시간" : "가장 오래 걸린 단계"}</strong> · ${position(slow)} · ${time(slow.duration_ms)}${["approval", "clarification"].includes(slow.stage) ? " · 사용자 응답 대기" : ""} <button class="text" data-inspect="${events.indexOf(slow)}">${events.length === 1 ? "해당 단계" : "최장 단계"} 원문</button></p>` : ""}
    </div>
    ${events.length > 1 ? diagnosticFlow(run, gaps) : ""}
    <div class="row"><h2>진단 이벤트 ${number(events.length)}건</h2><small>한국 시간 · 관측 순서 · 행을 펼쳐 호출 관계 확인</small></div>
    <p class="muted">CloudWatch 표본 기준입니다. 막대는 가장 긴 하위 단계 대비 소요 시간입니다. 중첩된 호출은 시간이 겹칠 수 있습니다.</p>
    ${diagnosticTimeline(run, gaps)}
  </section>`;
}

// 하나의 run_id로 조회한 기록만 받는다. 두 기록 체계의 시각·구간·순번은 연결 키가 아니다.
const callUUID = (value) =>
  typeof value === "string" && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value)
    ? value.toLowerCase()
    : null;
function inspectMatch(rows, event) {
  const scope = {
    kind: "run",
    message: event
      ? "같은 실행의 기록입니다. 선택한 단계에 직접 대응하는 기록을 확인하지 못했습니다."
      : "동의한 범위에서 수집한 기록을 저장 순서대로 표시합니다.",
  };
  if (!event) return scope;
  const call = callUUID(event.call_id);
  const model = event.stage === "llm";
  if (call && (model || event.stage === "tool")) {
    const matches = rows.filter(
      ({ kind, data }) =>
        kind === (model ? "model" : "tool") &&
        callUUID(data.call_id) === call &&
        (!model ||
          (Number.isSafeInteger(event.attempt) && event.attempt >= 0 && data.attempt === event.attempt)),
    );
    if (matches.length === 1)
      return {
        kind: "exact",
        row: matches[0],
        message: model
          ? "선택한 모델 호출의 ID와 전송 차수가 일치합니다."
          : "선택한 도구 호출의 ID가 일치합니다.",
      };
  }
  // 웹 동작은 상위 도구와 연결할 수 있지만 개별 명령에는 진단 호출 ID가 없다.
  const parent = callUUID(event.parent_call_id);
  if (parent && ["plan", "action", "verify"].includes(event.stage)) {
    const matches = rows.filter(({ kind, data }) => kind === "tool" && callUUID(data.call_id) === parent);
    if (matches.length === 1)
      return {
        kind: "parent",
        row: matches[0],
        message: "선택한 단계의 상위 도구를 펼쳤습니다. 개별 동작과 직접 연결된 기록은 없습니다.",
      };
  }
  if (call && ["model", "plan", "tool"].includes(event.stage)) {
    const children = rows.filter(
      ({ kind, data }) => ["model", "api"].includes(kind) && callUUID(data.parent_call_id) === call,
    );
    if (children.length)
      return {
        kind: "children",
        row: children.length === 1 ? children[0] : null,
        message: `선택한 단계에 연결된 하위 호출 기록 ${number(children.length)}건입니다. 개별 전송과의 일치는 확인할 수 없습니다.`,
        children: new Set(children),
      };
  }
  return scope;
}

const speakerNames = {
  user: "사용자",
  human: "사용자",
  assistant: "아이리스",
  ai: "아이리스",
  AIMessageChunk: "아이리스",
  system: "시스템",
  tool: "도구",
};
const inspectStates = {
  ...statusNames,
  tool_completed: "호출 완료",
  tool_failed: "호출 실패",
  tool_cancelled: "호출 취소",
  received: "수신",
  blocked: "차단",
  filtered: "필터 적용",
  issued: "발급",
  applied: "적용",
  discarded: "폐기",
  observed: "관찰",
  sent: "전송",
  error: "오류",
  omitted: "생략",
  included: "입력 준비",
  empty: "결과 없음",
};
const omittedTypes = new Set([
  "image",
  "image_url",
  "input_image",
  "file",
  "input_file",
  "audio",
  "media",
  "document",
]);
function displayedValue(key, value) {
  if (key === "encrypted_content") return undefined;
  if (/(?:password|passwd|passcode|secret|api[_-]?key|token|authorization|otp)$/i.test(key)) return "[가림]";
  if (value?.omitted === true || omittedTypes.has(value?.type)) return "[첨부 생략]";
  return value;
}
function inspectField(title, value) {
  if (value == null || value === "") return "";
  const text = typeof value === "string" ? value : JSON.stringify(value, displayedValue, 2);
  const body = `<pre>${esc(text)}</pre>`;
  if (text.length > 1200 || text.split("\n", 18).length >= 18)
    return `<details class="inspect-fold"><summary>${esc(title)} · ${number(text.length)}자</summary>${body}</details>`;
  return `<div class="inspect-field"><b>${esc(title)}</b>${body}</div>`;
}
function inspectTurn(message) {
  if (typeof message === "string") return inspectField("본문", message);
  if (!message) return "";
  if (displayedValue("", message) === "[첨부 생략]") return inspectField("첨부", "[첨부 생략]");
  const role = message.type || message.role;
  const name = [nameOf(speakerNames, role), message.name].filter(Boolean).map(esc).join(" · ");
  const content = message.content ?? message.text;
  const blocks = Array.isArray(content)
    ? content
        .map((part) =>
          displayedValue("", part) === "[첨부 생략]"
            ? "[첨부 생략]"
            : (part?.text ?? (typeof part === "string" ? part : JSON.stringify(part, displayedValue, 2))),
        )
        .join("\n")
    : content;
  const body =
    inspectField("본문", blocks) +
    inspectField("요청한 도구", message.tool_calls?.length ? message.tool_calls : null) +
    inspectField(
      "형식 오류가 있는 호출",
      message.invalid_tool_calls?.length ? message.invalid_tool_calls : null,
    ) +
    inspectField("도구 응답 ID", message.tool_call_id);
  return `<div class="inspect-turn"><small>${name}</small>${body || inspectField("내용", message)}</div>`;
}
function inspectTurns(title, messages, previous = false) {
  const values = Array.isArray(messages) ? messages : messages == null ? [] : [messages];
  if (!values.length) return "";
  const prefix = previous ? values : values.slice(0, -1);
  const folded = prefix.length
    ? `<details class="inspect-fold"><summary>${title} · 앞선 메시지 ${number(prefix.length)}건</summary>${prefix.map(inspectTurn).join("")}</details>`
    : "";
  if (previous) return folded;
  return `<div class="inspect-field"><b>${title}</b>${folded}${inspectTurn(values.at(-1))}</div>`;
}
function inspectPayload({ kind, data: d }) {
  const field = inspectField;
  switch (kind) {
    case "request":
      return (
        inspectTurns("앞 대화", d.previous?.messages, true) +
        field("요청 원문", d.message) +
        field("허용한 앱", d.mobile)
      );
    case "model":
      return (
        inspectTurns("모델 입력", d.messages) +
        field("사용 가능한 도구", d.tools?.length ? d.tools : null) +
        (inspectTurns("모델 응답", d.reply) || '<p class="muted">기록된 모델 응답이 없습니다.</p>')
      );
    case "tool":
      return (
        field("명령 인자", d.args) +
        (field("도구 응답", d.result) || '<p class="muted">기록된 도구 응답이 없습니다.</p>')
      );
    case "command":
      return field("기기 명령 인자", d.args);
    case "wait":
      return field("승인 요청", d.approval) + field("추가 질문", d.question);
    case "decision":
      return field("사용자 답변", d.answer) + field("수정한 항목", d.edits);
    case "end":
      return field(typeof d.message === "object" ? "처리 결과" : "최종 답변", d.message);
    case "note":
      return field("검토 메모", d.text || d.review);
    default:
      return "";
  }
}
const inspectProps = {
  source: "요청 출처",
  input_type: "입력 형식",
  files: "첨부 수",
  by: "처리 주체",
  reason: "사유",
  error_code: "오류 코드",
  failure_code: "실패 코드",
  outcome: "도구 결과",
  http_status: "HTTP 상태",
  answer: "응답 형식",
  app: "앱",
  screen_rev: "화면 버전",
  intent_rev: "지시 버전",
  turn_id: "관찰 번호",
  target_index: "선택한 항목",
  items: "화면 항목",
  actions: "동작",
  actions_removed: "제외한 동작",
  scroll_directions_removed: "제외한 스크롤 방향",
  index: "웹 대상 번호",
  step: "웹 단계",
  state: "화면 상태",
  links: "링크 수",
  controls: "조작 항목 수",
  frames: "프레임 수",
  tool_calls: "도구 호출 수",
  model_calls: "모델 호출 수",
  stage: "처리 단계",
  size: "파일 크기(B)",
  media_type: "파일 형식",
  pages: "페이지 수",
  command_id: "명령 ID",
  call_id: "호출 ID",
  parent_call_id: "상위 호출 ID",
};
function inspectMetadata(row) {
  const fields = [
    ["역할", row.role],
    ["Skill", row.skill],
    ["Playbook", row.guide],
  ];
  for (const [key, title] of Object.entries(inspectProps)) {
    if (key === "answer" && row.kind !== "model") continue;
    fields.push([title, row.data[key]]);
  }
  const list = fields
    .filter(([, v]) => v != null && v !== "" && typeof v !== "object")
    .map(([key, v]) => `<div><dt>${key}</dt><dd>${esc(v)}</dd></div>`)
    .join("");
  return list ? `<dl class="props">${list}</dl>` : "";
}

export function inspectRecords(rows, event = null) {
  if (!rows?.length) return '<p class="server-note">조회할 수 있는 상세 기록이 없습니다.</p>';
  const match = inspectMatch(rows, event);
  const first = rows.find((row) => row.kind === "request") || rows[0];
  const last = rows.findLast((row) => row.kind === "end");
  const items = rows.map((row, index) => {
    const { kind, data: d } = row;
    const exact = match.kind === "exact" && match.row === row;
    const open = match.row ? row === match.row : row === first || row === last;
    const heading = [
      kind === "request" && d.source !== "user" ? "요청" : nameOf(eventLabel, kind),
      d.model,
      d.name,
      d.op,
    ]
      .filter(Boolean)
      .map(esc)
      .join(" · ");
    const context = [
      exact ? "선택한 호출" : match.children?.has(row) ? "하위 호출" : match.row === row ? "상위 도구" : null,
      Number.isSafeInteger(d.attempt) ? (d.attempt ? `${d.attempt}차 전송` : "전송 전 중단") : null,
      nameOf(inspectStates, d.status),
      measured(d.duration_ms) ? time(d.duration_ms) : null,
      row.at ? date(row.at) : null,
    ]
      .filter(Boolean)
      .map(esc)
      .join(" · ");
    return `<details class="inspect-row${exact ? " is-match" : ""}" data-kind="${esc(kind)}"${exact ? " data-inspect-focus" : ""}${open ? " open" : ""}>
      <summary><span>${index + 1}</span><strong>${heading}</strong><small${blocked(row) ? ' class="bad"' : ""}>${context}</small></summary>
      <div class="inspect-body">${inspectPayload(row)}${inspectField("오류", d.error)}${inspectMetadata(row)}</div>
    </details>`;
  });
  return `<section class="inspect-records" aria-label="동의한 실행의 상세 기록">
    <p class="inspect-match" data-match="${match.kind}">${match.message}</p>${items.join("")}
  </section>`;
}
