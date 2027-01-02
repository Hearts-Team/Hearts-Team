import {
  esc,
  num,
  ms,
  date,
  stages,
  routes,
  verdicts,
  statuses,
  causes,
  dimensions,
  label,
  options,
  table,
  stageOf,
} from "./shared.js";
import { overview, heatmap, serverSummary } from "./analysis.js";
import {
  traceBody,
  initialEvent,
  diagnosticDetail,
  diagnosticRuns,
  diagnosticLabel,
  inspectRecords,
} from "./trace.js";
import { cloud, diagnosticList, mergeLogs, logWarning } from "./cloud.js";
import { operations, modelCatalog, workMatrix } from "./operations.js";
const $ = (s) => document.querySelector(s);
const adminHome =
  location.hostname === "admin.heyiris.xyz" &&
  location.protocol === "https:" &&
  ["/", "/index.html"].includes(location.pathname);
const pages = {
  overview: ["전체 흐름", "M12 8v4m-7 4v-4h14v4M9 3h6v5H9zM2 16h6v5H2zm14 0h6v5h-6z"],
  accounts: ["계정 활동", "M15 21v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M16 8h1l2-3 2 6 1-3h1"],
  records: ["실행 기록", "M5 2h10l4 4v16H5zM9 8h3m-3 4h6m-6 4h6"],
  matrix: ["업무별 분석", "M3 3h7v7H3zm11 0h7v7h-7zM3 14h7v7H3zm11 0h7v7h-7z"],
  catalog: ["모델과 도구", "m12 2 10 5-10 5L2 7zM2 12l10 5 10-5M2 17l10 5 10-5"],
  reports: ["답변 신고", "M4 22V4c5-5 10 5 16 0v10c-6 5-10-5-16 0"],
  performance: ["단계별 시간", "M21 12a9 9 0 1 1-9-9 9 9 0 0 1 9 9M12 7v5l4 2"],
  cost: ["모델 비용", "M3 6a9 4 0 0 0 18 0 9 4 0 0 0-18 0m0 0v12a9 4 0 0 0 18 0V6M3 12c0 5 18 5 18 0"],
  tools: ["도구와 승인", "m12 2 8 3v7q0 6-8 10-8-4-8-10V5zM8 12l3 3 5-6"],
  changes: [
    "배포 비교",
    "M6 3v12m0 0a3 3 0 1 1 0 6 3 3 0 0 1 0-6m12-6a3 3 0 1 1 0-6 3 3 0 0 1 0 6c0 6-10 3-10 7",
  ],
  aws: ["AWS CloudWatch", "M6 18a4.5 4.5 0 0 1-1-9 7 7 0 0 1 13 1 4 4 0 0 1 0 8z"],
};
function icon(path) {
  return `<svg aria-hidden="true" viewBox="0 0 24 24" width="19" height="19" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" fill="none"><path d="${path}"/></svg>`;
}
function brand() {
  const patterns = [
    "11111 00000 00100 00000",
    "00100 00000 00000 00000",
    "00100 10111 11100 01111",
    "00100 11000 00100 10000",
    "00100 10000 00100 01110",
    "00100 10000 00100 00001",
    "11111 10000 11111 11110",
  ];
  return `<svg viewBox="0 0 92 28" width="92" height="28" fill="currentColor" aria-hidden="true">${patterns.map((line, y) => [...line].map((v, x) => (v === "1" ? `<circle cx="${x * 4 + 2}" cy="${y * 4 + 2}" r="1.72"/>` : "")).join("")).join("")}</svg>`;
}
const signals = {
  failed: "단계 실패",
  retry: "재시도",
  refused: "거절",
  repeated: "행동 반복",
  missing_end: "종료 미확인",
};
const filterNames = {
  route: "경로",
  status: "서버 상태",
  verdict: "목표 검토",
  stage: "관측 단계",
  first_mismatch: "첫 이탈",
  signal: "이상 신호",
  min_ms: "이벤트 최소 시간(ms)",
  ...Object.fromEntries(Object.values(dimensions).map(([name, k]) => [k, name])),
};
const maps = {
  route: routes,
  status: statuses,
  verdict: verdicts,
  stage: stages,
  first_mismatch: stages,
  cause: causes,
  signal: signals,
};
const pageFromURL = () =>
  Object.hasOwn(pages, location.hash.slice(1)) ? location.hash.slice(1) : "overview";
const state = {
  page: pageFromURL(),
  days: 7,
  filters: {},
  offset: 0,
  mode: "statuses",
  axis: "skills",
  rate: false,
  workArea: "",
  consentPage: "",
  diagnostic: newQuery(),
  cloud: { hours: 6, runId: "", errorsOnly: false },
};
let generation = 0,
  controller,
  current,
  team,
  sample,
  trace,
  rawSearch;
