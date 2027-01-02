const $ = selector => document.querySelector(selector);
const form = $("form");
const base = location.pathname === "/admin/" ? "/admin" : "";
const input = $("#question");
const mode = $("#mode");
const defaultRuntime = $("#defaultRuntime");
const queueRuntime = $("#queueRuntime");
const browserRoute = $("#browserRoute");
const phoneRoute = $("#phoneRoute");
const mockPhonePath = "/runs/queue/phone";
const katRoute = "14-8-2-kat";
const katNotice = "승인하면 KAT로 실제 전화가 걸리며 요금이 발생할 수 있습니다.";
function phonePath(route) {
  if (!route) return "/phone-calls";
  if (route === "14-8-2") return mockPhonePath;
  if (route === katRoute) return "/runs/queue/phone-kat";
  throw new Error("전화 경로를 확인하세요.");
}
const mockNotice = "모의 전화 · 실제로 발신하거나 예약하지 않습니다.";
const llmGateway = $("#llmGateway");
const hybridGateway = $("#llmGateway option[value=hybrid]");
const readLoop = $("#readLoop");
const toolsLoop = $("#toolsLoop");
const defaultLoop = $("#defaultLoop");
const sseTransport = $("#sseTransport");
const wsTransport = $("#wsTransport");
const commandTransport = $("#commandTransport");
const detailTransport = $("#detailTransport");
const transportNotice = $("#transportNotice");
const originalPlaceholder = input.placeholder;
const intro = $("#welcome p");
const defaultIntro = intro.textContent;
const promptButtons = [...document.querySelectorAll(".prompts button")];
const originalPrompts = promptButtons.map(button => button.textContent.trim());
const readPrompts = [
  "월요일 일정과 그 장소의 날씨 알려줘",
  "화요일 일정을 먼저 보여주고 월요일 일정도 알려줘",
  "화요일 일정과 그 장소의 날씨를 확인하고 흐리면 근처 카페도 찾아줘",
  "일정 알려줘",
];

const readTools = [
  {key:"calendar", name:"Iris에 저장된 내 일정", example:"내일 내 일정 알려줘"},
  {key:"browser", name:"공개 HTTPS 문서의 제목과 설치 명령(실행 안 함)", example:"https://example.com/ 문서 제목 알려줘"},
];

function toolEnabled(tool) {
  return config?.read_tools?.[tool.key] === true;
}

function toolsUnavailable() {
  if (!readTools.some(toolEnabled)) return "서버에 실제 조회 도구가 없습니다.";
  if (mode.value !== "openai" && mode.value !== "bedrock") {
    return "실제 조회는 설정된 OpenAI 또는 Bedrock을 선택하세요.";
  }
  if (!selectedModel()) return modelHint();
  return "";
}

function toolsScope() {
  return readTools.filter(toolEnabled).map(tool => tool.name).join(" · ");
}

function showLoop() {
  const read = readLoop.checked;
  const tools = toolsLoop.checked;
  let labels = read ? readPrompts : originalPrompts;
  if (tools) labels = toolsUnavailable() ? [] : readTools.map(tool => toolEnabled(tool) && tool.example);
  promptButtons.forEach((button, i) => {
    button.hidden = !labels[i];
    button.querySelector("svg").nextSibling.textContent = labels[i] || "";
  });
  promptButtons[1].querySelector("use").setAttribute("href", tools ? "#external" : "#clock");
  if (tools) {
    const example = labels.find(Boolean);
    intro.textContent = toolsUnavailable() || toolsScope();
    input.placeholder = example ? "예) " + example : originalPlaceholder;
    return;
  }
  intro.textContent = read ? "가상 일정과 날씨를 조회하고 조건에 따라 카페를 찾아보세요." : defaultIntro;
  input.placeholder = read ? "예) 월요일 일정과 그 장소의 날씨 알려줘" : originalPlaceholder;
}
const send = $("#send");
const hint = $("#hint");
const defaultHint = hint.textContent;
const statusText = {
  unconfirmed: "미확인",
  waiting_approval: "승인 대기",
  waiting_clarification: "답변 대기",
  partial_failed: "일부 작업 실패",
  idle: "대기 중", running: "실행 중", completed: "완료", failed: "실패", cancelled: "중지됨",
};
const activeStatuses = ["running", "waiting_approval", "waiting_clarification"];
const validStatus = status => typeof status === "string" &&
  status !== "idle" && status !== "unconfirmed" && Object.hasOwn(statusText, status);
const taskText = {
  started: "실행 시작", completed: "실행 완료", cancelled: "실행 중지", failed: "실행 실패",
};
const toolOutcomeText = {
  succeeded: "성공", partial: "부분 성공", failed: "실패", unknown: "미확인",
};
let config;
let current;
// 마지막으로 완료된 실행의 ID. 다음 말이 실패해도 그 답에 이어 다시 말할 수 있게 한다.
let answered;
let busy = false;

function append(parent, tag, text, className = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = className;
  parent.append(el);
  return el;
}

function icon(parent, name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#" + name);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  parent.append(svg);
}

async function api(path, options) {
  const response = await fetch(base + path, options);
  if (response.status === 401 && !base) {
    current?.stream?.close();
    location.replace("/");
    throw new Error("다시 로그인해 주세요.");
  }
  if (response.status === 204) return;
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(typeof data.detail === "string" ? data.detail : "요청을 확인해 주세요.");
    error.status = response.status;
    throw error;
  }
  return data;
}

function showHint(error = "") {
  if (!error && phoneRoute.value === katRoute) {
    hint.className = "";
    hint.textContent = !config?.kat_phone || !config?.runtime_7a || !config?.phone_enabled
      ? "7a 또는 KAT 연결을 확인하세요. 기존 전화로 전환하지 않았습니다."
      : phoneActive ? "화면을 닫아도 실제 통화가 계속됩니다. 종료하려면 전화 끊기를 누르세요."
        : katNotice + (mode.value === "mock" ? " 채팅은 OpenAI 또는 Bedrock이 필요합니다." : "");
    return;
  }
  if (!error && phoneRoute.value) {
    hint.className = "";
    hint.textContent = !config?.mock_phone || !config?.runtime_7a
      ? "모의 전화 연결을 확인하세요. 기존 전화로 전환하지 않았습니다."
      : mockNotice + (mode.value === "mock" ? " ‘모의 전화 준비’를 누르세요. 채팅은 OpenAI 또는 Bedrock이 필요합니다." : " 채팅은 선택한 모델을 사용합니다.");
    return;
  }
  if (!error && phoneActive) {
    hint.className = "";
    hint.textContent = "화면을 닫아도 이미 연결된 통화는 계속됩니다.";
    return;
  }
  if (!error && toolsLoop.checked) {
    hint.className = "";
    hint.textContent = toolsUnavailable() || modelHint();
    return;
  }
  if (!error && readLoop.checked) {
    hint.className = "";
    const model = mode.value === "mock" ? "오프라인" : modelHint();
    hint.textContent = "가상 조회만 가능 · 이전 대화와 분리 · 서버 재시작 시 종료 · " + model;
    return;
  }
  hint.className = error ? "error" : "";
  hint.textContent = error || (mode.value === "mock" ? defaultHint : modelHint());
}

function browserUnavailable() {
  if (!queueRuntime.checked || !config?.browser_sessions) return "7a와 공개 브라우저 설정 필요";
  if (readLoop.checked) return "기존 또는 7c 실제 조회 선택";
  if (mode.value === "mock" || !selectedModel()) return "OpenAI 또는 Bedrock 선택";
  return "";
}

function updateControls() {
  mode.disabled = busy;
  const unavailable = toolsUnavailable();
  $("#mode option[value=mock]").disabled = toolsLoop.checked;
  $("#mode option[value=openai]").disabled = toolsLoop.checked && !config?.openai_model;
  $("#mode option[value=bedrock]").disabled = toolsLoop.checked && !config?.bedrock_model;
  const queueReady = config?.runtime_7a === true;
  const managed = !!phoneRoute.value;
  const simulated = phoneRoute.value === "14-8-2";
  const kat = phoneRoute.value === katRoute;
  const ready = queueRuntime.checked && queueReady && defaultLoop.checked;
  const canSimulate = ready && config?.mock_phone;
  const canDial = ready && config?.phone_enabled && config?.kat_phone;
  $("#phoneOptions").hidden = !queueRuntime.checked && !managed;
  phoneRoute.disabled = busy || phoneActive || (!canSimulate && !canDial && !managed);
  phoneRoute.options[0].textContent = canSimulate || canDial || managed ? "기존" : "기존 루프와 7a 필요";
  phoneRoute.options[1].disabled = !canSimulate;
  phoneRoute.options[2].disabled = !canDial;
  defaultRuntime.disabled = busy || phoneActive || managed;
  queueRuntime.disabled = busy || phoneActive || !queueReady;
  $("#browserOptions").hidden = !queueRuntime.checked;
  const browserReason = browserUnavailable();
  browserRoute.disabled = busy || phoneActive || !!browserReason;
  browserRoute.title = browserReason || "모델이 공개 웹 탐색을 요청할 때 사용하는 경로입니다.";
  browserRoute.options[0].textContent = browserReason || "기존";
  // 접수 여부가 불명인 동안 설정 갱신만으로 기존 브라우저에 새 요청을 보내지 않는다.
  const pendingBrowser = current?.retryStart?.browser_route && queueRuntime.checked
    && !readLoop.checked && mode.value === current.retryStart.mode;
  if (!busy && browserReason && !pendingBrowser) browserRoute.value = "";
  queueRuntime.title = queueReady ? "" : "7a를 사용하려면 서버에 PostgreSQL 설정이 필요합니다.";
  const gatewayReady = mode.value === "openai" && !!config?.openai_model;
  llmGateway.disabled = busy || phoneActive || !gatewayReady;
  hybridGateway.disabled = !gatewayReady || defaultLoop.checked;
  if (!busy && (!gatewayReady || (hybridGateway.disabled && hybridGateway.selected))) {
    llmGateway.value = "";
  }
  llmGateway.options[0].textContent = mode.value !== "openai" ? "OpenAI 전용" :
    gatewayReady ? "서버 기본" : "OpenAI 설정 필요";
  defaultLoop.disabled = readLoop.disabled = busy || phoneActive || managed;
  toolsLoop.disabled = busy || phoneActive || managed || !!unavailable;
  toolsLoop.parentElement.title = unavailable;
  sseTransport.disabled = wsTransport.disabled = busy || phoneActive;
  $("#phone").hidden = !defaultLoop.checked || (!simulated && !config?.phone_enabled);
  $("#phone").textContent = simulated ? "모의 전화 준비" : kat ? "실제 KAT 전화 준비" : "전화 준비";
  $("#phone").title = simulated ? mockNotice : kat ? katNotice : "입력한 내용으로 전화 초안 만들기";
  $("#reset").disabled = busy || phoneActive;
  $("#phone").disabled = busy || phoneActive || (simulated && !canSimulate) || (kat && !canDial);
  input.disabled = busy || phoneActive;
  send.classList.toggle("stop", busy);
  send.setAttribute("aria-label", busy ? "실행 중지" : "전송");
  send.disabled = busy ? !current?.path :
    phoneActive || !input.value.trim() || (toolsLoop.checked && !!unavailable);
  $("#modeNote").textContent = mode.value === "mock" ? "오프라인" : selectedModel() || "설정 필요";
  $("#openaiKey").hidden = !config || config.shared || mode.value !== "openai";
  commandTransport.disabled = detailTransport.disabled = wsTransport.disabled;
  if (busy && current?.commands && !current.commandsReady) send.disabled = true;
  $("#openaiKey").disabled = busy;
  $("#openaiKey").textContent = config?.openai_model ? "OpenAI 키 변경" : "OpenAI 키 입력";
}

function setStatus(status) {
  $("#status").textContent = statusText[status];
  $("#status").className = "dot " + status;
  $("#openTrace").setAttribute("aria-label", "실행 추적 열기 · " + statusText[status]);
}

function clearTrace() {
  $("#idle").hidden = false;
  $("#steps").replaceChildren();
  $("#lookups").hidden = true;
  $("#lookups").open = false;
  $("#lookups pre").textContent = "";
  $("#usage").hidden = true;
  $("#bedrockTiming").hidden = true;
  $("#modelLabel").textContent = "모델 호출";
  $("#bedrockUsage").hidden = true;
  $("#bedrockUsage details").open = false;
  $("#modelBreakdown").replaceChildren();
  $("#json").disabled = true;
  for (const cell of document.querySelectorAll("dd")) cell.textContent = "—";
  setStatus("idle");
}

function duration(ms) {
  if (ms == null) return "—";
  if (ms > 0 && ms < 1) return "<1 ms";
  return ms < 1000 ? Math.round(ms) + " ms" : (ms / 1000).toFixed(2) + " s";
}

function usd(value) {
  return value == null ? "미확인" :
    "$" + value.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 9});
}

function usageCost(usage) {
  if (usage.total_requests === 0) return usd(0);
  return usd(usage.estimated_cost_usd);
}

function cacheChange(usage) {
  const savings = usage?.cache_savings_usd;
  if (savings == null || usage.estimated_cost_usd == null) return "";
  return savings < 0 ? "캐시 추가 비용 " + usd(-savings) : "캐시 절감 " + usd(savings);
}

function cacheDetails(usage) {
  const parts = [];
  if (usage.cache_read_tokens != null && usage.cache_write_tokens != null) {
    parts.push(`캐시 읽기 ${usage.cache_read_tokens.toLocaleString()} · 쓰기 ${usage.cache_write_tokens.toLocaleString()} 토큰`);
  }
  if (usage.standard_cost_usd != null) parts.push("캐시 미적용 시 " + usd(usage.standard_cost_usd));
  const change = cacheChange(usage);
  if (change) parts.push(change);
  return parts.join(" · ");
}

function showBedrockUsage(usage) {
  $("#modelLabel").textContent = "모델 요청";
  $("#models").textContent = usage.total_requests.toLocaleString();
  const memory = usage.memory_calls ? ` · 기억 ${usage.memory_calls}회` : "";
  $("#requestCounts").textContent =
    `Agent ${usage.agent_calls}회${memory} · 브라우저 ${usage.browser_calls}회 · 재시도 ${usage.retries}회`;
  $("#estimatedCost").textContent = usageCost(usage);
  $("#cacheDetails").textContent = cacheDetails(usage);
  const list = $("#modelBreakdown");
  list.replaceChildren();
  for (const model of usage.models) {
    const row = append(list, "div", "");
    append(row, "strong", model.model_id);
    append(row, "span", usd(model.estimated_cost_usd));
    const tokens = model.input_tokens == null || model.output_tokens == null
      ? "토큰 확인 불가"
      : `입력 ${model.input_tokens.toLocaleString()} · 출력 ${model.output_tokens.toLocaleString()} 토큰`;
    append(row, "p", `${model.requests}회 · ${tokens}`);
    if (usage.models.length > 1) {
      const details = cacheDetails(model);
      if (details) append(row, "p", details);
    }
  }
  $("#bedrockUsage").hidden = false;
}

// 다음 실행에서 추적 패널을 비워도 이 실행의 수치는 답변과 함께 남긴다.
function showAnswerUsage(answer, models, tokens, elapsed, cost, usage) {
  const row = append(answer, "div", "", "answer-usage");
  row.setAttribute("role", "group");
  row.setAttribute("aria-label", "답변 실행 정보");
  for (const model of models) {
    const badge = append(row, "span", "", "answer-model");
    icon(badge, "cube");
    badge.append(model);
  }
  const metrics = append(row, "div", "", "answer-metrics");
  const total = append(metrics, "span", "");
  icon(total, "icon-tokens");
  total.append(tokens == null ? "토큰 미확인" : `${tokens} 토큰`);
  const time = append(metrics, "span", "");
  icon(time, "clock");
  time.append(elapsed);
  const change = cacheChange(usage);
  const label = change && usage.standard_cost_usd != null ? "캐시 적용 예상 비용 " : "예상 비용 ";
  append(row, "span", label + cost, "answer-cost");
  if (change) {
    const delta = append(row, "span", change, "answer-cache");
    if (usage.cache_savings_usd > 0) delta.classList.add("saved");
    if (usage.cache_savings_usd < 0) delta.classList.add("extra");
  } else if (usage?.standard_cost_usd != null) {
    append(row, "span", "캐시 미적용 시 " + usd(usage.standard_cost_usd), "answer-cache");
  }
}

