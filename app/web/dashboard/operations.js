// Aggregate-only views. Never persist server responses or inspect raw requests here.
const escape = (value) =>
  String(value ?? "—").replace(
    /[&<>"']/g,
    (c) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c],
  );
const number = (n, digits = 1) =>
  Number.isFinite(n) ? n.toLocaleString("ko-KR", { maximumFractionDigits: digits }) : "—";
const percent = (n) => (!Number.isFinite(n) ? "—" : n > 0 && n < 0.001 ? "0.1% 미만" : number(n * 100) + "%");
const rate = (n, total) => (total > 0 && Number.isFinite(n) ? percent(n / total) : "—");
const usd = (n) =>
  !Number.isFinite(n)
    ? "미확인"
    : n < 0
      ? "−" + usd(-n)
      : n > 0 && n < 0.0001
        ? "$0.0001 미만"
        : "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: n < 1 ? 4 : 2 });
const time = (n) =>
  !Number.isFinite(n)
    ? "—"
    : n > 0 && n < 1
      ? "1ms 미만"
      : n < 1000
        ? number(n, 0) + "ms"
        : n < 60000
          ? number(n / 1000, 2) + "초"
          : n < 3600000
            ? number(n / 60000) + "분"
            : number(n / 3600000) + "시간";
const sum = (rows, key) => rows.reduce((a, x) => a + x[key], 0);
const warning = (n) => (n > 0 ? '<span class="bad">' + number(n) + "</span>" : number(n));
const note = (message) => '<p class="muted">' + message + "</p>";
const section = (title, content) => "<section><h2>" + title + "</h2>" + content + "</section>";
const toggle = (title, content) => "<details><summary>" + title + "</summary>" + content + "</details>";
const line = (label, text) => label + (text ? "<br><small>" + text + "</small>" : "");
const pair = (low, high) => time(low) + " / " + time(high);
const period = (data) =>
  escape(data.start_date) +
  " – " +
  escape(data.end_date) +
  " · 한국 시간" +
  (data.persistent === false ? " · 서버를 시작한 이후의 기록만 포함" : "");
const missing = note("이 범위에는 기록이 없습니다.");
const human = (row) => row.step === "approval" || row.step === "clarification";
const label = (row) => line(escape(row.label), escape(row.area));

// Cells are escaped or formatted by their callers. Labels are local constants.
function table(headers, rows) {
  if (!rows.length) return missing;
  return (
    '<div class="table-scroll" role="region" aria-label="' +
    headers.join(", ") +
    '" tabindex="0"><table><thead><tr>' +
    headers.map((h) => '<th scope="col">' + h + "</th>").join("") +
    "</tr></thead><tbody>" +
    rows
      .map(
        ([name, ...cells]) =>
          '<tr><th scope="row">' + name + "</th>" + cells.map((x) => "<td>" + x + "</td>").join("") + "</tr>",
      )
      .join("") +
    "</tbody></table></div>"
  );
}

const statusNames = {
  started: "시작",
  completed: "완료",
  failed: "실패",
  cancelled: "취소",
  interrupted: "중단",
  stopped: "정지",
  deferred: "보류",
  waiting: "대기",
  approved: "승인",
  rejected: "거절",
  expired: "만료",
  answered: "답변",
  suspended: "일시 중지",
  restored: "복원",
  resumed: "재개",
  reopened: "재관찰",
  recovering: "복구 중",
  throttled: "호출 제한",
  queue_timeout: "대기 초과",
  succeeded: "성공",
  partial: "부분 성공",
  unknown: "미확인",
  warning: "경고",
  exhausted: "한도 소진",
};

function counts(map, names = {}) {
  return (
    Object.entries(map || {})
      .map(([key, n]) => escape(Object.hasOwn(names, key) ? names[key] : key) + " " + number(n) + "건")
      .join(" · ") || "—"
  );
}

function meter(value, max = 1) {
  if (!Number.isFinite(value) || !Number.isFinite(max) || max <= 0) return "";
  return '<meter aria-hidden="true" min="0" max="' + max + '" value="' + value + '"></meter> ';
}

