const $ = selector => document.querySelector(selector);
const form = $("form");
const base = location.pathname === "/admin/" ? "/admin" : "";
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
  const response = await fetch(base + path, options);
  if (response.status === 401 && !base) {
    current?.stream?.close();
    location.replace("/");
    throw new Error("다시 로그인해 주세요.");
  }
  if (response.status === 204) return;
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
        if (current !== run || !busy || data.status !== "running") return;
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
  run.preview?.remove();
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
  const stream = new EventSource(base + run.path + "/events");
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
  if (config.bedrock_model && config.browser) return "공개 웹 조회 가능 · 질문과 웹 자료가 AWS로 전송됩니다. 개인 정보와 비공개 링크는 입력하지 마세요. 모델 통계는 상위 호출만 집계합니다.";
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
  if (config.developer_keys) {
    append(panel, "button", "팀 API 키 관리 →", "outline keys-link").onclick = openKeys;
  }
  const section = (name, content) => {
    append(panel, "h3", name);
    append(panel, "p", content);
  };
  section("선택한 모델", mode.value === "mock" ? "Mock · 오프라인 가상 일정" :
    config.bedrock_model || bedrockHint());
  section("시스템 프롬프트", config.system_prompt);
  section("조회 도구", config.tools.map(t => t.name + " · " + t.description).join("\n"));
  if (config.browser) section("웹 탐색 1회 한도", "행동 " + config.browser.max_steps + "단계 · 내부 모델 " + config.browser.max_model_calls + "회 · " + config.browser.timeout + "초");
  section("요청별 호출 한도", "모델 " + config.max_model_calls + "회 · 도구 " + config.max_tool_calls + "회");
  section("대화 범위", "각 질문은 독립적으로 실행됩니다. 새 대화는 화면의 기록을 비웁니다.");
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