function summarize(run, event) {
  if (!event) return;
  const count = (n, max) => max == null ? String(n) : n + " / " + max;
  if (event.bedrock) showBedrockUsage(event.bedrock);
  else $("#models").textContent = count(event.model_calls, config?.max_model_calls);
  const timing = event.bedrock_timing;
  $("#bedrockTiming").hidden = !timing;
  if (timing) {
    $("#bedrockTiming").textContent =
      `공용 대기 ${duration(timing.shared_wait_ms)} · 개별 재시도 대기 ${duration(timing.retry_wait_ms)}\n` +
      `순서·자리 대기 ${duration(timing.queue_wait_ms)} · SDK 응답 ${duration(timing.sdk_response_ms)}`;
  }
  $("#tools").textContent = count(event.tool_calls, config?.max_tool_calls);
  const elapsed = duration(event.duration_ms);
  $("#duration").textContent = elapsed;
  const {input_tokens: inCount, output_tokens: outCount} = event.bedrock ?? event;
  const models = new Set(event.bedrock?.models.map(model => model.model_id));
  const skipped = (event.bedrock?.total_requests ?? event.model_calls) === 0;
  const mock = run.mode === "mock";
  if (!models.size) models.add(mock ? "Mock" : skipped ? "모델 호출 없음" : "모델 미확인");
  let tokens = null;
  $("#usage").hidden = false;
  if (inCount != null && outCount != null) {
    tokens = (inCount + outCount).toLocaleString();
    $("#usage").textContent = "입력 " + inCount + " · 출력 " + outCount + " 토큰";
  } else if (mock || skipped) {
    tokens = "0";
    $("#usage").textContent = mock ? "Mock은 토큰을 사용하지 않습니다." : "모델 호출 없음";
  } else {
    $("#usage").textContent = "토큰 사용량을 확인할 수 없습니다.";
  }
  $("#tokens").textContent = tokens ?? "—";
  const cost = event.bedrock ? usageCost(event.bedrock) : usd(mock || skipped ? 0 : null);
  showAnswerUsage(run.answer, models, tokens, elapsed, cost, event.bedrock);
  // 첫 전송 전에 차단되면 모델별 사용량이 없어도 예산 안내를 남긴다.
  for (const alert of event.budget_alerts ?? []) {
    const scope = { key: "이 API 키", user: "내 계정", server: "서버 전체" }[alert.scope];
    const message = {
      warning: "오늘 예산을 80% 이상 사용했습니다.",
      exhausted: "오늘 예산 한도에 도달해 추가 모델 호출이 차단됩니다.",
      insufficient: "오늘 남은 예산으로 이번 모델 호출에 필요한 금액을 예약할 수 없습니다.",
    }[alert.status];
    if (scope && message) append(run.answer, "div", scope + " · " + message, "budget-alert");
  }
}

function showBrowserPreview(run) {
  const preview = document.createElement("figure");
  run.answer.before(preview);
  const caption = append(preview, "figcaption", "브라우저를 여는 중…");
  const image = append(preview, "img", "");
  image.alt = "공개 웹페이지 탐색 화면";
  image.hidden = true;
  let frame = 0;
  let timer;
  let controller;

  async function poll(signal) {
    if (signal.aborted || document.hidden) return;
    try {
      const data = await api(run.path + "?after=" + frame, {signal});
      if (signal.aborted) return;
      if (!activeStatuses.includes(data.status)) return stop();
      if (data.browser_progress) caption.textContent = data.browser_progress;
      if (data.jpeg) {
        image.src = "data:image/jpeg;base64," + data.jpeg;
        image.hidden = false;
        frame = data.frame;
      }
    } catch { /* The event stream still delivers the final answer. */ }
    if (!signal.aborted) timer = setTimeout(poll, 700, signal);
  }

  function pause() {
    clearTimeout(timer);
    controller?.abort();
  }

  function refresh() {
    pause();
    if (document.hidden) return;
    controller = new AbortController();
    poll(controller.signal);
  }

  function stop() {
    pause();
    document.removeEventListener("visibilitychange", refresh);
  }

  document.addEventListener("visibilitychange", refresh);
  refresh();
  return () => {
    stop();
    preview.remove();
  };
}

const lastSequence = run => run.events.at(-1)?.sequence ?? 0;

// 병렬 도구의 종료 순서가 달라져도 시작한 행을 갱신한다.
function record(run, event) {
  if (event.sequence <= lastSequence(run)) return;
  run.events.push(event);
  if (!run.webSocket && (event.event_type.startsWith("model_") || event.event_type.startsWith("tool_"))) {
    schedulePreviews(run);
  }
  if (event.tool_name === "browser_use" && event.event_type === "tool_started" &&
      current === run && busy && !run.closePreview) {
    run.closePreview = showBrowserPreview(run);
  }
  $("#idle").hidden = true;
  $("#json").disabled = false;
  const [kind, phase] = event.event_type.split("_");
  const key = kind + "-" + (event.call_index ?? phase);
  let row = run.rows.get(key);
  if (!row) {
    row = append($("#steps"), "li", "");
    run.rows.set(key, row);
  }
  const task = kind === "task";
  const pending = phase === "started" && !task;
  row.className = pending ? "running" : phase;
  row.replaceChildren();
  const icon = append(row, "b", pending ? "…" : phase === "failed" ? "×" : phase === "cancelled" ? "■" : "✓");
  const label = (kind === "model" ? "모델 호출" : event.tool_name) + " #" + event.call_index;
  const title = append(row, "span", task ? taskText[phase] : label);
  if (kind === "tool" && !pending) {
    const outcome = Object.hasOwn(toolOutcomeText, event.tool_outcome) ? event.tool_outcome : "unknown";
    append(title, "small", taskText[phase] + " · 결과 " + toolOutcomeText[outcome]);
    if (phase === "completed") {
      row.dataset.outcome = outcome;
      icon.textContent = {succeeded:"✓", partial:"◐", failed:"×", unknown:"?"}[outcome];
    }
  }
  append(row, "time", event.duration_ms == null ? "" : duration(event.duration_ms));
  $("#trace").scrollTop = $("#trace").scrollHeight;
}

function autoScroll() {
  $("#messages").scrollTop = $("#messages").scrollHeight;
}

// 표시용 문자열만 렌더링한다. 승인 입력과 결정 전송은 showApproval에서 별도로 처리한다.
const previewTypes = {
  task: ["업무", "list"],
  progress: ["진행", "pulse"],
  approval: ["승인", "shield"],
  clarification: ["추가 질문", "ask"],
  result: ["결과", "report"],
};

function previewCard(kind, preview) {
  const [label, symbol] = previewTypes[kind];
  const card = document.createElement("article");
  card.className = "preview-card " + kind + "-preview";
  card.setAttribute("aria-label", label);
  const heading = append(card, "div", "", "preview-heading");
  icon(heading, symbol);
  append(heading, "span", label);
  append(heading, "strong", preview.title);
  for (const field of preview.fields ?? []) {
    const row = append(card, "div", "", "preview-field");
    const key = append(row, "span", field.label);
    if (kind === "task" && field.label === label) key.hidden = true;
    if (field.call_index != null) append(key, "span", " #" + field.call_index, "preview-index");
    if (field.before != null) append(row, "p", "변경 전  " + field.before, "preview-before");
    const value = append(row, "p", field.before == null ? field.value : "변경 후  " + field.value);
    if (field.outcome) value.dataset.outcome = field.outcome;
  }
  if (preview.notice) append(card, "small", preview.notice, "preview-notice");
  return card;
}

// 객체 키가 달리 정렬돼도 같은 값이다. 선택지와 입력란 배열의 순서는 유지한다.
function sameCardData(left, right) {
  if (left === right) return true;
  if (!left || !right || typeof left !== "object" || typeof right !== "object" ||
      Array.isArray(left) !== Array.isArray(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length &&
    keys.every(key => Object.hasOwn(right, key) && sameCardData(left[key], right[key]));
}

// 재접속 중에는 이전 카드를 잠근다. 대기 내용과 기한까지 같을 때만 입력을 이어 쓴다.
function restoreWaitingCards(run, view) {
  run.reconnecting = false;
  if (run.webSocket && !run.confirmed) transportNotice.textContent = "";
  // SSE로 전환하는 사이 다른 탭에서 응답했다면 대기 알림보다 현재 조회가 최신이다.
  if (activeStatuses.includes(view.status)) setStatus(view.status);
  if (run.question) {
    if (view.status === "waiting_clarification" && sameCardData(run.question.data, view.clarification)) {
      run.question.card.inert = false;
    } else {
      run.question.card.remove();
      run.question = null;
    }
  }
  if (run.pendingCard) {
    const previous = run.pendingApproval.data;
    if (view.status === "waiting_approval" && sameCardData(previous, view.approval)) {
      run.pendingCard.inert = false;
    } else {
      run.pendingCard.remove();
      run.pendingCard = run.pendingApproval = null;
      run.approvals.delete(previous.approval_id);
      run.answer.textContent = "실행 중…";
    }
  }
}

// 진행 상태를 제자리에서 교체한다. 별도 승인 카드에서 입력 중인 초안은 건드리지 않는다.
function showPreviews(run, view) {
  if (run.reconnecting) restoreWaitingCards(run, view);
  if (view.clarification && run.answered.has(view.clarification.question_id)) return;
  run.viewVersion++;
  if (run.question && run.question.id !== view.clarification?.question_id) {
    run.answered.add(run.question.id);
    run.question.card.remove();
    run.question = null;
    if (view.status === "running") setStatus("running");
  }
  if (view.status === "waiting_clarification" && view.clarification && !run.question) {
    showQuestion(run, view);
  }
  const {task_preview: task, progress_preview: progress, result_preview: result} = view;
  const snapshot = JSON.stringify([task, progress, result]);
  if (snapshot === run.snapshot) return;
  run.snapshot = snapshot;
  const cards = [];
  if (task) cards.push(previewCard("task", task));
  if (progress) {
    const card = previewCard("progress", progress);
    card.dataset.stage = progress.stage;
    cards.push(card);
  }
  if (result) {
    const card = previewCard("result", result);
    card.dataset.status = result.status;
    cards.push(card);
  }
  run.overview.replaceChildren(...cards);
  run.answer.hidden = Boolean(progress);
}

// 모델과 도구 전환이 연달아 오면 최신 RunView만 읽는다. 응답이 뒤늦게 오면 버린다.
function schedulePreviews(run) {
  if (run.refreshTimer || !run.overview.childElementCount) return;
  run.refreshTimer = setTimeout(async () => {
    run.refreshTimer = null;
    if (!busy || run !== current) return;
    const version = ++run.viewVersion;
    try {
      const view = await api(run.path);
      if (busy && current === run && version === run.viewVersion && view.progress_preview) {
        showPreviews(run, view);
      }
    } catch { /* 다음 단계 또는 SSE 최종 응답에서 갱신한다. */ }
  }, 100);
}

function showSearch(run, search) {
  if (!search || current !== run || !busy) return;
  if (!run.search) {
    run.search = document.createElement("div");
    run.search.className = "search-state";
    run.answer.before(run.search);
  }
  run.search.textContent = {
    searching: search.acknowledgement || "웹에서 검색하고 있어요",
    ready: "검색 결과를 확인하고 있어요",
    empty: "검색 결과가 없습니다.",
    failed: "웹 검색을 완료하지 못했습니다.",
  }[search.status] ?? "";
}

// 검색 후보(search.sources)와 답변에 사용한 출처(sources)를 구분한다.
function showSources(run, result) {
  const list = document.createElement("div");
  list.className = "source-list";
  const seen = new Set();
  for (const source of result.sources ?? []) {
    let url;
    try { url = new URL(source.url); } catch { continue; }
    if (url.protocol !== "https:" || url.port || url.username || url.password || seen.has(url.href)) continue;
    seen.add(url.href);
    const link = append(list, "a", "");
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const body = append(link, "span", "");
    append(body, "strong", source.title || url.hostname);
    append(body, "small", url.host);
    if (source.url === result.preview_url) append(link, "span", "대표", "primary-source");
    icon(link, "external");
  }
  if (!seen.size) return;
  const sources = document.createElement("section");
  sources.className = "sources";
  sources.setAttribute("aria-label", "답변 출처");
  append(sources, "h3", "답변 출처 " + seen.size);
  sources.append(list);
  run.answer.after(sources);
}

// 일반 실행은 탭별로, 추가 질문·승인 대기는 기존처럼 같은 브라우저에서도 이어 본다.
const savedRun = "hearts-run" + base;
const savedTransport = "hearts-run-transport" + base;

function storedId(key, shared = false) {
  try {
    return (shared ? localStorage : sessionStorage).getItem(key);
  } catch {
    return null;
  }
}

const previousRun = storedId(savedRun) || storedId(savedRun, true);

function rememberRun(run, waiting = false) {
  try {
    sessionStorage.setItem(savedRun, run.id);
    if (run.webSocket) sessionStorage.setItem(savedTransport, run.transport);
    else sessionStorage.removeItem(savedTransport);
    if (waiting) localStorage.setItem(savedRun, run.id);
  } catch { /* 저장소를 사용할 수 없어도 이미 접수한 실행을 계속 구독한다. */ }
}

function forgetRun(id) {
  if (!id) return;
  try {
    // 다른 탭이 응답을 기다리는 실행을 지우지 않는다.
    if (storedId(savedRun) === id) {
      sessionStorage.removeItem(savedRun);
      sessionStorage.removeItem(savedTransport);
    }
    if (storedId(savedRun, true) === id) localStorage.removeItem(savedRun);
  } catch { /* 브라우저 저장소가 차단된 경우 */ }
}

// 수동 전화 화면과 preview 도입 전에 저장된 승인안에만 쓴다.
const phoneInputs = [
  {key:"objective", label:"목적", max_length:1000, required:true},
  {key:"conditions", label:"조건", max_length:600},
  {key:"restrictions", label:"제한", max_length:600},
];

function legacyPreview(name, values) {
  if (name === "make_phone_call") return {
    title:"전화 초안", fields:[{label:"받는 번호", value:values.phone_number}],
    inputs:phoneInputs, approve_label:"전화 걸기", reject_label:"취소",
    notice:"전화 걸기를 누르면 위 내용이 KAT와 Gemini에 전달되고 실제 전화가 걸립니다. 요금이 발생할 수 있습니다. 최대 3분, 녹음하지 않습니다. 확정한 내용과 통화 결과는 선택한 대화 모델에 전달되어 다음 작업에 사용됩니다.",
  };
  const fields = Object.entries(values).filter(([, value]) => value !== "" && value != null)
    .map(([label, value]) => ({label, value:typeof value === "string" ? value : JSON.stringify(value)}));
  return {title:"승인 대기 · " + name, fields, inputs:[], approve_label:"승인하고 실행", reject_label:"거절"};
}

function approvalEditor(card, values, inputs) {
  const box = append(card, "div", "", "phone-form");
  const fields = inputs.map(({key, label, required, max_length}) => {
    const field = append(append(box, "label", label), "textarea", "");
    field.rows = required ? 2 : 1;
    field.required = Boolean(required);
    field.maxLength = max_length;
    field.value = values[key] ?? "";
    return {key, label, field};
  });
  return {
    read() {
      const edits = Object.create(null);
      for (const {key, field} of fields) {
        edits[key] = field.value.trim();
        field.setCustomValidity(field.required && !edits[key] ? "필수 항목을 입력해 주세요." : "");
        if (!field.reportValidity()) return null;
      }
      return edits;
    },
    disable(disabled) {
      for (const {field} of fields) field.disabled = disabled;
    },
    settle(details) {
      box.replaceChildren();
      for (const {key, label} of fields) {
        if (details[key]) append(box, "p", label + "  " + details[key]);
      }
    },
  };
}

function questionNotice(view) {
  const {kind, notice} = view.clarification.preview;
  const caution = "비밀번호나 인증번호 등 민감한 정보는 입력하지 마세요.";
  const provider = view.mode === "openai" ? "OpenAI" :
    view.mode === "bedrock" ? "AWS Bedrock" : "선택한 AI 서비스";
  let destination;
  if (view.agent_loop === "7c") {
    destination = "선택한 범위에서만 가상 일정을 조회해요. 이전 대화에는 연결되지 않아요.";
  } else if (view.agent_loop === "7c-tools") {
    destination = "선택한 항목만 실제로 조회해요. 이전 대화에는 연결되지 않아요.";
  } else if (view.mode === "mock") {
    destination = "모의 실행에서는 외부 AI 서비스로 답변을 보내지 않아요.";
  } else if (view.task_preview?.source === "proactive") {
    destination = provider + "에는 답변을 받았다는 사실만 알려요.";
  } else {
    const content = kind === "single_choice" ? "선택한 항목의 이름을" : "입력한 답변을";
    destination = content + " " + provider + "에 보내 다음 답변에 사용해요.";
  }
  return [destination, notice, !notice?.includes(caution) && caution].filter(Boolean).join("\n");
}

function showQuestion(run, view) {
  const {question_id, preview, expires_at} = view.clarification;
  const card = previewCard("clarification", {...preview, notice:questionNotice(view)});
  const notice = card.querySelector(".preview-notice");
  notice.id = "answer-notice-" + question_id;
  run.answer.before(card);
  setStatus("waiting_clarification");
  const box = append(card, "form", "", "clarification-form");
  box.setAttribute("aria-label", preview.title);
  box.autocomplete = "off";
  const fields = append(box, "fieldset", "");
  run.question = {id:question_id, card, fields, data:view.clarification};
  fields.setAttribute("aria-label", preview.title);
  fields.setAttribute("aria-describedby", notice.id);
  const choice = preview.kind === "single_choice";
  if (choice) {
    for (const option of preview.options) {
      const label = append(fields, "label", "");
      const radio = append(label, "input", "");
      radio.type = "radio";
      radio.name = "option_id";
      radio.value = option.id;
      radio.required = true;
      const text = append(label, "span", option.label);
      if (option.description) append(text, "small", option.description);
    }
  } else {
    const text = append(fields, "textarea", "");
    text.setAttribute("aria-label", "추가 질문 답변");
    text.name = "text";
    text.maxLength = 500;
    text.required = true;
    text.rows = 2;
    text.placeholder = preview.placeholder || "답변을 입력하세요";
  }
  const until = new Date(expires_at).toLocaleString("ko-KR");
  append(box, "small", until + "까지 답변할 수 있어요.");
  const note = append(box, "small", "");
  note.setAttribute("role", "status");
  const actions = append(box, "div", "", "question-actions");
  const submit = append(actions, "button", preview.submit_label, "outline");
  const cancel = append(actions, "button", "작업 취소", "outline");
  cancel.type = "button";
  cancel.onclick = () => form.requestSubmit();
  const value = () => new FormData(box).get(choice ? "option_id" : "text")?.trim();
  const sync = () => { submit.disabled = fields.disabled || !value(); };
  box.oninput = sync;
  sync();

  const received = view => {
    if (current !== run || !busy || run.question?.card !== card) return;
    if (view.clarification?.question_id === question_id) {
      note.textContent = "아직 답변이 접수되지 않았습니다. 다시 확인해 주세요.";
      fields.disabled = false;
      sync();
      return;
    }
    showPreviews(run, view);
    if (view.status === "waiting_approval" && view.approval) showApproval(run, view.approval);
    if (!activeStatuses.includes(view.status)) confirmEnd(run, view);
  };
  const check = async () => {
    if (current !== run || !busy || run.question?.card !== card) return;
    try {
      received(await api(run.path));
    } catch (err) {
      if (run.confirmed || run.question?.card !== card) return;
      if (err.status === 404) return finish(run, {run_id:run.id, status:"failed", message:"실행 기록이 없습니다."});
      setTimeout(check, 2500);
    }
  };
  box.onsubmit = async event => {
    event.preventDefault();
    if (run.reconnecting || run.question?.card !== card || fields.disabled ||
        !value() || current !== run || !busy) return;
    const body = {question_id, [choice ? "option_id" : "text"]:value()};
    fields.disabled = true;
    sync();
    note.textContent = "답변을 보내고 있어요…";
    try {
      if (run.commands) {
        await run.stream.command("answer", body, () => run.question?.card === card);
        if (!run.details) await check();
        return;
      }
      received(await api(run.path + "/answer", {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body),
      }));
    } catch (err) {
      if (!err.status || err.status === 404 || err.status === 409 || err.status >= 500) {
        note.textContent = "답변 접수 여부를 확인하고 있어요…";
        return check();
      }
      note.textContent = err.message;
      fields.disabled = false;
      sync();
    }
  };
  autoScroll();
}

function approvalPreview(approval) {
  const {tool_name, arguments: values} = approval.action;
  const preview = approval.preview ?? legacyPreview(tool_name, values);
  if (!approval.recovery_reason) return preview;
  // 재확인은 기존 작업과 인자를 그대로 사용한다. 원래 승인 화면에서 허용한 항목만 표시한다.
  const retry = approval.recovery_reason === "unknown_outcome";
  const phone = tool_name === "make_phone_call";
  const fields = (preview.inputs ?? []).map(({label, key}) => ({label, value:values[key] || "없음"}));
  return {
    ...preview,
    title:"다시 확인 · " + preview.title,
    fields:[...preview.fields, ...fields],
    inputs:[],
    approve_label:retry ? "재시도 승인" : phone ? "전화 걸기" : "확인 후 실행",
    reject_label:retry ? "재시도 안 함" : "실행 안 함",
  };
}

function showApproval(run, approval) {
  if (run.approvals.has(approval.approval_id)) return run.settleApproval(approval);
  // 이전 결정의 응답을 받기 전에 새 승인안이 도착할 수 있다.
  run.pendingCard?.remove();
  run.approvals.add(approval.approval_id);
  const {tool_name, arguments: values, operation_id} = approval.action;
  const simulated = tool_name === "simulate_phone_call";
  const phone = tool_name === "make_phone_call" || simulated;
  const preview = approvalPreview(approval);
  const card = previewCard("approval", preview);
  run.pendingCard = card;
  run.answer.before(card);
  const state = card.querySelector(".preview-heading strong");
  state.setAttribute("role", "status");
  const editor = preview.inputs?.length ? approvalEditor(card, values, preview.inputs) : null;
  if (editor && preview.notice) card.append(card.querySelector(".preview-notice"));
  if (approval.recovery_reason && approval.status === "pending") {
    let warning = "서버 재시작 전 이 작업을 취소했는지 확인할 수 없습니다. 계속 실행할지 다시 선택해 주세요.";
    if (approval.recovery_reason === "unknown_outcome") {
      warning = simulated ? "모의 통화 기록만 확인합니다. 실제로 발신하지 않습니다." : phone
        ? "이미 발신됐을 수 있습니다. 통화 내역을 먼저 확인해 주세요. 재시도를 승인해도 등록된 통화는 다시 걸지 않고 결과만 조회합니다."
        : "이미 처리됐을 수 있습니다. 다시 실행하면 중복될 수 있으니 외부 서비스에서 처리 내역을 먼저 확인해 주세요.";
    }
    append(card, "strong", warning).setAttribute("role", "alert");
  }
  const note = append(card, "small", "");
  const buttons = append(card, "div", "", "phone-actions");
  const approveLabel = run.commands && editor ? "수정 내용 승인 · " + preview.approve_label : preview.approve_label;
  const approve = append(buttons, "button", approveLabel, "outline dial");
  run.pendingApproval = {data:approval, approve};
  const decline = append(buttons, "button", preview.reject_label, "outline");
  const settle = (text, approved) => {
    run.pendingCard = run.pendingApproval = null;
    buttons.remove();
    card.querySelector('[role="alert"]')?.remove();
    state.textContent = preview.title + " · " + text;
    note.textContent = "";
    if (approved && phone) followCall(run, operation_id, card, simulated ? "14-8-2" : run.phoneRoute);
  };
  run.settleApproval = next => {
    if (next.approval_id !== approval.approval_id || next.status === "pending" || !buttons.isConnected) return;
    editor?.settle(next.action.arguments);
    const labels = {
      approved:"승인함", rejected:"거절함", expired:"승인 시간 만료",
      consumed:"처리됨", cancelled:"실행 취소",
    };
    settle(labels[next.status] ?? "처리 상태 확인 필요", next.status === "approved");
  };
  // 응답 유실 시 다른 화면에서 이미 처리했을 수 있다. 결정을 다시 보내지 않고 상태를 확인한다.
  const active = () => current === run && busy && !run.confirmed && run.pendingCard === card;
  const checkDecision = async () => {
    if (!active()) return;
    try {
      const view = await api(run.path);
      if (!active()) return;
      if (!activeStatuses.includes(view.status)) return confirmEnd(run, view);
      showPreviews(run, view);
      const next = view.approval;
      if (next?.approval_id !== approval.approval_id) {
        if (view.status === "waiting_approval" && next) showApproval(run, next);
        return;
      }
      if (next.status !== "pending") {
        if (run.commands) setStatus(view.status);
        return run.settleApproval(next);
      }
      note.textContent = "아직 처리되지 않았습니다. 내용을 다시 확인해 주세요.";
      editor?.disable(false);
      approve.disabled = decline.disabled = false;
    } catch {
      setTimeout(checkDecision, 2500);
    }
  };
  const decide = async approved => {
    if (!active() || run.reconnecting) return;
    const body = {approval_id:approval.approval_id, approve:approved};
    if (editor && approved) {
      body.edits = editor.read();
      if (!body.edits) return;
    }
    editor?.disable(true);
    approve.disabled = decline.disabled = true;
    try {
      if (run.commands) {
        const edit = approved && body.edits && Object.keys(body.edits).length;
        const intent = edit ? "approve_with_edits" : approved ? "approve" : "reject";
        await run.stream.command("decision", {
          approval_id:body.approval_id, intent, edits:edit ? body.edits : undefined,
        }, active);
        if (!run.details) await checkDecision();
        return;
      }
      const next = await api(run.path + "/decision", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify(body),
      });
      if (!active()) return;
      run.settleApproval(next.approval);
      if (run.webSocket && !activeStatuses.includes(next.status)) return confirmEnd(run, next);
      showPreviews(run, next);
      setStatus("running");
      run.answer.textContent = phone && approved && approval.recovery_reason !== "unknown_outcome"
        ? "전화를 준비하고 있어요…" : "다음 작업을 확인하고 있어요…";
    } catch (err) {
      if (!active()) return;
      if (!err.status || err.status === 409 || err.status >= 500) {
        note.textContent = "결정을 다시 보내지 않고 상태를 확인하고 있어요…";
        return checkDecision();
      }
      note.textContent = err.message;
      editor?.disable(false);
      approve.disabled = decline.disabled = false;
    }
  };
  approve.onclick = () => decide(true);
  decline.onclick = () => decide(false);
  if (approval.status === "pending") {
    note.textContent = new Date(approval.expires_at).toLocaleString("ko-KR") +
      (editor ? "까지 유효합니다. 수정 중인 내용은 화면을 닫으면 사라집니다." : "까지 승인할 수 있습니다.");
    setStatus("waiting_approval");
    run.answer.textContent = editor ? "초안을 확인하고 필요하면 수정해 주세요." : "내용을 확인하고 승인 여부를 알려 주세요.";
  } else run.settleApproval(approval);
  autoScroll();
}