const main = $("#content"),
  modal = $("dialog"),
  detail = $("#detail");
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
const loading = '<p class="empty" role="status">불러오는 중…</p>';
function errMessage(error) {
  return (
    {
      401: "다시 로그인해 주세요.",
      403: "관리자 권한이 필요합니다.",
      404: "기록이 없거나 보관 기한이 지났습니다. 서버 경로도 확인해 주세요.",
      410: "이전 조회가 만료됐습니다.",
      422: "조회 조건과 ID 형식을 확인해 주세요.",
      429: "조회 요청이 많습니다. 잠시 후 새로고침해 주세요.",
      503: "서버에서 조회하지 못했습니다. 조회 기간을 줄이거나 기록 저장 설정을 확인해 주세요.",
    }[error.status] || "서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요."
  );
}
async function api(path, params, body, signal) {
  if (!adminHome) throw new Error("잘못된 관리자 경로");
  const search = new URLSearchParams(params ?? {});
  const res = await fetch("/admin/" + path + (search.size ? "?" + search : ""), {
    mode: "same-origin",
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
    signal,
    ...(body
      ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
      : {}),
  });
  if (!res.ok) throw Object.assign(new Error(), { status: res.status });
  return res.status === 204 ? null : res.json();
}
function filterBar(d) {
  const keys = Object.entries(state.filters);
  const buckets = { ...maps };
  for (const [axis, [, key]] of Object.entries(dimensions)) {
    buckets[key] = Object.fromEntries(
      (d.dimensions[axis] || []).map((row) => [
        row.name,
        key === "cause" ? causes[row.name] || row.name : row.name,
      ]),
    );
  }
  buckets.status = {
    ...statuses,
    ...Object.fromEntries(Object.keys(d.statuses).map((k) => [k, statuses[k] || k])),
  };
  return `<div class="filters">
    <details id="filter-box"><summary>${icon("M4 6h16M7 12h10m-7 6h4")} 필터${keys.length ? " " + keys.length : ""}</summary>
      <form id="filters" class="tools">${Object.entries(filterNames)
        .map(([k, v]) => {
          const selected = state.filters[k];
          if (k === "min_ms")
            return `<label>${v}<input name="min_ms" type="number" value="${esc(selected || "")}" min="0" step="any"></label>`;
          const items = { ...buckets[k] };
          if (selected && !Object.hasOwn(items, selected)) items[selected] = selected;
          return `<label>${v}<select name="${k}">${options(items, selected, "전체")}</select></label>`;
        })
        .join("")}<button class="primary">적용</button><button type="button" data-reset>초기화</button></form>
    </details>
    <div class="applied">${keys.map(([key, val]) => `<button data-off="${key}">${filterNames[key]} · ${key === "min_ms" ? num(+val) : label(maps[key] || {}, val)} ×</button>`).join("")}${keys.length ? '<button data-reset class="text">모두 해제</button>' : ""}</div>
    ${!keys.length ? "<small>동의한 실행 기준 · 한국 시간</small>" : ""}
    </div>`;
}
function runList(d) {
  const count = d.examples.length;
  const search = `<details class="search-box"><summary>실행 ID · 요청 원문 · 파일 찾기</summary>
    <form id="search" class="tools" autocomplete="off"><select name="field" aria-label="검색 범위">${options({ run_id: "실행 ID", text: "기록 본문", request_key: "요청 키", file_id: "파일 ID" })}</select>
    <input type="search" spellcheck="false" name="value" maxlength="200" required placeholder="검색어 또는 UUID" aria-label="검색어"><button>찾기</button></form>
    <small>원문 검색은 위 필터와 독립적으로 조회 기간 내 최대 50건을 찾습니다. 실행 ID는 전체 보관 기간에서 찾습니다. 검색과 열람 이력이 남습니다.</small>
    <div id="matches"></div></details>`;
  return `${search}<div class="row"><h2>실행 ${num(d.runs)}건</h2><small>최근 순 · 상세를 열면 원문을 조회합니다.</small></div>
    <div class="signals">${Object.entries(signals)
      .map(
        ([k, name]) =>
          `<button class="text" data-pick="signal" data-value="${k}">${name} ${num(d.signals?.[k])}</button>`,
      )
      .join("")}</div>
    ${
      count
        ? table(
            [
              "시작 시각",
              "실행 ID",
              "경로",
              "서버 상태",
              "목표 검토",
              "첫 이탈",
              "이벤트",
              "소요 시간",
              "배포",
            ],
            d.examples
              .map(
                (a) => `<tr>
      <th><button class="text" data-trace="${esc(a.run_id)}">${date(a.started_at)}</button></th>
      <td><button class="plain mono" data-trace="${esc(a.run_id)}" title="${esc(a.run_id)}">${esc(a.run_id.slice(-8))}</button></td>
      <td>${label(routes, a.route)}</td><td class="${a.status === "failed" ? "bad" : ""}">${label(statuses, a.status)}</td><td class="${a.verdict === "missed" ? "bad" : ""}">${label(verdicts, a.verdict)}</td>
      <td>${label(stages, a.first_mismatch)}</td><td>${num(a.events)}</td><td>${ms(a.elapsed_ms)}</td><td class="mono">${esc(a.release?.slice(0, 10))}</td></tr>`,
              )
              .join(""),
            "runs",
          )
        : '<p class="empty">조회된 실행이 없습니다.</p>'
    }
    <div class="pager"><button data-move="-1" ${state.offset ? "" : "disabled"}>이전</button> ${count ? num(state.offset + 1) + "–" + num(state.offset + count) : "0"} / ${num(d.runs)} <button data-move="1" ${state.offset + count < d.runs ? "" : "disabled"}>다음</button></div>`;
}
function catalog(d) {
  return `<p class="muted">각 항목을 누르면 조건에 맞는 실행을 확인할 수 있습니다. 실행 수 기준 상위 100개까지 표시합니다.</p>
    <div class="catalog">${Object.entries(dimensions)
      .map(([axis, [title, key]]) => {
        const rows = d.dimensions[axis] || [];
        const top = rows[0]?.runs || 1;
        return `<section><h2>${title}</h2>${
          rows.length
            ? `<div class="long">${rows
                .map(
                  (r) => `<button class="catalog-line" data-pick="${key}" data-value="${esc(r.name)}">
        <span>${key === "cause" ? label(causes, r.name) : esc(r.name)}</span><meter min="0" max="${top}" value="${r.runs}"></meter><span>${num(r.runs)}건</span></button>`,
                )
                .join("")}</div>`
            : '<p class="muted">기록 없음</p>'
        }</section>`;
      })
      .join("")}</div>`;
}
function reports(data) {
  return `<p class="muted">최근 30일에 접수된 미처리 신고 중 오래된 순으로 최대 50건을 표시합니다.</p>
    ${
      data
        .map(
          (
            a,
          ) => `<details><summary>${date(a.created_at)} · ${label({ inaccurate: "부정확한 답변", unsafe: "위험한 내용", privacy: "개인정보", offensive: "불쾌한 내용", other: "기타" }, a.reason)}</summary>
    <h3>신고된 답변</h3><pre>${esc(a.answer)}</pre><h3>신고 내용</h3><pre>${esc(a.details || "상세 내용 없음")}</pre></details>`,
        )
        .join("") || '<p class="empty">미처리 신고가 없습니다.</p>'
    }`;
}
function newQuery(step = "", errors = false) {
  return { step, errors, kind: "all", order: "recent", limit: 50 };
}
function browse(step = "", errors = false) {
  state.consentPage = "";
  state.diagnostic = newQuery(step, errors);
  go("records");
}
function paintLogs() {
  const target = $("#diagnostic-list");
  if (target)
    target.innerHTML = diagnosticList(sample, sample.settings, team.value?.steps, state.page === "overview");
}
async function loadLogs(target, more = false) {
  if (target.loading) return;
  const { step, errors } = target.settings;
  target.loading = true;
  if (!more) target.logs = undefined;
  target.error = null;
  const render = () => {
    if (target === sample) paintLogs();
    else if (target === trace) paintDiagnostic(target);
  };
  render();
  try {
    const params = {
      days: target.days,
      ...(target.id ? { run_id: target.id } : {}),
      ...(step ? { step } : {}),
      ...(errors ? { errors_only: true } : {}),
      ...(more ? { cursor: target.logs.cursor } : {}),
    };
    const data = await api("runs/dashboard/aws", params, null, target.abort.signal);
    if (target.abort.signal.aborted) return;
    target.observed_at = data.observed_at;
    target.logs = mergeLogs(target.logs, data.logs);
  } catch (err) {
    target.error = errMessage(err);
  } finally {
    target.loading = false;
    if (!target.abort.signal.aborted) render();
  }
}
let inspectEnabled = false;
let configGeneration = 0;
let changingInspector = false;
function hideBodies(restoreFocus = false) {
  const host = $("#inspect-body");
  if (!host) return;
  trace?.read?.abort();
  host.hidden = true;
  host.replaceChildren();
  if (restoreFocus) {
    const origin = trace?.opener;
    if (origin?.isConnected) origin.focus();
    else $("#inspect-open")?.focus();
  }
}

