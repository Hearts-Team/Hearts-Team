// Run with node --test tests/dashboard/browser.cjs and Playwright installed.
// Optional CHROMIUM_EXECUTABLE_PATH selects an existing Chromium installation.
const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");
const { chromium } = require("playwright");

const root = path.resolve(__dirname, "../../app/web/dashboard");
const origin = "https://admin.heyiris.xyz";
const run = "00000000-0000-4000-8000-000000000001";
const call = "00000000-0000-4000-8000-000000000007";
const older = "00000000-0000-4000-8000-000000000002";
const cursor = "c".repeat(32);
const end = "2027-01-07";
const dates = { start_date: "2027-01-01", end_date: end, persistent: true };
const step = {
  area: "Interaction",
  calls: 3,
  failed: 1,
  cancelled: 0,
  unfinished: 0,
  untimed: 0,
  statuses: { completed: 2, failed: 1 },
  errors: { TIMEOUT: 1 },
  outcomes: {},
  usage: null,
  p50_ms: 980,
  p95_ms: 1250,
  self_p95_ms: 1150,
  share: 0.25,
  daily: [{ day: end, calls: 3, failed: 1, p50_ms: 980 }],
};
const metrics = {
  ...dates,
  steps: [
    { ...step, step: "task", label: "실행 전체" },
    { ...step, step: "tool.web_search", label: "웹 검색", outcomes: { succeeded: 2 } },
    {
      ...step,
      step: "llm.mobile_use",
      label: "기기 화면 조작 모델",
      usage: {
        models: { North: 3 },
        sent: 3,
        retries: 0,
        input_tokens: 713,
        output_tokens: 44,
        known_cost_usd: 1.32,
        missing_cost: 0,
        missing_usage: 0,
      },
    },
  ],
  priorities: [],
  changes: [],
};
const emptyRecords = {
  runs: 0,
  events: 0,
  signals: {},
  dimensions: {},
  stages: [],
  examples: [],
  statuses: {},
  routes: [],
  reviews: { passed: 0, missed: 0, unknown: 0, unreviewed: 0 },
};
function diagnostic(query) {
  const filtered = query.get("step"),
    detail = query.get("run_id"),
    more = query.has("cursor");
  const id = detail || (more ? older : run);
  const event = (seq, stage, status, fields = {}) => ({
    run_id: id,
    segment_id: "00000000-0000-4000-8000-000000000003",
    sequence: seq,
    at: "2027-01-0" + (id === run ? 7 : 6) + "T00:00:0" + seq + "Z",
    stage,
    status,
    ...fields,
  });
  const tool = event(2, "tool", "failed", {
    tool_name: "web_search",
    call_id: call,
    error_code: "TIMEOUT",
    duration_ms: 980,
  });
  const missing = filtered === "llm.mobile_use";
  const events = missing
    ? []
    : filtered
      ? [tool]
      : [event(1, "task", "started"), tool, event(3, "task", "failed", { duration_ms: 1300 })];
  const truncated = !!filtered && !more && !missing;
  return {
    enabled: true,
    region: "ap-northeast-2",
    days: Number(query.get("days")),
    observed_at: end + "T09:00:00Z",
    logs: { status: "ok", events, truncated, cursor: truncated ? cursor : null, step: filtered },
  };
}

