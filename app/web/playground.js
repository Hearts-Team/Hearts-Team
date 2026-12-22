const $ = selector => document.querySelector(selector);
const form = $("form");
const input = $("#question");
const mode = $("#mode");
const send = $("#send");
const hint = $("#hint");
const defaultHint = hint.textContent;
const statusText = {
  idle: "대기 중", running: "실행 중", completed: "완료", failed: "실패", cancelled: "중지됨",
};
const taskText = {
  started: "실행 시작", completed: "실행 완료", cancelled: "실행 중지", failed: "실행 실패",
};
let config;
let current;
let busy = false;

function append(parent, tag, text, className = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = className;
  parent.append(el);
  return el;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "요청을 확인해 주세요.");
  }
  return data;
}

function showHint(error = "") {
  hint.className = error ? "error" : "";
  hint.textContent = error || (mode.value === "mock" ? defaultHint : bedrockHint());
}

function updateControls() {
  mode.disabled = busy;
  $("#reset").disabled = busy;
  input.disabled = busy;
  send.classList.toggle("stop", busy);
  send.setAttribute("aria-label", busy ? "실행 중지" : "전송");
  send.disabled = busy ? !current?.path : !input.value.trim();
  $("#modeNote").textContent = mode.value === "mock" ? "오프라인" : config?.bedrock_model || "설정 필요";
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
  $("#json").disabled = true;
  for (const cell of document.querySelectorAll("dd")) cell.textContent = "—";
  setStatus("idle");
}

function duration(ms) {
  if (ms == null) return "—";
  if (ms > 0 && ms < 1) return "<1 ms";
  return ms < 1000 ? Math.round(ms) + " ms" : (ms / 1000).toFixed(2) + " s";
}

function summarize(event) {
  if (!event) return;
  const count = (n, max) => max == null ? String(n) : n + " / " + max;
  $("#models").textContent = count(event.model_calls, config?.max_model_calls);
  $("#tools").textContent = count(event.tool_calls, config?.max_tool_calls);
  $("#duration").textContent = duration(event.duration_ms);
  const {input_tokens: inCount, output_tokens: outCount} = event;
  $("#usage").hidden = false;
  if (inCount != null && outCount != null) {
    $("#tokens").textContent = (inCount + outCount).toLocaleString();
    $("#usage").textContent = "입력 " + inCount + " · 출력 " + outCount + " 토큰";
  } else {
    $("#usage").textContent = current.mode === "mock"
      ? "Mock은 토큰을 사용하지 않습니다." : "토큰 사용량을 확인할 수 없습니다.";
  }
}

// 병렬 도구의 종료 순서가 달라져도 시작한 행을 갱신한다.
function record(run, event) {
  if (event.sequence <= run.events.length) return;
  run.events.push(event);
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
  append(row, "b", pending ? "…" : phase === "failed" ? "×" : phase === "cancelled" ? "■" : "✓");
  const label = (kind === "model" ? "모델 호출" : event.tool_name) + " #" + event.call_index;
  append(row, "span", task ? taskText[phase] : label);
  append(row, "time", event.duration_ms == null ? "" : duration(event.duration_ms));
  $("#trace").scrollTop = $("#trace").scrollHeight;
}

function autoScroll() {
  $("#messages").scrollTop = $("#messages").scrollHeight;
}

function finish(run, result) {
  if (current !== run || !busy) return;
  run.stream?.close();
  run.result = result;
  busy = false;
  run.answer.textContent = result.message;
  run.answer.classList.add(result.status);
  setStatus(result.status);
  summarize(result.summary);
  if (result.lookups?.length) {
    $("#lookups").hidden = false;
    $("#lookups pre").textContent = JSON.stringify(result.lookups, null, 2);
  }
  $("#json").disabled = !run.path;
  updateControls();
  showHint();
  autoScroll();
  input.focus({preventScroll: true});
}

