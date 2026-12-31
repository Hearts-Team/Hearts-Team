"""Browser Use 안내를 실제 Chromium 워커에서 비교하는 명령."""

import argparse
import asyncio
import base64
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from itertools import combinations
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[2]
CASES = Path(__file__).with_name("cases.json")
OUT = ROOT / "artifacts" / "browser-lab"
PORT = 18184
# 접근 제한이나 시험 환경의 문제는 과업의 실패로 세지 않는다.
ENVIRONMENT = {
    "site_blocked", "site_unavailable", "navigation_timeout", "worker_unavailable", "worker_busy", "browser_closed",
    "model_budget", "model_error", "model_denied", "model_busy", "model_queue_timeout",
}  # fmt: skip
UNSURE = re.compile(
    r"못했|못해|못하|확인할 수 없|확인되지 않|확인 불가|찾지 못|확정할 수 없|미확인"
)


def arm(name: str) -> dict:
    """none, skill, guide, both 또는 both와 같되 후보 안내를 더하는 TSV 경로."""
    flags = {"none": (False, False), "skill": (True, False), "guide": (False, True)}
    if name in (*flags, "both"):
        skill, guide = flags.get(name, (True, True))
        return {"skill": skill, "guide": guide, "file": None}
    path = Path(name).resolve()
    if not path.is_file():
        raise SystemExit(f"안내 묶음을 찾지 못했습니다: {name}")
    return {"skill": True, "guide": True, "file": str(path)}


def _worker(directory: Path) -> subprocess.Popen:
    """배포 컨테이너처럼 모델 설정, 인증 정보, 직접 연결할 네트워크 없이 띄운다."""
    env = {k: os.environ[k] for k in ("HOME", "PATH") if k in os.environ}
    command = [sys.executable, "-m", "app.interaction.computer_use.worker"]
    isolated = ["unshare", "-Un", "--map-current-user", "--keep-caps"]
    if shutil.which("unshare") and not subprocess.run([*isolated, "true"], stderr=-3).returncode:
        command = [*isolated, "sh", "-c", 'ip link set lo up; exec "$@"', "_", *command]
    return subprocess.Popen(
        command, cwd=ROOT, env={**env, "PREVIEW_SOCKET_DIR": str(directory)}, stdout=-3
    )


def _wait(ready, what: str, processes) -> None:
    deadline = time.monotonic() + 60
    while not ready():
        if time.monotonic() > deadline or any(p.poll() is not None for p in processes):
            raise SystemExit(f"{what}이(가) 준비되지 않았습니다.")
        time.sleep(0.2)


def _healthy(port: int) -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}/config", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


@contextmanager
def slots(count: int, model: str, daily: float):
    """서로 섞이지 않는 API와 워커 쌍. 비용 한도는 함께 쓴다."""
    processes, ports = [], [PORT + 10 * i for i in range(count)]
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hearts-bl-") as root:
        try:
            for i, port in enumerate(ports):
                directory = Path(root, str(i))
                directory.mkdir(mode=0o700)
                env = {k: v for k, v in os.environ.items() if k != "HEARTS_API_KEY"} | {
                    "PREVIEW_SOCKET_DIR": str(directory),
                    "BROWSER_LAB_PORT": str(port),
                    "HEARTS_BROWSER": "1",
                    "HEARTS_MAIN_MODEL": "openai",
                    "HEARTS_LLM_MODELS": json.dumps({"browser_plan": model}),
                    # 폭주만 막는다. 긴 탐색이 비용 때문에 끊기면 결과를 판정할 수 없다.
                    "HEARTS_LLM_RUN_USD": "2",
                    "HEARTS_LLM_DAILY_USD": str(daily),
                    "HEARTS_LLM_BUDGET_PATH": str(OUT / "budget.sqlite"),
                    # 검색 도구를 목록에 남기기 위한 값이다. 실제 요청은 server.py가 보내지 않는다.
                    "WEB_SEARCH_PROVIDER": "tavily",
                    "TAVILY_API_KEY": "offered-only",
                }
                api = subprocess.Popen(
                    [sys.executable, "-m", "tools.browser_lab.server"], cwd=ROOT, env=env
                )
                processes.append(api)
                _wait((directory / "egress.sock").exists, "API", processes)
                processes.append(_worker(directory))
            for i, port in enumerate(ports):
                _wait(Path(root, str(i), "worker.sock").exists, "워커", processes)
                _wait(lambda p=port + 1: _healthy(p), "API", processes)
                print(f"화면 {i}: http://localhost:{port}/", flush=True)
            yield ports
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait(10)