function daily(step) {
  const days = step?.daily ?? [];
  if (!days.length) return "";
  const peak = Math.max(...days.map((d) => d.calls ?? 0));
  const slow = Math.max(...days.map((d) => d.p50_ms ?? 0));
  return table(
    ["날짜", "종료 호출", "실패", "실패율", "중앙값"],
    days.map((d) => [
      escape(d.day),
      meter(d.calls, peak) + number(d.calls),
      warning(d.failed),
      rate(d.failed, d.calls),
      meter(d.p50_ms, slow) + time(d.p50_ms),
    ]),
  );
}

function waitTable(steps) {
  const waits = steps.filter(human);
  if (!waits.length) return "";
  return section(
    "승인과 추가 질문",
    table(
      ["단계", "승인·답변", "거절", "만료", "종료 미확인", "중앙값 / P95"],
      waits.map((s) => [
        escape(s.label),
        number(s.statuses[s.step === "approval" ? "approved" : "answered"] ?? 0),
        s.step === "approval" ? number(s.statuses.rejected ?? 0) : "해당 없음",
        number(s.statuses.expired ?? 0),
        number(s.unfinished),
        pair(s.p50_ms, s.p95_ms),
      ]),
    ) + note("사용자 응답 대기는 실행 시간에서 제외합니다. 거절과 만료는 서버 실패에 포함하지 않습니다."),
  );
}

function release(value) {
  const id = String(value ?? "");
  if (id === "unknown" || !id) return "미확인";
  const pr = /^pr-([1-9][0-9]{0,6})$/.exec(id);
  const sha = /^sha-([a-f0-9]{12})$/.exec(id);
  if (!pr && !sha) return escape(id);
  const path = pr ? "pull/" + pr[1] : "commit/" + sha[1];
  return (
    '<a target="_blank" rel="noopener noreferrer" href="https://github.com/Hearts-Team/Iris-Server/' +
    path +
    '">' +
    (pr ? "#" + pr[1] : sha[1]) +
    "</a>"
  );
}

function priorities(report) {
  if (!report.priorities?.length) return "";
  return section(
    "먼저 확인할 단계",
    table(
      ["단계", "관측된 변화", "배포 후보"],
      report.priorities.map((s) => [
        label(s),
        line(escape(s.text), s.alongside ? escape(s.alongside) : ""),
        line(s.suspects.map(release).join(" · ") || "—", s.outside ? "외부 요인 가능" : ""),
      ]),
    ),
  );
}

