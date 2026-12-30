"""한 칸의 실제 Playground 앱. 제품 코드를 바꾸지 않고 같은 실행을 관찰한다.

기록은 메모리에만 두고, 실행한 사람이 받아 갈 때만 로컬 파일이 된다. 웹 검색은 고를 수 있게만 두고
보내지 않는다. 안내 묶음(arm)은 모델 입력의 task_skill과 site_guide만 바꾼다.
"""

import base64
import functools
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from app.core import llm
from app.core.logging import observers
from app.integration.connectors import search as search_provider
from app.interaction.computer_use import agent, guides
from app.interaction.computer_use.driver import BrowserDriver
from app.runtime.runs import Run

EVENTS: list[dict] = []
FRAMES: list[bytes] = []
START = time.monotonic()
ARM = {"skill": True, "guide": True, "file": None}
LOG_FIELDS = (
    "run_id", "stage", "status", "step", "tool_name", "model_id", "attempt",
    "duration_ms", "cost_nano_usd", "error_code", "tool_outcome",
)  # fmt: skip


def emit(kind: str, **data) -> None:
    EVENTS.append({"n": len(EVENTS), "t": round(time.monotonic() - START, 2), "kind": kind, **data})


def on_log(record, answer) -> None:
    if record.get("stage") in {"llm", "task", "tool", "plan", "action", "verify"}:
        emit("log", **{k: record[k] for k in LOG_FIELDS if record.get(k) is not None})


def _message(message) -> dict:
    calls = getattr(message, "tool_calls", None) or None
    return {"type": message.type, "content": message.content, "tool_calls": calls}


def _tools(kwargs) -> list[str]:
    return [
        t.get("name") or t.get("toolSpec", {}).get("name") or t.get("function", {}).get("name")
        for t in kwargs.get("tools") or []
    ]


def _input(model, messages, kwargs) -> None:
    emit(
        "model_input",
        model=model.model_id,
        tools=_tools(kwargs),
        messages=[_message(m) for m in messages],
    )


def observe() -> None:
    """모델 전송 직전의 입력과 원래 응답, 워커 명령과 새 화면을 순서대로 남긴다."""
    observers.append(on_log)
    generate, read_stream = llm._LimitedModel._agenerate, llm._LimitedModel._read_stream
    act, progress = BrowserDriver.act_one, Run._browser_progress

    @functools.wraps(generate)
    async def traced_generate(self, messages, stop=None, run_manager=None, **kwargs):
        _input(self, messages, kwargs)
        try:
            result = await generate(self, messages, stop=stop, run_manager=run_manager, **kwargs)
        except Exception as exc:
            emit("model_error", model=self.model_id, error=type(exc).__name__)
            raise
        reply = result.generations[0].message
        emit("model_output", model=self.model_id, **_message(reply), usage=reply.usage_metadata)
        return result

    async def traced_stream(self, messages, stop, run_manager, kwargs):
        _input(self, messages, kwargs)
        whole = None
        try:
            async for chunk in read_stream(self, messages, stop, run_manager, kwargs):
                whole = chunk.message if whole is None else whole + chunk.message
                yield chunk
        finally:
            if whole is not None:
                emit(
                    "model_output",
                    model=self.model_id,
                    **_message(whole),
                    usage=whole.usage_metadata,
                )

    async def traced_act(self):
        emit("worker_command", action=dict(self.action))
        await act(self)
        emit("worker_result", page={k: v for k, v in self.response.items() if k != "jpeg"})

    def traced_progress(self, text, jpeg, url):
        progress(self, text, jpeg, url)
        if jpeg:
            FRAMES.append(base64.b64decode(self.view(after=self.frame - 1).jpeg))
            emit("frame", run_id=str(self.id), frame=self.frame, image=len(FRAMES), url=url)

    async def offered_only(query):
        emit("web_search_chosen")

    llm._LimitedModel._agenerate = traced_generate
    llm._LimitedModel._read_stream = traced_stream
    BrowserDriver.act_one = traced_act
    Run._browser_progress = traced_progress
    search_provider.search = offered_only


