import { esc, ms, date, stages, verdicts, causes, label, options, stageOf } from "./shared.js";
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
    ["앞 대화", d.history],
    ["모델 입력", d.messages],
    ["화면", d.screen],
    ["허용 동작", d.allowed_actions],
    ["모델 응답", d.reply],
    ["결과", d.result],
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
