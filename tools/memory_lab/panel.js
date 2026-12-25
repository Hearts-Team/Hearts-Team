// 화면의 디자인이 바뀌어도 서로 영향을 주지 않도록 Shadow DOM 안에 그린다.
const style = `
  :host { font-size:14px; line-height:1.5; word-break:keep-all; overflow-wrap:break-word }
  * { box-sizing:border-box }
  button { font:inherit; color:inherit; cursor:pointer; border:1px solid #dee1e7; border-radius:9px; background:white; height:36px; padding:0 13px; white-space:nowrap }
  button:hover { background:#f2f4f8 }
  button:focus-visible,summary:focus-visible,input:focus-visible { outline:3px solid #ffbec7; outline-offset:2px }
  section { position:fixed; z-index:2; top:0; right:0; bottom:0; width:min(560px,100vw); overflow:auto; background:white; color:#20232c; border-left:1px solid #e6e8ee; box-shadow:-12px 0 40px #1014211f; padding:18px 22px 32px }
  section[hidden] { display:none }
  .top { display:flex; align-items:center; justify-content:space-between }
  h2 { font-size:18px; margin:0 }
  h3 { font-size:15px; margin:24px 0 6px }
  p { margin:6px 0 }
  .muted { color:#646b7a; font-size:13px }
  .notice { background:#fff3f5; border-radius:10px; padding:9px 12px; margin:14px 0 }
  .error:empty { display:none }
  .error { color:#b42336 }
  label { display:flex; align-items:center; gap:9px; font-weight:600; cursor:pointer; width:fit-content }
  input[type=checkbox] { width:18px; height:18px; accent-color:#cf3048; margin:0 }
  form { display:flex; flex-wrap:wrap; gap:8px; margin:8px 0 }
  form input { font:inherit; color:inherit; height:36px; border:1px solid #dee1e7; border-radius:9px; padding:0 10px; background:white }
  .moved { color:#b42336; font-weight:600 }
  table { width:100%; border-collapse:collapse; font-size:13px }
  th { text-align:left; font-weight:600; color:#646b7a; white-space:nowrap }
  th,td { padding:8px 8px 8px 0; border-bottom:1px solid #e6e8ee; vertical-align:top }
  td:not(:first-child) { white-space:nowrap }
  .used td { background:#effaf5 }
  .expired td { color:#646b7a }
  summary { cursor:pointer; padding:6px 0 }
  pre { white-space:pre-wrap; overflow-wrap:anywhere; background:#f8f9fb; border-radius:10px; padding:11px; font-size:12px; margin:4px 0 10px }
`;
const roles = {system:"규칙", human:"질문과 기억", ai:"AI가 앞서 한 말", tool:"도구 결과"};
const usedText = {
  off: "기억을 끄고 답했어요. AI에게 기억을 보내지 않았어요.",
  mock: "Mock은 기억을 쓰지 않아요.",
  pending: "기억을 고르는 중이에요.",
  restored: "답변 중에 서버가 다시 켜져서 어떤 기억을 보냈는지 표시할 수 없어요. 아래 보낸 글이 있으면 거기서 확인하세요.",
  not_sent: "AI에게 답변을 요청하기 전에 멈췄어요. 기억을 고르다 실패했을 수 있으니 대화의 안내를 확인하세요.",
};

function add(parent, tag, text = "", className = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = className;
  parent.append(el);
  return el;
}

function shadow(parent) {
  const host = add(parent, "div");
  const root = host.attachShadow({mode:"open"});
  add(root, "style", style);
  return root;
}