function performance(report) {
  const steps = report.steps;
  const tasks = steps.find((s) => s.step === "task");
  const totals = tasks
    ? section(
        "서버 실행",
        table(
          ["종료된 실행", "정상 종료", "실패", "취소", "종료 미확인", "중앙값 / P95"],
          [
            [
              number(tasks.calls),
              line(number(tasks.statuses.completed ?? 0), rate(tasks.statuses.completed ?? 0, tasks.calls)),
              warning(tasks.failed),
              number(tasks.cancelled),
              number(tasks.unfinished),
              pair(tasks.p50_ms, tasks.p95_ms),
            ],
          ],
        ) +
          note(
            "서버 전체 집계라서 기록에 동의한 실행 수와 다를 수 있습니다. 정상 종료된 요청도 실제 목표를 달성했는지는 별도로 검토합니다.",
          ) +
          (tasks.daily?.length ? toggle("날짜별 실행량과 지연 시간", daily(tasks)) : ""),
      )
    : "";
  const times = section(
    "단계별 처리 시간",
    table(
      ["단계", "자체 비중", "종료 호출", "실패", "중앙값 / P95", "자체 P95", "자체 누적"],
      steps
        .filter((s) => !human(s))
        .map((s) => [
          label(s),
          meter(s.share) + percent(s.share),
          number(s.calls),
          warning(s.failed),
          pair(s.p50_ms, s.p95_ms),
          time(s.self_p95_ms),
          time(s.self_total_ms),
        ]),
    ) +
      note(
        "자체 시간은 하위 호출을 뺀 시간입니다. 전화 결과 대기와 기기 응답 대기는 실행 시간에 포함하고 별도 단계로 집계합니다. 지연 시간은 정상 처리된 호출 기준이며 실패만 기록하는 단계의 전체 호출 수는 알 수 없습니다.",
      ),
  );
  const details = steps
    .map((s) => {
      const content =
        table(
          ["단계 코드", "취소", "종료 미확인", "시간 미확인", "자체 중앙값"],
          [
            [
              escape(s.step),
              number(s.cancelled),
              warning(s.unfinished),
              warning(s.untimed),
              time(s.self_p50_ms),
            ],
          ],
        ) +
        "<p>" +
        counts(s.statuses, statusNames) +
        "</p>" +
        (Object.keys(s.errors).length ? note("오류 · " + counts(s.errors)) : "") +
        (Object.keys(s.outcomes).length ? note("업무 결과 · " + counts(s.outcomes, statusNames)) : "") +
        (s.usage
          ? note(
              "전송 " +
                number(s.usage.sent) +
                "회 · 재시도 " +
                number(s.usage.retries) +
                "회 · " +
                counts(s.usage.models),
            )
          : "") +
        (s === tasks ? "" : daily(s));
      return toggle(
        escape(s.label) + "　<small>" + escape(s.area) + " · 실패 " + number(s.failed) + "건</small>",
        content,
      );
    })
    .join("");
  return (
    totals +
    priorities(report) +
    times +
    waitTable(steps) +
    (details ? section("단계별 상태와 일별 추이", details) : "")
  );
}

const changeNames = {
  time: "중앙값",
  slow: "지연율",
  failed: "실패율",
  unresolved: "결과 미확인율",
  cancelled: "취소율",
  rejected: "거절률",
  input_tokens: "평균 입력 토큰",
  calls: "실행당 호출",
};

function changes(report) {
  const items = report.changes ?? [];
  if (!items.length)
    return (
      priorities(report) +
      note("비교 기준을 넘는 변화가 없습니다. 전후 기록이 적으면 차이를 감지하지 못할 수 있습니다.")
    );
  const rows = items.map((c) => {
    const format =
      c.metric === "time" ? time : c.metric === "input_tokens" || c.metric === "calls" ? number : percent;
    const display = Object.hasOwn(changeNames, c.metric) ? changeNames[c.metric] : c.metric;
    const candidates = c.suspects.map(
      (x) => (x.previous ? release(x.previous) + " → " : "") + release(x.release),
    );
    return [
      line(escape(c.label), escape(display) + " · " + escape(c.since)),
      line(format(c.before), number(c.before_count) + "건"),
      line(format(c.after), number(c.after_count) + "건"),
      line(c.worse ? '<b class="bad">악화</b>' : '<b class="good">개선</b>', c.ongoing ? "최근" : "이전"),
      line(candidates.join("<br>") || "—", c.outside ? "외부 요인 가능" : ""),
    ];
  });
  return (
    section(
      "배포 전후 변화",
      table(["단계와 지표", "이전", "이후", "방향", "배포 후보"], rows) +
        note(
          "이전·이후 값 아래는 표본 수입니다. 배포일이 겹쳐도 원인은 제공자 지연이나 사용 패턴 변화일 수 있습니다.",
        ),
    ) +
    section(
      "변화별 근거",
      items
        .map((c) =>
          toggle(
            escape(c.since) + "　" + escape(c.label),
            "<p>" +
              escape(c.text) +
              "</p>" +
              (c.alongside ? note("함께 개선된 지표 · " + escape(c.alongside)) : "") +
              daily(report.steps.find((s) => s.step === c.step)),
          ),
        )
        .join(""),
    )
  );
}