// 승인한 전화는 발신을 시작한 뒤에 통화 기록이 생긴다. 끊기 버튼을 위해 통화 카드도 표시한다.
async function followCall(run, id, draftCard, route) {
  // 실행 결과와 탭에 남은 통화가 같으면 첫 조회가 끝나기 전에도 한 번만 복구한다.
  if (run?.calls.has(id)) return;
  run?.calls.add(id);
  const kat = route === katRoute;
  if (kat) {
    // Worker가 배정되기 전에 새로고침해도 같은 통화를 조회한다.
    try { sessionStorage.setItem(savedCall, "kat:" + id); } catch { /* 이 화면에서 계속 조회한다. */ }
  }
  const active = () => draftCard.isConnected && (run ? current === run : !busy && !phoneActive);
  // 7a 실제 발신은 승인 후 최대 5분간 시작할 수 있다. 10초 후부터는 조회 간격을 늘린다.
  for (let i = 0; i < (kat ? 140 : 20) && active(); i++) {
    try {
      const call = await api(phonePath(route) + "/" + encodeURIComponent(id));
      if (call.id !== id) throw new Error("전화 기록이 일치하지 않습니다.");
      if (active()) {
        showPhone(call, run, route);
        draftCard.remove();
      }
      return;
    } catch {
      if (!active()) return;
      await new Promise(resolve => setTimeout(resolve, i < 20 ? 500 : 2500));
    }
  }
  if (kat && active()) {
    run?.calls.delete(id);
    const retry = append(draftCard, "button", "원 통화 상태 다시 조회", "outline");
    retry.onclick = () => {
      retry.remove();
      if (active()) followCall(run, id, draftCard, route);
    };
  }
}

const phoneStates = {
  PENDING:"전화 초안", EXPIRED:"승인 시간 만료", REJECTED:"거절됨",
  CONSUMED:"발신 요청 중", ACCEPTED:"발신 접수", QUEUED:"발신 대기",
  DIALING:"전화 거는 중", RINGING:"연결 중", CONNECTED:"전화 연결됨",
  IN_PROGRESS:"통화 중", COMPLETED:"통화 종료", NO_ANSWER:"받지 않음",
  BUSY:"상대방 통화 중", CANCELED:"발신 취소됨", FAILED:"발신 실패",
  UNKNOWN:"발신 여부 미확인", SETUP_FAILED:"전화 설정 실패",
};
const outcomes = {
  CONFIRMED:"확정", ANSWERED:"문의 답변", ALTERNATIVE:"대안 제시",
  DECLINED:"요청 거절", NEEDS_USER:"추가 확인 필요", UNKNOWN:"결과 미확인",
};
const savedCall = "hearts-call" + base;
let phoneActive = false;

function showPhone(call, run = null, route = "") {
  const simulated = route === "14-8-2";
  const kat = route === katRoute;
  if (route !== (call.phone_route ?? "")) throw new Error("전화 경로를 확인하세요.");
  $("#welcome").hidden = true;
  const card = append($("#history"), "article", "", "phone-card");
  if (run) run.answer.before(card);
  const path = phonePath(route) + "/" + call.id;
  const state = append(card, "strong", "");
  state.setAttribute("role", "status");
  const number = call.destination.replace(/^(02|0[0-9]{2})([0-9]{3,4})([0-9]{4})$/, "$1-$2-$3");
  append(card, "b", number, "phone-destination");
  append(card, "small", simulated ? mockNotice : (kat ? "실제 KAT 발신 · " : "") + "최대 3분 · 녹음 안 함");
  const editor = approvalEditor(card, call.details, phoneInputs);
  const note = append(card, "small", "");
  const buttons = append(card, "div", "", "phone-actions");
  const approve = append(buttons, "button", simulated ? "모의 통화 시작" : "전화 걸기", "outline dial");
  const decline = append(buttons, "button", "취소", "outline");
  const end = append(buttons, "button", simulated ? "모의 통화 끊기" : "전화 끊기", "outline");
  const retry = append(buttons, "button", "상태 다시 조회", "outline");
  let timer, version = 0;
  async function update(suffix = "", body) {
    const seq = ++version;
    clearTimeout(timer);
    if (suffix) {
      editor.disable(true);
      for (const b of buttons.children) b.disabled = true;
      state.textContent = suffix === "/end" ? "종료 요청 중" : body.approve ? "발신 요청 중" : "취소 중";
    }
    try {
      const next = await api(path + suffix, suffix ? {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body),
      } : undefined);
      if (next.id !== call.id || route !== (next.phone_route ?? "")) throw new Error("전화 기록이 일치하지 않습니다.");
      if (seq === version) render(next);
    } catch (err) {
      if (seq !== version) return;
      state.textContent = "상태 확인 필요";
      note.textContent = err.message + " · 재발신 없이 상태만 확인합니다.";
      approve.hidden = decline.hidden = true;
      retry.disabled = end.disabled = retry.hidden = false;
      // 서버가 재시작되는 동안의 실패는 조회만 다시 시도한다. 승인과 종료 요청은 반복하지 않는다.
      if (!err.status || err.status >= 500) timer = setTimeout(() => update(), 2500);
    }
  }
  function render(c) {
    const pending = c.approval === "pending";
    if (run && busy && current === run) {
      run.answer.textContent = c.finished
        ? (c.status === "COMPLETED" ? "통화가 끝났어요. " : "") + "다음 작업을 확인하고 있어요…"
        : "통화가 끝날 때까지 기다리고 있어요…";
    }
    phoneActive = !c.finished;
    try {
      if (phoneActive) sessionStorage.setItem(savedCall, (simulated ? "mock:" : kat ? "kat:" : "") + c.id);
      else sessionStorage.removeItem(savedCall);
    } catch { /* 저장소가 차단돼도 통화 상태와 종료 버튼은 표시한다. */ }
    updateControls();
    showHint();
    for (const b of buttons.children) b.disabled = false;
    retry.hidden = true;
    if (pending) editor.disable(false);
    else editor.settle(c.details);
    approve.hidden = decline.hidden = !pending;
    end.hidden = pending || c.finished || c.status === "CONSUMED";
    state.textContent = phoneStates[c.status] || c.status;
    if (c.approval === "rejected") state.textContent = "발신하지 않았습니다";
    if (c.end_reason === "MAX_DURATION") state.textContent += " · 시간 제한";
    if (c.end_reason === "CUSTOMER_TERMINATED") state.textContent += " · 직접 종료";
    note.textContent = c.error || (c.result ? outcomes[c.result.outcome] + " · " + c.result.summary :
      pending && simulated ? mockNotice :
      pending ? "전화 걸기를 누르면 위 내용이 KAT와 Gemini에 전달되고 실제 전화가 걸립니다. 요금이 발생할 수 있습니다." :
      c.status === "COMPLETED" ? "통화가 끝났습니다. 업무 결과는 확인되지 않았습니다." :
      c.finished ? "자동으로 다시 걸지 않습니다." : "통화 상태를 확인하고 있습니다.");
    if (simulated) {
      state.textContent = "모의 전화 · " + state.textContent;
      if (c.status === "CANCELED") note.textContent = "모의 통화를 중단했습니다. 실제 발신은 없습니다.";
    }
    if (!c.reporting && pending) note.textContent += " 현재 통화 상태만 수신합니다.";
    if (run && !pending && !c.finished) note.textContent += " 실행을 중지해도 발신된 전화는 별도로 끊어야 합니다.";
    if (pending) timer = setTimeout(() => update(), Math.max(1000, Date.parse(c.expires_at) - Date.now() + 500));
    else if (!c.finished) timer = setTimeout(() => update(), 2500);
  }
  approve.onclick = () => {
    const edits = editor.read();
    if (edits) update("/decision", {approve:true, edits});
  };
  decline.onclick = () => update("/decision", {approve:false});
  end.onclick = () => update("/end");
  retry.onclick = () => update();
  render(call);
  autoScroll();
}

$("#phone").onclick = () => {
  const route = phoneRoute.value;
  const simulated = route === "14-8-2";
  const kat = route === katRoute;
  const panel = openDialog(simulated ? "모의 전화 준비" : kat ? "실제 KAT 전화 준비" : "전화 준비");
  const draft = append(panel, "form", "", "phone-form");
  const numberLabel = append(draft, "label", "받는 전화번호");
  const number = append(numberLabel, "input", "");
  number.type = "tel";
  number.placeholder = "휴대폰 또는 지역번호를 포함한 국내 번호";
  number.maxLength = 32;
  number.required = true;
  number.autocomplete = "off";
  if (simulated) number.value = "01000000000";
  const taskLabel = append(draft, "label", "부탁할 일");
  const task = append(taskLabel, "textarea", "");
  task.rows = 4;
  task.placeholder = "예) 토요일 저녁 7시에 두 자리 있는지 물어봐. 예약은 하지 마.";
  task.value = input.value.trim();
  task.maxLength = 1000;
  task.required = true;
  const error = append(draft, "div", "", "keys-error");
  error.setAttribute("role", "alert");
  draft.oninput = () => { error.textContent = ""; };
  append(draft, "small", simulated ? mockNotice + " 예시 번호와 가상 내용을 사용하세요." : "다음 화면에서 초안을 확인하고 전화 걸기를 누르면 발신합니다.");
  const submit = append(draft, "button", "초안 만들기", "outline");
  number.focus();
  draft.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const phone_number = number.value.trim();
    const objective = task.value.trim();
    if (!objective || objective.length > task.maxLength) {
      error.textContent = "부탁할 일을 1~1,000자로 입력해 주세요.";
      task.focus();
      return;
    }
    submit.disabled = true;
    try {
      const call = await api(phonePath(route), {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({phone_number, objective}),
      });
      if (!draft.isConnected || !$("dialog").open) return;
      $("dialog").close();
      input.value = "";
      input.style.height = "";
      showPhone(call, null, route);
    } catch (err) {
      error.textContent = err.message === "요청을 확인해 주세요."
        ? "010, 070 또는 지역번호로 시작하는 국내 번호를 확인해 주세요. 0507·15XX는 지원하지 않습니다."
        : err.message;
      number.focus();
    } finally {
      submit.disabled = false;
    }
  };
};

