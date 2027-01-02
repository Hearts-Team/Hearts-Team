import { esc, num, date, statuses } from "./shared.js";

const providers = { google: "Google", apple: "Apple", kakao: "카카오", team: "팀" };
const labels = {
  ...statuses,
  running: "작업 중",
  queued: "실행 대기",
  waiting_approval: "승인 대기",
  waiting_answer: "답변 대기",
  partial_failed: "일부 실패",
  idle: "작업 없음",
};
const groups = { all: "전체 계정", running: "작업 중", waiting: "대기 중", idle: "작업 없음" };
const path = "runs/dashboard/accounts";

function group(row) {
  if (row.current.some((t) => t.status === "running")) return "running";
  return row.current.length ? "waiting" : "idle";
}
function status(task) {
  const key = task?.status ?? "idle";
  const tone = key === "running" ? "live" : key.startsWith("wait") || key === "queued" ? "wait" : "quiet";
  return `<span class="acct-state ${tone}">${esc(labels[key] ?? "확인 중")}</span>`;
}
function action(task) {
  return `${esc(task.action)} <small>· ${task.channel === "web" ? "웹" : "앱"}</small>`;
}
function details(row, info) {
  const current = row.current
    .map(
      (t) =>
        `<li>${action(t)} · ${esc(labels[t.status])} <small>${t.at ? date(t.at) + " 시작" : ""}</small></li>`,
    )
    .join("");
  const details = `<div><b>${esc(providers[row.provider])} · ${esc(row.id.slice(0, 12))}</b>
    <p>최초 키 발급 ${date(row.created_at)}<br>${row.has_access ? "유효한 키 있음" : "유효한 키 없음"}</p>
    ${current ? `<b>현재 작업 ${num(row.current.length)}건</b><ul>${current}</ul>` : ""}</div>`;
  if (!info) return details + '<p role="status">상세 조회 중…</p>';
  if (info.error)
    return details + `<p role="alert">${esc(info.error)} <button data-acct-retry>다시 조회</button></p>`;
  const u = info.usage;
  const recent = info.recent
    .map((t) => `<li>${action(t)} · ${esc(labels[t.status])} <small>${date(t.at)}</small></li>`)
    .join("");
  return (
    details +
    `<div><b>최근 종료 작업</b> <small>제공에 동의한 기록 · 30일 이내</small>
      ${recent ? `<ul>${recent}</ul>` : `<p>${info.history_available ? "표시할 기록이 없습니다." : "기록을 조회할 수 없습니다."}</p>`}
    </div><div><b>최근 7일 AI 사용량</b>
      ${
        u
          ? `<p>모델 요청 ${num(u.requests)}건 · ${num(u.tokens)}토큰<br>추정 비용 $${u.known_cost_usd.toFixed(4)}</p>
      <small>${esc(u.start_date)} ~ ${esc(u.end_date)}${u.persistent ? "" : " · 서버 시작 이후"}
      ${u.unpriced_requests || u.missing_usage_requests ? " · 확인된 금액만 포함" : ""}</small>`
          : "<p>사용량을 조회할 수 없습니다.</p>"
      }</div>`
  );
}
function accountRow(row, expanded, info) {
  const task = row.current.find((t) => t.status === "running") ?? row.current[0];
  const tag = row.id.slice(0, 8);
  return `<tr data-account="${esc(row.id)}" class="acct-row">
    <th scope="row"><button data-acct-open aria-expanded="${expanded}">
      <span class="acct-name">${esc(row.email || "계정 " + tag).replace("@", "@<wbr>")}</span>
      <small>${esc(providers[row.provider])} · ${row.email ? esc(tag) : "이메일 미확인"}${row.has_access ? "" : " · 키 만료/폐기"}</small>
    </button></th>
    <td>${status(task)}</td>
    <td>${task ? action(task) : "—"}${row.current.length > 1 ? ` <small>외 ${num(row.current.length - 1)}건</small>` : ""}</td>
    <td><span class="acct-mobile">최근 인증 </span>${row.last_used_at ? date(row.last_used_at) : "기록 없음"}</td>
    <td aria-hidden="true"><svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="m5 3 5 5-5 5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></td>
  </tr>${expanded ? `<tr class="acct-extra"><td colspan="5"><div>${details(row, info)}</div></td></tr>` : ""}`;
}