async function inspectorSettings(change) {
  if (!adminHome || changingInspector) return;
  const generation = ++configGeneration;
  const button = $("#inspect-settings"),
    options = $("#inspect-options");
  changingInspector = change !== undefined;
  if (changingInspector) {
    button.disabled = true;
    options.querySelector("button").disabled = true;
  }
  try {
    const value = await api("runs/dashboard/inspect", null, changingInspector ? { enabled: change } : null);
    if (generation !== configGeneration) return;
    inspectEnabled = value.enabled === true;
    button.hidden = value.can_manage !== true;
    button.textContent = "테스트 설정";
    options.innerHTML = button.hidden
      ? ""
      : `<div><h2>메시지·명령어 보기 · ${inspectEnabled ? "켜짐" : "꺼짐"}</h2>
      <p>팀 전체의 실행별 진단 화면에 원문 보기 버튼을 표시합니다. 기록 동의와 보관 기간, 기존 동의 기록 열람 권한은 그대로 유지됩니다.</p></div>
      <button data-inspect-toggle>${inspectEnabled ? "팀 전체 끄기" : "팀 전체 켜기"}</button>`;
    if (changingInspector) options.querySelector("button")?.focus();
  } catch {
    if (generation !== configGeneration) return;
    inspectEnabled = false;
    button.hidden = false;
    button.textContent = "테스트 설정 확인";
    options.innerHTML = `<p role="alert">설정 상태를 확인할 수 없습니다. 원문 보기를 일시적으로 숨겼습니다.</p><button data-inspect-retry>다시 확인</button>`;
  } finally {
    if (generation === configGeneration) {
      changingInspector = false;
      button.disabled = false;
      if (button.hidden) {
        options.hidden = true;
        button.setAttribute("aria-expanded", "false");
      }
      document.body.classList.toggle("inspect-enabled", inspectEnabled);
      if (!inspectEnabled) hideBodies();
    }
  }
}