function subscribe(run) {
  const stream = new EventSource(run.path + "/events");
  run.stream = stream;
  stream.onmessage = event => record(run, JSON.parse(event.data));
  stream.addEventListener("result", event => finish(run, JSON.parse(event.data)));
  stream.onopen = () => showHint();
  stream.onerror = async () => {
    if (current !== run || !busy) return;
    // EventSource의 자동 재접속은 Last-Event-ID를 보낸다. POST는 반복하지 않는다.
    showHint("연결이 끊겼습니다. 실행 상태를 확인 중입니다.");
    try {
      const state = await api(run.path);
      if (state.status !== "running") return finish(run, state);
    } catch {
      // 일시적인 네트워크 단절은 자동 재접속으로 복구한다.
    }
    if (stream.readyState === EventSource.CLOSED || ++run.retries > 3) {
      finish(run, {status:"failed", message:"연결이 끊겨 결과를 확인할 수 없습니다. 서버에서 실행이 계속될 수 있습니다."});
    }
  };
}

function bedrockHint() {
  if (!config) return "서버 설정을 불러올 수 없습니다. 연결을 확인하고 새로고침하세요.";
  if (config.bedrock_model) return "질문과 가상 일정이 AWS로 전송되며 추론 요금이 발생합니다.";
  return config?.shared ? "공용 서버에 Bedrock 설정이 필요합니다. 서버 담당자에게 문의하세요."
    : ".env에서 BEDROCK_PROJECT_ID와 모델 설정을 확인하고 서버를 다시 시작하세요.";
}

async function start(message) {
  if (!message || busy) return;
  if (mode.value === "bedrock" && !config?.bedrock_model) {
    showHint(bedrockHint());
    return;
  }
  busy = true;
  clearTrace();
  setStatus("running");
  showHint();
  $("#welcome").hidden = true;
  $("#idle").hidden = true;
  append($("#history"), "div", message, "question");
  const answer = append($("#history"), "div", "실행 중…", "answer");
  const run = {answer, mode:mode.value, rows:new Map(), events:[], retries:0};
  current = run;
  input.value = "";
  input.style.height = "";
  updateControls();
  autoScroll();
  try {
    const data = await api("/runs", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({message, mode:run.mode}),
    });
    run.path = "/runs/" + data.run_id;
    updateControls();
    subscribe(run);
  } catch (err) {
    finish(run, {status:"failed", message:err.message});
  }
}

form.onsubmit = async event => {
  event.preventDefault();
  if (!busy) return start(input.value.trim());
  const run = current;
  if (!run.path || send.disabled) return;
  send.disabled = true;
  try {
    const result = await api(run.path + "/cancel", {method:"POST"});
    // SSE로 마지막 취소 이벤트까지 받은 다음 화면을 마무리한다.
    if (run.stream.readyState !== EventSource.OPEN) finish(run, result);
  } catch {
    if (busy && run === current) {
      showHint("중지하지 못했습니다. 다시 시도하세요.");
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
mode.onchange = () => { showHint(); updateControls(); };
$("#reset").onclick = () => {
  current = null;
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
$("#settings").onclick = () => {
  const panel = openDialog("실행 설정");
  if (!config) return append(panel, "p", "설정을 불러올 수 없습니다. 서버 연결을 확인하세요.");
  const section = (name, content) => {
    append(panel, "h3", name);
    append(panel, "p", content);
  };
  section("선택한 모델", mode.value === "mock" ? "Mock · 오프라인 가상 일정" :
    config.bedrock_model || bedrockHint());
  section("시스템 프롬프트", config.system_prompt);
  section("조회 도구", config.tools.map(t => t.name + " · " + t.description).join("\n"));
  section("요청별 호출 한도", "모델 " + config.max_model_calls + "회 · 도구 " + config.max_tool_calls + "회");
  section("대화 범위", "각 질문은 독립적으로 실행됩니다. 새 대화는 화면의 기록을 비웁니다.");
};
$("#json").onclick = () => {
  const panel = openDialog("실행 기록 JSON");
  append(panel, "pre", JSON.stringify({events:current.events, lookups:current.result?.lookups}, null, 2));
};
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
try {
  config = await api("/config");
  $("#connection").textContent = config.shared ? "공용 개발 서버 연결됨" : "로컬 서버 연결됨";
  $("#connection").classList.add("ready");
} catch {
  $("#connection").textContent = "연결 실패";
  $("#connection").classList.add("failed");
}
showHint();
updateControls();
