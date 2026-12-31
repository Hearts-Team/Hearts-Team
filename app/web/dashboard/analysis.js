import {
  esc,
  num,
  pct,
  ms,
  stages,
  routes,
  verdicts,
  statuses,
  causes,
  dimensions,
  label,
  options,
  table,
} from "./shared.js";
function kpi(key, value, sub, cls = "") {
  return `<div><dt>${key}</dt><dd class="${cls}">${value}</dd><small>${sub}</small></div>`;
}
function totals(d) {
  const { passed, missed, unknown, unreviewed } = d.reviews;
  return `<dl class="kpis">
  ${kpi("기록된 실행", num(d.runs), `이벤트 ${num(d.events)}건`)}
  ${kpi("서버 완료율", pct(d.statuses.completed || 0, d.runs), `실패 ${num(d.statuses.failed || 0)}건`)}
  ${kpi("검토 달성률", pct(passed, passed + missed), `달성 ${num(passed)} · 미달 ${num(missed)}`)}
  ${kpi("종료 미확인", num(d.missing_end), `누락된 순번 ${num(d.gaps)}개`)}
  ${kpi("소요 시간 P95", ms(d.p95_ms), `중앙값 ${ms(d.p50_ms)}`)}
  </dl>
  <details class="defs"><summary>집계 기준</summary>
    <p>기간 안에 기록된 실행 ID 기준입니다. 별도 ID로 남은 경로 판정과 본 실행은 따로 셉니다. 첨부만 있는 기록 ${num(d.uploads)}건은 실행에서 제외합니다.</p>
    <p>서버 완료율은 전체 중 completed 비율입니다. 검토 달성률은 사람이 판정한 달성 ÷ (달성 + 미달)입니다. 보류 ${num(unknown)}건과 미검토 ${num(unreviewed)}건은 제외합니다.</p>
    <p>P95는 관측값 중 95%가 이 시간 안에 끝났다는 뜻입니다. 요청부터 종료까지 잰 실행 ${num(d.timed)}건을 사용합니다. 단계별 시간은 소요 시간이 기록된 이벤트만 포함합니다. 종료 미확인에는 진행 중이거나 기록이 끊긴 경우도 포함됩니다.</p><p>실패 · 거절 · 반복은 단계 안에 해당 신호가 있는 실행 수, 재시도는 모델을 다시 호출한 횟수입니다. 한 실행이 여러 단계에 나타날 수 있습니다.</p></details>`;
}
const resultColors = {
  completed: "blue",
  failed: "rose",
  cancelled: "sand",
  canceled: "sand",
  unknown: "slate",
  passed: "teal",
  missed: "rose",
  unreviewed: "slate",
};
const routeColors = { mobile: "blue", browser: "teal", other: "slate" };
function flowchart(d, mode) {
  if (!d.runs) return '<div class="empty">이 조건에 맞는 실행이 없습니다.</div>';
  const isReview = mode === "reviews",
    map = isReview ? verdicts : statuses;
  const left = d.routes.filter((a) => a.runs);
  const allKeys = Array.from(new Set([...Object.keys(map), ...Object.keys(d[mode])]));
  const right = allKeys.filter((k) => d[mode][k] > 0).map((k) => ({ key: k, runs: d[mode][k] }));
  const height = Math.max(254, 44 * right.length + 88);
  const scale = 132 / d.runs;
  // Each unit has the same thickness in all three columns. Labels get their own space.
  function locate(nodes) {
    const taken = nodes.reduce((s, item) => s + Math.max(44, item.runs * scale), 0);
    let y = 0;
    const gap = nodes.length > 1 ? (height - taken) / (nodes.length - 1) : 0;
    return nodes.map((item) => {
      const h = item.runs * scale,
        span = Math.max(44, h);
      const mid = nodes.length === 1 ? height / 2 : y + span / 2;
      y += span + gap;
      return { ...item, h, mid, top: mid - h / 2, offset: mid - h / 2 };
    });
  }
  const l = locate(left),
    r = locate(right);
  let bands = "",
    nodes = "",
    y = (height - 132) / 2;
  function ribbon(x1, x2, y1, y2, n, fill, attrs, txt) {
    const h = n * scale,
      m = (x1 + x2) / 2;
    const path = `M${x1},${y1} C${m},${y1} ${m},${y2} ${x2},${y2} v${h} C${m},${y2 + h} ${m},${y1 + h} ${x1},${y1 + h}Z`;
    return `<path class="ribbon ${fill}" d="${path}" ${attrs}><title>${txt} · ${num(n)}건</title></path>`;
  }
  function node(x, item, fill, title, attrs, w) {
    return `<g class="node ${fill}" tabindex="0" role="button" aria-label="${title} ${num(item.runs)}건" ${attrs}>
      <rect x="${x}" width="7" y="${item.top}" height="${Math.max(item.h, 2)}" rx="2"/>
      <rect class="hit" x="${x - 3}" y="${item.mid - 22}" width="${w}" height="44"/>
      <text x="${x + 16}" y="${item.mid - 4}">${title}</text>
      <text class="counts" x="${x + 16}" y="${item.mid + 16}">${num(item.runs)} <tspan>${pct(item.runs, d.runs)}</tspan></text></g>`;
  }
  const outcomeAttr = (k) => `data-field="${isReview ? "verdict" : "status"}" data-value="${esc(k)}"`;
  for (const a of l) {
    const name = label(routes, a.route),
      attr = `data-route="${esc(a.route)}"`;
    bands += ribbon(94, 235, y, a.top, a.runs, routeColors[a.route], attr, name);
    nodes += `<rect class="bridge ${routeColors[a.route]}" x="241" width="129" y="${a.mid - Math.max(a.h, 44) / 2}" height="${Math.max(a.h, 44)}" ${attr}/>`;
    nodes += node(235, a, routeColors[a.route], name, attr, 135);
    y += a.h;
    for (const b of r) {
      const n = a[mode][b.key];
      if (!n) continue;
      bands += ribbon(
        370,
        573,
        a.offset,
        b.offset,
        n,
        resultColors[b.key] || "sand",
        `${attr} ${outcomeAttr(b.key)}`,
        name + " → " + label(map, b.key),
      );
      a.offset += n * scale;
      b.offset += n * scale;
    }
  }
  for (const b of r)
    nodes += node(573, b, resultColors[b.key] || "sand", label(map, b.key), outcomeAttr(b.key), 145);
  return `<svg class="flowmap" viewBox="0 0 720 ${height + 18}" role="group" aria-label="전체 실행의 경로와 ${isReview ? "검토 결과" : "종료 상태"}. 선 굵기는 실행 수입니다.">
    <g transform="translate(0 9)">${bands}
    <g class="node slate" tabindex="0" role="button" aria-label="모든 조건 해제" data-reset>
    <rect class="hit" x="0" y="${height / 2 - 30}" width="91" height="60"/>
    <rect x="87" y="${(height - 132) / 2}" width="7" height="132" rx="2"/>
    <text x="0" y="${height / 2 - 4}">전체</text><text x="0" y="${height / 2 + 19}" class="total">${num(d.runs)}</text></g>${nodes}</g></svg>`;
}
function bar(value, max, text, accent) {
  const width = max > 0 ? Math.max(0, (value * 100) / max) : 0;
  return `<span class="bar ${accent}"><svg viewBox="0 0 100 8" preserveAspectRatio="none" aria-hidden="true"><rect width="100" height="8" class="track"/><rect width="${width}" height="8"/></svg>${text}</span>`;
}
function bottlenecks(d) {
  const order = (key) => d.stages.filter((a) => a[key] > 0).sort((a, b) => b[key] - a[key])[0];
  const peak = order("p95_ms"),
    miss = order("first_mismatch"),
    repeat = order("repeated"),
    refuse = order("refused");
  const row = (
    name,
    target,
    measure,
    meta,
    by = "stage",
    signal = "",
  ) => `<button ${target ? `data-pick="${by}" data-value="${target.stage}" data-signal="${signal}" data-time="${target === peak && by === "stage" && !signal ? target.p95_ms : ""}"` : "disabled"}>
    <span><small>${name}</small>${target ? label(stages, target.stage) : "관측 없음"}</span>
    <span>${target ? measure : "—"}<small>${target ? meta : ""}</small></span></button>`;
  return `<div class="rank"><h2>주요 병목</h2>
    ${row("가장 긴 P95", peak, ms(peak?.p95_ms), `중앙값 ${ms(peak?.p50_ms)}`)}
    ${row("처음 어긋난 단계", miss, num(miss?.first_mismatch) + "건", `미달의 ${pct(miss?.first_mismatch, d.reviews.missed)}`, "first_mismatch")}
    ${row("행동 반복", repeat, num(repeat?.repeated) + "건", `단계 내 ${pct(repeat?.repeated, repeat?.runs)}`, "stage", "repeated")}
    ${!repeat ? row("거절", refuse, num(refuse?.refused) + "건", `단계 내 ${pct(refuse?.refused, refuse?.runs)}`, "stage", "refused") : ""}
    <button class="forward" data-page="records">실행 기록 보기 <span>→</span></button></div>`;
}
function ladder(d) {
  const max = (k) => Math.max(0, ...d.stages.map((item) => item[k]));
  const maxTime = max("p95_ms"),
    maxLoss = max("first_mismatch");
  const signal = (a, key, n) =>
    `<td><button class="plain" data-pick="stage" data-value="${a.stage}" data-signal="${key}" ${n ? "" : "disabled"}>${num(n)}</button></td>`;
  return table(
    [
      "실행 단계",
      "실행 수",
      "이벤트",
      "실패",
      "거절",
      "반복",
      "재시도",
      "중앙값",
      "소요 시간 P95",
      "첫 이탈 · 검토",
    ],
    d.stages
      .map(
        (a) => `<tr>
    <th scope="row"><button class="step ${a.first_mismatch && a.first_mismatch === maxLoss ? "risk" : ""}" data-pick="stage" data-value="${a.stage}">${stages[a.stage]}</button></th>
    <td>${num(a.runs)}</td><td>${num(a.events)}</td>${signal(a, "failed", a.failed)}${signal(a, "refused", a.refused)}${signal(a, "repeated", a.repeated)}${signal(a, "retry", a.retries)}
    <td>${ms(a.p50_ms)}</td><td title="측정된 이벤트 ${num(a.timed)}건 · P95 이상 걸린 실행 보기"><button class="plain" data-pick="stage" data-value="${a.stage}" data-time="${a.p95_ms ?? ""}" ${a.p95_ms == null ? "disabled" : ""}>${bar(a.p95_ms, maxTime, ms(a.p95_ms), "blue")}</button></td>
    <td><button class="plain" data-pick="first_mismatch" data-value="${a.stage}" ${a.first_mismatch ? "" : "disabled"}>${bar(a.first_mismatch, maxLoss, num(a.first_mismatch), "rose")}</button></td>
    </tr>`,
      )
      .join(""),
    "ladder",
  );
}
function overview(d, mode) {
  return `<section class="summary">${totals(d)}</section>
    <section class="flow"><div class="map">
      <div class="row"><h2>실행 경로</h2><div class="tabs"><button data-mode="statuses" aria-pressed="${mode === "statuses"}">서버 상태</button><button data-mode="reviews" aria-pressed="${mode === "reviews"}">목표 검토</button></div></div>
      <div class="visual">${flowchart(d, mode)}</div></div>${bottlenecks(d)}</section>
    <section class="steps"><div class="row"><h2>단계별 분석</h2><small>첫 이탈은 검토자가 처음 어긋났다고 표시한 단계입니다.</small></div>${ladder(d)}</section>`;
}
function heatmap(d, axis, asRate) {
  const data = d.dimensions[axis] || [];
  const [title, field] = dimensions[axis];
  const metric = (a, s) =>
    asRate && a.runs ? (a.first_mismatch?.[s] || 0) / a.runs : a.first_mismatch?.[s] || 0;
  const max = Math.max(0, ...data.flatMap((a) => Object.keys(stages).map((s) => metric(a, s))));
  return `<section>
    <div class="row"><h2>처음 어긋난 단계</h2><div class="controls">
    <select aria-label="분석 기준" id="axis">${options(Object.fromEntries(Object.entries(dimensions).map(([k, v]) => [k, v[0]])), axis)}</select>
    <div class="tabs"><button data-rate="0" aria-pressed="${!asRate}">건수</button><button data-rate="1" aria-pressed="${asRate}">비율</button></div></div></div>
    <p class="muted">각 행의 실행 수가 분모입니다. 한 실행이 여러 행에 포함될 수 있습니다. 진한 칸일수록 ${asRate ? "해당 단계에서 처음 어긋난 비율이 높습니다." : "해당 단계에서 처음 어긋난 건수가 많습니다."}</p>
    ${
      !data.length
        ? '<p class="empty">선택한 기준에 기록된 항목이 없습니다.</p>'
        : table(
            [title, "실행 수", "이벤트", "서버 실패", "목표 미달", ...Object.values(stages)],
            data
              .map((a) => {
                const attr = `data-pick="${field}" data-value="${esc(a.name)}"`;
                return `<tr><th><button class="text" ${attr}>${axis === "causes" ? label(causes, a.name) : esc(a.name)}</button></th>
      <td>${num(a.runs)}</td><td>${num(a.events)}</td><td>${num(a.failed)}</td><td>${num(a.missed)}</td>
      ${Object.entries(stages)
        .map(([s, stage]) => {
          const v = metric(a, s);
          return `<td><button class="heat l${v ? Math.ceil((5 * v) / max) : 0}" ${attr} data-first="${s}" title="${esc(a.name)} · ${stage}" ${v ? "" : "disabled"}>${asRate ? pct(a.first_mismatch?.[s] || 0, a.runs) : num(v)}</button></td>`;
        })
        .join("")}</tr>`;
              })
              .join(""),
            "matrix",
          )
    }</section>`;
}
export { overview, heatmap };