function confirmEnd(run, result) {
  if (current !== run || !busy) return;
  if (!run.webSocket) return finish(run, result);
  // 마지막 추적까지 받을 시간을 주되, 조용히 끊긴 소켓 때문에 확정 결과를 잃지 않는다.
  if (run.confirmed) return;
  run.confirmed = result;
  send.disabled = true;
  showPreviews(run, result);
  if (run.pendingCard) run.pendingCard.inert = true;
  transportNotice.textContent = "마지막 실행 기록을 불러오고 있습니다.";
  run.endTimer = setTimeout(() => finish(run, result), 3000);
}

function finish(run, result, applied) {
  if (current !== run || !busy) return;
  clearTimeout(run.refreshTimer);
  clearTimeout(run.endTimer);
  if (run.stopHint) transportNotice.textContent = "";
  if (run.confirmed) {
    if (run.pendingCard) run.pendingCard.inert = false;
    transportNotice.textContent = applied ? "" : "최종 결과를 표시했습니다. 마지막 실행 기록은 일부 누락될 수 있습니다.";
  }
  run.closePreview?.();
  run.closePreview = null;
  run.search?.remove();
  showPreviews(run, result);
  run.answer.textContent = result.message;
  run.answer.classList.add(result.status);
  showSources(run, result);
  setStatus(result.status);
  summarize(run, result.summary);
  if (result.approval) {
    // 취소가 승인 화면을 불러오는 것보다 빨랐다면 종료 후 승인 버튼을 생성하지 않는다.
    const approval = result.approval;
    if (approval.status !== "pending") showApproval(run, approval);
    else if (run.approvals.has(approval.approval_id)) run.settleApproval({...approval, status:"cancelled"});
  }
  if (result.lookups?.length) {
    $("#lookups").hidden = false;
    $("#lookups pre").textContent = JSON.stringify(result.lookups, null, 2);
  }
  // 화면을 완성하기 전에는 진행 중인 실행을 유지해 수신 오류 시 복구할 수 있게 한다.
  if (result.run_id) forgetRun(result.run_id);
  if (result.status === "completed" && run.loop === "default") answered = run.id;
  run.result = result;
  busy = false;
  $("#json").disabled = !run.path;
  updateControls();
  showHint();
  autoScroll();
  input.focus({preventScroll: true});
  try { applied?.(); } finally { run.stream?.close(); }
}

function showLiveView(run, view) {
  showPreviews(run, view);
  showSearch(run, view.search);
  if (view.approval) showApproval(run, view.approval);
}

commandTransport.onchange = () => {
  transportNotice.textContent = "실행은 HTTP로 시작하고 답변·승인·거절·취소는 WebSocket으로 보냅니다.";
};
detailTransport.onchange = () => {
  transportNotice.textContent = "실행은 HTTP로 시작합니다. 하나의 WebSocket으로 명령을 보내고 상태·실행 추적·결과를 받습니다.";
};

// 기본 구독은 알림 뒤 HTTP로 공개 화면을 읽고, 상세 수신은 같은 화면을 알림에서 읽는다.
function subscribeWebSocket(run) {
  const protocol = "hearts.v1";
  const scheme = location.protocol === "https:" ? "wss://" : "ws://";
  const controller = new AbortController();
  const {signal} = controller;
  let socket, timer, subscription;
  let sequence = -1, revision = 0, loading = false, ended = false;
  let negotiating = false, appliedRevision = 0;
  const features = run.details ? ["playground.commands", "playground.details"] : ["playground.commands"];
  const pending = new Map();
  const stream = {
    command,
    switchToSse() { fallback(); },
    close() {
      clearTimeout(timer);
      controller.abort();
      for (const request of pending.values()) request.done("unknown_outcome");
      socket?.close();
    },
  };
  run.stream = stream;
  const active = () => !signal.aborted && current === run && busy && run.stream === stream;
  const fallback = () => {
    if (!active()) return;
    if (run.confirmed) return finish(run, run.confirmed);
    stream.close();
    const connecting = run.commands && !run.commandsReady;
    run.webSocket = false;
    run.commands = false;
    run.details = false;
    sseTransport.checked = true;
    if (connecting) updateControls();
    rememberRun(run);
    transportNotice.textContent = "WebSocket 연결에 문제가 있어 같은 실행을 SSE로 이어봅니다.";
    replaySse(run);
  };
  const sendFrame = message => socket.send(JSON.stringify({...subscription, ...message}));

  // 접수 결과를 잃어도 같은 명령을 다시 보내지 않는다. 본문 없이 한 번만 확인한다.
  function command(action, data, waiting) {
    return new Promise((resolve, reject) => {
      const command_id = crypto.randomUUID?.() ?? randomUuidFallback();
      let deadline;
      const done = code => {
        clearTimeout(deadline);
        pending.delete(command_id);
        if (!code) return resolve();
        const status = code === "busy" ? 429 : code === "invalid_input" ? 422 : code === "conflict" ? 409 : 503;
        const message = status === 429 ? "실행이 많습니다. 잠시 후 다시 시도하세요." : "입력 내용을 확인해 주세요.";
        reject(Object.assign(new Error(message), {status}));
      };
      const receipt = code => {
        if (code || !run.details || !waiting()) return done(code);
        // 접수 뒤에는 해당 카드가 바뀔 때까지 기다린다. 중지는 종료 화면만 확정으로 본다.
        clearTimeout(deadline);
        deadline = setTimeout(fallback, action === "cancel" ? 3000 : 10000);
        pending.set(command_id, {done, waiting});
      };
      if (!active() || !appliedRevision || ended) return done("unknown_outcome");
      pending.set(command_id, {done, receipt});
      deadline = setTimeout(() => {
        try {
          sendFrame({type:"command.status", command_id});
          deadline = setTimeout(fallback, 10000);
        } catch {
          fallback();
        }
      }, 10000);
      try {
        sendFrame({type:"command", command_id, action, data, expected_revision:appliedRevision});
      } catch {
        fallback();
      }
    });
  }

  function applied(seq) {
    sendFrame({type:"applied", seq});
    for (const {done, waiting} of pending.values()) {
      if (waiting && (!busy || !waiting())) done();
    }
  }

  // 카드 ID를 기억하거나 결과를 표시하기 전에 화면에서 순회할 중첩 데이터부터 확인한다.
  function displayable(view) {
    const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
    const rows = items => Array.isArray(items) && items.every(object);
    const {summary, approval, clarification} = view;
    if (!rows(view.sources ?? []) || !rows(view.lookups ?? [])) return false;
    if (summary != null && (!object(summary) || !rows(summary.budget_alerts ?? []))) return false;
    const usage = summary?.bedrock;
    if (usage != null && (!Number.isSafeInteger(usage.total_requests) || !rows(usage.models))) return false;
    const previews = [view.task_preview, view.progress_preview, view.result_preview,
      approval?.preview, clarification?.preview];
    if (previews.some(card => card != null && (!object(card) || !rows(card.fields ?? [])))) return false;
    if (approval != null) {
      if (!approval.approval_id || !approval.action?.tool_name || !object(approval.action.arguments)) return false;
      if (approval.recovery_reason && approval.preview && !rows(approval.preview.fields)) return false;
      const inputs = approval.preview?.inputs ?? [];
      if (!rows(inputs) || inputs.some(field => !field.key || !Number.isInteger(field.max_length) ||
          field.max_length < 1 || field.max_length > 4000)) return false;
    }
    if (clarification != null) {
      const card = clarification.preview;
      if (!clarification.question_id || !card || (card.notice != null && typeof card.notice !== "string")) return false;
      if (card.kind === "single_choice") {
        if (!rows(card.options) || card.options.length < 2 ||
            card.options.some(option => !option.id || !option.label)) return false;
      } else if (card.kind !== "text") return false;
    }
    return true;
  }

  function matchesDetails(frame, view) {
    if (!displayable(view)) return false;
    const terminal = !activeStatuses.includes(view.status);
    if (terminal !== ended || (terminal && typeof view.message !== "string")) return false;
    if (view.summary?.run_id != null && view.summary.run_id !== run.id) return false;
    if ((view.status === "waiting_clarification") !== !!view.clarification) return false;
    if (view.status === "waiting_approval") {
      if (!view.approval?.approval_id || view.approval.status !== "pending") return false;
    } else if (!terminal && view.approval?.status === "pending") return false;
    if (frame.type === "sync") return frame.view.status === view.status;
    const {kind, data} = frame;
    if (kind === "result") {
      return data.status === view.status && data.result_id === run.id &&
        data.result_status === "available" && data.result_version === 1;
    }
    if (kind === "clarification") {
      return view.status === "waiting_clarification" && data.question_id === view.clarification.question_id;
    }
    if (kind === "approval") {
      return view.status === "waiting_approval" && data.approval_id === view.approval.approval_id;
    }
    return view.status === "running" && (kind === "search" || data.status === view.status);
  }

  // WS 순번은 적용 확인에만 쓴다. 추적 번호는 별도이며 한 번의 조회로 여러 알림을 처리할 수 있다.
  async function refresh(frame) {
    loading = true;
    try {
      while (active()) {
        const seq = sequence;
        const displayedRevision = revision;
        const version = run.viewVersion;
        let timeline;
        if (run.details) {
          timeline = frame.timeline;
        } else {
          timer = setTimeout(fallback, 10000);
          timeline = await api(run.path + "/timeline?after=" + lastSequence(run), {signal, cache:"no-store"});
          clearTimeout(timer);
          if (!active()) return;
        }
        const {view, events} = timeline;
        if (view.run_id !== run.id || !validStatus(view.status) || !Array.isArray(events)) return fallback();
        if (run.details && !matchesDetails(frame, view)) return fallback();
        let previous = lastSequence(run);
        for (const event of events) {
          if (((run.details || event.run_id) && event.run_id !== run.id) ||
              typeof event.event_type !== "string" || !event.event_type ||
              !Number.isSafeInteger(event.sequence) || event.sequence <= previous) return fallback();
          previous = event.sequence;
        }
        for (const event of events) record(run, event);
        if (!activeStatuses.includes(view.status)) {
          return finish(run, run.confirmed ?? view, () => applied(sequence));
        }
        if (ended && seq === sequence) return fallback();
        // 답변이나 승인 응답이 먼저 도착한 경우 오래된 화면으로 되돌리지 않는다.
        if (!run.confirmed) {
          if (version !== run.viewVersion) continue;
          if (view.status !== "running") rememberRun(run, true);
          setStatus(view.status);
          showLiveView(run, view);
        }
        applied(seq);
        appliedRevision = displayedRevision;
        if (run.commands && !run.commandsReady) {
          run.commandsReady = true;
          updateControls();
        }
        if (seq === sequence) break;
      }
    } catch {
      fallback();
    } finally {
      loading = false;
    }
  }

  function receive(event) {
    if (!active()) return;
    try {
      const frame = JSON.parse(event.data);
      if (!subscription) {
        if (socket.protocol !== protocol || frame.type !== "hello") return fallback();
        const sub_id = crypto.randomUUID?.() ?? crypto.getRandomValues(new Uint32Array(4)).join("-");
        subscription = {run_id:run.id, sub_id};
        if (run.commands) {
          if (frame.feature_negotiation !== true || !Array.isArray(frame.features) ||
              !frame.features.includes("playground.timeline")) return fallback();
          negotiating = true;
          return socket.send(JSON.stringify({type:"client.features", features}));
        }
        return sendFrame({type:"subscribe"});
      }
      if (negotiating) {
        if (frame.type !== "features.accepted" || !Array.isArray(frame.features) ||
            typeof frame.features_id !== "string" || !frame.features_id.trim()) return fallback();
        if (run.details) {
          if (frame.features.length !== features.length || features.some((feature, i) => frame.features[i] !== feature)) {
            return fallback();
          }
        } else if (!frame.features.includes("playground.commands")) return fallback();
        negotiating = false;
        return sendFrame({type:"subscribe", features_id:frame.features_id});
      }
      if (frame.run_id !== run.id || frame.sub_id !== subscription.sub_id) return fallback();
      if (run.commands && (frame.type === "ack" || frame.type === "error")) {
        if (typeof frame.command_id !== "string" || !frame.command_id || sequence < 0) return fallback();
        const receipt = pending.get(frame.command_id)?.receipt;
        // 상태 조회와 원 응답이 교차하면 처음 받은 결과만 처리한다.
        if (!receipt) return;
        if (frame.type === "ack" && ["accepted", "already_ended"].includes(frame.status)) return receipt();
        if (frame.type === "error" && frame.retryable === false && frame.code) {
          if (run.details && !["invalid_input", "busy"].includes(frame.code)) return fallback();
          return receipt(frame.code);
        }
        return fallback();
      }
      if (ended || !Number.isSafeInteger(frame.revision) || frame.revision < 1 ||
          frame.revision < revision || (run.commands && frame.revision !== 1)) {
        return fallback();
      }
      if (sequence < 0) {
        if (frame.type !== "sync" || frame.mode !== "snapshot" || frame.through !== 0 ||
            !frame.view_id || !validStatus(frame.view?.status)) return fallback();
        clearTimeout(timer);
        ended = !activeStatuses.includes(frame.view.status);
      } else {
        if (frame.type !== "event" || frame.seq !== sequence + 1 ||
            !frame.data || typeof frame.data !== "object" || Array.isArray(frame.data) ||
            !["agent", "approval", "clarification", "search", "result"].includes(frame.kind)) return fallback();
        ended = frame.kind === "result";
      }
      sequence++;
      revision = frame.revision;
      if (!loading) refresh(frame);
    } catch {
      fallback();
    }
  }

  function disconnected(event) {
    if (!active()) return;
    // 전송한 명령이나 HTTP 응답을 확인 중이면 기존 복구 경로에서만 결과를 확인한다.
    const waiting = pending.size || send.disabled ||
      run.question?.fields.disabled || run.pendingApproval?.approve.disabled;
    const transient = !event?.code || [1000, 1001, 1005, 1006, 1011, 1012, 1013, 1014].includes(event.code);
    if (!appliedRevision || ended || run.confirmed || waiting || !transient || run.retriedSocket) {
      return fallback();
    }
    // 기존 요청과 타이머를 폐기한 뒤 같은 실행에 새 구독을 하나만 연다.
    stream.close();
    run.retriedSocket = run.reconnecting = true;
    run.commandsReady = false;
    if (run.question) run.question.card.inert = true;
    if (run.pendingCard) run.pendingCard.inert = true;
    run.closePreview?.();
    run.closePreview = null;
    run.search?.remove();
    run.search = null;
    resetTrace(run);
    transportNotice.textContent = "WebSocket 연결이 끊겨 같은 실행에 다시 연결하고 있습니다.";
    updateControls();
    subscribeWebSocket(run);
  }

  function connect() {
    if (!active()) return;
    if (run.confirmed) return finish(run, run.confirmed);
    try {
      socket = new WebSocket(scheme + location.host + base + "/runs/ws", protocol);
      socket.onmessage = receive;
      socket.onerror = socket.onclose = disconnected;
      timer = setTimeout(fallback, 10000);
    } catch {
      fallback();
    }
  }

  if (run.reconnecting) timer = setTimeout(connect, 250 + Math.random() * 250);
  else connect();
}

// 서버가 이전 체크포인트로 복구됐을 수 있으므로 처음부터 보내는 추적은 새로 그린다.
function resetTrace(run) {
  run.events = [];
  run.rows.clear();
  $("#steps").replaceChildren();
  $("#json").disabled = true;
}

function replaySse(run) {
  resetTrace(run);
  subscribe(run);
}