function tools(report) {
  const rows = report.steps;
  const calls = rows.filter((s) => s.step.startsWith("tool.") || Object.keys(s.outcomes).length);
  const errors = rows.filter((s) => Object.keys(s.errors).length);
  const blocks = [
    [
      "웹 탐색과 외부 작업",
      (s) =>
        ["plan", "action", "verify", "phone_dial", "phone_result_wait", "device_response_wait",
          "search_api_wait", "public_api_wait", "calendar_api_wait", "slot_reacquire_wait",
          "speech", "public_select"].includes(s.step),
    ],
    ["기억과 선제 알림", (s) => ["Memory", "Proactivity"].includes(s.area) || s.step === "collect"],
  ];
  return (
    section(
      "도구별 실행 결과",
      table(
        ["도구", "종료 호출", "실패", "P95", "업무 결과"],
        calls.map((s) => [
          label(s),
          number(s.calls),
          warning(s.failed),
          time(s.p95_ms),
          counts(s.outcomes, statusNames),
        ]),
      ) +
        note(
          "업무 결과는 완료된 도구가 반환한 값입니다. 결과 미확인은 외부 서비스에서 처리 여부를 확인해야 합니다.",
        ),
    ) +
    waitTable(rows) +
    blocks
      .map(([heading, test]) =>
        section(
          heading,
          table(
            ["단계", "호출", "실패", "중앙값 / P95", "상태"],
            rows
              .filter(test)
              .map((s) => [
                label(s),
                number(s.calls),
                warning(s.failed),
                pair(s.p50_ms, s.p95_ms),
                counts(s.statuses, statusNames),
              ]),
          ),
        ),
      )
      .join("") +
    section(
      "단계별 오류 코드",
      table(
        ["단계", "실패율", "코드와 발생 건수"],
        errors.map((s) => [label(s), rate(s.failed, s.calls), counts(s.errors)]),
      ) + note("동일한 실행에서 여러 단계가 오류를 기록할 수 있습니다."),
    )
  );
}

function budgets(usage) {
  const server = usage.daily_budget,
    background = usage.background_daily_budget;
  const rows = [
    ["서버 전체", server],
    ["백그라운드", background],
  ].filter(([, b]) => b);
  if (!rows.length) return note("오늘의 예산 정보가 제공되지 않았습니다.");
  const amount = server && background ? Math.min(server.remaining_usd, background.remaining_usd) : null;
  return section(
    "오늘의 예산",
    table(
      ["범위", "한도", "사용", "예약", "잔액", "상태"],
      rows.map(([name, b]) => [
        name,
        usd(b.limit_usd),
        usd(b.spent_usd),
        usd(b.reserved_usd),
        usd(b.remaining_usd),
        b.status === "warning"
          ? '<span class="bad">80% 이상</span>'
          : b.status === "exhausted"
            ? '<span class="bad">한도 도달</span>'
            : b.status === "ok"
              ? "정상"
              : "미확인",
      ]),
    ) +
      note(
        "한국 시간 기준입니다. 예약액에는 진행 중이거나 비용이 확인되지 않은 호출이 포함됩니다." +
          (amount == null
            ? ""
            : " 백그라운드는 서버 전체에 포함되며 지금 추가로 쓸 수 있는 금액은 최대 " +
              usd(amount) +
              "입니다."),
      ),
  );
}

function subtotal(value, missing) {
  return missing ? line(value ? usd(value) : "미확인", "미확인 " + number(missing) + "건") : usd(value);
}