// 목록 갱신과 사용자가 펼친 동의 기록 조회를 분리한다.
export function monitor(main, api, errMessage, signal) {
  main.innerHTML = `<section class="acct">
    <div class="row"><div class="acct-sync" role="status">불러오는 중…</div>
      <button class="text" data-acct-pause>자동 갱신 중지</button></div>
    <div class="acct-counts">${Object.entries(groups)
      .map(
        ([key, name]) =>
          `<button data-acct-filter="${key}" aria-pressed="${key === "all"}">${name}<strong>—</strong></button>`,
      )
      .join("")}</div>
    <div class="row acct-tools">
      <input type="search" aria-label="이메일 또는 계정 ID 검색" placeholder="이메일 또는 계정 ID 검색" autocomplete="off" spellcheck="false">
      <select aria-label="로그인 유형"><option value="">모든 유형</option>${Object.entries(providers)
        .map(([k, v]) => `<option value="${k}">${v}</option>`)
        .join("")}</select>
      <small role="status" class="acct-matches"></small>
    </div>
    <div class="acct-result"></div>
    <p class="muted">현재 작업은 서버에서 처리하는 요청 기준입니다. 최근 인증은 API 키를 사용한 시각입니다. 모든 시각은 한국 시간입니다.</p>
  </section>`;
  const root = main.firstElementChild;
  const $ = (s) => root.querySelector(s);
  const search = $("input"),
    provider = $("select"),
    output = $(".acct-result");
  let data,
    timer,
    pending,
    detailRequest,
    selected,
    info,
    paused = false,
    filter = "all";
  function clearDetail() {
    detailRequest?.abort();
    selected = info = null;
  }
  function paint() {
    if (!data || signal.aborted) return;
    const accounts = data.accounts;
    const query = search.value.trim().toLowerCase();
    const rows = accounts.filter(
      (row) =>
        (!provider.value || row.provider === provider.value) &&
        (filter === "all" || group(row) === filter) &&
        (row.id.includes(query) || row.email?.toLowerCase().includes(query)),
    );
    if (selected && !rows.some((r) => r.id === selected)) clearDetail();
    for (const btn of root.querySelectorAll("[data-acct-filter]")) {
      const k = btn.dataset.acctFilter;
      btn.setAttribute("aria-pressed", String(filter === k));
      btn.querySelector("strong").textContent = num(
        k === "all" ? accounts.length : accounts.filter((r) => group(r) === k).length,
      );
    }
    $(".acct-matches").textContent = num(rows.length) + "개 표시";
    const focus = document.activeElement.closest("[data-account]")?.dataset.account;
    const body = rows.map((row) => accountRow(row, selected === row.id, info)).join("");
    const html = body
      ? `<table><thead><tr><th scope="col">계정</th><th scope="col">상태</th><th scope="col">현재 작업</th><th scope="col">최근 인증</th><th></th></tr></thead>
        <tbody>${body}</tbody></table>`
      : `<p class="empty">${accounts.length ? "조건에 맞는 계정이 없습니다." : "등록된 계정이 없습니다."}</p>`;
    if (output.lastHTML !== html) {
      output.innerHTML = html;
      output.lastHTML = html;
      if (focus) $(`[data-account="${CSS.escape(focus)}"] button`)?.focus({ preventScroll: true });
    }
    $(".acct-sync").textContent =
      (paused ? "자동 갱신 중지됨" : "5초마다 갱신") +
      " · " +
      date(data.as_of).slice(-8) +
      " 기준" +
      (data.email_error ? " · 이메일 조회 실패" : "");
  }
  function clear() {
    clearTimeout(timer);
    pending?.abort();
    clearDetail();
    search.value = "";
    data = null;
    output.replaceChildren();
    output.lastHTML = null;
    $(".acct-matches").textContent = "";
    for (const count of root.querySelectorAll(".acct-counts strong")) count.textContent = "—";
  }
  function fail(e) {
    clear();
    $(".acct-sync").textContent = "갱신 중단";
    output.innerHTML = `<p role="alert">${esc(errMessage(e))} <button data-retry>다시 조회</button></p>`;
  }
  async function refresh() {
    if (document.hidden || signal.aborted) return;
    clearTimeout(timer);
    pending?.abort();
    const req = (pending = new AbortController());
    try {
      const page = await api(path, {}, null, AbortSignal.any([req.signal, AbortSignal.timeout(12000)]));
      if (req.signal.aborted) return;
      const priority = { running: 0, waiting: 1, idle: 2 };
      page.accounts.sort(
        (a, b) =>
          priority[group(a)] - priority[group(b)] ||
          Date.parse(b.last_used_at || b.created_at) - Date.parse(a.last_used_at || a.created_at) ||
          a.id.localeCompare(b.id),
      );
      data = page;
      paint();
      if (!paused) timer = setTimeout(refresh, 5000);
    } catch (e) {
      if (!req.signal.aborted) fail(e);
    }
  }
  async function open(id) {
    clearDetail();
    selected = id;
    const req = (detailRequest = new AbortController());
    paint();
    try {
      const detail = await api(
        path,
        { account: id },
        null,
        AbortSignal.any([req.signal, AbortSignal.timeout(12000)]),
      );
      if (req.signal.aborted || detail.id !== selected) return;
      info = detail;
    } catch (e) {
      if (req.signal.aborted) return;
      if (e.status === 401 || e.status === 403) return fail(e);
      info = { error: errMessage(e) };
    }
    paint();
  }
  root.addEventListener("click", (e) => {
    const row = e.target.closest("[data-account]");
    const btn = e.target.closest("button");
    if (row) {
      if (selected !== row.dataset.account) return open(row.dataset.account);
      clearDetail();
    } else if (btn?.hasAttribute("data-acct-retry")) return open(selected);
    else if (btn?.hasAttribute("data-acct-filter")) filter = btn.dataset.acctFilter;
    else if (btn?.hasAttribute("data-acct-pause")) {
      paused = !paused;
      btn.textContent = paused ? "자동 갱신 재개" : "자동 갱신 중지";
      clearTimeout(timer);
      if (!paused) refresh();
    } else return;
    paint();
  });
  search.addEventListener("input", paint);
  provider.addEventListener("change", paint);
  document.addEventListener(
    "visibilitychange",
    () => {
      if (document.hidden) clear();
      else refresh();
    },
    { signal },
  );
  window.addEventListener("pagehide", clear, { signal });
  window.addEventListener(
    "pageshow",
    (e) => {
      if (e.persisted) refresh();
    },
    { signal },
  );
  signal.addEventListener("abort", clear, { once: true });
  refresh();
}