function subscribe(run) {
  const stream = new EventSource(base + run.path + "/events");
  run.stream = stream;
  stream.onmessage = event => record(run, JSON.parse(event.data));
  stream.addEventListener("search", event => showSearch(run, JSON.parse(event.data).search));
  const onWaiting = () => {
    if (current !== run || !busy || run.stream !== stream) return;
    const request = ++run.waitVersion;
    const load = async () => {
      if (current !== run || !busy || run.stream !== stream || request !== run.waitVersion) return;
      try {
        const view = await api(run.path);
        if (current === run && busy && run.stream === stream && request === run.waitVersion) {
          if (view.status === "waiting_approval" || view.status === "waiting_clarification") {
            rememberRun(run, true);
          }
          showPreviews(run, view);
          if (view.approval) showApproval(run, view.approval);
        }
      } catch {
        showHint("응답할 내용을 다시 불러오고 있습니다.");
        setTimeout(load, 2500);
      }
    };
    load();
  };
  stream.addEventListener("approval", onWaiting);
  stream.addEventListener("clarification", onWaiting);
  stream.addEventListener("result", event => finish(run, JSON.parse(event.data)));
  stream.onopen = () => {
    if (current !== run || !busy || run.stream !== stream) return;
    run.retries = 0;
    showHint(run.stopHint);
  };
  stream.onerror = async () => {
    if (current !== run || !busy || run.stream !== stream) return;
    // 서버가 재시작되는 동안에는 연결이 거절된다. 이벤트를 처음부터 다시 받고 POST는 반복하지 않는다.
    stream.close();
    showHint("연결이 끊겼습니다. 실행 상태를 확인 중입니다.");
    try {
      const state = await api(run.path);
      if (current !== run || !busy) return;
      if (!activeStatuses.includes(state.status)) return finish(run, state);
      showPreviews(run, state);
      if (state.status === "waiting_approval" && state.approval) {
        rememberRun(run, true);
        showApproval(run, state.approval);
      }
    } catch (err) {
      if (err.status === 404) {
        return finish(run, {run_id:run.id, status:"failed", message:"서버에 실행 기록이 없습니다. 다시 요청해 주세요."});
      }
    }
    if (++run.retries > 20) {
      return finish(run, {status:"failed", message:"연결이 끊겨 결과를 확인할 수 없습니다. 서버에서 실행이 계속될 수 있습니다."});
    }
    setTimeout(() => {
      if (current !== run || !busy) return;
      replaySse(run);
    }, 3000);
  };
}

function selectedModel() {
  if (mode.value !== "openai") return config?.bedrock_model;
  if (!config?.openai_model) return;
  if (llmGateway.value) return "상위 모델 · " + llmGateway.selectedOptions[0].text;
  return config.openai_auto ? "Luna · Terra 자동 선택" : config.openai_model;
}

function modelHint() {
  if (!config) return "서버 설정을 불러올 수 없습니다. 연결을 확인하고 새로고침하세요.";
  const openai = mode.value === "openai";
  const provider = openai ? "OpenAI" : "AWS Bedrock";
  if (!selectedModel()) {
    if (config.shared) return "공용 서버에 " + provider + " 설정이 필요합니다. 서버 담당자에게 문의하세요.";
    return openai ? "위의 'OpenAI 키 입력'을 눌러 키를 넣으세요."
      : ".env에서 BEDROCK_PROJECT_ID와 모델 설정을 확인하고 서버를 다시 시작하세요.";
  }
  let gateway = "";
  if (openai && hybridGateway.selected) {
    gateway = "첫 계획은 Luna가 세웁니다. 서버가 심층 계획이 필요하다고 판단할 때만 Terra를 최대 한 번 호출합니다. ";
    if (readLoop.checked) gateway += "가상 자료로 ‘월요일 면접 시간과 장소를 교차 확인해 줘’를 시도해 보세요. ";
  } else if (openai && llmGateway.value) {
    gateway = llmGateway.value === "auto" ? "역할에 따라 상위 모델을 자동 선택합니다. "
      : "상위 모델을 고정합니다. 역할별 서버 설정은 유지합니다. ";
  }
  if (readLoop.checked) {
    return gateway + "질문을 " + provider + "에 전송하며 요금이 발생합니다. 개인 정보와 비공개 링크는 입력하지 마세요.";
  }
  if (toolsLoop.checked) {
    const browser = config.read_tools?.browser === true
      ? "탐색 판단이 필요하면 서버 설정에 따라 공개 주소와 조회 항목, 화면을 AWS Bedrock 또는 OpenAI에 보냅니다. " : "";
    const calendar = config.read_tools?.calendar === true ? "내 일정 결과는 모델에 보내지 않습니다. " : "";
    return "실제 조회만 가능 · 로그인, 변경, 파일, 이전 대화 미지원 · 서버 재시작 시 종료 · " +
      gateway + "질문을 " + provider + "에 전송하며 요금이 발생합니다. " +
      browser + calendar + "개인 정보와 비공개 링크는 입력하지 마세요.";
  }
  const memory = config.memory_enabled ? "기억을 다음 대화에도 씁니다. '잊어 줘'라고 하면 지웁니다. " : "";
  const browser = config.browser ? "브라우저 판단에는 AWS를 사용합니다. " : "";
  return gateway + memory + "질문과 도구 결과" + (config.memory_enabled ? ", 기억이 " : "가 ") + provider +
    "에 전송되며 요금이 발생합니다. " + browser + "개인 정보와 비공개 링크는 입력하지 마세요.";
}

function beginRun(message) {
  busy = true;
  transportNotice.textContent = "";
  clearTrace();
  setStatus("running");
  showHint();
  $("#welcome").hidden = true;
  $("#idle").hidden = true;
  if (message) append($("#history"), "div", message, "question");
  const overview = append($("#history"), "div", "", "run-previews");
  const answer = append($("#history"), "div", "실행 중…", "answer");
  answer.classList.toggle("read-loop", readLoop.checked);
  answer.classList.toggle("tools-loop", toolsLoop.checked);
  const run = {
    loop:$("input[name=loop]:checked").value, transport:$("input[name=transport]:checked").value,
    phoneRoute:phoneRoute.value, overview, viewVersion:0, waitVersion:0, answered:new Set(),
    answer, mode:mode.value, rows:new Map(), events:[], retries:0, approvals:new Set(), calls:new Set(),
  };
  run.details = detailTransport.checked;
  run.commands = commandTransport.checked || run.details;
  run.webSocket = wsTransport.checked || run.commands;
  current = run;
  input.value = "";
  input.style.height = "";
  updateControls();
  autoScroll();
  return run;
}

function attachRun(run, state) {
  run.id = state.run_id;
  run.path = "/runs/" + run.id;
  // 이전 접수의 최종 결과가 이미 왔다면 재조회 실패로 그 결과를 잃지 않는다.
  if (!activeStatuses.includes(state.status)) return finish(run, state);
  rememberRun(run, state.status !== "running");
  // 양방향은 현재 구독의 화면을 받은 뒤에만 명령을 보낼 수 있다.
  if (!run.commands) showLiveView(run, state);
  updateControls();
  if (run.webSocket) subscribeWebSocket(run);
  else subscribe(run);
}

// HTTP 개발 환경에서도 7a, Gateway, 실제 조회 요청에는 재접수를 구분할 UUID가 필요하다.
function requiredRequestId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  return randomUuidFallback();
}

function randomUuidFallback() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

// 7a 가상 조회에서 접수가 불명확한 질문은 이 탭의 현재 대화에서만 기억한다.
const pendingReads = new Map();

async function startQueuedRead(message) {
  const run = beginRun(message);
  const fail = message => finish(run, {status:"failed", message});
  const post = (path, body) => api(path, {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body),
  });
  const validView = view => typeof view?.run_id === "string" && view.run_id && validStatus(view.status);
  const pending = pendingReads.get(message);
  const body = {message, mode:"mock", runtime:"7a", agent_loop:"7c"};
  let request_id = pending?.request_id;
  let view;
  if (!request_id) {
    try {
      request_id = (await post("/runs/queue/prepare", body))?.request_id;
    } catch (err) {
      return fail(err.status ? err.message : "요청 ID를 받지 못해 실행을 요청하지 않았습니다.");
    }
    if (typeof request_id !== "string" || !request_id) {
      return fail("요청 ID를 받지 못해 실행을 요청하지 않았습니다.");
    }
  }
  if (!pending || pending.full) {
    pendingReads.set(message, {request_id});
    try {
      view = await post("/runs/queue/submit", {...body, request_id});
    } catch (err) {
      // 접수 전 포화가 확실할 때만 다음 수동 전송에 같은 발급 ID를 다시 쓴다.
      if (err.status === 429) {
        pendingReads.set(message, {request_id, full:true});
        return fail(err.message);
      }
      // 응답이 끊겼다면 아래에서 접수 여부만 확인한다.
    }
  }
  if (!validView(view)) {
    let receipt;
    try {
      receipt = await post("/runs/status", {request_id});
      if (receipt.state === "rejected") {
        pendingReads.delete(message);
        return fail("서버가 조회 요청을 거절했습니다.");
      }
      if (receipt.state === "accepted" && receipt.run_id) {
        const original = await api("/runs/" + encodeURIComponent(receipt.run_id), {cache:"no-store"});
        if (original?.run_id === receipt.run_id) view = original;
      }
    } catch { /* 조회 실패는 미접수의 근거가 아니다. */ }
    if (!validView(view)) {
      const reason = receipt?.state === "accepted" ? "접수됐지만 실행 상태를 확인하지 못했습니다." :
        "접수 여부를 확인하지 못했습니다.";
      return finish(run, {
        status:"unconfirmed",
        message:reason + " 이 대화에서 같은 설정으로 같은 내용을 다시 보내면 기존 요청의 상태만 조회합니다.",
      });
    }
  }
  pendingReads.delete(message);
  attachRun(run, view);
}

async function start(message) {
  if (!message || busy || phoneActive) return;
  if (queueRuntime.checked && config?.runtime_7a !== true) {
    showHint("7a를 사용할 수 없습니다. 기존 Runtime을 선택하거나 서버 설정을 확인하세요.");
    return;
  }
  const phone = phoneRoute.value || undefined;
  if (phone === katRoute && (!queueRuntime.checked || !config?.kat_phone || !config?.phone_enabled || !defaultLoop.checked || mode.value === "mock")) {
    return showHint("실제 전화 채팅에는 7a 기존 루프와 KAT 설정, OpenAI 또는 Bedrock이 필요합니다.");
  }
  if (phone === "14-8-2" && (!queueRuntime.checked || !config?.mock_phone || !defaultLoop.checked || mode.value === "mock")) {
    return showHint("모의 전화 채팅에는 7a 기존 루프와 OpenAI 또는 Bedrock이 필요합니다. 수동 모의 전화는 모델 없이 사용할 수 있습니다.");
  }
  if (toolsLoop.checked && toolsUnavailable()) return showHint();
  if (mode.value !== "mock" && !selectedModel()) {
    showHint(modelHint());
    return;
  }
  if (config?.runtime_read_receipts === true && queueRuntime.checked && readLoop.checked && mode.value === "mock") {
    return startQueuedRead(message);
  }
  // 접수 응답이 끊긴 뒤 사용자가 같은 요청을 다시 보낼 때만 ID를 유지한다.
  const retry = current?.retryStart;
  const runtime = queueRuntime.checked ? "7a" : undefined;
  const browser = browserRoute.value || undefined;
  if (browser && browserUnavailable()) return showHint(browserUnavailable());
  const gateway = (mode.value === "openai" && llmGateway.value) || undefined;
  const loop = $("input[name=loop]:checked").value;
  const body = retry?.message === message && retry.mode === mode.value && current.loop === loop
    && retry.runtime === runtime && retry.llm_gateway === gateway && retry.browser_route === browser && retry.phone_route === phone
    ? retry : {
      message, mode:mode.value, runtime,
      request_id:(runtime || gateway || toolsLoop.checked) ? requiredRequestId() : crypto.randomUUID?.(),
      previous_run_id:defaultLoop.checked ? answered : undefined,
      llm_gateway:gateway,
      browser_route:browser, phone_route:phone,
      agent_loop:toolsLoop.checked || ((runtime || gateway) && readLoop.checked) ? loop : undefined,
    };
  const run = beginRun(message);
  try {
    const path = runtime ? "/runs/queue" : toolsLoop.checked ? "/runs/tools" :
      gateway ? "/runs/gateway" : readLoop.checked ? "/runs/read" : "/runs";
    const data = await api(path, {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(body),
    });
    attachRun(run, data);
  } catch (err) {
    if (!run.id && body.request_id && (!err.status || err.status >= 500)) {
      run.retryStart = body;
      finish(run, {status:"failed", message:"접수 여부를 확인하지 못했습니다. 모델과 실행 설정을 유지하고 같은 내용을 다시 보내면 기존 실행 기록을 먼저 확인합니다."});
      return;
    }
    finish(run, {status:"failed", message:err.message});
  }
}

form.onsubmit = async event => {
  event.preventDefault();
  if (!busy) return start(input.value.trim());
  const run = current;
  if (!run.path || send.disabled || run.confirmed) return;
  send.disabled = true;
  const commandStream = run.commands ? run.stream : null;
  try {
    let result;
    if (commandStream) {
      await commandStream.command("cancel", {}, () => busy);
      if (current !== run || !busy || run.confirmed || run.details) return;
      // 접수 응답을 받은 뒤에도 결과 조회가 멈추면 수동 중지를 다시 열어 둔다.
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 3000);
      try {
        result = await api(run.path, {signal:controller.signal, cache:"no-store"});
      } finally {
        clearTimeout(timer);
      }
      if (current !== run || !busy || run.confirmed) return;
      if (activeStatuses.includes(result.status)) throw Object.assign(new Error(), {status:503});
    } else {
      result = await api(run.path + "/cancel", {method:"POST"});
    }
    // 구독으로 마지막 취소 이벤트까지 받은 다음 화면을 마무리한다.
    if (run.webSocket || run.stream.readyState !== EventSource.OPEN) confirmEnd(run, result);
  } catch (err) {
    if (busy && run === current && !run.confirmed) {
      // 명령 저장소에 장애가 있어도 다음 사용자 중지는 기존 HTTP로 보낼 수 있다.
      // 이번 동작을 HTTP로 자동 재제출하지 않는다.
      if (commandStream) {
        commandStream.switchToSse();
        transportNotice.textContent = "같은 실행을 SSE로 이어봅니다. 다시 중지를 누르면 HTTP로 요청합니다.";
      }
      const notice = commandStream || err.status === 503
        ? "실행 중지 여부를 확인하지 못했습니다. 실행 상태를 확인한 뒤 필요하면 다시 중지해 주세요."
        : "중지하지 못했습니다. 다시 시도하세요.";
      if (commandStream || run.stopHint) run.stopHint = notice;
      showHint(notice);
      updateControls();
    }
  }
};
input.oninput = () => {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
  updateControls();
};
input.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    form.requestSubmit();
  }
};
for (const button of document.querySelectorAll(".prompts button")) {
  button.onclick = () => start(button.textContent.trim());
}
phoneRoute.onchange = () => {
  answered = undefined;
  updateControls();
  showHint();
};
defaultRuntime.onchange = queueRuntime.onchange = mode.onchange = llmGateway.onchange = () => {
  updateControls();
  showLoop();
  showHint();
};
sseTransport.onchange = wsTransport.onchange = () => { transportNotice.textContent = ""; };
defaultLoop.onchange = readLoop.onchange = toolsLoop.onchange = () => {
  answered = undefined;
  showLoop();
  updateControls();
  showHint();
};
$("#reset").onclick = () => {
  forgetRun(current?.id ?? previousRun);
  pendingReads.clear();
  transportNotice.textContent = "";
  current = null;
  answered = undefined;
  $("#history").replaceChildren();
  $("#welcome").hidden = false;
  input.value = "";
  input.style.height = "";
  clearTrace();
  showHint();
  updateControls();
  input.focus();
};

function openDialog(title) {
  $("#dialogTitle").textContent = title;
  $("#detail").replaceChildren();
  $("dialog").showModal();
  $("dialog").scrollTop = 0;
  return $("#detail");
}
$("#activities").onclick = () => {
  const root = append(openDialog("내 활동"), "div", "", "activities");
  const note = append(root, "p", "활동 내역을 불러오는 중입니다.");
  const list = append(root, "ol", "");
  const notice = append(root, "div", "", "activity-notice");
  notice.setAttribute("role", "status");
  const more = append(root, "button", "더 보기", "outline");
  more.hidden = true;
  const decisions = {approved:"승인", consumed:"승인", rejected:"거절", expired:"승인 만료"};
  const path = "/runs/activities";

  function row(item) {
    const line = append(list, "li", "");
    const info = append(line, "div", "");
    const date = new Date(item.finished_at);
    const when = date.toLocaleString("ko-KR", {dateStyle:"medium", timeStyle:"medium"});
    append(info, "time", when).dateTime = item.finished_at;
    const title = item.status === "completed" ? "답변 완료" : statusText[item.status];
    append(info, "strong", [title, decisions[item.last_approval]].filter(Boolean).join(" · "));
    for (const action of item.actions) {
      append(info, "div", action.kind + " · " + toolOutcomeText[action.outcome]);
    }
    const remove = append(line, "button", "삭제", "outline");
    remove.setAttribute("aria-label", when + " 활동 삭제");
    remove.onclick = async () => {
      if (!confirm("이 항목을 내 활동에서 삭제할까요? 대화와 기억, 이미 수행한 작업은 그대로 유지됩니다.")) return;
      remove.disabled = true;
      try {
        await api(path + "/" + item.activity_id, {method:"DELETE"});
      } catch (error) {
        if (error.status !== 404) {
          notice.textContent = "삭제를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.";
          remove.disabled = false;
          return;
        }
      }
      line.remove();
      notice.textContent = list.childElementCount || !more.hidden ? "활동 내역에서 삭제했습니다." : "표시할 활동이 없습니다.";
    };
  }

  async function load() {
    more.disabled = true;
    try {
      const page = await api(path + "?offset=" + list.childElementCount);
      if (!root.isConnected) return;
      note.textContent = "종료된 작업의 시각과 처리 결과만 표시합니다. " +
        (page.retention_minutes ? "보관 기간은 " + page.retention_minutes + "분입니다." :
          "최근 50건까지 보이며 서버 재시작 시 사라집니다.");
      page.items.forEach(row);
      notice.textContent = list.childElementCount ? "" : "표시할 활동이 없습니다.";
      more.hidden = !page.has_more;
      more.textContent = "더 보기";
    } catch {
      note.textContent = "활동 내역을 불러오지 못했습니다.";
      more.textContent = "다시 시도";
      more.hidden = false;
    } finally {
      more.disabled = false;
    }
  }
  more.onclick = load;
  load();
};