function roleCosts(report) {
  const roles = report.steps
    .filter((s) => s.usage)
    .sort((a, b) => b.usage.known_cost_usd - a.usage.known_cost_usd);
  if (!roles.length) return note("이 기간에 기록된 모델 역할이 없습니다.");
  const aggregate = (key) =>
    sum(
      roles.map((r) => r.usage),
      key,
    );
  const totals = note(
    period(report) +
      " · 전송 " +
      number(aggregate("sent")) +
      "회 · 재시도 " +
      number(aggregate("retries")) +
      "회 · 확인된 추정 비용 " +
      usd(aggregate("known_cost_usd")),
  );
  const countsByRole = roles.map(({ label, usage: u }) => [
    line(escape(label), counts(u.models)),
    number(u.sent),
    number(u.retries),
    line(number(u.input_tokens), "중앙값 " + number(u.input_p50, 0)),
    number(u.output_tokens),
    subtotal(u.known_cost_usd, u.missing_cost),
  ]);
  return section(
    "역할별 모델 전송",
    totals +
      table(["역할과 모델", "전송", "재시도", "입력 토큰", "출력 토큰", "확인 비용"], countsByRole) +
      note(
        "전송에는 재시도가 포함됩니다. 토큰 미확인 " +
          number(aggregate("missing_usage")) +
          "건 · 비용 미확인 " +
          number(aggregate("missing_cost")) +
          "건 · 전화, 음성 합성, 임베딩과 외부 도구 요금은 제외합니다.",
      ) +
      toggle(
        "전송 대기와 모델 응답 시간",
        table(
          ["역할", "전송 전 보류", "대기 누적", "응답 누적", "토큰 미확인", "비용 미확인"],
          roles.map(({ label, usage: u }) => [
            escape(label),
            number(u.held),
            time(u.wait_ms),
            time(u.sdk_ms),
            warning(u.missing_usage),
            warning(u.missing_cost),
          ]),
        ),
      ),
  );
}

function teamCosts(usage) {
  const t = usage.total;
  const models = usage.models ?? [];
  // Only the validated display name is shown. Neither IDs nor credentials enter the markup.
  const keys = (usage.keys ?? []).map(({ developer, usage: u, daily_budget: b }, i) => {
    const name =
      typeof developer === "string" &&
      /^[가-힣A-Za-z0-9_-]{1,40}$/.test(developer) &&
      !/^(?:hearts_dev_|sk-|AKIA|ASIA)/i.test(developer)
        ? escape(developer)
        : "팀 키";
    return [
      name + " · " + number(i + 1),
      number(u.requests),
      number(u.retries),
      number(u.total_tokens),
      subtotal(u.known_cost_usd, u.unpriced_requests),
      b ? usd(b.remaining_usd) : "—",
    ];
  });
  return section(
    "개인 키로 시작한 요청",
    note(period(usage) + " · 웹과 API 합산 · 최대 30일") +
      table(
        ["범위", "전송", "재시도", "입력 토큰", "출력 토큰", "확인 비용"],
        [
          [
            "모든 개인 키",
            number(t.requests),
            number(t.retries),
            number(t.input_tokens),
            number(t.output_tokens),
            subtotal(t.known_cost_usd, t.unpriced_requests),
          ],
          ...models.map((m) => [
            line(escape(m.model_id), escape(m.region)),
            number(m.requests),
            number(m.retries),
            number(m.input_tokens),
            number(m.output_tokens),
            subtotal(m.known_cost_usd, m.unpriced_requests),
          ]),
        ],
      ) +
      note(
        "캐시 토큰은 입력에 포함됩니다. 토큰 미확인 " +
          number(t.missing_usage_requests) +
          "건 · 미책정 비용을 제외한 추정치이며 청구 금액과 다를 수 있습니다.",
      ) +
      toggle(
        "모델별 캐시 사용량",
        table(
          ["모델", "읽기 토큰", "쓰기 토큰", "절감 추정액", "토큰 미확인"],
          models.map((m) => [
            line(escape(m.model_id), escape(m.region)),
            number(m.cache_read_tokens),
            number(m.cache_write_tokens),
            usd(m.cache_savings_usd),
            warning(m.missing_usage_requests),
          ]),
        ),
      ) +
      toggle(
        "발급 키별 사용량 · " + number(keys.length) + "개",
        table(["발급 이름 · 순번", "전송", "재시도", "확인 토큰", "확인 비용", "오늘 잔액"], keys) +
          note("비용순으로 표시하며 만료·폐기된 키도 포함합니다."),
      ),
  );
}