test("server data, diagnostics, pagination and independent outages with no consented runs", async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE_PATH,
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
  });
  try {
    const context = await browser.newContext({ offline: true, serviceWorkers: "block" });
    const page = await context.newPage();
    page.setDefaultTimeout(3500);
    const errors = [],
      requests = [];
    const unavailable = new Set();
    let enabled = true,
      owner = true,
      inspected = 0,
      missing = false;
    const accountsPath = "/admin/runs/dashboard/accounts";
    const asOf = "2027-01-02T03:12:20Z";
    const current = { channel: "app", status: "running", action: "웹 검색", at: asOf };
    const team = [
      ["google", "alpha@example.invalid", [current]],
      [
        "apple",
        "delta@privaterelay.example.invalid",
        [{ ...current, status: "waiting_approval", action: "전화 발신" }],
      ],
      ["kakao", null, [{ ...current, status: "waiting_answer", action: "추가 질문" }]],
      ["google", "west@example.invalid", [{ ...current, channel: "web", action: "브라우저 탐색" }]],
      ["team", null, []],
      ["apple", null, []],
    ].map(([provider, email, active], i) => ({
      provider,
      email,
      id: (0x176be8a1 + i * 0x11234567).toString(16).repeat(4),
      current: active,
      last_used_at: i === 5 ? null : asOf,
      created_at: asOf,
      has_access: i !== 4,
    }));
    const settings = "/admin/runs/dashboard/inspect";
    const record = "/admin/runs/records/" + run;
    const assets = new Set([
      "index.html",
      "dashboard.css",
      "dashboard.js",
      "analysis.js",
      "accounts.js",
      "cloud.js",
      "trace.js",
      "operations.js",
      "shared.js",
    ]);
    page.on("pageerror", (e) => errors.push(e.message));
    await context.route("**/*", async (route) => {
      const req = route.request(),
        url = new URL(req.url());
      const file = url.pathname.slice(1) || "index.html";
      if (url.origin === origin && url.pathname === settings) {
        if (req.method() === "POST" && owner) enabled = req.postDataJSON().enabled;
        else assert.equal(req.method(), "GET");
        return route.fulfill({ json: { enabled, can_manage: owner } });
      }
      if (req.method() === "GET" && url.origin === origin) {
        if (assets.has(file))
          return route.fulfill({
            path: path.join(root, file),
            headers: {
              "Content-Security-Policy":
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            },
          });
        requests.push(url);
        if (unavailable.has(url.pathname))
          return route.fulfill({ status: 503, json: { detail: "DO_NOT_EXPOSE" } });
        switch (url.pathname) {
          case accountsPath: {
            const id = url.searchParams.get("account");
            return route.fulfill({
              json: id
                ? {
                    id,
                    history_available: true,
                    recent: [{ ...current, status: "completed", action: "일정 조회" }],
                    usage: { ...dates, requests: 32, tokens: 12460, known_cost_usd: 0.45 },
                  }
                : { as_of: asOf, accounts: team },
            });
          }
          case record:
            assert.equal(url.search, "?inspect=true");
            inspected++;
            if (!enabled || missing) return route.fulfill({ status: enabled ? 404 : 403, json: {} });
            return route.fulfill({
              json: [
                {
                  kind: "request",
                  data: {
                    source: "user",
                    message: "검색 요청 예시",
                    previous: { messages: [{ role: "assistant", text: "앞 대화 예시" }] },
                  },
                },
                {
                  kind: "tool",
                  data: {
                    call_id: call,
                    name: "web_search",
                    args: { query: "<img src=x> 예시" },
                    result: "요청 시간 초과",
                    status: "failed",
                  },
                },
                { kind: "end", data: { message: "처리 결과 예시", status: "failed" } },
              ],
            });
          case "/admin/runs/dashboard":
            return route.fulfill({ json: emptyRecords });
          case "/admin/runs/metrics":
            return route.fulfill({ json: metrics });
          case "/admin/runs/dashboard/usage":
            return route.fulfill({ json: { ...dates, models: [], keys: [] } });
          case "/admin/runs/dashboard/aws":
            return route.fulfill({ json: diagnostic(url.searchParams) });
        }
      }
      errors.push("Unexpected " + req.method() + " " + url.pathname);
      return route.abort();
    });
    const nav = async (name) => {
      const link = "nav a[href='#" + name + "']";
      await page.locator(link).click();
      await page.locator(link + '[aria-current="page"]').waitFor();
    };
    const diagnosticRow = (id) => page.locator('.diag-runs th [data-diagnostic="' + id + '"]');
    const searchStep = '[data-diagnostic-step="tool.web_search"]';
    const visible = (selector) => page.locator(selector).first().waitFor();
    await page.goto(origin + "/");
    await visible(".server-summary .kpis");
    await diagnosticRow(run).waitFor();
    await nav("catalog");
    await visible('.ops [data-diagnostic-step="llm.mobile_use"]');
    assert.match(await page.locator("#content").innerText(), /North/);

    await page.locator('.ops [data-diagnostic-step="llm.mobile_use"]').first().click();
    await page.getByText(/실행별 순서를 확인할 수 없습니다/).waitFor();
    const scope = await page.locator(".diag-metrics").innerText();
    assert.match(scope, /기기 화면 조작 모델/);
    assert.match(scope, /종료 3건/);
    assert.match(scope, /실패 1건/);
    assert.match(scope, /P95 1\.25초/);
    assert.equal(await page.locator(".diag-runs").count(), 0);
    await page.locator("#diag-query [data-browse]").click();
    await diagnosticRow(run).waitFor();
    assert.equal(await page.locator(".diag-metrics").count(), 0);
    await diagnosticRow(run).click();
    await page.locator("dialog").getByText("진단 이벤트 3건").waitFor();
    assert.match(await page.locator("dialog").innerText(), /TIMEOUT/);
    assert.ok(
      requests.some((url) => url.searchParams.get("run_id") === run && !url.searchParams.has("step")),
    );
    await page.locator('dialog button[data-jump="1"]').click();
    assert.equal(await page.locator("dialog .diag-timeline details[open]").count(), 1);
    assert.equal(inspected, 0);
    await page.getByRole("button", { name: "첫 이상 원문" }).click();
    await visible(".inspect-row.is-match[open]");
    assert.match(await page.locator(".inspect-row.is-match").innerText(), /<img src=x> 예시/);
    assert.equal(await page.locator(".inspect-content img").count(), 0);
    assert.equal(inspected, 1);
    await page.getByRole("button", { name: "원문 숨기기" }).click();
    assert.equal(await page.locator(".inspect-content").count(), 0);
    await page.getByRole("button", { name: "최장 단계 원문" }).click();
    await visible(".inspect-row.is-match[open]");
    await page.locator("#inspect-open").click();
    await visible('.inspect-row[data-kind="request"][open]');
    assert.match(await page.locator(".inspect-content").textContent(), /앞 대화 예시/);
    for (const width of [390, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      assert.ok(await page.locator("dialog").evaluate((el) => el.scrollWidth <= el.clientWidth));
    }
    missing = true;
    await page.locator("#inspect-open").click();
    await page.getByText(/저장된 원문이 없습니다/).waitFor();
    assert.equal(await page.locator(".inspect-row").count(), 0);
    assert.equal(await page.locator(".diag-timeline details[open]").count(), 1);
    missing = false;
    await page.locator("dialog [data-close]").click();
    await page.locator("dialog").waitFor({ state: "hidden" });

    await page.locator("#inspect-settings").click();
    await page.getByRole("button", { name: "팀 전체 끄기" }).click();
    await page.getByRole("button", { name: "팀 전체 켜기" }).waitFor();
    await diagnosticRow(run).click();
    await visible(".diag-summary");
    assert.equal(await page.locator("#inspect-open").isVisible(), false);
    await page.locator("dialog [data-close]").click();
    await page.getByRole("button", { name: "팀 전체 켜기" }).click();
    await page.getByRole("button", { name: "팀 전체 끄기" }).waitFor();
    owner = false;
    await page.reload();
    await diagnosticRow(run).click();
    await visible("#inspect-open");
    assert.equal(await page.locator("#inspect-settings").isVisible(), false);
    await page.locator("dialog [data-close]").click();
    await page.locator('button[data-source="consent"]').click();
    await page.getByText(/상세 기록 0건/).waitFor();
    await page.locator('button[data-source="server"]').click();
    await diagnosticRow(run).waitFor();
    await nav("matrix");
    await page.locator(".daily-matrix " + searchStep).click();
    await visible("[data-log-more]");
    assert.equal(await page.locator("#diag-query [name=step]").inputValue(), "tool.web_search");
    await page.locator("[data-log-more]").click();
    await diagnosticRow(older).waitFor();
    assert.equal(await page.locator(".diag-runs tbody tr").count(), 2);
    assert.equal(await page.locator("[data-log-more]").count(), 0);
    const next = requests.find((url) => url.searchParams.get("cursor") === cursor);
    assert.equal(next.searchParams.get("step"), "tool.web_search");
    assert.equal(next.searchParams.get("days"), "7");

    unavailable.add("/admin/runs/dashboard");
    unavailable.add("/admin/runs/dashboard/usage");
    await nav("catalog");
    await visible(".ops " + searchStep);
    assert.match(await page.locator("#content").innerText(), /North/);
    unavailable.add("/admin/runs/dashboard/aws");
    await nav("records");
    await visible("[data-log-retry]");
    assert.doesNotMatch(await page.locator("#content").innerText(), /DO_NOT_EXPOSE/);
    unavailable.delete("/admin/runs/dashboard/aws");
    await page.locator("[data-log-retry]").first().click();
    await diagnosticRow(run).waitFor();
    unavailable.add("/admin/runs/metrics");
    await nav("overview");
    await diagnosticRow(run).waitFor();
    assert.doesNotMatch(await page.locator("#content").innerText(), /DO_NOT_EXPOSE/);
    unavailable.clear();
    await nav("accounts");
    await visible(".acct-row");
    assert.equal(await page.locator(".acct-row").count(), 6);
    assert.equal(await page.locator("#days").isHidden(), true);
    assert.deepEqual(await page.locator(".acct-counts strong").allTextContents(), ["6", "2", "2", "2"]);
    await page.getByText("alpha@example.invalid").click();
    await visible(".acct-extra ul");
    await page.getByText(/0[.]4500/).waitFor();
    assert.match(await page.locator(".acct-extra").innerText(), /일정 조회/);
    for (const width of [1380, 390, 320, 820]) {
      await page.setViewportSize({ width, height: 900 });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    }
    await page.locator('[data-acct-filter="waiting"]').click();
    assert.equal(await page.locator(".acct-row").count(), 2);
    assert.equal(await page.locator(".acct-extra").count(), 0);
    await page.locator(".acct-tools select").selectOption("kakao");
    assert.equal(await page.locator(".acct-row").count(), 1);
    await page.locator(".acct-tools input").fill("unmatched");
    await page.getByText("조건에 맞는 계정이 없습니다.").waitFor();
    await page.locator(".acct-tools input").fill("");
    await page.locator(".acct-tools select").selectOption("");
    await page.locator('[data-acct-filter="all"]').click();
    await page.locator(".acct-tools input").fill("ALPHA");
    assert.equal(await page.locator(".acct-row").count(), 1);
    team[0].current = [];
    await page.locator(".acct-row .quiet").waitFor({ timeout: 8500 });
    assert.equal(await page.locator(".acct-tools input").inputValue(), "ALPHA");
    assert.equal(requests.filter((u) => u.pathname === accountsPath && u.search).length, 1);
    assert.ok(requests.every((u) => !decodeURIComponent(u.href).includes("alpha@")));
    await page.locator("[data-acct-pause]").click();
    unavailable.add(accountsPath);
    await page.locator("[data-acct-pause]").click();
    await visible(".acct [role=alert]");
    assert.doesNotMatch(await page.locator("#content").innerText(), /alpha@|DO_NOT_EXPOSE/);
    unavailable.delete(accountsPath);
    await page.locator(".acct [data-retry]").click();
    await visible(".acct-row");
    await nav("overview");
    await visible(".server-summary .kpis");
    assert.equal(await page.locator(".acct").count(), 0);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
