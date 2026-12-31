import { escape, number, time, table, section, note, toggle, line, statusNames } from "./operations.js";

import { diagnosticRuns, diagnosticLabel, issue as problems } from "./trace.js";
import { options as choices, table as grid } from "./shared.js";

const labels = {
  CPUUtilization: "CPU 사용률",
  CPUCreditBalance: "CPU 크레딧 잔액",
  CPUCreditUsage: "CPU 크레딧 사용",
  InstanceEBSIOPSExceededCheck: "인스턴스 IOPS 한도 초과",
  InstanceEBSThroughputExceededCheck: "인스턴스 처리량 초과",
  VolumeAvgIOPS: "평균 초당 입출력",
  VolumeAvgThroughput: "평균 처리량",
  VolumeStalledIOCheck: "입출력 중단",
  VolumeAvgReadLatency: "평균 읽기 지연",
  VolumeAvgWriteLatency: "평균 쓰기 지연",
  VolumeIOPSExceededCheck: "볼륨 IOPS 한도 초과",
  VolumeThroughputExceededCheck: "볼륨 처리량 초과",
  CacheReadInputTokenCount: "캐시 읽기 토큰",
  CacheWriteInputTokenCount: "캐시 쓰기 토큰",
  EstimatedTPMQuotaUsage: "토큰 할당량 차감 추정치",
  RepositoryPullCount: "이미지 가져오기",
  StatusCheckFailed: "상태 검사 실패",
  NetworkIn: "네트워크 수신",
  NetworkOut: "네트워크 송신",
  VolumeQueueLength: "디스크 대기열",
  VolumeReadOps: "읽기 횟수",
  VolumeWriteOps: "쓰기 횟수",
  VolumeReadBytes: "읽은 용량",
  VolumeWriteBytes: "쓴 용량",
  Invocations: "모델 호출",
  InvocationLatency: "모델 응답 시간",
  InvocationThrottles: "호출 제한",
  InvocationClientErrors: "클라이언트 오류",
  InvocationServerErrors: "서버 오류",
  InputTokenCount: "입력 토큰",
  OutputTokenCount: "출력 토큰",
  IncomingLogEvents: "수집 이벤트",
  IncomingBytes: "수집 용량",
  BucketSizeBytes: "표준 스토리지 사용량",
  NumberOfObjects: "전체 객체 수",
};
const stats = { Average: "평균", Maximum: "최대", Sum: "합계", p95: "P95" };
const messages = {
  disabled: "서버에서 AWS 조회를 사용하지 않습니다.",
  denied: "AWS 조회 권한을 확인하세요.",
  unconfigured: "리전 또는 리소스 설정을 확인하세요.",
  unavailable: "AWS 응답을 받지 못했습니다.",
  partial: "일부 기록만 집계했습니다. 누락된 구간이 있을 수 있습니다.",
};
const lookup = (dict, key) => escape(Object.hasOwn(dict, key) ? dict[key] : key);
const uuid = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
const valid = new RegExp("^" + uuid + "$");
const options = [1, 6, 12, 24];
const windowHours = (hours) => (options.includes(+hours) ? +hours : 6);
const minute = 60000;

function filter({ hours, runId, errorsOnly }) {
  const choices = options
    .map(
      (h) =>
        '<option value="' +
        h +
        '"' +
        (h === windowHours(hours) ? " selected" : "") +
        ">최근 " +
        h +
        "시간</option>",
    )
    .join("");
  return (
    '<form id="cloud-filter"><label>기간 <select name="hours">' +
    choices +
    "</select></label>" +
    '<label>실행 ID <input name="run_id" type="search" maxlength="36" autocomplete="off" spellcheck="false"' +
    ' placeholder="모든 실행" pattern="' +
    uuid +
    '" title="하이픈이 포함된 실행 UUID" value="' +
    escape(runId || "") +
    '"></label>' +
    '<label><input type="checkbox" name="errors_only" value="true"' +
    (errorsOnly ? " checked" : "") +
    "> 오류·경고만</label>" +
    '<button type="submit">조회</button></form>'
  );
}