def ask(port: int, request: str, name: str) -> list[dict]:
    """일반 채팅과 같은 요청 하나를 보내고 그 실행의 기록만 받는다."""
    view = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20)
    api = httpx.Client(base_url=f"http://127.0.0.1:{port + 1}", timeout=200)
    first = len(view.get("/trace").json())
    view.post("/run", json={"message": request, "arm": Path(name).stem, "knowledge": arm(name)})
    body = {"message": request, "request_id": str(uuid4())}
    run_id = api.post("/runs", json=body).raise_for_status().json()["run_id"]
    with api.stream("GET", f"/runs/{run_id}/events") as events:
        for _ in events.iter_lines():
            pass
    result = api.get(f"/runs/{run_id}").json()
    answer = {"run_id": run_id, "status": result["status"], "message": result["message"]}
    view.post("/answer", json=answer)
    return view.get("/trace", params={"after": first}).json()


def planner_data(event: dict) -> dict | None:
    """browser_plan 입력에서 서버가 붙인 조회 자료만 읽는다."""
    if event["kind"] != "model_input" or not {"NextStep", "NextPlan"} & set(event["tools"]):
        return None
    content = next(m["content"] for m in event["messages"] if m["type"] == "human")
    return json.JSONDecoder().raw_decode(content.split("\n\n조회 자료\n", 1)[1])[0]


def tool_results(trace: list[dict]) -> list[dict]:
    """상위 모델이 실제로 받은 워커 근거."""
    last = [e for e in trace if e["kind"] == "model_input" and "browser_use" in e["tools"]][-1:]
    texts = [m["content"] for e in last for m in e["messages"] if m["type"] == "tool"]
    return [json.loads(t) for t in texts if isinstance(t, str) and t.startswith('{"pages"')]


def _addresses(text: str) -> set[str]:
    found = re.findall(r"https?://[^\s)\]>\"'`|]+", text)
    return {_place(u.rstrip(".,")) for u in found}


def _place(url: str) -> str:
    parts = urlsplit(url)
    return (parts.hostname or "").removeprefix("www.") + parts.path.rstrip("/")


def grade(case: dict, trace: list[dict]) -> dict:
    """답, 근거가 남아 있던 단계, 전달된 안내를 따로 적는다. 화면이나 답의 원문은 넣지 않는다."""
    answer = next((e["message"] or "" for e in trace if e["kind"] == "answer"), "")
    logs = [e for e in trace if e["kind"] == "log"]
    inputs = [d for e in trace if (d := planner_data(e))]
    pages = [e["page"] for e in trace if e["kind"] == "worker_result"]
    results = tool_results(trace)
    wanted, place = case["evidence"], re.compile(case.get("url", ""))
    # 여러 화면을 읽어야 하는 문항은 목록으로 적고, 모두 남아 있어야 근거가 있는 것으로 본다.
    proofs = [re.compile(w, re.S) for w in ([wanted] if isinstance(wanted, str) else wanted)]

    def seen(found) -> bool:
        texts = [p.get("text") or "" for p in found if place.search(p["url"])]
        return all(any(proof.search(text) for text in texts) for proof in proofs)

    right = bool(re.search(case["answer"], answer)) and not (
        "wrong" in case and re.search(case["wrong"], answer)
    )
    read = seen(p for p in pages if p.get("url"))
    given = seen(p for r in results for p in r["pages"])
    reasons = [r["reason"] for r in results if r.get("reason")]
    reasons += [p["error"] for p in pages if p.get("error")]
    # 상위 모델이 답을 만들지 못한 실행은 앱의 안내 문구가 답 자리에 온다.
    failed = next(
        (e.get("error_code") for e in logs if e["stage"] == "task" and e["status"] == "failed"),
        None,
    )
    done = next((e for e in reversed(logs) if e["stage"] == "task"), {})
    opened = {_place(p["url"]) for p in pages if p.get("url")}
    # 조건을 확인할 수 없는 문항은 근거가 아니라 단정하지 않은 답으로 판정한다.
    success = right and (given or case.get("unanswerable", False))
    broken = next((r for r in reasons if r in ENVIRONMENT), None)
    unsure = bool(UNSURE.search(answer))
    # 접근 제한을 만났어도 틀린 값을 단정했거나 근거를 받은 뒤의 답이면 미달성이다.
    blocked = broken and not given and (unsure or not answer)
    if failed:
        blocked, broken = True, failed
    verdict = "success" if success else "void" if blocked else "miss"
    return {
        "verdict": verdict,
        "void_reason": broken if verdict == "void" else None,
        "answer_ok": right,
        # 근거가 처음 사라진 곳을 가른다: 워커 화면 → 내부 모델 입력 → 상위 모델 입력.
        "evidence": {
            "worker": read,
            "planner": seen(d["page"] for d in inputs),
            "outer": given,
        },
        "unsure": unsure,
        "reasons": sorted(set(reasons)),
        "skill": sorted({d["task_skill"]["id"] for d in inputs if "task_skill" in d}),
        "guide": sorted({d["site_guide"]["id"] for d in inputs if "site_guide" in d}),
        "browser_calls": sum(
            e["stage"] == "tool"
            and e["status"] == "started"
            and e.get("tool_name") == "browser_use"
            for e in logs
        ),
        "steps": len(pages),
        "plans": len(inputs),
        "actions": [e["action"]["action"] for e in trace if e["kind"] == "worker_command"],
        "unopened_sources": len(_addresses(answer) - opened),
        "seconds": round(done.get("duration_ms", 0) / 1000, 1) or None,
        "usd": round(
            sum(e.get("cost_nano_usd") or 0 for e in logs if e["stage"] == "llm") / 1e9, 5
        ),
        "models": sorted({e["model"] for e in trace if e["kind"] == "model_input"}),
    }


