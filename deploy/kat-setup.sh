# hearts-dev 의 Session Manager 터미널에 이 블록 전체를 붙여넣는다.
sudo python3 -I - <<'PY'
import fcntl, getpass, ipaddress, os, re, secrets, subprocess, tempfile, warnings
from pathlib import Path

os.umask(0o077)
root = Path("/opt/hearts")
lock = (root / ".deploy.lock").open("a")
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
env = root / ".env"
original = env.read_text()
if env.is_symlink() or re.search(r"(?m)^\s*(?:export\s+)?KAT_\w+\s*=", original):
    raise SystemExit("기존 KAT 설정 또는 링크가 있어 변경하지 않았습니다.")
hosts = re.findall(r"""(?m)^[ \t]*PLAYGROUND_HOST=["']?([0-9.]+)["']?[ \t]*$""", original)
if len(hosts) != 1 or not ipaddress.IPv4Address(hosts[0]).is_global:
    raise SystemExit("PLAYGROUND_HOST 공인 IPv4 설정을 확인하세요.")
url = "https://" + hosts[0] + "/kat/result"
print("결과 수신 주소", url, flush=True)

# 활성 설정 중 Hearts 서버 한 개만 선택하고 기존 인증 규칙을 그대로 사용한다.
dump = subprocess.check_output(["nginx", "-T"], text=True)
files = re.findall(r"(?m)^# configuration file (/etc/nginx/[^\n]+):$", dump)
matches = []
for name in files:
    path = Path(name).resolve()
    text = path.read_text()
    if "hearts-proxy-key.conf" in text and "server_name " + hosts[0] + ";" in text:
        matches.append((path, text))
if len(matches) != 1:
    raise SystemExit("Hearts Nginx 설정 파일을 한 개로 특정할 수 없습니다.")
conf, before = matches[0]
if (before.count("server {") != 1 or "phone-calls" in before or "/kat/result" in before
        or "http://127.0.0.1:8000/health;" not in before or before.count("location = /health {") != 1):
    raise SystemExit("기존 설정이 예시와 다릅니다. deploy/playground.nginx.conf.example과 비교하세요.")
routes = [line for line in before.splitlines() if 'location ~ "^/' in line and '|runs(?:/' in line]
if len(routes) != 3 or not any('^/api/' in line for line in routes):
    raise SystemExit("기존 API, 웹, 관리자 경로를 확인하세요. 변경하지 않았습니다.")
phone = 'phone-calls(?:/[0-9a-fA-F-]{36}(?:/(?:decision|end))?)?'
runs = 'runs(?:/[A-Za-z0-9_-]+)*'
after = before
for line in routes:
    # 이전 설치의 동작별 목록만 교체한다. 다른 인증 규칙과 전화 경로는 분리한다.
    new = line
    for actions in ('events|cancel', 'events|cancel|decision', 'events|cancel|decision|answer'):
        legacy = 'runs(?:/[0-9a-fA-F-]{36}(?:/(?:' + actions + '))?)?'
        new = new.replace(legacy, runs)
    if new.count('|' + runs + ')') != 1:
        raise SystemExit("알 수 없는 runs 규칙입니다. 기존 설정을 확인하세요.")
    after = after.replace(line, new.replace('|' + runs, '|' + phone + '|' + runs))
callback = """location = /kat/result {
        auth_basic off;
        limit_except POST { deny all; }
        limit_req zone=hearts_dev burst=30 nodelay;
        proxy_pass http://127.0.0.1:8000/kat/result;
        proxy_set_header Host $host;
        proxy_set_header X-Hearts-User "";
        proxy_set_header X-API-Key "";
        proxy_set_header Cookie "";
    }

    """
after = after.replace("location = /health {", callback + "location = /health {")
warnings.simplefilter("error", getpass.GetPassWarning)
key = getpass.getpass("KAT_API_KEY 값만 붙여넣고 Enter (입력 숨김) ").strip()
if not re.fullmatch(r"[A-Za-z0-9._+/=-]+", key) or key.startswith("KAT_API_KEY="):
    raise SystemExit("API 키 값만 입력하세요. 변경하지 않았습니다.")
updated = original.rstrip("\n") + f"\nKAT_API_KEY={key}\nKAT_RESULT_URL={url}\nKAT_RESULT_SECRET={secrets.token_hex(32)}\n"

def write(path, data, mode):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        os.fchmod(tmp.fileno(), mode)
    os.replace(tmp.name, path)

backup = Path(tempfile.mkdtemp(prefix="before-kat-", dir=root))
(backup / ".env").write_text(original)
(backup / "nginx.conf").write_text(before)
print("백업 폴더", backup, "Nginx 설정", conf, flush=True)
mode = conf.stat().st_mode & 0o777
try:
    write(conf, after, mode)
    subprocess.run(["nginx", "-t"], check=True)
    write(env, updated, 0o600)
    subprocess.run(["systemctl", "reload", "nginx"], check=True)
except BaseException:
    write(conf, before, mode)
    write(env, original, 0o600)
    subprocess.run(["systemctl", "reload", "nginx"])
    raise
print("설정 완료. dev 배포 후 전화 기능을 확인하세요.")
PY