const memoryPath = "/runs/memory";
const consentPath = memoryPath + "/sensitive-consent";
// 법에서 동의 전에 알리도록 정한 네 가지. 항목은 app/memory/extraction.py의 sensitive 기준과 같아야 한다.
const consentFacts = [
  ["목적", "알려 준 건강 상태나 신념에 맞춰 다음 대화에 답하기"],
  ["항목", "본인이 말한 건강, 질병, 장애, 복용하는 약, 알레르기, 임신, 성생활, 종교, 사상과 신념, 정치적 견해, 정당이나 노동조합 가입, 유전정보, 생체정보, 범죄 경력, 인종과 민족"],
  ["보관 기간", "동의를 철회하거나 직접 지울 때까지. '이번 주만'처럼 기간을 말한 내용은 그 기간이 끝나면 쓰지 않고, 그 뒤 서버가 정리할 때 지웁니다."],
  ["거부할 권리와 불이익", "동의하지 않아도 대화와 나머지 기억은 그대로 쓸 수 있습니다. 민감정보는 필요할 때마다 다시 알려 줘야 합니다. 동의한 뒤에도 언제든지 철회할 수 있습니다."],
];

// 창을 닫아도 보낸 변경은 계속된다. 다시 연 창은 변경이 끝난 뒤에 읽는다.
let memoryWork = Promise.resolve();
let consentDecided = false;

// 응답이 오지 않는 요청 하나가 다음 조회와 철회를 계속 막지 않게 한다.
// 변경은 서버의 연결 대기(10초)와 문장별 제한(5초)을 모두 합친 시간보다 오래 기다린다.
// 먼저 포기하면 다시 읽은 뒤에 저장되거나 지워져 화면과 서버가 달라진다.
// DB 연결 자체가 더 오래 멈추면 그럴 수 있어, 확인하지 못했을 때는 다시 열어 보라고 안내한다.
function memoryApi(path, options) {
  return api(path, {...options, signal:AbortSignal.timeout(options?.method ? 90000 : 20000)});
}

function changeMemory(work) {
  // 끝난 것만 알면 된다. 응답을 남기면 지운 기억의 글이 화면을 닫아도 남는다.
  memoryWork = Promise.allSettled([memoryWork, work]).then(() => {});
  return work;
}

function showConsentPrompt(choice) {
  // 한 번 고르면 고르지 않은 상태로 돌아가지 않는다. 늦게 온 예전 응답으로 다시 권하지 않는다.
  consentDecided ||= choice.decided_at !== null;
  $("#consentPrompt").hidden = !config?.memory_enabled || consentDecided;
}

async function readConsent() {
  await memoryWork;
  const choice = await memoryApi(consentPath);
  showConsentPrompt(choice);
  return choice;
}

async function saveConsent(agreed, confirmed) {
  if (!agreed && !confirmed) {
    // 다른 탭에서 동의했을 수 있다. 확인받지 않고 저장된 민감정보를 지우지 않는다.
    const now = await memoryApi(consentPath);
    if (now.agreed) return now;
  }
  return memoryApi(consentPath, {
    method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({agreed}),
  });
}

function openMemories() {
  const root = append(openDialog("기억"), "div", "", "memories");
  const about = [
    config && !config.memory_enabled && "이 서버는 지금 새로 기억하지 않습니다. 이미 저장한 기억은 보고 지울 수 있지만 고칠 수는 없습니다.",
    config?.shared && "지금 로그인한 방법으로 저장한 기억만 보입니다. 앱이나 API 키로 저장한 기억은 따로 보관합니다.",
  ].filter(Boolean).join(" ");
  if (about) append(root, "p", about);

  const status = parent => {
    const el = append(parent, "div", "", "memory-notice");
    el.setAttribute("role", "status");
    return el;
  };
  const heading = text => {
    const el = append(root, "h3", text);
    el.tabIndex = -1;
    return el;
  };
  const consentTitle = heading("민감정보 기억");
  const consent = append(root, "div", "", "memory-consent");
  const consentNotice = status(root);
  const listTitle = heading("저장된 기억");
  const summary = append(root, "p", "");
  const list = append(root, "ul", "");
  const listNotice = status(root);
  const retry = append(root, "button", "다시 시도", "outline");
  let latest = 0;

  function showConsent({agreed, decided_at}) {
    consent.replaceChildren();
    const when = decided_at && new Date(decided_at).toLocaleDateString("ko-KR", {dateStyle:"medium"});
    append(consent, "p", agreed ? "동의함 · " + when
      : when ? "동의하지 않음 · " + when
      : "아직 선택하지 않았습니다. 선택하기 전에는 동의하지 않은 것으로 처리합니다.");
    const details = append(consent, "details", "");
    details.open = !decided_at;
    append(details, "summary", "민감정보를 기억하는 목적과 범위");
    for (const [name, text] of consentFacts) {
      const fact = append(details, "div", "", "consent-fact");
      append(fact, "strong", name);
      append(fact, "span", text);
    }
    append(details, "p", "동의는 저장에만 적용합니다. 보낸 메시지는 동의하지 않아도 답변을 만드는 AI 모델에 전송되고, 저장한 기억도 이후 대화에서 전송됩니다. 민감정보인지는 AI가 판단하므로 놓친 내용은 동의 없이 저장될 수 있습니다. 아래 목록에서 확인하고 지워 주세요.");
    // 동의 버튼은 안내를 펼쳐야 보인다. 철회는 바로 할 수 있게 밖에 둔다.
    const actions = append(agreed ? consent : details, "div", "", "consent-actions");
    if (agreed) {
      append(actions, "button", "동의 철회", "outline").onclick = () => {
        if (confirm("동의를 철회할까요? 동의를 받아 저장한 민감정보를 바로 모두 지우며 되돌릴 수 없습니다.")) decide(false, true);
      };
      return;
    }
    append(actions, "button", "동의", "outline").onclick = () => decide(true);
    if (!decided_at) append(actions, "button", "동의하지 않음", "outline").onclick = () => decide(false);
  }

  async function decide(agreed, confirmed) {
    // 응답이 늦어도 예전 선택과 지우는 중인 글을 남겨 두지 않는다.
    consent.replaceChildren();
    append(consent, "p", "선택을 저장하는 중입니다.");
    consentNotice.textContent = "";
    const saving = changeMemory(saveConsent(agreed, confirmed));
    if (!agreed) load();
    let choice;
    try {
      choice = await saving;
      showConsentPrompt(choice);
    } catch { /* 저장하고 응답만 잃었을 수 있어 아래에서 현재 선택을 다시 읽는다. */ }
    if (!root.isConnected) return;
    let known = true;
    if (choice) showConsent(choice);
    else known = await loadConsent();
    consentNotice.textContent = !known ? "선택을 저장했는지 확인하지 못했습니다. '다시 시도'를 눌러 현재 상태를 확인해 주세요."
      : !choice ? "선택을 저장했는지 확인하지 못했습니다. 위에 표시된 상태가 늦게 바뀔 수 있으니 잠시 뒤 '기억'을 다시 열어 확인해 주세요."
      : choice.agreed !== agreed ? "다른 화면에서 이미 동의했습니다. 그만두려면 '동의 철회'를 눌러 주세요."
      : agreed ? "동의를 저장했습니다. 지금 처리 중인 메시지에도 적용될 수 있습니다."
      : "선택을 저장했습니다. 동의를 받아 저장한 민감정보는 남아 있지 않습니다.";
    consentTitle.focus();
  }

  async function loadConsent() {
    consent.replaceChildren();
    append(consent, "p", "동의 여부를 불러오는 중입니다.");
    try {
      showConsent(await readConsent());
      return true;
    } catch {
      consent.replaceChildren();
      append(consent, "p", "동의 여부를 불러오지 못했습니다.");
      append(consent, "button", "다시 시도", "outline").onclick = () => {
        consentNotice.textContent = "";
        loadConsent();
      };
      return false;
    }
  }

  function count() {
    summary.textContent = list.childElementCount
      ? list.childElementCount + "건 · 최근에 저장한 순서"
      : "저장된 기억이 없습니다.";
  }

  function editor(item, line) {
    const box = document.createElement("li");
    box.className = "editing";
    const text = append(box, "textarea", item.content);
    text.rows = 3;
    text.maxLength = 4000;
    text.setAttribute("aria-label", "고칠 글");
    append(box, "small", "저장하면 기존 글은 바로 지워지며 되돌릴 수 없습니다. 고친 글은 민감정보인지 판단하도록 AI 모델에 보냅니다.");
    const actions = append(box, "span", "", "memory-actions");
    const save = append(actions, "button", "저장", "outline edit");
    const cancel = append(actions, "button", "취소", "outline edit");
    const notice = status(box);
    const check = () => {
      const now = text.value.trim();
      save.disabled = !now || now === item.content;
    };
    check();
    text.oninput = check;
    cancel.onclick = () => {
      box.replaceWith(line);
      line.querySelector(".edit").focus();
    };
    save.onclick = async () => {
      save.disabled = cancel.disabled = text.readOnly = true;
      listNotice.textContent = "";
      notice.textContent = "저장하는 중입니다.";
      let changed;
      try {
        changed = await changeMemory(memoryApi(memoryPath + "/" + item.memory_id, {
          method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({text:text.value}),
        }));
      } catch (error) {
        // 그사이 목록을 새로 읽었으면 새 목록이 결과를 보여 준다.
        if (!box.isConnected) return;
        if (error.status === 404) {
          await load();
          listNotice.textContent = "이미 고쳤거나 지웠거나 기간이 끝난 기억이라 저장하지 않았습니다.";
          listTitle.focus();
          return;
        }
        // 상태가 없으면 응답을 받지 못한 것이다. 서버에는 저장됐을 수 있다.
        notice.textContent = error.status ? error.message
          : "고쳤는지 확인하지 못했습니다. 잠시 뒤 '기억'을 다시 열어 확인해 주세요.";
        cancel.disabled = text.readOnly = false;
        check();
        text.focus();
        return;
      }
      if (!box.isConnected) return;
      const next = row(changed);
      box.replaceWith(next);
      listNotice.textContent = "기억을 고쳤습니다.";
      next.querySelector(".edit").focus();
    };
    return box;
  }

  function row(item) {
    const line = document.createElement("li");
    const info = append(line, "div", "");
    append(info, "p", item.text);
    // expires_at은 마지막 날의 다음 날 0시(서울)이다.
    const until = item.expires_at && new Date(new Date(item.expires_at) - 1)
      .toLocaleDateString("ko-KR", {dateStyle:"medium", timeZone:"Asia/Seoul"}) + "까지";
    const labels = [item.sensitive && "민감정보", until].filter(Boolean).join(" · ");
    if (labels) append(info, "small", labels);
    const actions = append(line, "span", "", "memory-actions");
    if (config?.memory_enabled) {
      const edit = append(actions, "button", "고치기", "outline edit");
      edit.setAttribute("aria-label", "고치기: " + item.text.slice(0, 80));
      edit.onclick = () => {
        const box = editor(item, line);
        line.replaceWith(box);
        box.querySelector("textarea").focus();
      };
    }
    const remove = append(actions, "button", "삭제", "outline remove");
    remove.setAttribute("aria-label", "삭제: " + item.text.slice(0, 80));
    remove.onclick = async () => {
      if (!confirm("이 기억을 지울까요? 되돌릴 수 없습니다. 대화에 남은 글은 함께 지우지 않습니다.\n\n바꿔 말하기 전의 말이 목록에 남아 있으면 이 기억을 지운 뒤 그 말이 다시 쓰일 수 있습니다. 필요 없으면 그 기억도 지워 주세요.")) return;
      remove.disabled = true;
      listNotice.textContent = "";
      try {
        await changeMemory(memoryApi(memoryPath + "/" + item.memory_id, {method:"DELETE"}));
      } catch (error) {
        // 그사이 목록을 새로 읽었으면 새 목록이 결과를 보여 준다.
        if (!line.isConnected) return;
        // 404는 이미 지웠거나 기간이 끝났다는 뜻이다.
        if (error.status !== 404) {
          listNotice.textContent = "지웠는지 확인하지 못했습니다. 다시 삭제하거나 잠시 뒤 '기억'을 다시 열어 확인해 주세요.";
          remove.disabled = false;
          return;
        }
      }
      if (!line.isConnected) return;
      const next = line.nextElementSibling ?? line.previousElementSibling;
      line.remove();
      count();
      listNotice.textContent = "기억을 지웠습니다.";
      (next?.querySelector("button:last-of-type") ?? listTitle).focus();
    };
    return line;
  }

  async function load() {
    const request = ++latest;
    retry.hidden = true;
    // 새 목록을 받을 때까지 철회로 지운 글을 남겨 두지 않는다.
    list.replaceChildren();
    listNotice.textContent = "";
    summary.textContent = "기억을 불러오는 중입니다.";
    let items;
    try {
      await memoryWork;
      ({items} = await memoryApi(memoryPath));
    } catch {
      if (request !== latest) return;
      summary.textContent = "기억을 불러오지 못했습니다.";
      retry.hidden = false;
      return;
    }
    // 철회하기 전에 요청한 목록이 늦게 와도 지운 민감정보를 다시 보여 주지 않는다.
    if (request !== latest) return;
    list.append(...items.map(row));
    count();
  }
  retry.onclick = load;
  loadConsent();
  load();
}
$("#memories").onclick = $("#consentPrompt").onclick = openMemories;

function openUsage(title, path) {
  const panel = openDialog(title);
  const root = append(panel, "div", "", "usage-report");
  const tabs = append(root, "div", "", "usage-period");
  const body = append(root, "div", "");
  body.setAttribute("aria-live", "polite");
  const number = n => n.toLocaleString("ko-KR");

  function details(parent, row) {
    const parts = [
      "입력 " + number(row.input_tokens), "출력 " + number(row.output_tokens),
      "모델 요청 " + number(row.requests) + "회", "재시도 " + number(row.retries) + "회",
    ];
    append(parent, "small", parts.join(" · "));
    if (row.cache_read_tokens || row.cache_write_tokens) append(parent, "small", cacheDetails(row));
    if (row.missing_usage_requests) {
      append(parent, "small", "토큰 미확인 " + row.missing_usage_requests + "건은 합계에서 제외했습니다.", "usage-warning");
    }
    if (row.unpriced_requests) {
      append(parent, "small", "비용 미확인 " + row.unpriced_requests + "건 · 계산 가능한 금액 " + usd(row.known_cost_usd), "usage-warning");
    }
  }

  function dailyBudget(parent, budget, label, {background = false, server} = {}) {
    if (!budget) return;
    const box = append(parent, "div", "", "daily-budget");
    append(box, "b", label + " · 오늘 예산 (한국 시간)");
    const amounts = ["한도 " + usd(budget.limit_usd), "사용 " + usd(budget.spent_usd)];
    if (budget.reserved_usd) amounts.push("예약 " + usd(budget.reserved_usd));
    amounts.push("잔액 " + usd(budget.remaining_usd));
    append(box, "small", amounts.join(" · "));
    if (background && server) {
      append(box, "small", "백그라운드 비용은 서버 전체 예산에 포함됩니다.");
      if (server.remaining_usd < budget.remaining_usd) {
        append(box, "small", "서버 잔액을 고려하면 지금 사용 가능한 금액은 최대 " + usd(server.remaining_usd) + "입니다.", "usage-warning");
      }
    }
    if (budget.reserved_usd && !server?.reserved_usd) {
      append(box, "small", "예약액에는 진행 중이거나 비용이 미확인된 호출이 포함됩니다.");
    }
    if (background && budget.limit_usd === 0) {
      append(box, "small", "한도가 0으로 설정되어 백그라운드 모델 호출이 꺼져 있습니다.", "usage-warning");
    } else if (budget.status === "warning") {
      append(box, "small", "오늘 예산을 80% 이상 사용했습니다.", "usage-warning");
    } else if (budget.status === "exhausted") {
      const calls = background ? "추가 백그라운드 모델 호출" : "추가 모델 호출";
      append(box, "small", "오늘 한도 도달 · " + calls + "이 차단됩니다.", "usage-warning");
    }
  }

  function line(parent, label, row, budget) {
    const item = append(parent, "div", "", "usage-item");
    const headline = append(item, "div", "");
    append(headline, "strong", label);
    append(headline, "strong", number(row.total_tokens) + " 토큰 · " + usd(row.estimated_cost_usd));
    details(item, row);
    dailyBudget(item, budget, "이 API 키");
  }

  async function load(button, days) {
    for (const choice of tabs.children) choice.setAttribute("aria-pressed", choice === button);
    const result = document.createElement("div");
    body.replaceChildren(result);
    result.textContent = "사용량을 불러오는 중입니다.";
    try {
      const data = await api(path + days);
      if (!result.isConnected) return;
      result.replaceChildren();
      dailyBudget(result, data.daily_budget, data.keys ? "서버 전체" : "내 API 키");
      if (config.developer_keys && data.keys) {
        dailyBudget(result, data.background_daily_budget, "백그라운드", {
          background: true, server: data.daily_budget,
        });
      }
      const dates = data.start_date === data.end_date ? data.start_date : data.start_date + " – " + data.end_date;
      append(result, "small", dates + " · 한국 시간");
      if (!data.persistent) append(result, "small", "서버를 시작한 이후의 사용량만 표시합니다.", "usage-warning");
      const total = data.total;
      const card = append(result, "div", "", "usage-summary");
      const values = append(card, "div", "");
      const costLabel = data.keys ? "개인 키 합산 예상 비용" : "예상 비용";
      for (const [label, value] of [
        [costLabel, usd(total.estimated_cost_usd)], ["확인된 토큰", number(total.total_tokens)],
      ]) {
        const metric = append(values, "div", "");
        append(metric, "small", label);
        append(metric, "strong", value);
      }
      details(card, total);
      if (!total.requests) append(result, "p", "이 기간에 기록된 모델 요청이 없습니다.");
      if (data.keys) {
        append(result, "h3", "키별 사용량");
        for (const key of data.keys) line(result, key.developer + " · " + key.id.slice(0, 8), key.usage, key.daily_budget);
        if (!data.keys.length) append(result, "p", "발급한 키가 없습니다.");
      }
      if (data.models.length) {
        append(result, "h3", "모델별 사용량");
        for (const model of data.models) line(result, model.model_id, model);
      }
      append(result, "small", "최근 30일간 개인 키로 시작한 Playground와 API 요청 중 선택한 기간의 합계입니다. 캐시 토큰은 입력에 포함되며, 예상 비용은 실제 청구액과 다를 수 있습니다.");
    } catch (err) {
      result.textContent = err.message;
    }
  }
  for (const [days, label] of [[1, "오늘"], [7, "최근 7일"], [30, "최근 30일"]]) {
    const button = append(tabs, "button", label);
    button.onclick = () => load(button, days);
  }
  tabs.lastElementChild.click();
}