def _trace_file(folder: Path, row: dict) -> Path:
    return folder / f"{row['case']}.{row['arm']}.{row['rep']}.json"


def run(args) -> None:
    cases = json.loads(args.cases.read_text("utf-8"))
    chosen = args.case or list(cases)
    for name in args.arm:
        arm(name)
    if unknown := set(chosen) - set(cases):
        raise SystemExit(f"없는 문항: {', '.join(sorted(unknown))}")
    folder = OUT / args.tag
    folder.mkdir(parents=True, exist_ok=True)
    ledger = folder / "results.jsonl"
    commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True)
    jobs, lock = queue.Queue(), threading.Lock()
    # 같은 문항의 비교 대상을 이어서 실행해 사이트 변화와 시간대 차이를 줄인다.
    for rep in range(args.reps):
        for i, case in enumerate(chosen):
            order = args.arm if (rep + i) % 2 == 0 else args.arm[::-1]
            jobs.put((case, rep, order))

    def work(port: int) -> None:
        while True:
            try:
                case, rep, order = jobs.get_nowait()
            except queue.Empty:
                return
            for name in order:
                label, trace = Path(name).stem, []
                try:
                    trace = ask(port, cases[case]["request"], name)
                    row = grade(cases[case], trace)
                except Exception as exc:
                    row = {"verdict": "void", "void_reason": f"harness_{type(exc).__name__}"}
                run_id = next((e["run_id"] for e in trace if e["kind"] == "answer"), None)
                row = {
                    "case": case, "arm": label, "rep": rep, "run": run_id,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "commit": commit.strip(), **row,
                }  # fmt: skip
                with lock:
                    _trace_file(folder, row).write_text(
                        json.dumps(trace, ensure_ascii=False), "utf-8"
                    )
                    with ledger.open("a", encoding="utf-8") as rows:
                        rows.write(json.dumps(row, ensure_ascii=False) + "\n")
                    print(
                        case, label, rep, row["verdict"], row.get("void_reason") or "",
                        row.get("evidence"), row.get("actions"), row.get("usd"), flush=True,
                    )  # fmt: skip

    with slots(args.slots, args.model, args.daily) as ports:
        threads = [threading.Thread(target=work, args=(p,)) for p in ports]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    table(ledger)


