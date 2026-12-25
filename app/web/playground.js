const $ = selector => document.querySelector(selector);
const form = $("form");
const base = location.pathname === "/admin/" ? "/admin" : "";
const input = $("#question");
const mode = $("#mode");
const send = $("#send");
const hint = $("#hint");
const defaultHint = hint.textContent;
const statusText = {
  waiting_approval: "승인 대기",
  idle: "대기 중", running: "실행 중", completed: "완료", failed: "실패", cancelled: "중지됨",
};
const taskText = {
  started: "실행 시작", completed: "실행 완료", cancelled: "실행 중지", failed: "실행 실패",
};
const toolOutcomeText = {
  succeeded: "성공", partial: "부분 성공", failed: "실패", unknown: "미확인",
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
  if (!error && phoneActive) {
    hint.className = "";
    hint.textContent = "화면을 닫아도 이미 연결된 통화는 계속됩니다.";
    return;
  }
  hint.className = error ? "error" : "";
  hint.textContent = error || (mode.value === "mock" ? defaultHint : modelHint());
}

function updateControls() {
  mode.disabled = busy;
  $("#reset").disabled = busy || phoneActive;
  $("#phone").disabled = busy || phoneActive;
  input.disabled = busy || phoneActive;
  send.classList.toggle("stop", busy);
  send.setAttribute("aria-label", busy ? "실행 중지" : "전송");
  send.disabled = busy ? !current?.path : phoneActive || !input.value.trim();
  $("#modeNote").textContent = mode.value === "mock" ? "오프라인" : selectedModel() || "설정 필요";
  $("#openaiKey").hidden = !config || config.shared || mode.value !== "openai";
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

function showBedrockUsage(usage) {
  const usd = value => value == null ? "확인 불가" :
    "$" + value.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 9});
  $("#modelLabel").textContent = "모델 요청";
  $("#models").textContent = usage.total_requests.toLocaleString();
  $("#requestCounts").textContent =
    `Agent ${usage.agent_calls}회 · 브라우저 ${usage.browser_calls}회 · 재시도 ${usage.retries}회`;
  $("#estimatedCost").textContent = usd(usage.estimated_cost_usd);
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
  }
  $("#bedrockUsage").hidden = false;
}

function summarize(event) {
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
  $("#duration").textContent = duration(event.duration_ms);
  const {input_tokens: inCount, output_tokens: outCount} = event.bedrock ?? event;
  $("#usage").hidden = false;
  if (inCount != null && outCount != null) {
    $("#tokens").textContent = (inCount + outCount).toLocaleString();
    $("#usage").textContent = "입력 " + inCount + " · 출력 " + outCount + " 토큰";
  } else {
    $("#tokens").textContent = "—";
    $("#usage").textContent = current.mode === "mock"
      ? "Mock은 토큰을 사용하지 않습니다." : "토큰 사용량을 확인할 수 없습니다.";
  }
}