const repository = "https://github.com/Hearts-Team/Iris-Server";
const stepStatusText = {
  started: "시작", completed: "완료", failed: "실패", cancelled: "취소", interrupted: "중간에 끊김",
  stopped: "중단", throttled: "요청 제한", queue_timeout: "대기 시간 초과", deferred: "보류",
  waiting: "기다림", approved: "승인", rejected: "거절", expired: "만료", answered: "답변 받음",
  suspended: "일시 중지", restored: "복원", resumed: "재개", reopened: "다시 열림",
  recovering: "복구 중", warning: "경고", exhausted: "한도 소진",
};
const errorCodeText = {
  TIMEOUT: "시간 초과", QUEUE_TIMEOUT: "대기 시간 초과", RETRY_EXHAUSTED: "재시도 한도 소진",
  MODEL_UNAVAILABLE: "모델 응답 실패", OPENAI_ACCESS: "OpenAI 인증·접근 오류",
  OPENAI_THROTTLED: "OpenAI 요청 제한", OPENAI_QUOTA: "OpenAI 결제 한도·크레딧 부족",
  BEDROCK_THROTTLED: "Bedrock 요청 제한", BUDGET_EXCEEDED: "예산 초과", STEP_STOP: "단계 중단",
  SAVE_FAILED: "저장 실패", CLEANUP_FAILED: "정리 실패", run: "실행 예산", daily: "서버 하루 예산",
  key_daily: "키 하루 예산", user_daily: "사용자 하루 예산", background: "백그라운드 하루 예산",
  policy_unavailable: "예산 설정 확인 실패", invalid_estimate: "예상 비용 오류",
  ledger_unavailable: "비용 기록 확인 실패", unknown_price_or_limit: "단가·한도 미확인",
  unknown: "원인 미확인", other: "그 밖의 오류",
};

function elapsed(ms) {
  if (ms == null) return "미확인";
  if (ms > 0 && ms < 1) return "1ms 미만";
  if (Math.round(ms) < 1000) return Math.round(ms) + "ms";
  const seconds = Math.round(ms / 100) / 10;
  if (seconds < 60) return seconds + "초";
  return (ms / 60000).toLocaleString("ko-KR", {maximumFractionDigits: 1}) + "분";
}

function percent(ratio) {
  if (ratio > 0 && ratio < 0.001) return "0.1% 미만";
  return Number((ratio * 100).toFixed(1)) + "%";
}

function times(value) {
  return value.toLocaleString("ko-KR") + "회";
}

function monthDay(date) {
  const [, month, day] = date.split("-").map(Number);
  return month + "월 " + day + "일";
}

function showRelease(parent, release) {
  const pull = /^pr-(\d+)$/.exec(release);
  const commit = /^sha-([0-9a-f]{12})$/.exec(release);
  if (!pull && !commit) return append(parent, "span", release ?? "미확인");
  const link = append(parent, "a", pull ? "#" + pull[1] : commit[1]);
  link.href = repository + (pull ? "/pull/" + pull[1] : "/commit/" + commit[1]);
  link.target = "_blank";
  link.rel = "noreferrer";
}

function showCauses(parent, {suspects, outside, alongside}) {
  if (alongside) append(parent, "small", "같은 배포에서 좋아진 점: " + alongside);
  if (!suspects.length) {
    if (outside) append(parent, "small", "이때 바뀐 배포가 없어요. 외부 서비스, 설정, 사용 방식을 먼저 보세요.");
    return;
  }
  const list = (line, items) => items.forEach(({release, previous}, index) => {
    if (index) line.append(", ");
    showRelease(line, release);
    if (!previous) return;
    line.append(" (직전 배포 ");
    showRelease(line, previous);
    line.append(" 다음)");
  });
  const line = append(parent, "small", "원인 후보 ");
  list(line, suspects.slice(0, 3));
  if (outside) line.append(" · 외부 서비스나 사용 방식 때문일 수도 있어요");
  if (suspects.length <= 3) return;
  // 실제 원인이 네 번째 뒤에 있는 일도 많아서 나머지도 펼쳐 볼 수 있게 한다.
  const more = append(parent, "details", "");
  append(more, "summary", "나머지 후보 " + (suspects.length - 3) + "개");
  list(append(more, "small", ""), suspects.slice(3));
}

function knownCost(usage) {
  if (!usage) return "해당 없음";
  if (usage.missing_cost && !usage.known_cost_usd) return "미확인";
  return usd(usage.known_cost_usd) + (usage.missing_cost ? " 이상" : "");
}

function bar(parent, ratio) {
  const track = append(parent, "div", "", "metrics-bar");
  track.setAttribute("aria-hidden", "true");
  append(track, "div", "").style.width = ratio * 100 + "%";
  return track;
}

function stepFacts(parent, step) {
  const table = append(parent, "table", "", "metrics-facts");
  const fact = (label, parts, className) => {
    const row = append(table, "tr", "");
    append(row, "th", label).scope = "row";
    append(row, "td", parts.join(" · "), className);
  };
  const named = (counts, texts, withCode) => Object.entries(counts).map(([key, count]) => {
    const text = Object.hasOwn(texts, key) ? texts[key] + (withCode ? " (" + key + ")" : "") : key;
    return text + " " + times(count);
  });
  const {usage, calls, failed} = step;
  if (calls == null) {
    append(parent, "small", "실패나 경고만 기록하는 단계라 전체 횟수와 시간은 알 수 없어요.");
    fact("실패", [times(failed)]);
  } else {
    fact("전체 시간", ["중앙값 " + elapsed(step.p50_ms), "p95 " + elapsed(step.p95_ms)]);
    fact("자체 시간", [
      "중앙값 " + elapsed(step.self_p50_ms), "p95 " + elapsed(step.self_p95_ms),
      "합계 " + elapsed(step.self_total_ms),
    ]);
    fact("호출", [
      times(calls), "실패 " + times(failed) + (calls ? " (" + percent(failed / calls) + ")" : ""),
      "취소 " + times(step.cancelled),
    ]);
  }
  const statuses = named(step.statuses, stepStatusText);
  if (statuses.length) fact("상태", statuses);
  const errors = named(step.errors, errorCodeText, true);
  if (errors.length) fact("오류 코드", errors);
  const outcomes = named(step.outcomes, toolOutcomeText);
  if (outcomes.length) fact("업무 결과", outcomes);
  if (usage) {
    const number = value => value == null ? "미확인" : Math.round(value).toLocaleString("ko-KR");
    const tokens = value => usage.missing_usage && !value ? "미확인" :
      number(value) + (usage.missing_usage ? " 이상" : "");
    fact("모델 전송", [
      times(usage.sent), "재시도 " + times(usage.retries), "보내기 전에 멈춤 " + times(usage.held),
    ]);
    const models = named(usage.models, {});
    if (models.length) fact("모델별 요청", models);
    fact("토큰", [
      "입력 " + tokens(usage.input_tokens), "출력 " + tokens(usage.output_tokens),
      "전송당 입력 중앙값 " + number(usage.input_p50),
    ]);
    fact("비용", [knownCost(usage)]);
    fact("대기 시간", [
      "합계 " + elapsed(usage.wait_ms), "모델 응답 시간 합계 " + elapsed(usage.sdk_ms),
    ]);
  }
  if (calls == null) return;
  const missing = [
    ["끝을 확인하지 못한 호출", step.unfinished], ["시간을 모르는 호출", step.untimed],
    ["토큰", usage?.missing_usage], ["비용", usage?.missing_cost],
  ].filter(([, count]) => count).map(([label, count]) => label + " " + times(count));
  fact("미확인", missing.length ? missing : ["없음"], missing.length ? "usage-warning" : "");
}

function stepDays(parent, days) {
  const table = append(parent, "table", "", "metrics-days");
  const head = append(append(table, "thead", ""), "tr", "");
  for (const label of ["날짜", "호출", "중앙값"]) append(head, "th", label).scope = "col";
  const rows = append(table, "tbody", "");
  const most = Math.max(...days.map(day => day.calls));
  const slowest = Math.max(...days.map(day => day.p50_ms ?? 0));
  for (const {day, calls, failed, p50_ms} of days) {
    const row = append(rows, "tr", "");
    append(row, "th", monthDay(day)).scope = "row";
    const count = append(row, "td", times(calls) + (failed ? " · 실패 " + times(failed) : ""));
    if (most) bar(count, calls / most);
    const time = append(row, "td", elapsed(p50_ms));
    if (p50_ms != null && slowest) bar(time, p50_ms / slowest);
  }
}

// 단계마다 한 번만 만들고 정렬할 때는 순서와 값만 바꾼다. 펼쳐 둔 상세가 닫히지 않게 한다.
function showSteps(parent, steps) {
  const sum = amount => steps.reduce((total, step) => total + (amount(step) ?? 0), 0);
  const cost = ({usage}) => usage?.missing_cost && !usage.known_cost_usd ? null : usage?.known_cost_usd;
  const failed = step => step.failed;
  const totalCost = sum(cost);
  const totalFailed = sum(failed);
  const views = [
    ["시간", "자체 시간의 합과, 모든 단계에서 차지하는 비중이에요.", step => step.self_total_ms,
      step => step.share,
      step => elapsed(step.self_total_ms) + (step.share == null ? "" : " · " + percent(step.share))],
    ["비용", "확인된 모델 비용의 합이에요. 막대는 모든 단계의 비용에서 차지하는 비중이에요.", cost,
      step => cost(step) != null && totalCost ? cost(step) / totalCost : null, step => knownCost(step.usage)],
    ["실패", "실패한 횟수예요. 막대는 모든 단계의 실패에서 차지하는 비중이에요.", failed,
      step => totalFailed ? step.failed / totalFailed : null,
      step => step.calls == null ? "실패 " + times(step.failed) :
        times(step.calls) + " 중 " + times(step.failed)],
  ];
  const head = append(parent, "div", "", "metrics-head");
  append(head, "h3", "단계별 상태");
  const tabs = append(head, "div", "", "usage-period");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "정렬 기준");
  const note = append(parent, "small", "");
  const list = append(parent, "div", "", "metrics-steps");
  const rows = new Map(steps.map(step => {
    const row = append(list, "details", "");
    const summary = append(row, "summary", "");
    const name = append(summary, "span", "", "metrics-name");
    append(name, "strong", step.label);
    append(name, "small", step.area);
    const value = append(summary, "span", "", "metrics-value");
    icon(summary, "down");
    const detail = append(row, "div", "", "metrics-detail");
    stepFacts(detail, step);
    if (step.calls != null && step.daily.length > 1) stepDays(detail, step.daily);
    return [step.step, {step, row, summary, value}];
  }));

  function sort(button, [, text, amount, share, format]) {
    for (const choice of tabs.children) choice.setAttribute("aria-pressed", choice === button);
    note.textContent = text;
    const order = [...rows.values()].sort((a, b) => (amount(b.step) ?? -1) - (amount(a.step) ?? -1));
    for (const {step, summary, value} of order) {
      value.textContent = format(step);
      summary.querySelector(".metrics-bar")?.remove();
      const ratio = share(step);
      if (ratio != null) bar(summary, ratio);
    }
    list.append(...order.map(({row}) => row));
  }
  for (const view of views) {
    const button = append(tabs, "button", view[0]);
    button.onclick = () => sort(button, view);
  }
  tabs.firstElementChild.click();
  return rows;
}

function openMetrics() {
  const root = append(openDialog("기능별 병목"), "div", "", "usage-report metrics-report");
  const tabs = append(root, "div", "", "usage-period");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "기간");
  const status = append(root, "div", "", "metrics-status");
  status.setAttribute("role", "status");
  const body = append(root, "div", "");

  function heading(parent, {step, label, area}, rows) {
    const line = append(parent, "div", "", "metrics-heading");
    const name = append(line, "span", "", "metrics-name");
    append(name, "strong", label);
    append(name, "small", area);
    const target = rows.get(step);
    if (!target) return name;
    const button = append(line, "button", "근거 보기");
    button.setAttribute("aria-label", label + " 근거 보기");
    button.onclick = () => {
      target.row.open = true;
      target.summary.focus({preventScroll: true});
      target.row.scrollIntoView();
    };
    return name;
  }

  function showPriorities(parent, items, rows) {
    append(parent, "h3", "먼저 볼 것");
    if (!items.length) {
      append(parent, "small", "지금 먼저 고칠 곳은 찾지 못했어요. 기록이 적으면 문제가 있어도 나타나지 않을 수 있어요.");
      return;
    }
    const list = append(parent, "ol", "", "metrics-priorities");
    for (const item of items) {
      const row = append(append(list, "li", ""), "div", "");
      heading(row, item, rows);
      append(row, "div", item.text);
      showCauses(row, {...item, suspects: item.suspects.map(release => ({release}))});
    }
  }

  function showChanges(parent, changes, rows) {
    append(parent, "h3", "달라진 점");
    if (!changes.length) return append(parent, "small", "이 기간에는 뚜렷한 변화가 없어요.");
    const list = append(parent, "ul", "", "metrics-changes");
    for (const change of changes) {
      const row = append(list, "li", "");
      const name = heading(row, change, rows);
      const tag = document.createElement("span");
      tag.className = "metrics-tag " + (change.worse ? "worse" : "better");
      tag.textContent = change.worse ? "나빠짐" : "좋아짐";
      name.prepend(tag);
      append(row, "div", change.text);
      const count = value => value.toLocaleString("ko-KR") + "건";
      append(row, "small", monthDay(change.since) + "부터 · 앞 " + count(change.before_count) + "과 뒤 " +
        count(change.after_count) + " 비교" + (change.ongoing ? "" : " · 지난 변화"));
      showCauses(row, change);
    }
  }

  async function load(button, days) {
    for (const choice of tabs.children) choice.setAttribute("aria-pressed", choice === button);
    const result = document.createElement("div");
    body.replaceChildren(result);
    status.textContent = "기능별 수치를 불러오는 중이에요.";
    let data;
    try {
      data = await api("/runs/metrics?days=" + days);
    } catch (err) {
      if (result.isConnected) status.textContent = err.message;
      return;
    }
    if (!result.isConnected) return;
    const {start_date: from, end_date: to, first_date: first} = data;
    status.textContent = "";
    const line = append(status, "small", (from === to ? "" : monthDay(from) + " – ") + monthDay(to) + " · 지금 켜진 배포 ");
    showRelease(line, data.release);
    if (first > from) append(status, "small", monthDay(first) + "부터 모은 기록이에요.");
    if (!data.persistent) append(status, "small", "기록이 저장되지 않고 있어서 서버를 다시 시작하면 사라져요.", "usage-warning");
    if (!data.steps.length) {
      append(result, "p", "이 기간에는 모은 기록이 없어요. Mock이 아닌 모델로 메시지를 한 번 보내 보면 여기에 나타나요.");
      return;
    }
    const top = append(result, "section", "");
    const middle = append(result, "section", "");
    const rows = showSteps(append(result, "section", ""), data.steps);
    showPriorities(top, data.priorities, rows);
    showChanges(middle, data.changes, rows);
    const help = append(result, "small", "자체 시간은 하위 호출을 뺀 시간이고, 사람을 기다린 시간은 넣지 않아요. Mock 실행은 뺀 수치예요. ", "metrics-help");
    const link = append(help, "a", "사용법 문서");
    link.href = repository + "/blob/dev/docs/team-metrics.md";
    link.target = "_blank";
    link.rel = "noreferrer";
  }
  for (const [days, label] of [[1, "오늘"], [7, "최근 7일"], [30, "최근 30일"]]) {
    const button = append(tabs, "button", label);
    button.onclick = () => load(button, days);
  }
  tabs.children[1].click();
}

function showMailJudgment(item, judgment) {
  const states = {running:"판단 중", notify:"알림 필요", quiet:"알리지 않음", question:"추가 질문", failed:"판단 실패"};
  append(item, "p", [states[judgment.status], judgment.message].filter(Boolean).join(" · "));
  const details = append(item, "details", "");
  append(details, "summary", `판단 과정 (${judgment.steps.length}단계)`);
  const list = append(details, "ol", "");
  for (const step of judgment.steps) {
    const row = append(list, "li", "");
    row.style.whiteSpace = "pre-wrap";
    switch (step.stage) {
      case "model_input":
        append(row, "strong", `모델 입력 (전체 ${step.total}건 중 새 메시지)`);
        for (const message of step.added) append(row, "p", `${message.type}: ${message.text}`);
        break;
      case "model_choice":
        append(row, "strong", "모델 선택");
        for (const call of step.calls) append(row, "p", `${call.tool} ${JSON.stringify(call.args)}`);
        if (step.text) append(row, "p", step.text);
        break;
      case "model_error":
        append(row, "strong", `모델 오류: ${step.kind}`);
        break;
      case "tool":
        append(row, "strong", `${step.name} · ${step.event}`);
        if (step.outcome) append(row, "p", `${step.outcome} · ${step.ms}ms`);
        break;
      case "result":
        append(row, "strong", `결과: ${step.message}`);
        for (const option of step.question?.options ?? []) append(row, "p", option.label);
        append(row, "small", `실행 ID: ${step.run_id}`);
        break;
    }
  }
}