function stamp(at, seconds = false) {
  const date = new Date(new Date(at).getTime() + 9 * 60 * minute);
  return Number.isFinite(+date)
    ? date
        .toISOString()
        .slice(5, seconds ? 19 : 16)
        .replace("T", " ")
    : "—";
}

function format(value, unit) {
  if (!Number.isFinite(value)) return "—";
  if (unit === "Milliseconds") return time(value);
  if (unit === "Percent") return number(value, 2) + "%";
  if (unit === "Ops/s" || unit === "KiB/s") return number(value, 2) + " " + unit;
  if (unit !== "Bytes") return number(value, 3);
  const i = Math.min(4, Math.floor(Math.log2(Math.max(value, 1)) / 10));
  return number(value / 1024 ** i, 2) + " " + ["B", "KiB", "MiB", "GiB", "TiB"][i];
}

// Keep the time axis fixed across each group. Missing points interrupt the line.
function graph(series, until, hours) {
  const { name, statistic, period_seconds: seconds, unit } = series;
  const interval = seconds * 1000;
  const end = until;
  const daily = seconds === 86400;
  const start = Math.floor((end - (daily ? 72 : hours) * 60 * minute) / interval) * interval;
  const points = series.points
    .map((p) => ({ at: Date.parse(p.at), value: p.value }))
    .filter((p) => Number.isFinite(p.value) && p.at >= start && p.at <= end)
    .sort((a, b) => a.at - b.at);
  const title = lookup(labels, name);
  const heading =
    title +
    " <small>" +
    (daily ? "일" : seconds === 3600 ? "1시간" : seconds === 60 ? "1분" : "5분") +
    " " +
    lookup(stats, statistic) +
    "</small>";
  if (!points.length)
    return "<figure><figcaption>" + heading + "</figcaption>" + note("관측값 없음") + "</figure>";
  const latest = points.at(-1),
    peak = Math.max(...points.map((p) => p.value));
  const alert = peak > 0 && /(?:ExceededCheck|StalledIOCheck|Failed|Errors|Throttles)$/.test(name);
  const value = (n) => format(n, unit);
  const offset = (n) => Number(n.toFixed(2));
  const xy = points.map((p) => ({
    x: offset(5 + 290 * ((p.at - start) / (end - start))),
    y: offset(56 - (49 * p.value) / (peak || 1)),
  }));
  const separated = (i) => !points[i - 1] || points[i].at - points[i - 1].at > interval * 1.5;
  const path = xy.map((p, i) => (separated(i) ? "M" : "L") + p.x + " " + p.y).join("");
  const dots = xy
    .map((p, i) => {
      const isolated = separated(i) && (!points[i + 1] || separated(i + 1));
      if (!isolated && !daily && i !== xy.length - 1) return "";
      return '<circle cx="' + p.x + '" cy="' + p.y + '" r="2.5" fill="currentColor"/>';
    })
    .join("");
  return (
    "<figure" +
    (alert ? ' class="bad"' : "") +
    '><figcaption title="' +
    escape(name) +
    '">' +
    heading +
    "<br><b>" +
    value(latest.value) +
    "</b> <small>" +
    stamp(latest.at) +
    " · 최고 " +
    value(peak) +
    "</small></figcaption>" +
    '<svg viewBox="0 0 300 78" role="img" aria-label="' +
    title +
    " 최근 관측 " +
    stamp(latest.at) +
    " " +
    value(latest.value) +
    '">' +
    '<path d="M5 7H295 M5 31H295 M5 56H295" stroke="currentColor" opacity=".14"/>' +
    '<path d="' +
    path +
    '" stroke="currentColor" stroke-width="1.7" fill="none" stroke-linejoin="round"/>' +
    dots +
    '<g fill="currentColor" opacity=".8" font-size="11"><text x="5" y="73">' +
    stamp(start) +
    '</text><text x="295" y="73" text-anchor="end">' +
    stamp(end) +
    "</text></g></svg></figure>"
  );
}