// 병렬 도구의 종료 순서가 달라져도 시작한 행을 갱신한다.
function record(run, event) {
  if (event.sequence <= run.events.length) return;
  run.events.push(event);
  if (event.tool_name === "browser_use" && event.event_type === "tool_started" && !run.preview) {
    run.preview = document.createElement("figure");
    run.answer.before(run.preview);
    const caption = append(run.preview, "figcaption", "브라우저를 여는 중…");
    const image = append(run.preview, "img", "");
    image.alt = "공개 웹페이지 탐색 화면";
    image.hidden = true;
    let frame = 0;
    const poll = async () => {
      if (current !== run || !busy) return;
      try {
        const data = await api(run.path + "?after=" + frame);
        if (current !== run || !busy || !["running", "waiting_approval"].includes(data.status)) return;
        if (data.browser_progress) caption.textContent = data.browser_progress;
        if (data.jpeg) {
          image.src = "data:image/jpeg;base64," + data.jpeg;
          image.hidden = false;
          frame = data.frame;
        }
      } catch { /* The event stream still delivers the final answer. */ }
      if (current === run && busy) setTimeout(poll, 700);
    };
    poll();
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

// 승인이 필요한 도구는 모두 이 카드를 사용한다. 서버는 사용자가 승인한 값으로만 실행한다.
const savedRun = "hearts-run" + base;
const argumentNames = {phone_number:"받는 번호", objective:"목적", conditions:"조건", restrictions:"제한"};
const toolNotes = {
  make_phone_call:"전화 걸기를 누르면 위 내용이 KAT와 Gemini에 전달되고 실제 전화가 걸립니다. 요금이 발생할 수 있습니다. 최대 3분, 녹음하지 않습니다. 확정한 내용과 통화 결과는 선택한 대화 모델에 전달되어 다음 작업에 사용됩니다.",
};

// 초안은 이 화면에서만 편집한다. 번호와 식별자는 edits에 넣지 않는다.
function phoneEditor(card, values) {
  const box = append(card, "div", "", "phone-form");
  const fields = {};
  for (const key of ["objective", "conditions", "restrictions"]) {
    const field = append(append(box, "label", argumentNames[key]), "textarea", "");
    field.rows = key === "objective" ? 2 : 1;
    field.maxLength = key === "objective" ? 1000 : 600;
    field.value = values[key] ?? "";
    fields[key] = field;
  }
  return {
    read() {
      const edits = {};
      for (const [key, field] of Object.entries(fields)) edits[key] = field.value.trim();
      fields.objective.setCustomValidity(edits.objective ? "" : "통화 목적을 입력해 주세요.");
      return fields.objective.reportValidity() ? edits : null;
    },
    disable(disabled) {
      for (const field of Object.values(fields)) field.disabled = disabled;
    },
    settle(details) {
      box.replaceChildren();
      for (const key of Object.keys(fields)) {
        if (details[key]) append(box, "p", argumentNames[key] + "  " + details[key]);
      }
    },
  };
}

function showApproval(run, approval) {
  if (run.approvals.has(approval.approval_id)) return run.settleApproval(approval);
  run.approvals.add(approval.approval_id);
  const {tool_name, arguments: values, operation_id} = approval.action;
  const card = document.createElement("article");
  card.className = "phone-card";
  run.answer.before(card);
  const phone = tool_name === "make_phone_call";
  const state = append(card, "strong", phone ? "전화 초안" : "승인 대기 · " + tool_name);
  state.setAttribute("role", "status");
  // DB에서 다시 읽으면 순서가 바뀔 수 있으므로 아는 항목은 정해진 순서로 표시한다.
  for (const name of new Set([...Object.keys(argumentNames), ...Object.keys(values)])) {
    if (phone && name !== "phone_number") continue;
    const value = values[name];
    if (value === "" || value == null) continue;
    append(card, "p", (argumentNames[name] || name) + "  " + (typeof value === "string" ? value : JSON.stringify(value)));
  }
  const editor = phone ? phoneEditor(card, values) : null;
  const note = append(card, "small", "");
  const buttons = append(card, "div", "", "phone-actions");
  const approve = append(buttons, "button", phone ? "전화 걸기" : "승인하고 실행", "outline dial");
  const decline = append(buttons, "button", phone ? "취소" : "거절", "outline");
  const settle = (text, approved) => {
    buttons.remove();
    state.textContent = text;
    note.textContent = "";
    if (approved && phone) followCall(run, operation_id, card);
  };
  run.settleApproval = next => {
    if (next.approval_id !== approval.approval_id || next.status === "pending" || !buttons.isConnected) return;
    editor?.settle(next.action.arguments);
    settle({approved:"승인함", rejected:"거절함", expired:"승인 시간 만료"}[next.status], next.status === "approved");
  };
  // 응답 유실 시 다른 화면에서 이미 처리했을 수 있다. 결정을 다시 보내지 않고 상태를 확인한다.
  const checkDecision = async () => {
    if (!buttons.isConnected || current !== run || !busy) return;
    try {
      const {approval: next} = await api(run.path);
      if (next?.approval_id !== approval.approval_id) return;
      if (next.status !== "pending") return run.settleApproval(next);
      note.textContent = "아직 처리되지 않았습니다. 내용을 다시 확인해 주세요.";
      editor?.disable(false);
      approve.disabled = decline.disabled = false;
    } catch {
      setTimeout(checkDecision, 2500);
    }
  };
  const decide = async approved => {
    const body = {approval_id:approval.approval_id, approve:approved};
    if (editor && approved) {
      body.edits = editor.read();
      if (!body.edits) return;
    }
    editor?.disable(true);
    approve.disabled = decline.disabled = true;
    try {
      const next = await api(run.path + "/decision", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify(body),
      });
      run.settleApproval(next.approval);
      if (current !== run || !busy) return;
      setStatus("running");
      run.answer.textContent = phone && approved ? "전화를 준비하고 있어요…" : "다음 작업을 확인하고 있어요…";
    } catch (err) {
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
    note.textContent = (toolNotes[tool_name] ? toolNotes[tool_name] + " " : "") +
      new Date(approval.expires_at).toLocaleString("ko-KR") +
      (phone ? "까지 유효합니다. 수정 중인 내용은 화면을 닫으면 사라집니다." : "까지 승인할 수 있습니다.");
    setStatus("waiting_approval");
    run.answer.textContent = phone ? "초안을 확인하고 필요하면 수정해 주세요." : "내용을 확인하고 승인 여부를 알려 주세요.";
  } else run.settleApproval(approval);
  autoScroll();
}

// 승인한 전화는 발신을 시작한 뒤에 통화 기록이 생긴다. 끊기 버튼을 위해 통화 카드도 표시한다.
async function followCall(run, id, draftCard) {
  for (let i = 0; i < 20 && !run.calls.has(id); i++) {
    try {
      const call = await api("/phone-calls/" + id);
      if (current === run && !run.calls.has(id)) {
        run.calls.add(id);
        draftCard.remove();
        showPhone(call, run);
      }
      return;
    } catch {
      if (current !== run) return;
      await new Promise(resolve => setTimeout(resolve, 500));
    }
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

function showPhone(call, run = null) {
  $("#welcome").hidden = true;
  const card = append($("#history"), "article", "", "phone-card");
  if (run) run.answer.before(card);
  const path = "/phone-calls/" + call.id;
  const state = append(card, "strong", "");
  state.setAttribute("role", "status");
  const number = call.destination.replace(/^(02|0[0-9]{2})([0-9]{3,4})([0-9]{4})$/, "$1-$2-$3");
  append(card, "b", number, "phone-destination");
  append(card, "small", "최대 3분 · 녹음 안 함");
  const editor = phoneEditor(card, call.details);
  const note = append(card, "small", "");
  const buttons = append(card, "div", "", "phone-actions");
  const approve = append(buttons, "button", "전화 걸기", "outline dial");
  const decline = append(buttons, "button", "취소", "outline");
  const end = append(buttons, "button", "전화 끊기", "outline");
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
    if (phoneActive) sessionStorage.setItem(savedCall, c.id);
    else sessionStorage.removeItem(savedCall);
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
      pending ? "전화 걸기를 누르면 위 내용이 KAT와 Gemini에 전달되고 실제 전화가 걸립니다. 요금이 발생할 수 있습니다." :
      c.status === "COMPLETED" ? "통화가 끝났습니다. 업무 결과는 확인되지 않았습니다." :
      c.finished ? "자동으로 다시 걸지 않습니다." : "통화 상태를 확인하고 있습니다.");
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
  const panel = openDialog("전화 준비");
  const draft = append(panel, "form", "", "phone-form");
  const numberLabel = append(draft, "label", "받는 전화번호");
  const number = append(numberLabel, "input", "");
  number.type = "tel";
  number.placeholder = "휴대폰 또는 지역번호를 포함한 국내 번호";
  number.maxLength = 32;
  number.required = true;
  number.autocomplete = "off";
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
  append(draft, "small", "다음 화면에서 초안을 확인하고 전화 걸기를 누르면 발신합니다.");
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
      const call = await api("/phone-calls", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({phone_number, objective}),
      });
      if (!draft.isConnected || !$("dialog").open) return;
      $("dialog").close();
      input.value = "";
      input.style.height = "";
      showPhone(call);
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

function finish(run, result) {
  if (current !== run || !busy) return;
  if (result.run_id) localStorage.removeItem(savedRun);
  run.stream?.close();
  run.result = result;
  run.preview?.remove();
  busy = false;
  run.answer.textContent = result.message;
  run.answer.classList.add(result.status);
  setStatus(result.status);
  summarize(result.summary);
  if (result.approval) {
    showApproval(run, result.approval);
    run.settleApproval(result.status === "cancelled" && result.approval.status === "pending"
      ? {...result.approval, status:"rejected"} : result.approval);
  }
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
  const stream = new EventSource(base + run.path + "/events");
  run.stream = stream;
  stream.onmessage = event => record(run, JSON.parse(event.data));
  stream.addEventListener("approval", event => {
    const {run_id} = JSON.parse(event.data);
    // 나중에 같은 브라우저로 돌아와 승인할 수 있게 실행 ID만 저장한다.
    localStorage.setItem(savedRun, run_id);
    const load = async () => {
      if (current !== run || !busy || run.stream !== stream) return;
      try {
        const {approval} = await api(run.path);
        if (current === run && busy && approval) showApproval(run, approval);
      } catch {
        showHint("승인안을 다시 불러오고 있습니다.");
        setTimeout(load, 2500);
      }
    };
    load();
  });
  stream.addEventListener("result", event => finish(run, JSON.parse(event.data)));
  stream.onopen = () => { run.retries = 0; showHint(); };
  stream.onerror = async () => {
    if (current !== run || !busy || run.stream !== stream) return;
    // 서버가 재시작되는 동안에는 연결이 거절된다. 이벤트를 처음부터 다시 받고 POST는 반복하지 않는다.
    stream.close();
    showHint("연결이 끊겼습니다. 실행 상태를 확인 중입니다.");
    try {
      const state = await api(run.path);
      if (current !== run || !busy) return;
      if (!["running", "waiting_approval"].includes(state.status)) return finish(run, state);
    } catch (err) {
      if (err.status === 404) {
        localStorage.removeItem(savedRun);
        return finish(run, {status:"failed", message:"서버에 실행 기록이 없습니다. 다시 요청해 주세요."});
      }
    }
    if (++run.retries > 20) {
      return finish(run, {status:"failed", message:"연결이 끊겨 결과를 확인할 수 없습니다. 서버에서 실행이 계속될 수 있습니다."});
    }
    setTimeout(() => {
      if (current !== run || !busy) return;
      run.events = [];
      run.rows.clear();
      $("#steps").replaceChildren();
      subscribe(run);
    }, 3000);
  };
}

function selectedModel() {
  return mode.value === "openai" ? config?.openai_model : config?.bedrock_model;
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
  const memory = config.memory_enabled ? "기억을 다음 대화에도 씁니다. '잊어 줘'라고 하면 지웁니다. " : "";
  const browser = config.browser ? "브라우저 판단에는 AWS를 사용합니다. " : "";
  return memory + "질문과 도구 결과" + (config.memory_enabled ? ", 기억이 " : "가 ") + provider +
    "에 전송되며 요금이 발생합니다. " + browser + "개인 정보와 비공개 링크는 입력하지 마세요.";
}

function beginRun(message) {
  busy = true;
  clearTrace();
  setStatus("running");
  showHint();
  $("#welcome").hidden = true;
  $("#idle").hidden = true;
  if (message) append($("#history"), "div", message, "question");
  const answer = append($("#history"), "div", "실행 중…", "answer");
  const run = {
    answer, mode:mode.value, rows:new Map(), events:[], retries:0, approvals:new Set(), calls:new Set(),
  };
  current = run;
  input.value = "";
  input.style.height = "";
  updateControls();
  autoScroll();
  return run;
}

async function start(message) {
  if (!message || busy || phoneActive) return;
  if (mode.value !== "mock" && !selectedModel()) {
    showHint(modelHint());
    return;
  }
  const run = beginRun(message);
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
  if (config.developer_keys) {
    append(panel, "button", "팀 API 키 관리 →", "outline keys-link").onclick = openKeys;
  }
  const section = (name, content) => {
    append(panel, "h3", name);
    append(panel, "p", content);
  };
  section("선택한 모델", mode.value === "mock" ? "Mock · 오프라인 가상 일정" :
    selectedModel() || modelHint());
  section("시스템 프롬프트", config.system_prompt);
  section("조회 도구", config.tools.map(t => t.name + " · " + t.description).join("\n"));
  if (config.browser) section("웹 탐색 1회 한도", "행동 " + config.browser.max_steps + "단계 · 내부 모델 " + config.browser.max_model_calls + "회 · " + config.browser.timeout + "초");
  section("요청별 호출 한도", "모델 " + config.max_model_calls + "회 · 도구 " + config.max_tool_calls + "회");
  section("대화 범위", config.memory_enabled
    ? "기억한 내용을 다음 질문에도 씁니다. 새 대화는 화면의 기록만 비웁니다."
    : "각 질문은 독립적으로 실행됩니다. 새 대화는 화면의 기록을 비웁니다.");
};
// 화면 밖에서 서버 설정을 바꾼 경우 안내를 다시 맞춘다.
addEventListener("hearts:config", async () => {
  try {
    config = await api("/config");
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
try {
  config = await api("/config");
  mode.value = config.default_mode;
  $("#phone").hidden = !config.phone_enabled;
  const previousRun = localStorage.getItem(savedRun);
  if (previousRun) {
    // 승인을 요청했던 실행을 다시 구독한다. 메시지와 승인 내용은 브라우저에 저장하지 않는다.
    try {
      const state = await api("/runs/" + encodeURIComponent(previousRun));
      if (!busy && !phoneActive) {
        mode.value = state.mode;
        const run = beginRun();
        run.path = "/runs/" + state.run_id;
        updateControls();
        subscribe(run);
      }
    } catch (err) {
      if (err.status === 404) localStorage.removeItem(savedRun);
    }
  }
  if (!busy && config.phone_enabled && sessionStorage.getItem(savedCall)) {
    try { showPhone(await api("/phone-calls/" + sessionStorage.getItem(savedCall))); }
    catch { sessionStorage.removeItem(savedCall); showHint("이전 전화 상태는 KAT 콘솔에서 확인하세요."); }
  }
  $("#logout").hidden = !config.web_session;
  $("#connection").textContent = config.shared ? "공용 개발 서버 연결됨" : "로컬 서버 연결됨";
  $("#connection").classList.add("ready");
} catch {
  $("#connection").textContent = "연결 실패";
  $("#connection").classList.add("failed");
}
showHint();
updateControls();

$("#logout").onclick = async () => {
  try {
    await api("/logout", {method:"POST"});
    current?.stream?.close();
    location.replace("/");
  } catch {
    showHint("로그아웃하지 못했습니다. 연결을 확인하고 다시 시도하세요.");
  }
};
window.addEventListener("pageshow", event => {
  if (event.persisted && config?.web_session) location.reload();
});
