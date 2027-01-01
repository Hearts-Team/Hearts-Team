# 관리자 대시보드의 AWS 조회

[API](../app/core/dashboard_aws.py)는 CloudWatch 지표와 [진단 이벤트](run-logging.md#개발자-진단-로그)를 따로 조회합니다. 예를 들어 실행이 느려진 시각에 EC2의 CPU 크레딧이 떨어졌는지, EBS 대기열이 길어졌는지, 같은 실행의 모델 호출이 재시도됐는지 확인할 수 있습니다. 지표는 리소스 전체를 집계하므로 특정 실행이 부하를 일으켰다고 단정할 수 없습니다.

## 활성화

대시보드와 조회 API는 `admin.heyiris.xyz`에서 Cloudflare Access 인증을 거친 허용 목록의 계정만 사용합니다. API는 서버가 확인한 대시보드 조회 권한(`can_view_dashboard`)을 매번 검사합니다. Basic 인증 계정과 키 관리 권한으로는 열리지 않습니다.

AWS 조회의 기본값은 꺼짐입니다. 화면을 배포해도 AWS 권한이나 수집 설정은 바뀌지 않습니다.

1. [공용 서버의 진단 로그 전송](development.md#공용-서버의-진단-로그-전송)을 확인합니다. 기존 전송기는 서울 리전의 `/hearts/dev/runtime` 그룹과 `api` 스트림에 씁니다. `HEARTS_LOG_KEY_ID=1`이면 키 가명이 포함된 행은 전송되지 않습니다.
2. API가 사용하는 EC2 인스턴스 역할에 [아래 두 조회 권한](#조회-권한)을 준비합니다. API는 서버의 Boto3 자격 증명 체인을 사용합니다. 브라우저에서 AWS 자격 증명이나 역할을 받지 않습니다.
3. 공용 서버의 `/opt/hearts/.env`에 `HEARTS_DASHBOARD_AWS=1`과 아래 표의 필요한 설정을 넣습니다. [Compose](../docker-compose.yml)가 API 컨테이너에 전달합니다. 기존 `AWS_REGION`은 기본값이 `ap-northeast-2`이며 다른 서버 기능과 공유합니다.
4. 변경한 API 이미지와 Compose 파일을 함께 배포합니다. 환경만 변경했다면 [API 컨테이너를 다시 생성](development.md#내-활동-보관)합니다. CI는 호스트의 Nginx와 환경 파일을 변경하지 않습니다. 허용한 계정으로 [관리자 대시보드](https://admin.heyiris.xyz/)의 AWS CloudWatch 화면을 열고, 허용 목록에 없는 계정과 IP 직접 접속으로는 조회할 수 없는지 확인합니다.
5. 조회를 끄려면 `HEARTS_DASHBOARD_AWS=0`으로 바꾸고 API를 다시 생성합니다. 조회 권한도 회수하려면 전용 읽기 스택만 제거합니다. 호스트 로그 전송과 기존 보관 기간은 그대로 유지됩니다.

## 조회 권한

[기본 개발 스택](../deploy/dev.yml)의 `RuntimeLogWriter`는 전송 권한만 부여합니다. [조회 전용 템플릿](../deploy/dashboard-read.yml)은 기존 호스트 역할에 인라인 정책 하나를 추가합니다. 서울 리전에서 `hearts-dev` 스택의 논리 리소스 `HostRole`을 찾아 물리적 역할 이름을 `HostRoleName`에 지정합니다. ARN이나 GitHub 배포 역할을 넣지 않습니다.

기존 개발 스택과 분리한 `hearts-dev-dashboard-read` 스택의 변경 세트를 만듭니다. 이름이 지정된 IAM 정책을 검토하고 기존 역할에 같은 이름의 정책이 없는지 확인합니다. 변경 세트에는 `DashboardRead` 한 건만 있어야 합니다. 이 정책은 EC2 인스턴스, 네트워크, 배포 역할 또는 로그 보관 기간을 변경하지 않습니다.

EC2의 인스턴스 역할을 쓰는 경우 API 컨테이너가 IMDSv2에 접근할 수 있어야 합니다. [개발 서버 구성](development.md#기존-공용-서버에서-bedrock-활성화)에서 Bedrock 활성화 시 응답 홉 제한은 2입니다. 같은 역할을 사용하는 호스트 프로세스와 컨테이너에도 읽기 권한이 생기므로 접근 범위를 함께 검토합니다.

| 필요한 권한 | 범위 |
| --- | --- |
| [cloudwatch:GetMetricData](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/permissions-reference-cw.html) | `Resource`는 `*`, `aws:RequestedRegion` 조건은 해당 리전으로 제한합니다. 역할의 지표 조회 범위가 화면에서 사용하는 지표보다 넓다는 점을 검토합니다. |
| [logs:FilterLogEvents](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_FilterLogEvents.html) | 서울 개발 서버는 `arn:aws:logs:ap-northeast-2:<계정ID>:log-group:/hearts/dev/runtime:*`로 한정합니다. API는 `api` 스트림만 요청하며 마스킹 해제 권한이 필요 없습니다. |

이 화면은 EC2·EBS 목록, S3 객체, ECR 이미지, Bedrock 요청 본문을 읽지 않습니다. CloudWatch 조회에 [비용](https://aws.amazon.com/cloudwatch/pricing/)이 발생할 수 있습니다.

## 조회 범위

| 대상 | 추가 설정 | 표시 지표 |
| --- | --- | --- |
| Logs | 위 전송기와 고정 로그 그룹 | 수집 이벤트 수, 바이트 |
| ECR | 배포 저장소 `hearts-dev` | 이미지 가져오기 횟수 |
| EC2 | `HEARTS_DASHBOARD_EC2_INSTANCE`에 인스턴스 ID | CPU 사용률과 크레딧 잔량·사용량, 상태 검사 실패, 네트워크 송수신량, 인스턴스의 EBS IOPS·처리량 초과 여부 |
| EBS | `HEARTS_DASHBOARD_EBS_VOLUME`에 볼륨 ID | 대기열 길이, 읽기·쓰기 횟수와 바이트 |
| EBS 연결 | 위 두 ID가 모두 필요 | 평균 읽기·쓰기 지연, IOPS, 처리량, IOPS·처리량 초과 여부와 I/O 정체 여부 |
| Bedrock | `HEARTS_DASHBOARD_BEDROCK_MODEL`에 CloudWatch의 `ModelId` 값 | 호출, p95 지연, 호출 제한, 클라이언트·서버 오류, 입출력·캐시 읽기·쓰기 토큰, 추정 할당량 소비 |
| S3 | 기존 `HEARTS_FILES_BUCKET`을 사용 | Standard 클래스 바이트, 전체 클래스 객체 수. [저장소 지표](https://docs.aws.amazon.com/AmazonS3/latest/userguide/metrics-dimensions.html)에는 이전 버전도 포함될 수 있습니다. |

서버 설정에 없는 선택 항목은 조회하지 않습니다. 지표만 보려고 `HEARTS_FILES_BUCKET`을 추가하거나 변경하면 [채팅 첨부 설정](development.md#채팅-첨부-저장소)까지 바뀝니다.

- 시계열은 5분 단위입니다. `*Check`와 `StatusCheckFailed`의 최댓값 1은 해당 구간에 문제가 감지됐다는 뜻입니다. Bedrock의 `EstimatedTPMQuotaUsage`는 5분간의 추정 소비량 합계입니다. S3는 선택한 시간과 별도로 최근 3일의 일별 지표를 요청합니다.
- 데이터가 없으면 시계열이 비어 있습니다. 0으로 대체하지 않습니다. 리전·차원 조합과 실제 지표 게시 여부를 확인합니다.
- 최대 35개 지표를 두 번 이내의 `GetMetricData` 요청으로 조회합니다. 각 요청은 최대 10,000개 관측값을 받으며 다음 페이지가 있으면 `partial`로 표시합니다.
- API 프로세스 하나에서 AWS 조회를 두 건까지 동시에 처리합니다. 두 건 모두 진행 중이면 추가 요청은 HTTP 429로 거절합니다.

## API 확인

`GET /admin/runs/dashboard/aws?hours=6&errors_only=true`는 최근 6시간의 리소스 지표와 해당 기간의 오류·경고·지연 이벤트를 반환합니다. 관리자 도메인의 프록시가 `/admin`을 제거해 서버의 `/runs/dashboard/aws`로 전달합니다. 응답은 `Cache-Control: no-store`입니다.

- `hours`는 1~24 사이의 정수이며 기본값은 6입니다. `run_id`에 실행 UUID를 지정하면 해당 실행의 이벤트만 봅니다. 두 로그 필터 모두 리소스 지표에는 적용되지 않습니다.
- `GET /admin/runs/dashboard/aws?days=7&step=llm.chat`은 리소스 지표를 조회하지 않고 실행 로그만 반환합니다. `days`는 오늘을 포함해 1·7·14·30일 중 하나입니다. 시작은 첫날 한국 시간 자정이고 끝은 최초 조회 시각인 `observed_at`입니다. `hours`와 함께 쓸 수 없습니다.
- `days` 조회에서 `run_id` 대신 `step`으로 집계 단계 하나를 지정할 수 있습니다. [집계 단계 목록](../app/core/metrics.py)의 `STEPS`에 있는 값만 허용합니다. 응답의 `logs.step`은 실제로 검색한 범위입니다. 진단 로그에 응답 형식이 없어 `llm.mobile_use`는 `llm.mobile_plan`, `llm.mobile_route`는 `llm.tool_select` 역할 전체를 보여 줍니다. 진단 로그에서 이름을 구분하지 않는 도구는 `tool.other`로 묶입니다. 단계를 지정하지 않으면 `logs.step`은 `null`입니다.
- `errors_only=true`는 `failed`, `warning`, `deferred`, `exhausted`, `throttled`, `queue_timeout`, `interrupted` 상태와 도구의 실패·부분 실패 또는 오류 코드가 있는 이벤트를 찾습니다.
- 요청마다 로그를 최신순으로 최대 3쪽, 쪽당 최대 100건 읽습니다. 같은 응답 안에서 중복된 `run_id`·`segment_id`·`sequence` 조합은 한 번만 표시합니다. 여러 응답을 합칠 때도 이 조합으로 중복을 제거합니다. 표본 건수를 전체 실패율 계산에 쓰지 않습니다.
- `logs.truncated=true`면 더 오래된 결과가 있을 수 있습니다. `days` 조회에서 `logs.cursor`가 있으면 최초 요청의 필터를 그대로 유지하고 `cursor`를 추가해 같은 기간을 이어 읽습니다. 이벤트가 비어 있어도 다음 쪽이 올 수 있습니다. 커서가 없으면 이어 읽을 수 없습니다.
- 서버는 AWS 토큰 대신 임의의 커서를 발급합니다. 커서는 발급받은 관리자와 리전, 조회 조건에 한해 5분간 유효합니다. 프로세스마다 최대 256개를 유지하므로 재시작, 다른 프로세스로 연결, 용량 초과로 더 일찍 만료될 수 있습니다. HTTP 410이면 첫 쪽부터 다시 조회하고, HTTP 422이면 조회 조건을 확인합니다.
- [진단 이벤트](privacy.md#실행-로그)는 고정 스키마와 허용 필드를 검증한 뒤 반환합니다. `run_id`로 대조해도 원문 열람은 [개선용 사용 기록](privacy.md#개선용-사용-기록)의 별도 동의와 보관 범위를 따릅니다.

`metrics.status`와 `logs.status`를 각각 확인합니다. `ok`는 조회 완료, `partial`은 일부 결과 누락 또는 검증 탈락, `disabled`는 기능 꺼짐, `denied`는 자격 증명이나 권한 부족, `unconfigured`는 리전 설정 오류나 대상 없음, `unavailable`은 연결 실패 등으로 조회하지 못한 상태입니다. 한쪽이 실패해도 다른 쪽의 결과는 유지합니다.