function metricTable(series) {
  const rows = new Map();
  for (const [index, item] of series.entries()) {
    for (const { at, value } of item.points) {
      const t = Date.parse(at);
      if (!Number.isFinite(t) || !Number.isFinite(value)) continue;
      if (!rows.has(t)) rows.set(t, Array(series.length).fill("—"));
      rows.get(t)[index] = format(value, item.unit);
    }
  }
  if (!rows.size) return "";
  return toggle(
    "시각별 수치",
    table(
      ["한국 시간", ...series.map((item) => lookup(labels, item.name))],
      [...rows.entries()].sort(([a], [b]) => b - a).map(([t, cells]) => [stamp(t), ...cells]),
    ),
  );
}

function metrics(report) {
  const { status, series } = report.metrics;
  const groups = [...new Set(["EC2", "Bedrock", "EBS", "Logs", "S3", ...series.map((s) => s.service)])];
  const nav = groups
    .filter((service) => series.some((s) => s.service === service))
    .map(
      (service) =>
        '<button class="text" data-service="' + escape(service) + '">' + escape(service) + "</button>",
    )
    .join("");
  const sections = groups
    .map((service) => {
      const items = series.filter((item) => item.service === service);
      if (!items.length) return "";
      const headline =
        service === "Logs" ? "CloudWatch Logs" : service === "S3" ? "S3 · 최근 3일" : escape(service);
      return section(
        '<span data-region="' +
          escape(service) +
          '">' +
          headline +
          "</span> <small>" +
          number(items.filter((x) => x.points.length).length) +
          " / " +
          number(items.length) +
          "개 관측</small>",
        '<div class="cloud-series"> ' +
          items.map((item) => graph(item, Date.parse(report.observed_at), report.hours)).join("") +
          "</div>" +
          metricTable(items),
      );
    })
    .join("");
  const statusLine = status === "ok" ? "" : note("지표 · " + lookup(messages, status));
  return (
    statusLine +
    '<div class="signals">' +
    nav +
    "</div>" +
    (sections || (status === "ok" ? note("설정된 지표가 없습니다.") : ""))
  );
}

function row(event) {
  const id = event.run_id;
  const link = valid.test(id)
    ? '<button type="button" data-diagnostic="' +
      id +
      '" title="' +
      id +
      '" aria-label="실행 ' +
      id +
      ' 상세">' +
      id.slice(0, 6) +
      "…" +
      id.slice(-6) +
      "</button>"
    : "—";
  const status = lookup(statusNames, event.status);
  const failed =
    event.error_code ||
    ["failed", "throttled", "queue_timeout", "interrupted", "exhausted"].includes(event.status) ||
    ["failed", "partial"].includes(event.tool_outcome);
  const context = [event.tool_name, event.role, event.model_id].filter(Boolean).map(escape).join(" · ");
  const detail = [
    ["실행 ID", id],
    ["구간 ID", event.segment_id],
    ["호출 ID", event.call_id],
    ["상위 호출 ID", event.parent_call_id],
  ]
    .filter(([, v]) => valid.test(v))
    .map(([k, v]) => k + " " + v);
  for (const [key, value] of [
    ["호출 번호", event.call_index],
    ["단계 번호", event.step],
    ["시도 번호", event.attempt],
    ["입력 토큰", event.input_tokens],
    ["출력 토큰", event.output_tokens],
  ]) {
    if (Number.isFinite(value)) detail.push(key + " " + number(value));
  }
  if (Number.isFinite(event.wait_ms)) detail.push("대기 " + time(event.wait_ms));
  if (Number.isFinite(event.sdk_ms)) detail.push("모델 응답 " + time(event.sdk_ms));
  if (Number.isFinite(event.cost_nano_usd)) detail.push("비용 $" + number(event.cost_nano_usd / 1e9, 9));
  const outcome = event.tool_outcome ? lookup(statusNames, event.tool_outcome) : "";
  const code = event.error_code ? escape(event.error_code) : "";
  return [
    stamp(event.at, true),
    link,
    line(escape(event.stage), context),
    line(
      failed ? '<span class="bad">' + status + "</span>" : status,
      [outcome, code].filter(Boolean).join(" · "),
    ),
    time(event.duration_ms),
    toggle("#" + number(event.sequence), detail.join("<br>")),
  ];
}