// 개발자용 화면이 따로 있으면 버튼을 그 안에만 둔다.
const tools = document.querySelector("#dev-tools") ?? document.querySelector("header");
const open = add(shadow(tools), "button", "기억 보기");
const panel = add(shadow(document.body), "section");
panel.hidden = true;
panel.setAttribute("aria-label", "기억 보기");
const top = add(panel, "div", "", "top");
add(top, "h2", "기억 보기");
const close = add(top, "button", "닫기");
add(panel, "p", "지어낸 정보만 쓰세요. 입력과 기억은 고른 AI 회사로 전송되고 요금이 들어요.", "notice");
const label = add(panel, "label");
const toggle = add(label, "input");
toggle.type = "checkbox";
toggle.setAttribute("role", "switch");
add(label, "span", "기억 사용");
add(panel, "p", "끄면 새로 저장하지도, 꺼내 쓰지도 않아요. 저장된 기억은 지우지 않아요.", "muted");
add(panel, "h3", "날짜 넘기기");
const nowText = add(panel, "p");
const form = add(panel, "form");
const when = add(form, "input");
when.type = "datetime-local";
when.required = true;
when.min = "2000-01-01T00:00";
when.max = "2099-12-31T23:59";
when.setAttribute("aria-label", "옮길 날짜와 시각");
const move = add(form, "button", "이 시각으로");
const monday = add(form, "button", "다음 월요일 9시");
const back = add(form, "button", "실제 시각으로");
monday.type = back.type = "button";
add(panel, "p", "옮긴 시각에 멈춰 있어요. 과거로 옮겨도 그 뒤에 저장한 기억은 남아 있어요.", "muted");
const error = add(panel, "p", "", "error");
error.setAttribute("role", "alert");
const stale = add(panel, "p", "", "error");
const body = add(panel, "div");

let shown;
let timer;
let at = null;

async function request(path, options) {
  const response = await fetch("/memory-lab/" + path, options);
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === "string" ? detail : "");
  }
  return response.status === 204 ? undefined : response.json();
}

function korean(time) {
  return new Date(time).toLocaleString("ko-KR", {
    timeZone:"Asia/Seoul", year:"numeric", month:"long", day:"numeric", weekday:"short", hour:"numeric", minute:"2-digit",
  });
}

function showClock(time) {
  at = time;
  nowText.textContent = at ? "지금은 " + korean(at) + "인 것으로 하고 있어요." : "실제 시각을 쓰고 있어요.";
  nowText.className = at ? "moved" : "";
  back.hidden = !at;
  open.textContent = at ? "기억 보기 · 날짜 옮김" : "기억 보기";
}

function until(memory) {
  if (memory.expired) return "끝남";
  if (!memory.expires_at) return "계속";
  // 만료 시각은 마지막 날의 다음 날 0시다.
  const last = new Date(Date.parse(memory.expires_at) - 1);
  return last.toLocaleDateString("ko-KR", {timeZone:"Asia/Seoul", month:"long", day:"numeric"}) + "까지";
}

function sent(memory, run) {
  if (memory.used) return "예";
  if (memory.new) return "방금 저장";
  return !run || ["pending", "not_sent", "restored"].includes(run.memory) ? "—" : "아니요";
}

