# Iris 관리자 접속과 배포

`https://admin.heyiris.xyz/`에서 서버 전체 지표와 동의한 실행의 세부 흐름을 조회합니다. 기본 설정에서는 접근이 차단됩니다. 기존 앱의 공인 IPv4 주소와 `heyiris.xyz`의 웹사이트는 그대로 사용합니다.

## 인증 경계

1. Cloudflare Access에서 관리자 호스트 전체에 대해 허용 목록에 등록된 개별 이메일만 인증합니다.
2. Cloudflare Tunnel이 같은 서버의 `127.0.0.1:8789`로 전달합니다. 이 포트에는 새 인바운드 보안 그룹 규칙을 만들지 않습니다. [전용 Nginx](../deploy/dashboard.nginx.conf.example)는 다른 호스트, 허용 목록에 없는 경로와 메서드를 거부합니다. 앱 쿠키, API 키, Basic 인증 및 인증 사용자 힌트는 제거합니다.
3. [서버](../app/core/dashboard_access.py)가 각 요청의 프록시 키와 Access 애플리케이션 토큰 서명, 발급자, 애플리케이션 대상, 유효 시간, 사용자 식별자, 이메일을 검사합니다. 인증서 조회에 실패하고 유효한 캐시도 없으면 거부합니다. 이메일 헤더 하나만으로 허용하지 않습니다.
4. 통과한 사람은 [실행 기록](dashboard-records.md)을 조회하고 메모와 검토를 추가할 수 있습니다. 신고는 읽기만 가능하며 키 사용량에는 키 ID와 이름이 없습니다. [계정 활동](dashboard-records.md#계정-활동)에서 계정 가명과 확인된 로그인 이메일, 현재 작업 상태와 계정별 비용을 조회할 수 있습니다. 키 발급·폐기, 신고 삭제, 실행 명령은 허용하지 않습니다. 기존 Basic 관리자용 CLI는 별도의 기존 경로를 사용합니다.
5. 프록시한 응답에는 동의한 대화, 도구 입력과 신고 내용 등 민감한 정보가 포함될 수 있습니다. Cloudflare는 관리자 로그인 이메일과 프록시 트래픽을 처리합니다. 관리자 도메인은 캐시 우회로 설정하고 요청 본문, 쿠키, 인증 헤더와 응답을 로그나 분석 도구에 남기지 않습니다. 접속 권한이 있는 사람만 원문을 확인합니다.

## 연결 순서

1. 권한 관리자가 승인한 계정으로 Cloudflare Zero Trust를 준비합니다. [일회용 PIN](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/)과 [Self-hosted 애플리케이션](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)을 구성합니다. 호스트는 `admin.heyiris.xyz` 하나, 경로는 전체입니다. Allow 정책은 Include → Emails에 승인된 개별 주소만 넣습니다. 도메인 전체나 Everyone, Bypass, 서비스 토큰은 추가하지 않습니다. PIN은 로그인 수단이며 허용 조건은 이메일 목록입니다.
2. [지원하는 토큰 형식](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/application-token/)은 RS256입니다. 팀 도메인의 첫 부분과 이 애플리케이션의 AUD 값을 사용합니다. [공개 키](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)는 서버가 팀 도메인에서 가져옵니다. 다른 애플리케이션의 AUD나 전체 도메인을 팀 이름에 넣지 않습니다.
3. 서버의 `/opt/hearts/.env`에 아래 설정을 넣고 API 이미지와 Compose를 함께 배포합니다. 기존 공유 서버의 `PLAYGROUND_PROXY_KEY`, 키 DB, 실행 기록 저장소 설정을 유지합니다. 미설정 시 예시 데이터를 반환하지 않습니다. AWS 탭은 [별도 권한과 설정](dashboard-aws.md)이 필요합니다.

| 변수 | 값 |
| --- | --- |
| `HEARTS_DASHBOARD_TEAM` | 팀 이름만 입력 |
| `HEARTS_DASHBOARD_AUD` | 관리자 애플리케이션의 AUD 한 개 |
| `HEARTS_DASHBOARD_EMAILS` | 승인된 이메일을 쉼표로 구분한 목록. Access 정책과 동일하게 유지 |
| `HEARTS_DASHBOARD_INSPECT_OWNER` | 위 목록 중 테스트용 원문 보기 설정을 변경할 한 명의 주소. 미설정·목록 불일치·저장소 없음은 비활성화. 유효한 소유자와 저장소가 있고 저장된 선택이 없으면 처음에 켜짐 |

4. `/etc/nginx/hearts-proxy-key.conf`의 프록시 키가 기존 서버 설정과 맞는지 확인합니다. [전용 설정](../deploy/dashboard.nginx.conf.example)을 `/etc/nginx/conf.d/hearts-dashboard.conf`에 설치하고 `nginx -t`가 성공한 뒤에만 다시 읽습니다. 루프백에서 Host를 `admin.heyiris.xyz`로 보낸 요청은 토큰 없이는 403, 다른 Host는 404여야 합니다. 기존 앱의 상태 확인도 반복합니다.
5. [전용 터널](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/)을 만들고 서버에서 전용 커넥터를 구동합니다. 터널 인증 정보는 서버에 제한된 권한으로 보관하고 Git, 작업 로그, SSM 명령 본문, 채팅에 넣지 않습니다. Access 정책이 적용된 뒤에만 `admin.heyiris.xyz`를 `http://127.0.0.1:8789`로 연결합니다. HTTP Host Header는 포트 없이 `admin.heyiris.xyz`입니다. 원본 IP를 가리키는 공개 DNS 레코드는 만들지 않습니다.
6. 외부 시크릿 창에서 페이지와 `/admin/runs/dashboard` 모두 인증 전에는 데이터를 반환하지 않는지 확인합니다. 허용한 계정의 PIN 로그인 후에만 화면과 API가 열리고, 미허용 계정은 거절돼야 합니다. 키 관리와 신고 삭제는 허용된 계정에서도 막혀야 합니다. 로그아웃 뒤 재요청도 확인합니다. 실제 PIN, 토큰, 원문은 테스트 보고서에 넣지 않습니다.

계정 활동을 배포할 때 전용 Nginx 허용 목록에 `/accounts.js`와 `/admin/runs/dashboard/accounts`를 반영합니다. 두 경로의 GET은 인증 전 차단되고 허용된 관리자만 사용할 수 있어야 합니다. 목록과 선택한 계정의 상세 조회 모두 저장하지 않도록 캐시를 우회합니다. 응답이나 주소를 로그로 수집하지 않습니다.

테스트 원문 설정을 사용하려면 [관리자 전용 Nginx](../deploy/dashboard.nginx.conf.example)의 정확한 경로 `/admin/runs/dashboard/inspect`도 반영합니다. 대시보드 사용자는 설정을 조회할 수 있고, 서버가 확인한 Access 이메일이 지정한 소유자와 일치하는 경우에만 변경할 수 있습니다. [끄는 방법](dashboard-records.md#테스트-중-실패지연-원문-보기)을 참고하세요.

## 회수와 복구

한 명의 접근을 회수할 때는 Access 정책에서 이메일을 삭제하고 해당 사용자 세션을 취소합니다. 서버 목록에서도 삭제한 뒤 API에 다시 적용합니다. 전체 접속을 차단할 때는 전용 터널 경로를 먼저 제거하고 커넥터를 중지합니다. 서버 허용 목록을 비워 재적용하고 전용 Nginx 설정만 해제합니다. 기존 IP 서비스, 다른 호스트와 기록 동의 상태는 변경하지 않습니다. AWS 조회 권한을 별도로 추가했다면 해당 전용 정책도 회수합니다.