async function inspectRun(opener) {
  const t = trace;
  const host = $("#inspect-body");
  if (!inspectEnabled || !t?.settings || !host || !modal.open) return;
  const position = opener.dataset.inspect;
  const event = position === "run" ? null : t.run?.events[Number(position)];
  if (position !== "run" && !event) return;
  hideBodies();
  const read = (t.read = new AbortController());
  t.opener = opener;
  const title = event ? `진단 #${Number(position) + 1} · ${esc(diagnosticLabel(event))}` : "실행 전체";
  host.hidden = false;
  host.innerHTML = `<div class="row inspect-top"><h3>메시지·명령어 <small>${title}</small></h3>
    <button type="button" data-hide-bodies>원문 숨기기</button></div><div class="inspect-content" role="region" aria-label="동의한 메시지와 명령어">${loading}</div>`;
  host.querySelector("button").focus({ preventScroll: true });
  modal.scrollTop = 0;
  const output = host.querySelector(".inspect-content");
  const currentRead = () =>
    trace === t && !read.signal.aborted && !t.abort.signal.aborted && modal.open && inspectEnabled;
  try {
    const rows = await api("runs/records/" + t.id, { inspect: true }, null, read.signal);
    if (!currentRead()) return;
    if (!Array.isArray(rows)) throw new Error();
    if (!rows.length) throw Object.assign(new Error(), { status: 404 });
    output.innerHTML =
      `<p class="muted">동의 기록 · 한국 시간 · 열람 이력이 남습니다. 개인 정보가 포함될 수 있습니다.</p>` +
      inspectRecords(rows, event);
    const focus = output.querySelector("[data-inspect-focus]");
    if (focus) {
      const offset = focus.getBoundingClientRect().top - output.getBoundingClientRect().top;
      if (offset > output.clientHeight / 2) output.scrollTop = offset - 6;
    }
  } catch (error) {
    if (!currentRead()) return;
    if (error.status === 404) {
      output.innerHTML = `<p class="server-note">이 실행에 저장된 원문이 없습니다. 별도 동의 이후 시작한 실행만 최대 30일간 보관합니다. CloudWatch에는 본문이 없어 이전 메시지를 복원할 수 없습니다.</p>
        <p class="muted">테스트 전에 Android의 개인정보 → 사용 기록 제공 또는 웹 Playground의 실행 설정 → 개선용 사용 기록을 확인하세요. 앱과 웹은 따로 동의합니다.</p>`;
    } else if (error.status === 403) {
      output.innerHTML = '<p role="alert">테스트용 원문 보기가 꺼졌거나 열람 권한이 없습니다.</p>';
      inspectorSettings();
    } else {
      output.innerHTML = `<p role="alert">원문을 불러오지 못했습니다. ${esc(errMessage(error))}</p><button data-inspect-again>다시 조회</button>`;
    }
  }
}