// This distribution uses only terminal counts. The telemetry ledger has no per-run joins.
function serverOutcomes(task) {
  const done = task.statuses.completed ?? 0;
  const counts = [
    ["완료", done, "blue"],
    ["실패", task.failed, "rose"],
    ["취소", task.cancelled, "sand"],
    ["기타 종료", task.calls - done - task.failed - task.cancelled, "slate"],
  ].filter(([, n]) => n > 0);
  if (!task.calls) return '<div class="empty">종료된 실행이 없습니다.</div>';
  let source = 48,
    dest = 16;
  const bands = counts.map(([name, n, color], i) => {
    const height = (120 * n) / task.calls;
    const y = dest + (counts.length === 1 ? 32 : i * (64 / (counts.length - 1)));
    const mid = y + height / 2;
    const path = `M105 ${source} C212 ${source} 238 ${y} 349 ${y} v${height} C238 ${y + height} 212 ${source + height} 105 ${source + height}Z`;
    source += height;
    dest += height;
    return `<g class="${color}"><path d="${path}" fill-opacity=".45"/><rect x="349" y="${y}" width="7" height="${Math.max(2, height)}" rx="1.5"/>
      <text x="370" y="${mid + 5}">${name}</text><text x="483" y="${mid + 5}" text-anchor="end" font-weight="650">${num(n)}</text><text class="portion" x="558" y="${mid + 5}" text-anchor="end">${pct(n, task.calls)}</text></g>`;
  });
  const description = counts.map(([name, n]) => name + " " + num(n) + "건").join(", ");
  return `<svg viewBox="0 0 570 216" role="img" class="server-map" aria-label="종료 ${num(task.calls)}건 중 ${description}">
   <text x="0" y="100">종료된 실행</text><text x="0" y="127" class="server-count">${num(task.calls)}</text><rect x="98" y="48" width="7" height="120" fill="#9aaac4" rx="2"/>${bands.join("")}</svg>`;
}
export function serverSummary(report, error, expanded) {
  if (!report) return `<p class="server-note" role="alert">서버 전체 지표 · ${esc(error)}</p>`;
  const root = report.steps.find((s) => s.step === "task");
  const top = report.steps
    .filter((s) => s.step !== "task" && s.share > 0)
    .sort((a, b) => b.share - a.share)
    .slice(0, 5);
  const byFailure = report.steps
    .filter((s) => s.step !== "task" && s.failed > 0)
    .sort((a, b) => b.failed - a.failed);
  const period = `${esc(report.start_date)} – ${esc(report.end_date)} · 한국 시간${report.persistent ? "" : " · 서버 시작 이후"}`;
  const data = root
    ? `<dl class="kpis">
    ${kpi("종료된 실행", num(root.calls), "취소 " + num(root.cancelled) + "건 포함")}
    ${kpi("완료율", pct(root.statuses.completed ?? 0, root.calls), "완료 " + num(root.statuses.completed ?? 0) + "건")}
    ${kpi("실패", root.failed ? `<button class="plain bad" data-diagnostic-step="task" data-failures aria-label="실패 ${num(root.failed)}건 · 실행 오류와 경고 보기">${num(root.failed)} ↗</button>` : num(root.failed), root.calls ? "실패율 " + pct(root.failed, root.calls) : "종료 기록 없음", root.failed ? "bad" : "")}
    ${kpi("종료 미확인", num(root.unfinished), "종료 건수에서 제외")}
    ${kpi("소요 시간 P95", ms(root.p95_ms), "중앙값 " + ms(root.p50_ms))}</dl>`
    : '<p class="server-note">이 기간에 전체 실행 지표가 수집되지 않았습니다.</p>';
  const rows = top
    .map(
      (s) =>
        `<tr><th scope="row"><button class="text" data-diagnostic-step="${esc(s.step)}">${esc(s.label)}</button></th><td>${bar(s.share, 1, pct(s.share, 1), "blue")}</td><td>${num(s.calls)}</td><td>${ms(s.self_p95_ms)}</td></tr>`,
    )
    .join("");
  const details = `<div class="server-grid">
    <div><h2>종료 결과</h2><div class="visual">${root ? serverOutcomes(root) : '<div class="empty">종료 결과가 없습니다.</div>'}</div></div>
    <div><div class="row"><h2>처리 시간 상위 단계</h2><a href="#performance">전체 단계 보기 →</a></div>
    ${rows ? table(["단계", "자체 시간 비중", "종료", "자체 P95"], rows) : '<p class="server-note">측정된 단계가 없습니다.</p>'}</div></div>
    <div class="server-failures"><h2>단계별 실패</h2>${
      byFailure
        .slice(0, 5)
        .map(
          (s) =>
            `<button class="text" data-diagnostic-step="${esc(s.step)}" data-failures>${esc(s.label)} <b class="bad">${num(s.failed)}건</b></button>`,
        )
        .join("") || "관측된 실패 없음"
    }</div>
    <small>단계 이름을 누르면 해당 단계의 진단 로그를 볼 수 있습니다. 한 번의 실행에서 여러 단계가 실패할 수 있습니다. 자체 시간은 하위 호출과 사용자 응답 대기를 뺀 시간입니다.</small>`;
  return `<section class="server-summary"><div class="row"><h2>서버 전체</h2><small>${period}</small></div>${data}
    ${expanded ? details : "<details><summary>종료 결과와 병목 보기</summary>" + details + "</details>"}</section>`;
}