export function operations(view, report, usage, ctx = {}) {
  if (!Array.isArray(report?.steps)) report = null;
  const noMetrics = note(
    "서버 단계 지표를 불러오지 못했습니다. " +
      escape(ctx.reportError || "집계 설정과 조회 권한을 확인하세요."),
  );
  let output;
  if (view === "cost") {
    output =
      (usage?.total
        ? budgets(usage)
        : note(
            "팀 키 사용량을 불러오지 못했습니다. " +
              escape(ctx.usageError || "관리자 권한과 집계 설정을 확인하세요."),
          )) +
      (report ? roleCosts(report) : noMetrics) +
      (usage?.total ? teamCosts(usage) : "");
  } else if (!report) {
    output = noMetrics;
  } else {
    const date = report.start_date && report.end_date ? period(report) : "최근 " + number(ctx.days) + "일";
    output =
      note(date + " · 현재 배포 " + release(report.release)) +
      (view === "changes" ? changes(report) : view === "tools" ? tools(report) : performance(report));
  }
  return '<div class="ops">' + output + "</div>";
}

export { escape, number, time, table, section, note, toggle, line, statusNames };

// These are independent server aggregates. One run can contribute many calls and failures.
function diagnosticLink(row) {
  const text = escape(row.label || row.step);
  return (
    '<button type="button" class="text" data-diagnostic-step="' +
    escape(row.step) +
    '" aria-label="' +
    text +
    ' 진단 기록 보기">' +
    text +
    "</button>"
  );
}

function byFailures(a, b) {
  return b.failed - a.failed || (b.share ?? 0) - (a.share ?? 0) || (b.calls ?? 0) - (a.calls ?? 0);
}

// API dates already name Korean calendar days. UTC arithmetic keeps the labels independent
// of the browser time zone, including when a date is missing from every series.
function calendar(report) {
  const start = Date.parse(report.start_date);
  const end = Date.parse(report.end_date);
  const day = 86400000;
  const n = (end - start) / day + 1;
  if (!Number.isInteger(n) || n < 1 || n > 90) return [];
  return Array.from({ length: n }, (_, i) => new Date(end - day * i).toISOString().slice(0, 10));
}

function heatValue(what, value, peak, volume) {
  if (!Number.isFinite(value)) return "<span>—</span>";
  const level = peak > 0 ? Math.ceil((5 * value) / peak) : 0;
  const cls = (volume ? "volume v" : "l") + level;
  return (
    '<span class="' + cls + '" title="' + what + " " + number(value) + '건">' + number(value) + "</span>"
  );
}

function dayCell(day, maxCalls, maxFailed) {
  if (!day) return '<td class="day-pair" aria-label="기록 없음">—</td>';
  const calls = day.calls == null ? "종료 수 미확인" : "종료 " + number(day.calls) + "건";
  const description = calls + ", 실패 " + number(day.failed) + "건, 중앙값 " + time(day.p50_ms);
  return (
    '<td class="day-pair" aria-label="' +
    description +
    '" title="' +
    description +
    '">' +
    heatValue("종료", day.calls, maxCalls, true) +
    heatValue("실패", day.failed, maxFailed, false) +
    "</td>"
  );
}

const diagnose = "단계 이름을 누르면 최근 CloudWatch 진단 기록을 확인할 수 있습니다.";
const unavailable = note("서버 단계 지표를 불러오지 못했습니다. 조회 권한과 집계 설정을 확인하세요.");
const noSteps = note("선택한 기간에 기록된 서버 단계가 없습니다.");

// Group measured steps only. The ledger has no task IDs for distinct counts per group.
function workArea({ step, area }) {
  if (step === "device_response_wait" || /^llm\.(shopping|mobile_.*)$/.test(step)) return "기기 조작·상품 비교";
  if (["plan", "action", "verify", "tool.browser_use", "tool.web_search", "search_api_wait", "llm.browser_plan"].includes(step))
    return "웹 탐색·검색";
  if (
    ["phone_dial", "phone_result_wait", "speech", "llm.phone_draft", "tool.make_phone_call"].includes(step) ||
    /booking|venue/.test(step)
  )
    return "전화·예약";
  if (["approval", "clarification"].includes(step)) return "승인·추가 질문";
  if (step.includes("memory") || area === "Memory") return "기억";
  if (/mail|notice/.test(step) || area === "Proactivity") return "메일·선제 알림";
  if (area === "Integration") return "연동·조회";
  if (step.startsWith("llm.") || step === "model" || step === "decision_7c") return "대화·판단";
  return "기타 실행 단계";
}