function openGmail() {
  const root = append(openDialog("Gmail 새 메일"), "div", "", "usage-report");
  const refresh = append(root, "button", "새로 고침", "outline");
  const body = append(root, "div", "");
  body.setAttribute("aria-live", "polite");
  const states = {
    unavailable: "이 서버에서는 새 메일 확인을 아직 켜지 않았습니다.",
    not_connected: "연결한 Gmail이 없습니다. 앱에서 Gmail을 연결해 주세요.",
    waiting: "Gmail은 연결했지만 새 메일 신호를 아직 신청하지 못했습니다. 자동으로 다시 시도합니다.",
    watching: "새 메일을 기다리는 중입니다.",
  };
  refresh.onclick = async () => {
    refresh.disabled = true;
    try {
      const data = await api("/runs/gmail");
      body.replaceChildren();
      append(body, "p", states[data.status]);
      for (const mail of data.mails) {
        const item = append(body, "div", "", "usage-item");
        append(item, "strong", mail.subject || "(제목 없음)");
        append(item, "small", mail.sender);
        append(item, "small", new Date(mail.received_at).toLocaleString("ko-KR", {dateStyle:"medium", timeStyle:"medium"}) + " 도착");
        if (mail.judgment) showMailJudgment(item, mail.judgment);
      }
      append(body, "small", "최근 20건과 시험 메일의 판단 과정(조회한 본문·일정 포함)은 서버 메모리에만 둡니다. 연결을 끊거나 다시 연결하면 지워지고 서버를 다시 시작해도 비워집니다.");
    } catch (err) {
      body.textContent = err.message;
    } finally {
      refresh.disabled = false;
    }
  };
  refresh.click();
}

// 창을 다시 열면 앞서 보낸 변경이 끝난 뒤에 서버의 선택을 읽는다.
let recordUpdate = Promise.resolve();

function openRecordConsent() {
  const path = "/runs/record-consent";
  const root = $("#recordConsent").content.firstElementChild.cloneNode(true);
  openDialog("개선용 사용 기록").append(root);
  const status = root.querySelector("[role=status]");
  const actions = root.querySelector(".consent-actions");
  const button = (text, click) => { append(actions, "button", text, "outline").onclick = click; };

  async function load(agreed) {
    const changing = agreed !== undefined;
    actions.replaceChildren();
    status.textContent = changing ? "선택을 저장하고 있습니다." : "현재 동의 상태를 확인하고 있습니다.";
    try {
      let choice;
      if (changing) {
        const saving = api(path, {
          method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({agreed}),
          signal:AbortSignal.timeout(90000),
        });
        recordUpdate = saving.then(() => {}, () => {});
        choice = await saving;
      } else {
        await recordUpdate;
        if (!root.isConnected) return;
        choice = await api(path, {cache:"no-store", signal:AbortSignal.timeout(20000)});
      }
      if (!root.isConnected) return;
      if (typeof choice?.agreed !== "boolean" || (changing && choice.agreed !== agreed)) {
        throw new Error();
      }
      if (choice.agreed) {
        status.textContent = "동의함 · 다음 웹 실행부터 기록합니다.";
        button("동의 철회", () => {
          if (confirm("동의를 철회할까요? 이 웹 계정의 기존 개선용 사용 기록도 즉시 삭제하며 되돌릴 수 없습니다.")) load(false);
        });
      } else {
        status.textContent = changing ? "동의를 철회하고 기존 웹 개선용 기록을 삭제했습니다."
          : choice.decided_at ? "동의하지 않음 · 기록하지 않습니다." : "미선택 · 기록하지 않습니다.";
        // 다른 탭에서 이미 동의했을 수 있다. 단순히 닫을 때 삭제 요청을 보내지 않는다.
        button("선택하지 않고 닫기", () => $("dialog").close());
        button("동의하기", () => load(true));
      }
    } catch (error) {
      if (!root.isConnected) return;
      status.textContent = error.status === 404 ? "이 서버에서는 개선용 사용 기록을 지원하지 않습니다."
        : changing ? "저장 결과를 확인하지 못했습니다. 잠시 뒤 현재 상태를 다시 조회해 주세요."
        : "동의 상태를 불러오지 못했습니다. 잠시 뒤 다시 조회해 주세요.";
      button("다시 조회", () => load());
    }
    if (changing) status.focus();
  }
  load();
}

$("#settings").onclick = () => {
  const panel = openDialog("실행 설정");
  if (!config) return append(panel, "p", "설정을 불러올 수 없습니다. 서버 연결을 확인하세요.");
  const usageButton = (title, path) => {
    append(panel, "button", title + " →", "outline keys-link").onclick = () => openUsage(title, path);
  };
  if (config.web_session) {
    if (!base) append(panel, "button", "개선용 사용 기록 →", "outline keys-link").onclick = openRecordConsent;
    usageButton("내 API 키 사용량", "/runs/usage?days=");
    if (config.team_usage) usageButton("팀 API 키 사용량", "/runs/usage/team?days=");
    append(panel, "button", "Gmail 새 메일 →", "outline keys-link").onclick = openGmail;
  } else if (config.developer_keys) {
    append(panel, "button", "Iris 대시보드 →", "outline keys-link").onclick = () =>
      location.assign("https://admin.heyiris.xyz/");
    usageButton("팀 API 키 사용량", "/developer/keys?usage_days=");
    append(panel, "button", "팀 API 키 관리 →", "outline keys-link").onclick = openKeys;
  }
  append(panel, "button", "기능별 병목 →", "outline keys-link").onclick = openMetrics;
  const section = (name, content) => {
    append(panel, "h3", name);
    append(panel, "p", content);
  };
  section("선택한 모델", mode.value === "mock" ? "Mock · 오프라인 가상 일정" :
    selectedModel() || modelHint());
  if (toolsLoop.checked) {
    section("7c · 실제 조회", toolsScope() || toolsUnavailable());
    section("조회 범위와 비용", toolsUnavailable() || modelHint());
    return;
  }
  section("시스템 프롬프트", config.system_prompt);
  section("조회 도구", config.tools.map(t => t.name + " · " + t.description).join("\n"));
  if (config.browser) section("웹 탐색 1회 한도", "행동 " + config.browser.max_steps + "단계 · 내부 모델 " + config.browser.max_model_calls + "회 · " + config.browser.timeout + "초");
  section("요청별 호출 한도", "모델 " + config.max_model_calls + "회 · 도구 " + config.max_tool_calls + "회");
  section("대화 범위", config.memory_enabled
    ? "앞의 답에 30분 안에 이어 말할 수 있습니다. 새 대화를 시작해도 기억한 내용은 씁니다."
    : "앞의 답에 30분 안에 이어 말할 수 있습니다. 새 대화를 시작하면 앞의 답을 넘기지 않습니다.");
};
// 화면 밖에서 서버 설정을 바꾼 경우 안내를 다시 맞춘다.
addEventListener("iris:config", async () => {
  try {
    config = await api("/config");
    showLoop();
    showHint();
    updateControls();
  } catch (err) {
    showHint(err.message);
  }
});
$("#openaiKey").onclick = () => {
  const root = append(openDialog("OpenAI API 키"), "div", "", "keys");
  append(root, "p", "키는 켜져 있는 이 로컬 서버의 메모리에만 두고, 서버를 끄면 사라집니다. 파일, DB, 브라우저에는 저장하지 않습니다. OpenAI로 보내면 이 키의 계정에 요금이 청구됩니다.");
  const entry = append(root, "form", "");
  const key = append(entry, "input", "");
  key.type = "password";
  key.setAttribute("aria-label", "OpenAI API 키");
  key.placeholder = "sk-…";
  key.autocomplete = "off";
  key.required = true;
  const save = append(entry, "button", "저장", "outline");
  const error = append(root, "div", "", "keys-error");
  error.setAttribute("role", "alert");
  const remove = append(root, "button", "서버에서 키 지우기", "outline");
  remove.hidden = !config.openai_model;

  async function change(options) {
    save.disabled = remove.disabled = true;
    error.textContent = "";
    try {
      await api("/openai-key", options);
      config = await api("/config");
      showLoop();
      showHint();
      updateControls();
      if (root.isConnected) $("dialog").close();
    } catch (err) {
      error.textContent = err.message;
      save.disabled = remove.disabled = false;
    }
  }
  entry.onsubmit = event => {
    event.preventDefault();
    if (save.disabled) return;
    change({
      method:"PUT", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({key:key.value}),
    });
  };
  remove.onclick = () => change({method:"DELETE"});
  key.focus();
};
function openKeys() {
  const panel = openDialog("팀 API 키");
  const root = append(panel, "div", "", "keys");
  append(root, "p", "개발자별로 30일간 유효한 키를 최대 5개 발급할 수 있습니다. 같은 이름으로 발급한 키는 실행 기록을 공유합니다.");
  const create = append(root, "form", "");
  const label = append(create, "input", "");
  label.setAttribute("aria-label", "개발자 이름");
  label.placeholder = "개발자 이름 또는 고유 ID";
  label.maxLength = 40;
  label.required = true;
  label.autocomplete = "off";
  const issue = append(create, "button", "키 발급", "outline");
  const error = append(root, "div", "", "keys-error");
  error.setAttribute("role", "alert");
  const secret = append(root, "div", "", "keys-secret");
  const list = append(root, "div", "목록을 불러오는 중…");
  const date = value => new Date(value).toLocaleString("ko-KR", {dateStyle:"medium", timeStyle:"short"});

  async function refresh() {
    const rows = await api("/developer/keys");
    list.replaceChildren();
    if (!rows.length) append(list, "p", "발급한 키가 없습니다.");
    for (const key of rows) {
      const row = append(list, "div", "", "keys-row");
      const info = append(row, "div", "");
      append(info, "strong", key.developer);
      append(info, "small", key.id.slice(0, 8) + " · " + date(key.created_at) + " 발급");
      if (key.revoked_at) {
        append(info, "small", date(key.revoked_at) + " 폐기");
      } else {
        const expired = Date.parse(key.expires_at) <= Date.now();
        append(info, "small", date(key.expires_at) + (expired ? " 만료됨" : " 만료 예정"));
        if (!expired) {
          const revoke = append(row, "button", "폐기", "outline");
          revoke.onclick = async () => {
            if (!confirm(key.developer + " (" + key.id.slice(0, 8) + ") 키를 폐기할까요? 이 키로 새 요청을 보낼 수 없게 됩니다.")) return;
            revoke.disabled = true;
            error.textContent = "";
            try {
              await api("/developer/keys/" + key.id, {method:"DELETE"});
              if (secret.dataset.id === key.id) {
                secret.replaceChildren();
                issue.disabled = false;
              }
              await refresh();
            } catch (err) {
              error.textContent = err.message;
              revoke.disabled = false;
            }
          };
        }
      }
      append(info, "small", key.last_used_at ? "마지막 사용 " + date(key.last_used_at) : "사용 기록 없음");
    }
  }

  create.onsubmit = async event => {
    event.preventDefault();
    if (issue.disabled) return;
    if (!/^[가-힣A-Za-z0-9_-]{1,40}$/.test(label.value.trim())) {
      error.textContent = "개발자 이름은 한글, 영문, 숫자, 밑줄, 하이픈으로 입력하세요.";
      label.focus();
      return;
    }
    issue.disabled = true;
    error.textContent = "";
    try {
      const key = await api("/developer/keys", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({developer:label.value.trim()}),
      });
      if (!root.isConnected) return;
      label.value = "";
      secret.dataset.id = key.id;
      secret.replaceChildren();
      append(secret, "strong", "지금만 확인할 수 있습니다. 안전한 곳에 저장하세요.");
      const value = append(secret, "code", key.api_key);
      const copy = append(secret, "button", "키 복사", "outline");
      copy.onclick = async () => {
        try {
          await navigator.clipboard.writeText(value.textContent);
          copy.textContent = "복사 완료";
        } catch {
          error.textContent = "키를 직접 선택해서 복사하세요.";
        }
      };
      append(secret, "button", "저장했어요", "outline").onclick = () => {
        secret.replaceChildren();
        issue.disabled = false;
      };
      await refresh();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      issue.disabled = !!secret.childElementCount;
    }
  };
  issue.disabled = true;
  refresh().then(() => { issue.disabled = false; }).catch(err => { list.textContent = err.message; });
}

$("#json").onclick = () => {
  const panel = openDialog("실행 기록 JSON");
  append(panel, "pre", JSON.stringify({events:current.events, lookups:current.result?.lookups}, null, 2));
};
$("dialog").onclose = () => $("#detail").replaceChildren();
$("#close").onclick = () => $("dialog").close();
function toggleTrace(open) {
  $("aside").classList.toggle("open", open);
  $("#chat").inert = open;
  $(open ? "#closeTrace" : "#openTrace").focus();
}
$("#openTrace").onclick = () => toggleTrace(true);
$("#closeTrace").onclick = () => toggleTrace(false);
matchMedia("(max-width:850px)").onchange = () => toggleTrace(false);
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && $("aside").classList.contains("open") && !$("dialog").open) toggleTrace(false);
});

async function restoreRun(id) {
  let state;
  try {
    state = await api("/runs/" + encodeURIComponent(id));
  } catch (err) {
    if ([403, 404, 422].includes(err.status)) {
      forgetRun(id);
      return "이전 실행 기록이 만료되었거나 조회할 수 없습니다.";
    }
    return "이전 실행을 확인하지 못했습니다. 새로고침하면 다시 조회합니다.";
  }
  if (busy || phoneActive) return;
  mode.value = state.mode;
  llmGateway.value = state.llm_gateway ?? "";
  browserRoute.value = state.browser_route ?? "";
  phoneRoute.value = state.phone_route ?? "";
  (state.runtime === "7a" ? queueRuntime : defaultRuntime).checked = true;
  const loop = state.agent_loop === "7c-tools" ? toolsLoop : state.agent_loop === "7c" ? readLoop : defaultLoop;
  loop.checked = true;
  // 새로고침 전에 끝난 실행은 기존처럼 구독하지 않고 결과와 진행 중인 통화를 바로 복구한다.
  if (activeStatuses.includes(state.status) && storedId(savedRun) === id) {
    const transport = storedId(savedTransport);
    if (transport === "7b") wsTransport.checked = true;
    if (transport === "7b-commands") commandTransport.checked = true;
    if (transport === "7b-details") detailTransport.checked = true;
  }
  showLoop();
  attachRun(beginRun(), state);
}

let restoreHint;
if (previousRun) {
  $("#chat").inert = true;
  $("#connection").textContent = "이전 실행 확인 중";
}
try {
  config = await api("/config");
  mode.value = config.default_mode;
  $("#phone").hidden = !config.phone_enabled;
  if (previousRun) restoreHint = await restoreRun(previousRun);
  const saved = !busy && storedId(savedCall);
  const simulated = !!saved && saved.startsWith("mock:");
  const kat = !!saved && saved.startsWith("kat:");
  const route = simulated ? "14-8-2" : kat ? katRoute : "";
  const previousCall = simulated ? saved.slice(5) : kat ? saved.slice(4) : saved;
  if (previousCall && (route || config.phone_enabled) && !current?.calls.has(previousCall)) {
    if (route) {
      queueRuntime.checked = defaultLoop.checked = true;
      phoneRoute.value = route;
    }
    try {
      const path = phonePath(route);
      showPhone(await api(path + "/" + encodeURIComponent(previousCall)), null, route);
    } catch (err) {
      if (kat) {
        const card = append($("#history"), "article", "원 통화 상태 확인 중", "phone-card");
        followCall(null, previousCall, card, route);
      } else if (!route || err.status === 404) sessionStorage.removeItem(savedCall);
      restoreHint = simulated ? "이전 모의 통화를 확인하지 못했습니다. 실제 발신은 없습니다." : "이전 전화 상태는 KAT 콘솔에서 확인하세요.";
    }
  }
  $("#logout").hidden = !config.web_session;
  $("#connection").textContent = config.shared ? "공용 개발 서버 연결됨" : "로컬 서버 연결됨";
  $("#connection").classList.add("ready");
} catch {
  $("#connection").textContent = "연결 실패";
  $("#connection").classList.add("failed");
} finally {
  if (previousRun) $("#chat").inert = false;
}
showHint(restoreHint);
updateControls();
// 확인하지 못하면 권하지 않는다. 고르기 전에는 서버가 민감정보를 저장하지 않는다.
if (config?.memory_enabled) readConsent().catch(() => {});

$("#logout").onclick = async () => {
  try {
    await api("/logout", {method:"POST"});
    forgetRun(current?.id ?? previousRun);
    current?.stream?.close();
    location.replace("/");
  } catch {
    showHint("로그아웃하지 못했습니다. 연결을 확인하고 다시 시도하세요.");
  }
};
window.addEventListener("pagehide", () => {
  if (busy && current?.webSocket) current.stream?.close();
});
window.addEventListener("pageshow", event => {
  if (event.persisted && (config?.web_session || (busy && current?.webSocket))) location.reload();
});