function logs({ status, truncated, events }) {
  const info = status === "ok" ? "" : note(lookup(messages, status));
  const count = events.length;
  return section(
    count || status === "ok" ? "실행 로그 · " + number(count) + "건" : "실행 로그",
    info +
      (truncated
        ? note(
            '최신 표본입니다. <button class="text" data-browse>실행 기록에서 이전 이벤트 더 보기 →</button>',
          )
        : "") +
      (count
        ? table(
            ["발생 시각", "실행 ID", "단계와 모델·도구", "상태와 결과", "소요", "순번과 상세"],
            [...events]
              .sort((a, b) => Date.parse(b.at) - Date.parse(a.at) || b.sequence - a.sequence)
              .map(row),
          )
        : status === "ok"
          ? note(
              '이 시간 범위에 일치하는 이벤트가 없습니다. <button class="text" data-browse>실행 기록에서 기간을 늘려 찾기 →</button>',
            )
          : ""),
  );
}

export function cloud(report, ctx = {}) {
  const form = filter(ctx);
  let body;
  if (report?.enabled === false) {
    body = note(messages.disabled);
  } else if (!report) {
    body = note("AWS 조회에 실패했습니다. " + escape(ctx.error || "관리자 권한과 조회 조건을 확인하세요."));
  } else {
    const hasMetrics = Array.isArray(report.metrics?.series);
    const hasLogs = Array.isArray(report.logs?.events);
    const count = report.metrics?.series?.length;
    const figures = !hasMetrics
      ? note("지표 · " + messages.unavailable)
      : count
        ? "<details" +
          (ctx.runId || ctx.errorsOnly ? "" : " open") +
          "><summary>CloudWatch 지표 · " +
          number(report.metrics.series.filter((item) => item.points.length).length) +
          " / " +
          number(count) +
          "개 관측</summary>" +
          metrics(report) +
          "</details>"
        : metrics(report);
    const jump =
      !ctx.runId && !ctx.errorsOnly && hasLogs && report.logs.events.length
        ? '<button class="text" data-log-list>실행 로그 ' +
          number(report.logs.events.length) +
          "건으로 이동 ↓</button>"
        : "";
    body =
      note(
        escape(report.region) +
          " · " +
          stamp(report.observed_at, true) +
          " KST 기준 · 실행 ID와 오류 필터는 로그에만 적용됩니다.",
      ) +
      jump +
      figures +
      '<div id="log-list">' +
      (hasLogs ? logs(report.logs) : note("실행 로그 · " + messages.unavailable)) +
      "</div>";
  }
  return '<div class="ops">' + form + body + "</div>";
}

// A page may repeat the last event or cut a run in two.
export function mergeLogs(before, next) {
  const seen = new Map();
  for (const e of [...(before?.events ?? []), ...next.events])
    seen.set(`${e.run_id}/${e.segment_id}/${e.sequence}`, e);
  return {
    ...next,
    events: [...seen.values()],
    status: before?.status === "partial" && next.status === "ok" ? "partial" : next.status,
  };
}
export function logWarning(logs) {
  if (!logs || logs.status === "ok") return "";
  return `<p class="server-note bad" role="alert">CloudWatch · ${lookup(messages, logs.status)} <button class="text" data-log-retry>다시 조회</button></p>`;
}
const observedTask = (r) => !r.standalone;
function outcome(r, filtered) {
  if (!observedTask(r)) {
    if (filtered) return "단계만 관측";
    return r.events.length === 1 ? "단독 관측" : "경계 미관측";
  }
  return r.status === "unknown" ? "종료 미확인" : lookup(statusNames, r.status);
}