function draw({memories, run}) {
  body.replaceChildren();
  add(body, "h3", "저장된 기억 " + memories.length + "개");
  if (memories.length) {
    const table = add(body, "table");
    const head = add(add(table, "thead"), "tr");
    for (const name of ["저장된 말", "내 얘기", "언제까지", "이번에 AI에게"]) add(head, "th", name).scope = "col";
    const rows = add(table, "tbody");
    for (const memory of memories.toReversed()) {
      const row = add(rows, "tr", "", (memory.used ? "used " : "") + (memory.expired ? "expired" : ""));
      add(row, "td", memory.text);
      add(row, "td", memory.about_user ? "예" : "아니요");
      add(row, "td", until(memory));
      add(row, "td", sent(memory, run));
    }
  } else {
    add(body, "p", "아직 저장된 기억이 없어요.", "muted");
  }

  add(body, "h3", "가장 최근 질문");
  if (!run) return add(body, "p", "아직 질문하지 않았어요.", "muted");
  add(body, "p", run.question);
  // 제품은 보낼 기억이 있을 때만 오늘 날짜를 함께 보낸다.
  if (run.at) add(body, "p", run.used.length
    ? korean(run.at) + "에 물은 것으로 했어요."
    : "날짜를 옮겼지만, 보낸 기억이 없어서 AI에게 옮긴 날짜도 보내지 않았어요.", "muted");
  add(body, "p", usedText[run.memory] ?? (run.used.length
    ? "기억 " + run.used.length + "개를 골라 AI에게 보냈어요. 답에 반영했는지는 답을 읽고 확인하세요."
    : "기억을 살펴봤지만 이 질문에 맞는 것이 없어 보내지 않았어요."), "muted");
  const gone = run.used.filter(u => !memories.some(m => m.text === u.text && m.source === u.source));
  for (const memory of gone) add(body, "p", "보낸 뒤 지워진 기억: " + memory.text, "muted");

  if (!run.calls.length) return;
  add(body, "h3", "AI에게 보낸 글");
  add(body, "p", "답을 만들 때 보낸 글이에요. 쓸 수 있는 도구의 목록은 뺐어요.", "muted");
  run.calls.forEach((messages, index) => {
    const details = add(body, "details");
    add(details, "summary", index + 1 + "번째 요청");
    for (const message of messages) {
      add(details, "strong", roles[message.role] ?? message.role);
      const calls = message.tool_calls.map(call => "도구 요청 " + call.name + " " + JSON.stringify(call.args));
      add(details, "pre", [message.text, ...calls].filter(Boolean).join("\n"));
    }
  });
}

async function refresh() {
  clearTimeout(timer);
  try {
    const state = await request("state");
    if (!toggle.disabled) toggle.checked = state.enabled;
    if (!move.disabled) showClock(state.at);
    const next = JSON.stringify([state.memories, state.run]);
    if (next !== shown) draw(state);
    shown = next;
    stale.textContent = "";
  } catch {
    stale.textContent = "기억을 불러오지 못했어요. 아래 내용은 예전 것일 수 있어요.";
  }
  clearTimeout(timer);
  if (!panel.hidden) timer = setTimeout(refresh, 2000);
}

toggle.onchange = async () => {
  const enabled = toggle.checked;
  toggle.disabled = true;
  try {
    await request("enabled", {
      method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({enabled}),
    });
    dispatchEvent(new Event("hearts:config"));
    error.textContent = "";
  } catch {
    toggle.checked = !enabled;
    error.textContent = "기억 설정을 바꾸지 못했어요. 다시 시도하세요.";
  }
  toggle.disabled = false;
};
async function moveTo(to) {
  move.disabled = monday.disabled = back.disabled = true;
  try {
    await request("clock", {
      method:"PUT", headers:{"Content-Type":"application/json"}, body:JSON.stringify({to}),
    });
    error.textContent = "";
  } catch (err) {
    error.textContent = err.message || "날짜를 바꾸지 못했어요. 다시 시도하세요.";
  }
  move.disabled = monday.disabled = back.disabled = false;
  await refresh();
}
form.onsubmit = event => { event.preventDefault(); moveTo(when.value); };
monday.onclick = () => {
  // 서울 시각의 숫자를 UTC 칸에 넣어 내 컴퓨터의 시간대와 상관없이 계산한다.
  const day = new Date((at ? Date.parse(at) : Date.now()) + 9 * 3600e3);
  day.setUTCDate(day.getUTCDate() + ((8 - day.getUTCDay()) % 7 || 7));
  when.value = day.toISOString().slice(0, 10) + "T09:00";
  moveTo(when.value);
};
back.onclick = () => moveTo(null);
open.onclick = () => { panel.hidden = !panel.hidden; refresh(); };
close.onclick = () => { panel.hidden = true; clearTimeout(timer); open.focus(); };
// 새로고침해도 날짜를 옮긴 상태인지 버튼에 바로 보이게 한다.
refresh();
