const escapeHtml = (value) =>
  String(value ?? "—").replace(
    /[&<>"']/g,
    (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char],
  );
const number = (value) =>
  Number.isFinite(value) ? value.toLocaleString("ko-KR", { maximumFractionDigits: 1 }) : "—";
const fraction = (n, denom) => (denom ? ((100 * n) / denom).toFixed(1) + "%" : "—");
const time = (ms) =>
  !Number.isFinite(ms) ? "—" : ms < 1000 ? Math.round(ms) + "ms" : (ms / 1000).toFixed(2) + "초";
function date(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(+date)) return "—";
  return date.toLocaleString("sv-SE", { timeZone: "Asia/Seoul" }).slice(5);
}
const stages = {
  request: "사용자 요청",
  route: "앱·웹 선택",
  input: "모델 입력",
  action: "행동 선택",
  execute: "실행·재관찰",
  end: "최종 답변·종료",
};
const routes = { mobile: "모바일", browser: "브라우저", other: "기타" };
const verdicts = { passed: "목표 달성", missed: "목표 미달", unknown: "판단 보류", unreviewed: "미검토" };
const statuses = {
  completed: "완료",
  failed: "실패",
  cancelled: "취소",
  canceled: "취소",
  unknown: "종료 미확인",
  expired: "만료",
  running: "진행 중",
  blocked: "차단",
};
const causes = { tool: "도구", observation: "관찰", knowledge: "지식", other: "기타" };
const dimensions = {
  skills: ["업무 · Skill", "skill"],
  guides: ["플레이북", "guide"],
  tools: ["도구", "tool"],
  apps: ["앱", "app"],
  roles: ["모델 역할", "role"],
  models: ["모델", "model"],
  inputs: ["입력 유형", "input_type"],
  providers: ["API 제공자", "provider"],
  operations: ["동작", "operation"],
  errors: ["오류 코드", "error"],
  reasons: ["사유", "reason"],
  by: ["종료 주체", "by"],
  causes: ["검토 원인", "cause"],
  releases: ["배포 버전", "release"],
};
function label(map, key) {
  return escapeHtml(Object.hasOwn(map, key) ? map[key] : key);
}
function options(map, value, empty) {
  return (
    (empty ? `<option value="">${escapeHtml(empty)}</option>` : "") +
    Object.entries(map)
      .map(
        ([key, name]) =>
          `<option value="${escapeHtml(key)}" ${value === key ? "selected" : ""}>${escapeHtml(name)}</option>`,
      )
      .join("")
  );
}
function table(head, body, cls = "") {
  return `<div class="table-scroll" tabindex="0"><table class="${cls}"><thead><tr>${head.map((h) => `<th scope="col">${h}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function stageOf({ kind, data }) {
  if (kind === "request" || kind === "end") return kind;
  if (kind === "model" && data.answer === "RouteChoice") return "route";
  if (["observation", "attachment"].includes(kind)) return "input";
  if (
    ["model", "command", "refused", "wait", "decision"].includes(kind) ||
    (kind === "browser" && data.status === "sent")
  )
    return "action";
  if (["tool", "api", "receipt", "browser"].includes(kind)) return "execute";
  return null;
}
export {
  escapeHtml as esc,
  number as num,
  fraction as pct,
  time as ms,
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
};