def use_arms() -> None:
    """같은 서버에서 실행마다 안내를 끄거나 후보 파일로 바꾼다. 선택 규칙은 제품 코드 그대로다."""
    task_skill, site_guide, index = agent.task_skill, agent.site_guide, guides._index

    @functools.cache
    def candidate(path: str):
        """후보 파일은 등록 파일과 형식이 같다. scopes가 `-`인 행은 업무 Skill의 문구를 바꾼다."""
        rows = [r.split("\t") for r in Path(path).read_text("utf-8").splitlines()[1:]]
        replaced = {key for key, *_ in rows}
        hosts = {h: [c for c in cs if c[2] not in replaced] for h, cs in index().items()}
        for key, scopes, terms, hint in rows:
            for scope in scopes.split() if scopes != "-" else []:
                host, _, prefix = scope.partition("/")
                hosts.setdefault(host, []).append((prefix, terms.split(), key, hint))
        return hosts, {key: hint for key, scopes, _, hint in rows if scopes == "-"}

    def skill(goal):
        chosen = task_skill(goal) if ARM["skill"] else None
        if chosen and ARM["file"]:
            hints = candidate(ARM["file"])[1]
            chosen = {**chosen, "hint": hints.get(chosen["id"], chosen["hint"])}
        return chosen

    guides._index = lambda: candidate(ARM["file"])[0] if ARM["file"] else index()
    agent.task_skill = skill
    agent.site_guide = lambda url, goal: site_guide(url, goal) if ARM["guide"] else None


PAGE = """<!doctype html><html lang=ko><meta charset=utf-8><title>Hearts 브라우저 워커</title>
<style>body{margin:0;background:#17181b;color:#e8e8ea;font:15px/1.6 system-ui;word-break:keep-all;
overflow-wrap:break-word}main{display:grid;grid-template-columns:minmax(0,2fr) minmax(300px,1fr);
gap:20px;padding:20px}img{width:100%;border-radius:8px;background:#26282d;min-height:200px}
h1{font-size:17px;margin:0 0 10px}ol{list-style:none;padding:0;margin:0;max-height:88vh;overflow:auto}
li{padding:8px 0;border-bottom:1px solid #303238}small{color:#9a9da6}</style><main><section>
<h1 id=s>요청을 기다리고 있어요</h1><img id=i alt="워커 화면"><p id=u></p></section><ol id=l></ol></main>
<script>let n=0;const $=x=>document.getElementById(x);
function row(a,b){const l=document.createElement('li');l.textContent=a;if(b){
const s=document.createElement('small');s.textContent=b;l.append(document.createElement('br'),s)}
$('l').prepend(l)}
async function poll(){try{const r=await fetch('trace?after='+n);for(const e of await r.json()){n=e.n+1;
if(e.kind==='frame'){$('i').src='frame/'+e.image+'.jpg';$('u').textContent=e.url;
$('s').textContent='화면 '+e.frame+' · 실행 '+e.run_id.slice(0,8)}
if(e.kind==='run'){$('l').replaceChildren();$('s').textContent='실행 중 · '+e.arm+' · '+e.message}
if(e.kind==='model_output'){const c=(e.tool_calls||[])[0];
row(e.t+'초 · 모델 선택: '+(c?c.name+' '+JSON.stringify(c.args):'답변'),e.model)}
if(e.kind==='worker_command')row(e.t+'초 · 워커 실행: '+JSON.stringify(e.action));
if(e.kind==='worker_result')row(e.t+'초 · 새로 읽은 화면: '+
(e.page.title||e.page.error||e.page.state),e.page.url);
if(e.kind==='answer')row(e.t+'초 · 최종 답변 ('+e.status+')',e.message)}}catch{}
setTimeout(poll,500)}poll()</script></html>"""


class Viewer(BaseHTTPRequestHandler):
    """로컬에서만 여는 관찰 화면. 실행에 명령을 보내지 않는다."""

    def log_message(self, format, *args):
        pass

    def reply(self, body: bytes, kind: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/run", "/answer") or self.headers.get("Origin"):
            return self.send_error(404)
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/run":
            ARM.update(data.pop("knowledge"))
        emit(self.path[1:], **data)
        self.reply(b"{}", "application/json")

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.send_error(404)
        parts = urlsplit(self.path)
        if parts.path == "/":
            return self.reply(PAGE.encode(), "text/html; charset=utf-8")
        if parts.path == "/trace":
            after = int(parts.query.removeprefix("after=") or 0)
            body = json.dumps(EVENTS[after:], ensure_ascii=False, default=str)
            return self.reply(body.encode(), "application/json")
        name = parts.path.removeprefix("/frame/").removesuffix(".jpg")
        if name.isdigit() and 0 < int(name) <= len(FRAMES):
            return self.reply(FRAMES[int(name) - 1], "image/jpeg")
        self.send_error(404)


if __name__ == "__main__":
    port = int(os.environ["BROWSER_LAB_PORT"])
    observe()
    use_arms()
    viewer = ThreadingHTTPServer(("127.0.0.1", port), Viewer)
    threading.Thread(target=viewer.serve_forever, daemon=True).start()
    uvicorn.run("app.playground:app", host="127.0.0.1", port=port + 1, log_level="warning")