function paintDiagnostic(t) {
  const result = diagnosticRuns(t.logs?.events).find((r) => r.id === t.id);
  t.run = result;
  const more = t.logs?.truncated;
  const error = t.error
    ? `<p role="alert">${esc(t.error)} <button data-log-retry>다시 조회</button></p>`
    : "";
  $("#diagnosis").innerHTML =
    logWarning(t.logs) +
    error +
    (more
      ? `<p class="server-note">일부 이벤트만 표시했습니다. ${t.logs.cursor && !t.error ? `<button data-log-more ${t.loading ? "disabled" : ""}>앞선 이벤트 더 보기</button>` : ""}</p>`
      : "") +
    (t.loading ? loading : "") +
    (result
      ? diagnosticDetail({ ...result, partial: result.partial || more || t.logs.status !== "ok" })
      : !t.loading && !error && t.logs?.status === "ok"
        ? '<p class="empty">이 ID에 해당하는 진단 로그를 찾지 못했습니다.</p>'
        : "");
}
function openDiagnostic(id) {
  if (!uuid.test(id)) return;
  hideBodies();
  trace?.abort.abort();
  const t = (trace = { id: id.toLowerCase(), settings: newQuery(), days: 30, abort: new AbortController() });
  detail.innerHTML = `<div class="row trace-title"><div><h2 id="trace-title">실행별 진단 흐름</h2><small class="mono">${esc(t.id)}</small></div><div class="controls"><button type="button" id="inspect-open" data-inspect="run" aria-controls="inspect-body">메시지·명령어 보기</button><button data-close>닫기 ×</button></div></div>
  <section id="inspect-body" hidden aria-label="메시지와 명령어"></section>
  <div id="diagnosis"></div><div class="row record-heading"><small>요청·답변 원문은 별도로 동의한 실행에만 저장됩니다.</small><button class="text" data-trace="${esc(t.id)}">동의 기록 확인 →</button></div>`;
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
  inspectorSettings();
  loadLogs(t);
}
function consentView() {
  const { page, mode, axis, rate, filters, days } = state;
  const filtered = Object.keys(filters).length > 0;
  if (!current)
    return `<p class="server-note" role="alert">동의 기록 조회 실패 · ${esc(errMessage(team.recordError))} <button data-retry>다시 조회</button>${filtered ? " <button data-reset>필터 해제</button>" : ""}</p>`;
  const bar = current.runs || filtered ? filterBar(current) : "";
  const empty = filtered
    ? "이 조건에 맞는 동의 기록이 없습니다. <button data-reset>필터 해제</button>"
    : `최근 ${days}일간 상세 기록 0건 · 기록에 동의한 뒤 시작한 실행부터 요청 원문과 검토 내역이 표시됩니다.`;
  if (!current.runs)
    return bar + `<p class="server-note">${empty}</p>` + (page === "records" ? runList(current) : "");
  if (page === "records") return bar + runList(current);
  if (page === "matrix") return bar + heatmap(current, axis, rate);
  if (page === "catalog") return bar + catalog(current);
  return bar + overview(current, mode);
}
function paint() {
  const { page } = state;
  const diag = `<div id="diagnostic-list"></div>`;
  if (page === "overview") {
    main.innerHTML =
      serverSummary(team.value, team.reason && errMessage(team.reason), true) +
      diag +
      '<div class="row record-heading"><h2>동의한 실행의 상세 흐름</h2><small>요청 원문 · 목표 검토</small></div>' +
      consentView();
    return paintLogs();
  }
  const consent = state.consentPage === page;
  const source = page === "records" ? "실행별 진단" : "서버 전체";
  const tabs = `<div class="row sources"><div class="tabs">
    <button data-source="server" aria-pressed="${!consent}">${source}</button>
    <button data-source="consent" aria-pressed="${consent}">동의 기록${current ? ` · ${num(current.runs)}건` : ""}</button>
    </div><small>${consent ? "원문 저장에 동의한 실행만 표시" : page === "records" ? "한국 시간 · 최근 이벤트부터 조회" : "한국 시간 · 모든 서버 호출 기준"}</small></div>`;
  const warning = (label, error) =>
    error
      ? `<p role="alert">${label} · ${esc(errMessage(error))} <button data-retry>다시 조회</button></p>`
      : "";
  main.innerHTML =
    tabs +
    (consent
      ? consentView()
      : warning("서버 전체 집계", team.reason) +
        (page === "records"
          ? diag
          : page === "matrix"
            ? workMatrix(team.value, state.workArea)
            : warning("키별 사용량", team.usageError) + modelCatalog(team.value, team.usage)));
  if (!consent && page === "records") paintLogs();
}
async function load() {
  const request = ++generation,
    { page, days } = state;
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  current = undefined;
  sample = undefined;
  rawSearch?.abort();
  $("h1").textContent = pages[page][0];
  document.title = `${pages[page][0]} · Iris`;
  $("#days").hidden = ["aws", "reports", "accounts"].includes(page);
  document
    .querySelectorAll("nav a")
    .forEach((a) => a.setAttribute("aria-current", a.hash === "#" + page ? "page" : "false"));
  main.innerHTML = loading;
  try {
    if (page === "accounts") {
      const { monitor } = await import("./accounts.js");
      if (!signal.aborted) monitor(main, api, errMessage, signal);
      return;
    }
    let html;
    if (["overview", "matrix", "records", "catalog"].includes(page)) {
      const filters = {
        days,
        ...state.filters,
        offset: page === "records" ? state.offset : 0,
        limit: page === "records" ? 50 : 1,
      };

      const [records, metrics, usage] = await Promise.allSettled([
        api("runs/dashboard", filters, null, signal),
        api("runs/metrics", { days }, null, signal),
        page === "catalog" ? api("runs/dashboard/usage", { days }, null, signal) : null,
      ]);
      if (request !== generation) return;
      current = records.value;
      team = { ...metrics, recordError: records.reason, usage: usage.value, usageError: usage.reason };
      if (page === "records" && current && !current.examples.length && state.offset) {
        state.offset = 0;
        return load();
      }
      if (page === "matrix" && current?.runs && !current.dimensions[state.axis]?.length) {
        state.axis = Object.keys(dimensions).find((k) => current.dimensions[k]?.length) || "skills";
      }
      sample = { days, settings: page === "records" ? state.diagnostic : newQuery(), abort: controller };
      if (page === "overview" || (page === "records" && state.consentPage !== page)) loadLogs(sample);
      return paint();
    } else if (page === "reports") {
      html = reports(await api("developer/answer-reports", {}, null, signal));
    } else if (page === "aws") {
      const { hours, runId, errorsOnly } = state.cloud;
      const data = await api(
        "runs/dashboard/aws",
        { hours, ...(runId ? { run_id: runId } : {}), errors_only: errorsOnly },
        null,
        signal,
      );
      html = cloud(data, state.cloud);
    } else {
      const [report, usage] = await Promise.allSettled([
        api("runs/metrics", { days }, null, signal),
        page === "cost" ? api("runs/dashboard/usage", { days }, null, signal) : null,
      ]);
      if (signal.aborted) return;
      html = operations(page, report.value, usage.value, {
        days,
        reportError: report.status === "rejected" ? errMessage(report.reason) : null,
        usageError: usage.status === "rejected" ? errMessage(usage.reason) : null,
      });
    }
    if (request === generation) main.innerHTML = html;
  } catch (err) {
    if (request !== generation) return;
    const reset =
      err.status === 422 && Object.keys(state.filters).length
        ? "<button data-reset>조건 초기화</button>"
        : "";
    main.innerHTML =
      page === "aws"
        ? cloud(null, { ...state.cloud, error: errMessage(err) })
        : `<div class="empty" role="alert">${errMessage(err)} ${reset}<button data-retry>다시 조회</button></div>`;
  }
}
function go(page) {
  if (state.page === page) return load();
  location.hash = page;
}
function navigate() {
  if (modal.open) modal.close();
  state.page = pageFromURL();
  if (state.page !== state.consentPage) state.consentPage = "";
  if (state.page !== "records") state.diagnostic = newQuery();
  window.scrollTo(0, 0);
  load();
}
function setTrace(index, scope = "", query = "") {
  const data = trace;
  const draft = $("#note")?.elements.text.value;
  const review = $("#review") && Object.fromEntries(new FormData($("#review")));
  data.index = index;
  $("#trace-body").innerHTML = traceBody(data.id, data.rows, index, query, scope);
  if (draft) $("#note").elements.text.value = draft;
  if (review) {
    for (const [k, v] of Object.entries(review)) $("#review").elements[k].value = v;
    for (const k of ["first_mismatch", "cause"])
      $("#review").elements[k].disabled = review.verdict !== "missed";
  }
  const list = $(".events"),
    selected = $(".events [aria-pressed=true]");
  if (list && selected) list.scrollTop = selected.offsetTop - list.clientHeight / 2;
}
async function openTrace(id) {
  if (!uuid.test(id)) return;
  hideBodies();
  trace?.abort.abort();
  const t = (trace = { id, rows: [], abort: new AbortController() });
  detail.innerHTML = `<div class="row trace-title"><div><h2 id="trace-title">실행 상세</h2><small class="mono">${esc(id)}</small></div><button data-close>닫기 ×</button></div>
    <div id="notice" role="status"></div><div id="trace-body">${loading}</div>`;
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
  try {
    const data = await api("runs/records/" + id, null, null, t.abort.signal);
    if (trace !== t) return;
    if (!data?.length) throw Object.assign(new Error(), { status: 404 });
    t.rows = data;
    const f = state.filters;
    const slow =
      state.page === "records" && f.min_ms
        ? data.findIndex((row) => (!f.stage || stageOf(row) === f.stage) && row.data.duration_ms >= +f.min_ms)
        : -1;
    setTrace(slow >= 0 ? slow : initialEvent(data));
  } catch (e) {
    if (trace === t)
      $("#trace-body").innerHTML =
        `<p class="empty">${e.status === 404 ? "이 ID에 연결된 개선용 기록이 없습니다. 진단 로그와 동의한 실행 기록은 수집 범위가 다릅니다." : errMessage(e)} <button class="text" data-diagnostic="${esc(id)}">진단 흐름 보기 →</button></p>`;
  }
}
async function save(form) {
  const t = trace,
    kind = form.id,
    payload = Object.fromEntries(new FormData(form));
  if (kind === "review") {
    payload.first_mismatch = payload.first_mismatch || null;
    payload.cause = payload.cause || null;
  }
  if (kind === "note" && !payload.text.trim()) return;
  if (t.busy) return;
  t.busy = true;
  const btn = form.querySelector("button");
  btn.disabled = true;
  const notice = $("#notice");
  try {
    await api("runs/records/" + t.id + "/" + kind, null, payload);
    if (current) load();
    if (t !== trace) return;
    if (kind === "note") form.reset();
    notice.textContent = "저장했습니다.";
    try {
      const rows = await api("runs/records/" + t.id, null, null, t.abort.signal);
      if (t !== trace) return;
      if (!rows?.length) throw Object.assign(new Error(), { status: 404 });
      t.rows = rows;
      setTrace(t.index);
    } catch (e) {
      notice.textContent = "저장했지만 기록을 새로 불러오지 못했습니다. " + errMessage(e);
    }
  } catch (e) {
    notice.textContent = errMessage(e);
  } finally {
    t.busy = false;
    btn.disabled = false;
  }
}
async function search(form) {
  const field = form.elements.field.value,
    val = form.elements.value.value.trim();
  const target = $("#matches");
  if (field !== "text" && !uuid.test(val)) {
    target.textContent = "UUID 형식의 ID를 입력해 주세요.";
    return;
  }
  if (!val) return;
  if (field === "run_id") return openTrace(val);
  rawSearch?.abort();
  const ctrl = (rawSearch = new AbortController());
  const params = { days: state.days, [field]: val, limit: 50 };
  target.innerHTML = loading;
  try {
    const rows = await api("runs/records/search", null, params, ctrl.signal);
    if (ctrl.signal.aborted) return;
    target.innerHTML = rows.length
      ? table(
          ["시작 시각", "요청", "서버 상태", "도구"],
          rows
            .map(
              (
                a,
              ) => `<tr><th><button class="text" data-trace="${esc(a.run_id)}">${date(a.started_at)}</button></th>
      <td>${esc(a.request?.slice(0, 80))}</td><td>${label(statuses, a.status)}</td><td>${esc(a.tools?.join(", "))}</td></tr>`,
            )
            .join(""),
        )
      : '<p class="muted">검색 결과가 없습니다.</p>';
  } catch (e) {
    if (!ctrl.signal.aborted) target.textContent = errMessage(e);
  }
}
function filter(f, page = state.page) {
  state.consentPage = page;
  state.offset = 0;
  state.filters = Object.fromEntries(Object.entries(f).filter(([, v]) => v));
  go(page);
}
async function related(key) {
  const target = $("#related"),
    params = { days: 30, request_key: key, limit: 50 };
  target.innerHTML = loading;
  try {
    const result = await api("runs/records/search", null, params, trace.abort.signal);
    target.innerHTML =
      '<p class="muted">요청 키가 같은 다른 실행 · 최근 30일, 최대 50건 중</p>' +
      (result
        .filter((r) => r.run_id !== trace.id)
        .map(
          (r) =>
            `<button data-trace="${esc(r.run_id)}">${date(r.started_at)} · ${esc(r.features?.join(", "))}</button>`,
        )
        .join(" ") || "<p>다른 실행이 없습니다.</p>");
  } catch (e) {
    target.textContent = errMessage(e);
  }
}
function click(e) {
  const btn = e.target.closest("button,[data-field],[data-route],[data-reset]");
  if (!btn || btn.disabled) return;
  const a = btn.dataset;
  if ("close" in a) return modal.close();
  if (btn.id === "inspect-settings") {
    const options = $("#inspect-options");
    options.hidden = !options.hidden;
    btn.setAttribute("aria-expanded", String(!options.hidden));
    if (!options.hidden) inspectorSettings();
    return;
  }
  if ("inspectToggle" in a) return inspectorSettings(!inspectEnabled);
  if ("inspectRetry" in a) return inspectorSettings();
  if ("inspect" in a) return inspectRun(btn);
  if ("hideBodies" in a) return hideBodies(true);
  if ("inspectAgain" in a && trace?.opener) return inspectRun(trace.opener);
  if (a.jump != null) {
    const item = $(".diag-timeline")?.children[Number(a.jump)]?.querySelector("details");
    if (item) {
      item.open = true;
      item.querySelector("summary").focus({ preventScroll: true });
      item.scrollIntoView({ block: "center" });
    }
    return;
  }
  if (a.source) {
    state.consentPage = a.source === "consent" ? state.page : "";
    if (!state.consentPage && state.page === "records" && !sample.logs && !sample.loading) loadLogs(sample);
    return paint();
  }
  if ("browse" in a) return browse();
  if (a.diagnosticStep) return browse(a.diagnosticStep, "failures" in a);
  if (a.diagnostic) return openDiagnostic(a.diagnostic);
  if ("logMore" in a || "logRetry" in a) {
    const target = btn.closest("dialog") ? trace : sample;
    if ("logMore" in a && target === sample) state.diagnostic.limit += 50;
    return loadLogs(target, "logMore" in a);
  }
  if ("showMore" in a) {
    state.diagnostic.limit += 50;
    return paintLogs();
  }
  if (a.trace) return openTrace(a.trace);
  if ("retry" in a) return load();
  if (a.service) {
    const scope = btn.closest(".ops");
    const heading = Array.from(scope.querySelectorAll("[data-region]")).find(
      (h) => h.dataset.region === a.service,
    );
    return heading?.scrollIntoView({ block: "start" });
  }
  if ("logList" in a) return $("#log-list")?.scrollIntoView();
  if (a.related && uuid.test(a.related)) return related(a.related);
  if (a.cloud) return openDiagnostic(a.cloud);
  if (a.event) {
    const outside = !btn.closest(".events");
    return setTrace(
      +a.event,
      outside ? "" : $("#event-scope").value,
      outside ? "" : $("#event-search").value,
    );
  }
  if (a.page) return filter(state.filters, a.page);
  if ("reset" in a) return filter({});
  if (a.off) return filter({ ...state.filters, [a.off]: "" });
  if (a.move) {
    state.offset = Math.max(0, state.offset + Number(a.move) * 50);
    window.scrollTo(0, 0);
    return load();
  }
  if (a.mode) {
    state.mode = a.mode;
    return paint();
  }
  if (a.rate) {
    state.rate = a.rate === "1";
    return paint();
  }
  const f = { ...state.filters };
  if (a.route) f.route = a.route;
  if (a.field) f[a.field] = a.value;
  if (a.pick) {
    if (a.pick === "signal" || a.pick === "stage") {
      delete f.min_ms;
      delete f.signal;
    }
    f[a.pick] = a.value;
    if (a.signal) f.signal = a.signal;
    if (a.time) f.min_ms = a.time;
    if (a.first) f.first_mismatch = a.first;
    return filter(f, "records");
  }
  if (a.route || a.field) return filter(f);
}
document.addEventListener("click", click);
document.addEventListener("keydown", (e) => {
  if (["Enter", " "].includes(e.key) && e.target.matches("g.node")) {
    e.preventDefault();
    e.target.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  }
});
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.id === "diag-kind" || el.id === "diag-sort") {
    state.diagnostic[el.id === "diag-kind" ? "kind" : "order"] = el.value;
    state.diagnostic.limit = 50;
    paintLogs();
    $("#" + el.id)?.focus({ preventScroll: true });
    return;
  }
  if (el.id === "days") {
    state.days = Number(el.value);
    state.offset = 0;
    load();
  }
  if (el.id === "work-area") {
    state.workArea = el.value;
    paint();
    $("#work-area")?.focus({ preventScroll: true });
  }
  if (el.id === "axis") {
    state.axis = el.value;
    paint();
  }
  if (el.id === "event-scope") setTrace(trace.index, el.value, $("#event-search").value);
  if (el.form?.id === "review" && el.name === "verdict") {
    for (const name of ["first_mismatch", "cause"]) el.form.elements[name].disabled = el.value !== "missed";
  }
});
document.addEventListener("input", (e) => {
  const el = e.target;
  if (el.id === "event-search" && !e.isComposing) {
    const pos = el.selectionStart;
    setTrace(trace.index, $("#event-scope").value, el.value);
    $("#event-search").focus({ preventScroll: true });
    $("#event-search").setSelectionRange(pos, pos);
  }
});
document.addEventListener("submit", (e) => {
  e.preventDefault();
  const form = e.target;
  const fields = Object.fromEntries(new FormData(form));
  if (form.id === "diag-open") return openDiagnostic(fields.run);
  if (form.id === "diag-query") return browse(fields.step, !!fields.errors);
  if (form.id === "search") return search(form);
  if (form.id === "review" || form.id === "note") return save(form);
  if (form.id === "filters") return filter(fields);
  if (form.id === "cloud-filter") {
    state.cloud = { hours: +fields.hours, runId: fields.run_id.trim(), errorsOnly: !!fields.errors_only };
    load();
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) hideBodies();
  else inspectorSettings();
});
window.addEventListener("pagehide", () => hideBodies());
modal.addEventListener("close", () => {
  hideBodies();
  trace?.abort.abort();
  trace = undefined;
  detail.replaceChildren();
});
window.addEventListener("hashchange", navigate);
$(".brand").innerHTML = brand();
$("nav").innerHTML = Object.entries(pages)
  .map(
    ([key, [title, path]]) =>
      (key === "performance" ? '<div class="group">서버 운영</div>' : "") +
      `<a href="#${key}">${icon(path)} ${title}</a>`,
  )
  .join("");
if (adminHome) $("footer").innerHTML = '<a href="/cdn-cgi/access/logout">로그아웃</a>';
$("#refresh").innerHTML = icon("M20 11a8 8 0 1 0-1 5M20 4v7h-7");
$("#refresh").onclick = () => {
  inspectorSettings();
  load();
};
inspectorSettings();
navigate();