export function workMatrix(report, focus = "") {
  const title = "서버 전체 · 일별 호출과 실패";
  const steps = report?.steps;
  if (!steps?.length) return '<div class="ops">' + section(title, steps ? noSteps : unavailable) + "</div>";

  const days = calendar(report);
  const dates = new Set(days);
  const all = steps.flatMap((s) => s.daily ?? []).filter((d) => dates.has(d.day));
  const peak = (key) => all.reduce((max, d) => Math.max(max, d[key] ?? 0), 0);
  const maxCalls = peak("calls"),
    maxFailed = peak("failed");
  const columns = days
    .map(
      (day) =>
        '<th scope="col"><time datetime="' +
        day +
        '" aria-label="' +
        day +
        '">' +
        day.slice(5).replace("-", "/") +
        "</time></th>",
    )
    .join("");
  const areas = [...new Set(steps.filter((s) => s.step !== "task").map(workArea))];
  const selected = areas.includes(focus) ? focus : "";
  const choose =
    '<label>업무 <select id="work-area"><option value="">전체 업무</option>' +
    areas
      .map((area) => "<option" + (area === selected ? " selected" : "") + ">" + escape(area) + "</option>")
      .join("") +
    "</select></label>";
  const sorted = steps
    .filter((s) => !selected || s.step === "task" || workArea(s) === selected)
    .sort((a, b) => Number(b.step === "task") - Number(a.step === "task") || byFailures(a, b));
  const rows = sorted
    .map((s) => {
      const cells = new Map((s.daily ?? []).map((d) => [d.day, d]));
      const kind = s.step.startsWith("llm.")
        ? "모델"
        : s.step.startsWith("tool.")
          ? "도구"
          : human(s)
            ? "사용자 대기"
            : s.step === "task"
              ? "전체"
              : "처리 단계";
      return (
        '<tr><th scope="row">' +
        line(diagnosticLink(s), kind) +
        "</th><td>" +
        number(s.calls) +
        "</td><td>" +
        line(warning(s.failed), rate(s.failed, s.calls)) +
        "</td><td>" +
        time(s.p95_ms) +
        "</td>" +
        days.map((day) => dayCell(cells.get(day), maxCalls, maxFailed)).join("") +
        "</tr>"
      );
    })
    .join("");
  const matrix =
    '<div class="table-scroll" role="region" aria-label="서버 단계별 일간 종료와 실패 건수" tabindex="0">' +
    '<table class="daily-matrix"><thead><tr><th scope="col">단계</th><th scope="col">종료</th>' +
    '<th scope="col">실패 · 비율</th><th scope="col">P95</th>' +
    columns +
    "</tr></thead><tbody>" +
    rows +
    "</tbody></table></div>";
  return (
    '<div class="ops">' +
    section(
      title,
      '<div class="row">' +
        choose +
        note(period(report) + " · 실행 전체는 모든 업무 기준입니다. " + diagnose) +
        "</div>" +
        note(
          "날짜별 위쪽은 종료 수, 아래쪽은 실패 수입니다. 각 색은 표 전체에서 해당 건수가 많을수록 진합니다. —는 집계값이 없다는 뜻입니다.",
        ) +
        matrix +
        note(
          "왼쪽 세 수치는 조회 기간 전체 기준입니다. 한 실행에 같은 단계가 여러 번 포함될 수 있습니다. 실패만 기록하는 단계는 종료 수와 실패율을 계산하지 않습니다.",
        ),
    ) +
    "</div>"
  );
}