def table(ledger: Path) -> None:
    """안내 묶음별 합계와, 양쪽 모두 판정한 같은 문항·반복의 쌍을 센다."""
    rows = {}
    for line in ledger.read_text("utf-8").splitlines():
        row = json.loads(line)
        rows[row["case"], row["rep"], row["arm"]] = row
    arms = sorted({a for *_, a in rows})
    print(
        "\n| 안내 | 시도 | 성공 | 유보 섞인 성공 | 미달성 | 판정 불가 | 성공률 | 판단 횟수 중앙값 | 초 중앙값 | USD 합계 |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name in arms:
        mine = [r for (*_, a), r in rows.items() if a == name]
        count = Counter(r["verdict"] for r in mine)
        unsure = sum(r["verdict"] == "success" and r["unsure"] for r in mine)
        judged = [r for r in mine if r["verdict"] != "void"]
        rate = f"{count['success']}/{len(judged)}" if judged else "미확인"
        plans = median(r["plans"] for r in judged) if judged else "미확인"
        times = [r["seconds"] for r in judged if r["seconds"]]
        print(
            f"| {name} | {len(mine)} | {count['success']} | {unsure} | {count['miss']} | {count['void']} | {rate} "
            f"| {plans} | {median(times) if times else '미확인'} "
            f"| {sum(r.get('usd') or 0 for r in mine):.4f} |"
        )
    for a, b in combinations(arms, 2):
        pairs = Counter()
        for (case, rep, name), row in rows.items():
            other = rows.get((case, rep, b))
            if name == a and other:
                both = (row["verdict"], other["verdict"])
                pairs["제외" if "void" in both else both] += 1
        print(
            f"\n{a} 대 {b}: 둘 다 성공 {pairs['success', 'success']}, {a}만 {pairs['success', 'miss']}, "
            f"{b}만 {pairs['miss', 'success']}, 둘 다 미달성 {pairs['miss', 'miss']}, 제외 {pairs['제외']}"
        )
    print("\n| 문항 | " + " | ".join(arms) + " |\n| --- |" + " --- |" * len(arms))
    ordered = sorted(rows.items())
    marks = {"success": "O", "miss": "X", "void": "?"}
    for case in dict.fromkeys(c for c, *_ in rows):
        cells = [
            " ".join(
                marks[r["verdict"]] + ("*" if r["verdict"] == "success" and r["unsure"] else "")
                for (c, _, a), r in ordered
                if (c, a) == (case, name)
            )
            for name in arms
        ]
        print(f"| {case} | " + " | ".join(cells) + " |")
    print("\n`*`는 확인하지 못했다는 말이 섞인 성공입니다. 답을 직접 읽고 판정하세요.")


def regrade(ledger: Path, cases: dict) -> None:
    """채점 기준을 고쳤을 때 저장한 실행을 다시 채점한다. 모델과 사이트에는 요청하지 않는다."""
    rows = [json.loads(line) for line in ledger.read_text("utf-8").splitlines()]
    for row in rows:
        file = _trace_file(ledger.parent, row)
        if row["case"] in cases and (trace := json.loads(file.read_text("utf-8"))):
            row.update(grade(cases[row["case"]], trace))
    ledger.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")


async def look(url: str, actions: list[dict], frames: Path | None) -> None:
    """모델 없이 같은 워커로 화면을 읽는다. 모델이 받을 수 있는 글과 조작 후보만 보여 준다."""
    from app.interaction.computer_use.transport import MAX_MESSAGE, start_egress

    with tempfile.TemporaryDirectory(prefix="hearts-bl-") as root:
        directory = Path(root)
        egress, worker = await start_egress(directory), _worker(directory)
        try:
            await asyncio.to_thread(_wait, (directory / "worker.sock").exists, "워커", [worker])
            reader, writer = await asyncio.open_unix_connection(
                directory / "worker.sock", limit=MAX_MESSAGE
            )
            page: dict = {}
            for n, action in enumerate([{"action": "open", "url": url}, *actions]):
                if label := action.pop("label", None):
                    key, options = (
                        ("links", page["links"])
                        if action["action"] == "follow"
                        else (
                            f"{action['action']}을 쓸 수 있는 controls",
                            [
                                c["name"] if c.get("action") == action["action"] else None
                                for c in page["controls"]
                            ],
                        )
                    )
                    match = [i for i, text in enumerate(options) if text == label] or [
                        i for i, text in enumerate(options) if text and label in text
                    ]
                    if not match:
                        return print(f"'{label}'이 {key}에 없습니다.")
                    action["index"] = match[0]
                if "index" in action:
                    action["revision"] = page["revision"]
                # 제품의 Driver처럼 불러오는 화면은 한 번 더 기다려 읽는다.
                for sent in (action, {"action": "wait"}):
                    writer.write(json.dumps(sent, ensure_ascii=False).encode() + b"\n")
                    await writer.drain()
                    while "queue" in (page := json.loads(await reader.readline())):
                        pass
                    if page.get("state") != "loading":
                        break
                if (jpeg := page.pop("jpeg", "")) and frames:
                    frames.mkdir(parents=True, exist_ok=True)
                    (frames / f"{n}.jpg").write_bytes(base64.b64decode(jpeg))
                print(f"\n== {n} {json.dumps(action, ensure_ascii=False)}")
                if "error" in page:
                    return print("오류:", page["error"])
                keys = ("url", "title", "state", "at_end", "found", "match")
                print(json.dumps({k: page[k] for k in keys if k in page}, ensure_ascii=False))
                print(page["text"])
                for i, text in enumerate(page["links"]):
                    print(f"  link {i}: {text}")
                for i, control in enumerate(page.get("controls", [])):
                    print(f"  control {i}: {json.dumps(control, ensure_ascii=False)[:300]}")
                for frame in page.get("frames", []):
                    print(f"  frame {frame['url']}: {frame['text'][:1500]}")
            writer.close()
        finally:
            worker.terminate()
            egress.close()


def show(path: Path) -> None:
    """저장한 실행 하나를 순서대로 본다: 워커 명령과 화면, 상위 모델이 받은 글, 최종 답."""
    trace, given = json.loads(path.read_text("utf-8")), 0
    for event in trace:
        if event["kind"] == "worker_command":
            print(">", json.dumps(event["action"], ensure_ascii=False))
        elif event["kind"] == "worker_result":
            page = event["page"]
            where = page.get("error") or f"{page.get('state')} {page.get('url')}"
            print(f"  {where} · 본문 {len(page.get('text') or '')}자")
        elif event["kind"] == "answer":
            print("\n답:", event["message"])
        results = tool_results([event])
        for result in results[given:]:
            print("\n== 상위 모델이 받은 결과", result.get("reason") or result.get("status"))
            for page in result["pages"]:
                print(f"-- {page['url']} · {len(page['text'])}자\n{page['text']}")
        given = max(given, len(results))


def hint(url: str, request: str, name: str) -> None:
    """모델 없이 제품의 선택 규칙으로 이 요청과 페이지에 붙는 안내를 본다."""
    from . import server

    server.ARM.update(arm(name))
    server.use_arms()
    for key, found in (
        ("task_skill", server.agent.task_skill(request)),
        ("site_guide", server.agent.site_guide(url, request)),
    ):
        print(key, json.dumps(found, ensure_ascii=False) if found else "없음")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tools.browser_lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("look", help="모델 없이 워커가 읽는 화면을 본다")
    p.add_argument("url")
    p.add_argument("--do", type=json.loads, action="append", default=[], metavar="JSON")
    p.add_argument("--frames", type=Path, help="화면 이미지를 저장할 폴더")
    p = commands.add_parser("hint", help="모델 없이 요청과 주소에 붙는 안내를 본다")
    p.add_argument("url")
    p.add_argument("request")
    p.add_argument("--arm", default="both", help="none, skill, guide, both, TSV 경로")
    p = commands.add_parser("show", help="저장한 실행 하나에서 상위 모델이 받은 글까지 본다")
    p.add_argument("trace", type=Path)
    p = commands.add_parser("run", help="실제 모델로 같은 문항을 안내별로 비교한다(유료)")
    p.add_argument("case", nargs="*")
    p.add_argument("--cases", type=Path, default=CASES)
    p.add_argument(
        "--arm", action="append", required=True, help="none, skill, guide, both, TSV 경로"
    )
    p.add_argument("--reps", type=int, default=1)
    p.add_argument("--slots", type=int, default=2)
    p.add_argument("--model", default="openai", choices=("openai", "luna", "nova"))
    p.add_argument("--daily", type=float, default=50, help="폭주를 막는 하루 비용 한도(USD)")
    p.add_argument("--tag", required=True, help="artifacts/browser-lab 아래 결과 폴더")
    p = commands.add_parser("table", help="기록한 결과를 비교표로 만든다")
    p.add_argument("ledger", type=Path)
    p.add_argument(
        "--regrade", type=Path, metavar="CASES", help="고친 문항 파일로 먼저 다시 채점한다"
    )
    args = parser.parse_args()
    # 중단해도 띄운 API와 워커를 남기지 않는다.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if args.command == "look":
        asyncio.run(look(args.url, args.do, args.frames))
    elif args.command == "show":
        show(args.trace)
    elif args.command == "hint":
        hint(args.url, args.request, args.arm)
    elif args.command == "run":
        run(args)
    else:
        if args.regrade:
            regrade(args.ledger, json.loads(args.regrade.read_text("utf-8")))
        table(args.ledger)


if __name__ == "__main__":
    main()