// Keep observed order and never draw a direct edge across a cut.
function preview(run) {
  const stops = [];
  let prev;
  for (const e of run.events) {
    if (prev && (prev.segment_id !== e.segment_id || e.sequence !== prev.sequence + 1))
      stops.push({ title: "…", cls: "break" });
    prev = e;
    const title = e.stage === "task" ? lookup(statusNames, e.status) : escape(diagnosticLabel(e));
    const cls = problems(e) ? "warn" : e === run.slow ? "slow" : "";
    if (stops.at(-1)?.title === title) {
      if (cls && stops.at(-1).cls !== "warn") stops.at(-1).cls = cls;
    } else stops.push({ title, cls });
  }
  const focus = stops.findIndex((s) => s.cls === "warn");
  const pivot = focus < 0 ? stops.findIndex((s) => s.cls === "slow") : focus;
  const offset = Math.max(0, Math.min(stops.length - 3, pivot - 1));
  const cut = '<span class="break">…</span>';
  return `<span class="flow-mini">${offset ? cut : ""}${stops
    .slice(offset, offset + 3)
    .map(
      (s, i, range) =>
        `${i && s.cls !== "break" && range[i - 1].cls !== "break" ? '<i aria-hidden="true">→</i>' : ""}<span class="${s.cls}">${s.title}</span>`,
    )
    .join("")}${offset + 3 < stops.length ? cut : ""}</span>`;
}
function diagnosticRow(run, filtered) {
  const flag = run.events.find(problems);
  const first = flag ? escape(flag.error_code || diagnosticLabel(flag)) : "";
  const slow = run.slow;
  const name = outcome(run, filtered);
  const id = escape(run.id);
  const title = `진단 흐름 열기 · ${id}`;
  return `<tr>
    <th scope="row"><button class="text" data-diagnostic="${id}" title="${title}">${stamp(run.last, true)}<small class="mono">${id.slice(-8)} ↗</small></button></th>
    <td><button class="plain" data-diagnostic="${id}" aria-label="${title}">${preview(run)}</button></td>
    <td class="${run.status === "failed" ? "bad" : run.status === "completed" ? "good" : ""}">${name}<small>${number(run.events.length)}건${run.gaps && !filtered ? " · 순번 누락" : ""}</small></td>
    <td>${flag ? `<b class="bad">${number(run.issues)}건</b><small>${first}</small>` : "—"}</td>
    <td>${slow ? `${time(slow.duration_ms)}<small>${escape(diagnosticLabel(slow))}</small>` : "—"}</td>
    <td>${time(run.duration)}</td>
  </tr>`;
}
export function diagnosticList(data, settings, steps, compact = false) {
  const { logs, error, loading, observed_at } = data;
  const { step, errors, order, kind } = settings;
  const filtered = Boolean(step || errors);
  const runs = logs?.events ? diagnosticRuns(logs.events) : [];
  const byType = {
    all: "모든 ID",
    task: "실행 이벤트 있음",
    isolated: "실행 경계 미관측",
    failed: "실행 실패",
    cancelled: "실행 취소",
    issues: "이상 신호",
    retry: "모델 재시도",
  };
  const selected = compact ? "task" : filtered ? "all" : kind;
  const rows = runs.filter(
    (r) =>
      ({
        all: true,
        task: observedTask(r),
        isolated: !observedTask(r),
        failed: r.status === "failed",
        cancelled: r.status === "cancelled",
        issues: r.issues > 0,
        retry: r.retries > 0,
      })[selected],
  );
  if (compact && !rows.length) rows.push(...runs);
  if (compact || order === "issues") rows.sort((a, b) => b.issues - a.issues);
  else if (order === "slow") rows.sort((a, b) => (b.slow?.duration_ms ?? -1) - (a.slow?.duration_ms ?? -1));
  else if (order === "elapsed") rows.sort((a, b) => (b.duration ?? -1) - (a.duration ?? -1));
  const items = rows.slice(0, compact ? 4 : settings.limit);
  const labels = Object.fromEntries((steps || []).map((s) => [s.step, s.label]));
  if (step && !Object.hasOwn(labels, step)) labels[step] = step;
  const find = `<form id="diag-query" class="tools">
    <label>관측 단계<select name="step">${choices(labels, step, "전체 단계")}</select></label>
    <label class="check"><input name="errors" type="checkbox" ${errors ? "checked" : ""}>오류·경고만</label>
    <button>조회</button>${filtered ? '<button class="text" type="button" data-browse>조건 해제</button>' : ""}</form>
    <form class="tools" id="diag-open"><input name="run" aria-label="실행 UUID" type="search" placeholder="실행 UUID로 바로 찾기" pattern="${uuid}" required maxlength="36" autocomplete="off" spellcheck="false"><button>흐름 열기</button></form>`;
  const messages = [
    observed_at ? `${stamp(observed_at, true)} KST 기준` : "",
    logs ? `이벤트 ${number(logs.events.length)}건 · 실행 ID ${number(runs.length)}개` : "",
    logs?.truncated ? "일부 조회" : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const controls = `<div class="controls">
    ${!filtered ? `<select aria-label="불러온 기록 분류" id="diag-kind">${choices(byType, kind)}</select>` : ""}
    <select aria-label="불러온 기록 정렬" id="diag-sort">${choices({ recent: "최근 관측순", issues: "이상 신호순", slow: "단계 시간순", ...(!filtered ? { elapsed: "실행 시간순" } : {}) }, order)}</select>
  </div>`;
  const warning =
    logWarning(logs) +
    (error
      ? `<p role="alert">${escape(error)} <button class="text" data-log-retry>처음부터 조회</button></p>`
      : "");
  const metric = step && steps?.find((s) => s.step === step);
  const context = metric
    ? `<p class="diag-metrics"><strong>서버 집계 · ${escape(metric.label)}</strong> · 종료 ${number(metric.calls)}건 · 실패 ${number(metric.failed)}건 · P95 ${time(metric.p95_ms)}</p>`
    : "";
  const match = logs?.step;
  const scope = filtered
    ? `조건에 맞는 이벤트만 표시합니다. 실행을 열면 같은 ID의 전체 단계를 다시 조회합니다.${match ? ` 진단 로그의 <code>${escape(match)}</code> 분류는 여러 업무를 포함할 수 있습니다.` : ""}`
    : "시각은 마지막 관측 기준입니다. 실행을 열면 전체 순서와 상위 호출을 확인할 수 있습니다.";
  let empty = "조회 범위에서 일치하는 이벤트를 찾지 못했습니다.";
  if (runs.length) empty = "불러온 이벤트에서 이 분류에 해당하는 기록이 없습니다.";
  else if (logs?.cursor) empty = "이 페이지에 일치하는 이벤트가 없습니다. 이전 이벤트를 더 불러오세요.";
  else if (logs?.status === "ok" && !logs.truncated && metric?.calls > 0 && !errors)
    empty = "서버에 호출 집계가 있지만 이 기간의 CloudWatch 진단 이벤트가 없어 실행별 순서를 확인할 수 없습니다.";
  const body = !items.length
    ? !warning && !loading
      ? `<p class="server-note">${empty}</p>`
      : ""
    : grid(
        ["마지막 관측 · ID", "관측 순서 일부", "상태 · 이벤트", "이상 신호", "최장 관측 단계", "실행 시간"],
        items.map((r) => diagnosticRow(r, filtered)).join(""),
        "diag-runs",
      );
  return `<section class="diagnostics">
     ${compact ? "" : `<div class="row diag-find">${find}</div>`}
     ${context}
     <div class="row"><h2>${compact ? "최근 실행 흐름" : "진단 이벤트"} <small>CloudWatch</small></h2>
      ${compact ? '<button data-browse class="text">실행 기록 전체 보기 →</button>' : controls}</div>
     <p class="muted">${messages} ${compact ? " · 이상 신호가 많은 실행 우선" : ""}</p>
     <p class="muted">서버 집계는 모의 실행을 제외합니다. 진단 로그는 모의 실행이 섞이거나 일부 단계가 빠질 수 있습니다.</p>
     ${compact ? "" : `<p class="muted">${scope}</p>`}
     ${warning}${body}
     ${loading ? '<p role="status" class="muted">진단 이벤트를 불러오는 중…</p>' : ""}
     ${logs?.truncated && !logs.cursor ? '<p class="muted">이전 기록이 더 있을 수 있습니다. 기간이나 단계를 좁혀 다시 조회하세요.</p>' : ""}
     ${
       compact
         ? ""
         : `<div class="pager">${items.length ? `불러온 ID ${number(rows.length)}개 중 ${number(items.length)}개` : ""}
     ${rows.length > items.length ? "<button data-show-more>50개 더 보기</button>" : ""}
     ${logs?.cursor && !error ? `<button data-log-more ${loading ? "disabled" : ""}>이전 이벤트 더 불러오기</button>` : ""}
     </div>`
     }
  </section>`;
}