function rolesTable(roles) {
  const ranked = [...roles].sort(
    (a, b) => b.usage.known_cost_usd - a.usage.known_cost_usd || byFailures(a, b),
  );
  const rows = ranked.map((s) => {
    const u = s.usage;
    return [
      line(diagnosticLink(s), escape(s.step)),
      counts(u.models),
      line(number(u.sent), "재시도 " + number(u.retries)),
      warning(s.failed),
      time(s.p95_ms),
      line(
        number(u.input_tokens) + " / " + number(u.output_tokens),
        u.missing_usage ? "미확인 " + number(u.missing_usage) + "건" : "",
      ),
      subtotal(u.known_cost_usd, u.missing_cost),
    ];
  });
  return section(
    "서버 전체 · 모델 역할별 사용량",
    table(["모델 역할", "모델별 전송", "전체 전송", "실패", "P95", "입력 / 출력 토큰", "추정 비용"], rows) +
      note(
        "확인된 비용이 큰 순입니다. 전송에는 재시도가 포함됩니다. 한 역할에서 여러 모델을 썼다면 비용과 토큰은 역할 합계입니다.",
      ),
  );
}

function executionTable(title, steps, isTool) {
  const rows = [...steps]
    .sort(byFailures)
    .map((s) => [
      line(diagnosticLink(s), escape(s.step)),
      number(s.calls),
      line(warning(s.failed), rate(s.failed, s.calls)),
      pair(s.p50_ms, s.p95_ms),
      meter(s.share) + percent(s.share),
      counts(isTool ? s.outcomes : s.statuses, statusNames),
      counts(s.errors),
    ]);
  return section(
    title,
    table(
      [
        "단계",
        "종료",
        "실패 · 비율",
        "중앙값 / P95",
        "자체 시간 비중",
        isTool ? "업무 결과" : "상태",
        "오류 코드",
      ],
      rows,
    ) +
      note(
        isTool
          ? "실패가 많은 순입니다. 업무 결과는 호출을 완료한 도구가 보고한 작업의 성공 여부입니다."
          : "실패가 많은 순입니다. 자체 시간은 하위 호출을 뺀 시간이며 사용자 응답 대기는 비중 계산에서 제외합니다.",
      ),
  );
}

// Per-model spend is available only for requests attributed to issued keys. Do not split
// role totals proportionally across models or combine them with this second ledger.
function modelCosts(usage) {
  const models = [...usage.models].sort((a, b) => b.known_cost_usd - a.known_cost_usd);
  return section(
    "개인 키 사용분 · 모델별 비용",
    note(
      period(usage) + " · 개인 키로 시작한 웹·API 요청만 포함합니다. 서버 전체 비용과 중복될 수 있습니다.",
    ) +
      table(
        [
          "모델과 리전",
          "전송",
          "재시도",
          "입력 토큰",
          "출력 토큰",
          "토큰 미확인",
          "캐시 절감 추정액",
          "추정 비용",
        ],
        models.map((m) => [
          line(escape(m.model_id), escape(m.region)),
          number(m.requests),
          number(m.retries),
          number(m.input_tokens),
          number(m.output_tokens),
          warning(m.missing_usage_requests),
          usd(m.cache_savings_usd),
          subtotal(m.known_cost_usd, m.unpriced_requests),
        ]),
      ),
  );
}

export function modelCatalog(report, usage) {
  const steps = report?.steps;
  const sections = [];
  if (steps?.length) {
    const roles = steps.filter((s) => s.usage);
    const tools = steps.filter((s) => s.step.startsWith("tool."));
    const workflow = steps.filter((s) => !s.usage && !s.step.startsWith("tool."));
    sections.push(note(period(report) + " · " + diagnose));
    if (roles.length) sections.push(rolesTable(roles));
    if (tools.length) sections.push(executionTable("도구별 처리 결과", tools, true));
    if (workflow.length) sections.push(executionTable("실행 단계별 상태", workflow, false));
  } else {
    sections.push(steps ? noSteps : unavailable);
  }
  if (usage?.models?.length) sections.push(modelCosts(usage));
  else if (usage?.models) sections.push(note("이 기간에 개인 키로 전송한 모델 요청이 없습니다."));
  return '<div class="ops">' + sections.join("") + "</div>";
}
