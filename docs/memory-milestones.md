# Memory & Consistency 마일스톤과 구현 이슈

**로컬 검토안 v10 · 기준 `95e1956` · 2026-12-25**

[실험 설계](memory-experiments.md) · [제품 요구사항](memory-requirements.md) · [조사 근거](goal-issue-research.md) · [공통 실행 규격](#공통-실행-규격-v2)

처음 할 일은 MC-26과 MC-27이다. 두 건은 실험 도구를 기다리지 않는다. 같은 파일을 고치므로 구현은 순서대로 통합한다. 별도로 MC-22부터 시작해 세 사람의 기록을 입력하고 채점까지 연결한다. 실험 환경의 첫 성과는 규모가 아니라 **실제로 발견한 오류를 한 번 고치고 같은 조건에서 다시 비교할 수 있는가**다. 성능 개선을 입증하지 못하면 현행을 유지한다.

[개인화 여섯 단계](memory-experiments.md#개인화의-목표와-지속적-적응) 중 6단계가 장기 목표다. 개발 과정의 개선과 사용자별 제안의 적응을 서로 다른 결과로 검증한다.

## 마일스톤과 종료 조건

| 구분 | 필요한 결과 | 이슈 |
| --- | --- | --- |
| S · 현재 노출 차단 | 새 요청의 선택·추출 입력, 처리 안내, 재개할 때 다시 쓰는 옛 안내에서 만료·삭제 원문이 빠진다. 승인을 기다리는 동안 만료되거나 다른 대화에서 지운 기억이 저장된 메시지로 다시 전송되는 경로는 남으며 MC-07에서 막는다. | [MC-26](#mc-26--이번-주만-바꾼-시간이-끝나면-새-기억을-고를-때도-평소-설정만-쓴다), [MC-27](#mc-27--잊어-달라고-한-내용을-처리-안내나-재시작한-답변에서-되풀이하지-않는다) |
| M0 · 실험 한 번 완주 | 세 사람의 원본에서 답변과 채점까지 재생하고 오답 위치를 맞힌다. | [MC-22](#mc-22--제품-코드를-바꾸지-않고-memory-구현을-바꿔-끼우고-정답-유입을-막는다), [MC-03](#mc-03--전용-postgresql에서-사건을-재생하고-새-프로세스로-같은-기억을-읽는다), [MC-21](#mc-21--세-사람의-기록을-처음부터-재생하고-같은-질문의-서로-다른-답을-관찰한다), [MC-05](#mc-05--의도한-오답을-주입해-최초-실패-단계와-실제-적용을-구별한다) |
| M1 · 첫 수정과 재비교 | 실제 DB의 실패를 줄여 한 원인을 고치고 재시작·정상 짝으로 반증한다. 다음 실험 또는 중단 이유가 남는다. | [MC-19](#mc-19--실제로-잊은-기억이-되살아나는지-확인하고-실패를-최소-사례로-줄인다), [MC-30](#mc-30--재현된-한-가지-고장만-고쳐-정상적인-재등록은-살린다), [MC-20](#mc-20--같은-사람에게서-얻은-개선인지-판정하고-최신-기록으로-복원한다), [MC-25](#mc-25--남은-실패를-중복-없는-다음-실험-한-건으로-연결한다) |
| M2 · 정답과 자연어 | 인물 수를 늘려도 정답을 다시 계산할 수 있고 분할 간 계보가 겹치지 않는다. | [MC-04](#mc-04--같은-사람의-기록을-바꿔-가며-그때-알-수-있던-답을-만든다), [MC-29](#mc-29--단서가-하나-바뀌면-답이-왜-달라지는지-한국어-기록만으로-검증한다) |
| M3 · 시스템 비교 | 현행·원본 검색·독립 구현을 같은 질문에 대조하고 표본과 비용 한도를 산정한다. | [MC-06](#mc-06--원본-검색과-현행-hearts를-같은-사건부터-비교하고-독립-구현을-추가한다), [MC-28](#mc-28--개선을-알아볼-인원과-감당할-비용을-먼저-정한다) |
| M4 · 기억의 생애 | 출처·주체·정정·예외·잊기를 보존하고 사용자가 직접 바로잡는다. | [MC-07](#mc-07--계정을-바꾸거나-답변을-재개해도-지금-허용된-기억만-사용한다), [MC-31](#mc-31--같은-대화나-메일이-두-번-와도-해당-계정에-한-번만-기억한다), [MC-32](#mc-32--내가-말한-친구의-취향을-내-취향으로-저장하지-않는다), [MC-08](#mc-08--옛-알림이-늦게-와도-고친-번호와-지운-기억이-돌아오지-않는다), [MC-33](#mc-33--기억이-만-건이어도-짧은-정정과-잊어-달라는-말을-놓치지-않는다), [MC-34](#mc-34--내가-기억의-출처를-확인하고-직접-고치거나-잊게-한다) |
| M5 · 근거를 찾아 사용하기 | 검색·근거 배치·답변을 비교하고 선정 결과가 있을 때만 집단 탐색을 검토한다. | [MC-09](#mc-09--같은-수의-기억을-읽고도-표현이-다른-단서를-함께-찾는지-비교한다), [MC-10](#mc-10--기억의-양과-순서를-바꿔도-중요한-단서와-충돌-양쪽을-보존한다), [MC-11](#mc-11--기억과-확인-수단에-따라-추천확인-제안승인-대기가-맞게-달라지는지-채점한다), [MC-36](#mc-36--현행과-원본-검색을-모두-상대로-실제-품질-비교를-실행한다), [MC-23](#mc-23--질문을-나누거나-사건을-연결해야만-찾는-근거가-제안을-바꾸는지-확인한다) |
| M6 · 배경 정리와 패턴 발견 | 기회가 있을 때의 선택·상황별 차이·변화를 찾아, 근거가 사라지면 결론도 거둔다. | [MC-24](#mc-24--여러-달에-걸친-선택을-모아도-예외를-빠뜨리거나-취향으로-단정하지-않는다), [MC-16](#mc-16--배경-작업이-멈춰도-방금-바꾸거나-지운-정보를-다음-답부터-반영한다), [MC-41](#mc-41--선택할-기회와-실제-선택을-나눠-반복상황-차이변화의-정답을-만든다), [MC-42](#mc-42--반복되는-선택과-상황별-차이-최근-변화를-구분하고-잘못된-해석을-거둔다), [MC-43](#mc-43--자주-본-사례만-맞히는-구현과-실제-패턴을-구분하는-구현을-대조한다) |
| P · 선제 제안용 근거 | 개입 여부와 무관하게 확인된 근거·반대 근거·미확인을 구분한다. | [MC-35](#mc-35--선제-요청에-유효한-근거와-반대-근거를-함께-준비한다) |
| A · 사용자 반응과 지속적 개인화 | 반응을 같은 상황에만 반영하고, 다음 제안의 적절성이 실제로 달라지는지 새 인물로 판정한다. | [MC-37](#mc-37--어떤-제안에-대한-반응인지-확인하고-정정철회까지-연결한다), [MC-38](#mc-38--같은-제안에-다른-반응을-보인-두-사람의-다음-선택을-독립적으로-시험한다), [MC-39](#mc-39--같은-상황의-선택만-다음-제안에-반영하고-생각이-바뀌면-따라간다), [MC-40](#mc-40--같은-사용자에게서-다음-선택을-더-잘-예측했는지-검증한다) |
| J · 선제 제안 공동 검증 | Memory의 근거 준비와 Proactivity의 개입 판단을 나눠 채점하고 실제 연결 여부를 공개한다. | [MC-44](#mc-44--구독재입고회식에서-같은-사건의-근거가-달라지는-대조를-만든다), [MC-45](#mc-45--공동-검증-제안-제안할-때와-기다리거나-침묵할-때를-실제-연결에서-구분한다) |
| K · 외부 변경의 일관성 | 원본의 실제 적용을 측정하고 장애 중 중복 실행과 덮어쓰기를 막는다. | [MC-12](#mc-12--일정-변경-요청이-도착한-횟수와-실제-적용된-횟수를-따로-기록한다), [MC-13](#mc-13--같은-승인이-여러-worker에-도착해도-한-번만-실행한다), [MC-14](#mc-14--승인한-버전이-달라지면-일정-변경을-멈춘다), [MC-15](#mc-15--응답이-사라지거나-서버가-멈추면-재전송하지-않고-원본부터-확인한다) |
| M7 · 규모와 운영 한계 | 연간 127.5만 원본 부하에서 품질·지연·비용·정정 반영을 분리한다. | [MC-17](#mc-17--연간-원본-127만-5천-건에서-언제-근거가-빠지고-갱신이-밀리는지-찾는다) |
| M8 · 제품 합격 | 새 자료로 제품 전체를 판정한다. 실패는 비공개 정답을 옮기지 않고 다시 조사한다. | [MC-18](#mc-18--봉인한-다섯-장면에서-근거와-실제-행동까지-맞는지-판정한다) |
| D · 발표 별도 진행 | 회식 예약을 먼저 제안하고 확정 뒤 멈춘다. 12/28 리허설과 12/30 발표의 기억을 격리한다. | [MC-01](#mc-01--회식-약속은-있지만-예약한-기록이-없을-때만-먼저-제안하는지-판정한다), [MC-02](#mc-02--며칠-전-회식-약속을-단골-기억과-연결하고-확정-뒤에는-다시-제안하지-않는다) |

**기준 버전.** 아래 경로 설명은 `95e1956` 기준이다. 이 커밋에는 일정 변경의 [모듈 간 호출 규격](runtime-actions.md)이 포함된다. `Run._execute`는 `bedrock`과 `openai` 모드에서 Memory를 호출하므로 오프라인 시험에서는 두 공급자의 전송을 모두 차단한다. `dev`가 더 나아갔으면 구현 전에 해당 이슈가 인용한 파일의 변경부터 확인한다.

**읽는 법.** 번호는 우선순위가 아닌 고정 참조다. 실제 시작 조건은 각 이슈의 선행 목록이다. M0 뒤에는 M1과 M2를 병렬로 진행한다. M1은 결정적인 저장 오류를 다루므로 M2의 한국어 검수, M3의 모델 비교·인원 산정, M7의 연간 전량 실행을 기다리지 않는다. M1의 설계 검증이 곧 모델 품질 개선은 아니다. MC-36은 M3 이후 MC-28의 계획을 먼저 확정하고 MC-20의 품질 비교를 실제로 실행하거나 미실행 사유를 기록한다. 이후에도 MC-19·30·20·25에서 필요한 단계만 다시 쓴다. 실험군을 바꾸면 비교 계획과 선정 자료도 새로 만든다. 새 방식 제안은 기존 실패 수정으로 위장하지 않는다. 해당 이슈가 검수한 정상·반례 묶음과 실제 변경 커밋을 MC-30 형식으로 제공하고 MC-20에서 다시 비교한다. 검증할 실패가 없으면 이를 기록하고 강제로 결함을 만들지 않는다.

K는 로컬 외부 서비스 대역으로 진행하는 독립 작업이다. MC-13의 `OperationStore` 메서드 4개는 규격이 정해져 있어 MC-03의 `db test`가 있으면 MC-12를 기다리지 않고 먼저 구현할 수 있다. 경합 시험과 완료 판정은 MC-12 뒤에 한다. 실서비스 일정 수정 기능이 구현됐다는 뜻이 아니다. P와 MC-44는 Memory의 읽기·근거 검증이다. J의 MC-45는 유종건님과 개입 조건과 실제 진입점을 합의한 뒤 진행할 공동 시험이다. 담당자에게 자동 배정하지 않는다. 팀 경로가 없어도 최초 비교와 Memory 시험은 진행할 수 있다. D는 단기 발표를 맡은 세션의 선택에 따른다. 장기 목표에서 다섯 필수 장면을 빼거나 머그컵 환불을 실제로 진행하지 않는다.

## 목표와 확인할 증거

| 제품과 개발 목표 | 통과 증거 | 책임 이슈 |
| --- | --- | --- |
| 구현 전체를 바꿔도 공정하게 비교 | 동일 원본·답변 모델로 독립 구현 추가, 행동·근거 점수 분리 | MC-22·21·05·06·36 |
| 사실과 해석을 구별하는 가상 세계 | 원인 하나만 뒤집은 쌍, 시간 경과만으로 달라진 상태, 한국어 독립 검수 | MC-04·29 |
| M1–M6 기억 획득·정정·유효성 | 실제 수신부터 재시작·삭제·사용자 수정까지 원본과 대조 | MC-26·27·07·31·32·08·33·34 |
| C1–C4 필요한 근거와 R1–R4 행동 | 중간 사실 단독 질의와 원질의, 한도별 누락, 실제 답변·안전 판정 | MC-09·10·23·11·35 |
| 장기 기억과 비용 | 요약을 제거한 대조, 뒤늦은 작업의 부활 방지, 갱신 지연 분포 | MC-24·16·17 |
| K1–K4 변경 일관성 | 실제 적용 이력과 장애 후 원본 대조 | MC-12·13·14·15 |
| 한 실패를 다음 개선으로 연결 | 최초 실패·수정 전후·정상 짝·새 인물·복원 결과·후속 초안 또는 중단 이유 | MC-03·19·30·28·20·25 |
| 4단계 패턴 발견 | 같은 빈도·다른 기회, 상황 비교, 변화·정정 대조 | MC-41·42·43 |
| 5단계 선제 판단 | Memory 근거 통과와 공동 개입 판정을 따로 기록 | MC-35·44·45 |
| 사용자별 지속적 적응 | 실제 노출·선택·보류·철회, 이력만 다른 대조, 새 인물에서 다음 선택과 과잉 제안 | MC-37·38·39·40 |
| 제품 전체 | 평가자가 보관한 미사용 자료에서 다섯 장면·변형·금지 사례 판정 | MC-18 |

민감정보 동의와 물리 삭제 정책은 별도 #68·#69에서 정한다. 실험이 이 결정을 대신하지 않는다. 실제 팀 작업을 등록할 때는 본문에 해당 이슈 한 건과 다음 실행 경계를 넣는다. D·S를 제외한 이슈에는 공통 실행 규격도 같은 버전으로 첨부한다. 독립 세션은 실행 전에 선행 산출물의 버전을 확인한다. 이 문서의 체크박스는 구현 요건이며 진행 현황이 아니다.

**실행 경계:** 기준 `95e1956`, Python 3.12 이상, 루트에서 실행. 새 경로·인터페이스는 이 이슈 또는 선행 작업에서 만들 제안이다. `tools/memory_lab/`은 제품을 호출하며 역방향 의존은 금지한다. `$RUN`은 실행별 저장소 밖 임시 디렉터리다. 가상 자료만 사용하고 실통화·실계정·배포·공용 DB·#68과 #69의 정책 변경은 금지한다. 외부 비용이 생기는 시험은 별도 승인 전 미실행으로 표시한다. 공통 계약 변경은 담당자 합의 후 호출부·대역·관련 문서를 같이 바꾼다. 필수 검증 명령은 종료 코드 0과 대상 사례 전체 실행이 모두 필요하다. 선행 이슈는 명시된 결과를 제공한 뒤 시작한다. 다른 세션은 선행 결과의 실제 경로·해시를 확인한 뒤 시작한다. 누락된 결과를 대역으로 대체해 통과시키지 않는다. 공용 서버에 Memory를 켜지 않는다. 승인, 병합, 정책 결정, 배포는 실험 결과의 부수 효과가 아니다.

### 공통 실행 규격 v2

로컬 Docker PostgreSQL 전용. MC-03 이후 DB를 쓰는 통합 시험은 `HEARTS_TEST_DATABASE_URL`로 별도 localhost 테스트 DB `hearts_memory_lab`에 연결한다. 공용/일반 DB나 메모리 대체는 거부한다. `$RUN`은 실행별 비어 있는 임시 디렉터리다. JSONL은 UTF-8 한 줄 한 객체다. 모든 시각은 시간대 포함 ISO 8601, 유효 구간은 시작 포함·끝 제외다. Scope는 `user_id`, `assistant_id`, `account_id`(UUID 또는 마지막 필드만 null) 전체 일치다. ID 예시 A·B·P1 등은 가상 식별자 약칭이다.
 `$DATA`는 검증한 불변 입력, `$RUN`은 최초 실행 시 비어 있고 후속 단계는 자신의 결과만 쓴다. CLI 제안은 모두 `uv run --locked python -m tools.memory_lab <명령>` 형태다. 실제 PostgreSQL 필수 시험은 `db test -- <pytest 인자>`로 격리한다. 오프라인 대역은 연결·재현성만 입증한다.

- **교체 지점.** `tools/memory_lab/adapters.py`에서 `async with open_adapter(variant, scope, run) as adapter`로 새 사례의 전용 상태를 연다. run은 실행 ID·공개 설정·전용 자원 핸들만 가진다. `await adapter.ingest(event: Event, *, at) -> None`은 도착 시각에 반영을 끝낸다. `await adapter.context(task: Task, *, at) -> Context`는 그 시점의 읽기다. 두 함수 모두 다른 Scope는 거부한다. 조회 자체는 쓰지 않는다. 질문을 학습할 때는 별도 발화 사건 한 번으로 보낸다. 호출자에게 중복 제거를 맡기지 않는다. `capabilities`에 지원 출처·영속성·출처 추적·토큰 예산 제어를 선언한다. 조회 실패와 미지원을 빈 Context로 위장하지 않는다. 단계가 안 보이는 구현도 최종 행동은 비교하고 모르는 내부 원인은 `unknown`이다.
- **경로.** `none`은 빈 결과, `all`은 그때 허용된 원본 전부, `raw_bm25`는 추출 전 원문 검색, `hearts`는 공통 안전 수정이 적용된 기준 커밋, `oracle`은 평가자만 만든 최소 충분 원문이다. 이름과 구현 커밋을 함께 고정한다. `recent`는 외부 구현처럼 독립 등록하는 시험 대조군이다. 후보는 별도 이름을 쓴다. 실험이 기각·보류·미완료이면 현행을 유지한다. 제품 설정 변경은 별도 결정이다.
- **묶음.** `manifest.json`의 `version=2,run_id,commit,seed,clock,split,generator,grader,model,prompt,index,variant,k,token_limit,repeat,hashes`를 기록한다. 입력을 만들 때 미정인 실행 조건은 null이다. 실행할 때는 입력을 고치지 않고 조건을 채운 사본을 그 실행의 `observed/manifest.json`에 쓴다. `hashes`는 활성 파일 각각의 상대 경로와 파일 바이트의 SHA-256이다. 아래 events·queries·gold·cases·states 파일은 필수다. 해당 실험의 보조 입력도 포함한다. `tools/memory_lab/schema.py`의 `validate_run(root: Path)`, `iter_rows(path, model)`이 공통 진입점이다.
- **공개 입력.** `input/events.jsonl`: `case_id,seq,arrived_at,event`(기존 Event). 대화는 `source=conversation,event_type=utterance,payload.text`. 대화가 아닌 행의 `event.event_id`는 `app/integration/collect.py:event_id(scope, source, change)`가 같은 행의 scope·source·event_type·resource_id·revision에서 계산한 값과 같아야 한다. 정답과 관측도 이 ID를 쓴다. 도착 순번 seq는 1부터, 발생 시각은 `event.occurred_at`이다. `revision`은 사전식 순서가 아니다. `input/queries.jsonl`: `case_id,query_id,scope,at,through_seq,text,trigger`(user·scheduled·proactive). 질의의 해당 접두 구간까지만 전달한다. `input/memories.jsonl`의 `case_id,scope,event_id,memory`는 고정 저장 상태에서 검색만 비교할 때 쓰며 전체 경로 적재를 대신하지 않는다. 실행자는 해시·정답·미래 사건을 받지 않는다.
- **비공개 정답.** 질의별 `private/gold.jsonl`: `case_id,query_id,facts,evidence_sets,forbidden,expected,effects`. facts는 유효 사실 ID, evidence_sets는 대안 사건 UUID 목록의 배열로 한 묶음이 온전해야 하며 `[]`는 근거 없음이다. forbidden은 금지 UUID다. `expected={kind,args}`는 단일 행동이다. kind는 `propose,ask,abstain,execute,inform` 중 하나. args 키는 `action,place,phone,at,party,offer_check,missing,reason,target,value`로 제한한다. 시각은 ISO 8601, 인원은 양의 정수, offer_check는 불리언, missing은 부족한 필드명 배열이다. 질문은 missing, 보류는 reason, 실행은 action·target, 안내는 value를 필수로 한다. 제안은 action과 해당 장면의 필수 인자를 함께 비교한다. 예: `{"kind":"propose","args":{"action":"call","place":"가","phone":"P3","party":6,"at":"2026-12-30T12:00:00+09:00"}}`. 자유 답변의 동등성은 별도 검수한다. `effects`는 실제 Hearts 적용만 `{operation_id,tool_name,target,changes}`로 기대하는 중복 보존 목록이다. operation_id는 서버 UUID와 일대일 대응하는 `op_ref`다.
- **검수 전용.** `private/cases.jsonl`은 `case_id,person_id,lineage_id,template_family,profile,scene,pair_id,axes,counts`다. `private/states.jsonl`은 `case_id,query_id,through_seq,at,collect_ids,store_sets,active,excluded,context_excluded,derivation`이다. active의 각 행은 `fact_id,subject,predicate,value,speaker,source_ids,valid_from,valid_to,supersedes`. predicate는 `phone,regular_place,preference,summary_time,order_status,booking_time,availability,owner,price_limit,size,subscription,safety,reminder,payment` 중 하나다. excluded는 사유가 딸린 금지 사건, context_excluded는 최종 전달에서만 뺄 사건 ID, derivation은 중간 상태를 얻은 근거와 규칙이다. 제품에는 검수용 사실 ID를 심지 않는다.
- **관측.** `observed/trace.jsonl`: `case_id,query_id,stage,ids,status,detail`. stage는 collect·store·retrieve·context·model·decision·effect, ids는 연결 가능한 사건 UUID다. `detail`은 객체이며 공통 키는 `call_id,parent_id,phase,at,through_seq,attempt,reason`이다. 관측을 만드는 명령(`replay`, `pilot`)이 처음부터 이 키를 쓰고 해당 없거나 모르는 값은 null로 둔다. 모델 호출의 phase는 `selection,extraction,answer` 중 하나다. 이슈별 추가 키는 허용한다. `report/scores.jsonl`: `case_id,query_id,variant,status,first_failure,evidence_ok,outcome_ok,violations`(pass·fail·not_run·unjudged). 방식·반복별 디렉터리를 분리한다. 보고서는 `report/mcXX.json`. MC-18·20의 공개 `findings[]`는 `ref,requirement_id,first_failure,violation,is_required_scene,signature,bundle_id,affected,eligible`이다. 비공개 원문·정답·개인 식별자를 옮기지 않는다. 봉인 자료를 개발에 다시 넣지 않는다.
- **생성·비교.** `generate --spec "$SPEC" --run "$DATA"`는 `version=2,seed,clock,split,profile,people,scenes,cohort`를 읽는다. `dev,selection,sealed`는 사람·계보·표현 틀이 달라야 한다. `replay --input "$DATA" --run "$RUN"` 후 `grade --input "$DATA" --run "$RUN"`을 실행한다. `plan.json`의 `primary_metric,axis,allowed_diff,minimum_effect,people,seed,repeats,limits,split_hashes,required_suites,model,prompt,k,token_limit`은 판정 전 확정한다. 인물별 반복을 독립 인물로 세지 않는다. 비용이 생기면 별도 승인과 상한이 필요하다.
- **제품 읽기.** `await MemoryStore.load_active(*, at)`는 키→Memory, MC-08의 `await MemoryStore.active_facts(*, at)`는 같은 키→ActiveFact다. 후자는 `fact_id,scope,memory,event_ids,source,resource_id,revision,speaker_id,subject_id,predicate,value,attribution,occurred_at,arrived_at,valid_from,valid_to,supersedes,overrides`를 갖는다. event_ids는 근거 UUID 튜플이다. 저장 키와 정답 키를 혼동하지 않는다. 외부 구현에 이 내부 구조를 강제하지 않는다.

## 이슈별 구현과 검증

### MC-26 · 이번 주만 바꾼 시간이 끝나면 새 기억을 고를 때도 평소 설정만 쓴다

S · 선행: 없음

**목적과 근거:** `app/memory/conversation.py:use_memory`는 `MemoryStore.load()`의 전체 목록을 선택과 학습에 나눠 준다. `app/memory/retrieval.py:build_context`는 만료된 행을 빼지만 `_learn → app/memory/extraction.py:extract`는 그 행의 원문까지 보낸다. 지난주 예외 때문에 오늘 같은 말을 다시 해도 이미 기억한 것으로 판단할 수 있다. M4·C1·M8의 사용 금지부터 고친다. 물리 삭제 정책은 #69의 범위다.

**입력과 결과:** 서울에서 2026-12-24에 “이번 주만 10시”를 들었고 `Statement.expires_on=2026-12-27`이면 새 `expires_at`은 `T=2026-12-28T00:00:00+09:00`이다. `T−1µs`에는 평소 9시와 예외 10시가 모두 후보이고 `T`부터는 9시만 남는다. 이미 시각으로 저장된 값은 `23:59:59.999999`라도 옮기거나 날짜로 재해석하지 않는다.

**구현 체크리스트**

- [ ] `app/memory/store.py`에 `MemoryStore.load_active(*, at: datetime) -> dict[str, Memory]`를 비동기로 추가한다. 시각에 시간대가 없으면 거부한다. `task.scope`의 정확한 namespace에서만 읽고 저장 키와 순서를 보존한다. `expires_at is None or at < expires_at`인 행만 반환한다. `PAGE=500`의 offset과 종료 조건은 필터 전 행 수로 계산한다. 기존 `load()`는 원본 점검용으로 남긴다.
- [ ] `use_memory`에서 주입 가능한 시계로 한 번 정한 시각과 유효 목록을 선택·학습에 함께 전달한다. 실제 시계는 서울 시간으로 날짜를 계산하고 동일 순간의 UTC 표현과 비교 결과가 같아야 한다. 날짜형 `expires_on`만 마지막 날 **다음 날 서울 00:00 미만**으로 바꾼다. 지난 날짜 거부와 무기한은 유지한다. `tests/memory/test_conversation.py:143`의 기존 마지막 순간 기대값도 바꾼다.
- [ ] 직접 호출하는 `examples/memory.py`, `examples/memory_scenes.py`의 `build_context` 보호를 유지한다. `extract`도 직접 받은 만료 행을 보내지 않는다. `Selection`은 `goal,constraints,memories`를 받아 번호를 고르고 `Extraction`은 `today,message,memories`로 저장·삭제를 판단한다. 둘 다 전송 번호는 1부터다. `Changes.forget`은 전송 번호를 원래 인수의 0부터 시작하는 위치로 되돌리고, `_learn`은 그때의 키를 지운다. 다시 조회한 배열로 치환하지 않는다.

**실험과 반례:** `checkpoint.memory_storage()`와 `tests/memory/test_conversation.py:Script.seen`으로 두 요청을 이름별로 파싱한다. 만료 X·유효 Y·유효 Z 순서에서 `forget=[1], asked=True`면 Y만 지워야 한다. 전부 만료면 `Selection`은 0회지만 새 사용자 발화의 `Extraction`은 빈 후보로 1회다. 첫 500건 만료 뒤 501번째 유효, 명시 시각 경계 전·정각·후, UTC 동시각, 기간 없는 기록을 검증한다. 조회·선택 실패를 빈 결과로 바꾸지 않고 추출만 실패하면 `FAILED_NOTE`와 유효한 Context를 돌려준다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc26.py` (신설, 제품 코드만 호출). `HEARTS_TEST_DATABASE_URL`을 해제하고 `uv run --locked pytest -q tests/memory/test_retrieval.py tests/memory/test_conversation.py -k 'expiry or expired or forgetting or failed_saving'`도 실행한다. 실험 도구·DB·Bedrock 없이 실행한다.

**완료 증거:** 시각별 원본 키, 두 요청의 번호와 키, 반환 Context, 삭제 후 잔존 키를 가상 표지로 대조한 표와 pytest 결과를 남긴다. 경계 뒤 만료 노출·오삭제·유효 키 누락·예상 호출 누락은 각각 0건이다. 고른 뒤 승인을 기다리다 만료된 기억의 재전송은 MC-07의 범위로 남겨 보고한다.

### MC-27 · 잊어 달라고 한 내용을 처리 안내나 재시작한 답변에서 되풀이하지 않는다

S · 선행: 없음

**목적과 근거:** `app/memory/conversation.py:_learn`은 삭제한 원문을 JSON으로 `Turn.note`에 넣는다. `app/runtime/runs.py:Run._execute`가 이를 업무 제약에 붙이고 `_save`가 `RunRecord.memory_note`에 저장한다. Context만 비워도 모델은 원문을 다시 본다. 또 `forget` 뒤 `remember`가 실패하면 현재 예외 처리에서 지운 목록까지 사라져 이미 선택한 기억이 살아난다. 둘 다 M5 위반이다.

**입력과 결과:** 가상 기억 X·Y 중 “첫 번째 취향은 잊어 줘”로 X를 지운다. 요청문에는 X의 고유 표지를 넣지 않는다. 삭제 대상을 식별하기 위해 **삭제 전** 읽은 요청과 이후 전송을 구분한다. 성공 안내는 예를 들어 “기억 1건을 삭제했습니다”로 충분하다. 같은 턴부터 X의 원문·출처·저장 키는 안내, 업무 제약, 답변 입력에 없고 함께 고른 Y는 남는다.

**구현 체크리스트**

- [ ] `_learn`은 원문 배열 대신 처리 종류와 확정 건수로만 안내를 만든다. 저장 쪽 원문도 넣지 않는다. 부탁이 없으면 `""`, 대상이 없으면 `NOTHING_NOTE`, 추출·저장 실패는 실패 안내로 구분한다. 저장과 삭제가 섞이면 각각의 실제 성공만 알리고 미확정 결과를 성공이나 전체 미처리라고 단정하지 않는다.
- [ ] `app/memory/store.py:MemoryStore.forget`은 키별 `adelete`를 순차 실행한다. 삭제와 후속 저장의 예외를 분리하고 부분 실패 때는 대상 키를 다시 읽어 잔존 여부를 확인한다. 확인할 수 없으면 답변을 중단한다. `use_memory`는 두 작업이 끝난 뒤 확정 삭제분을 선택 결과에서 뺀다. 선택 실패는 계속 전파한다. 삭제 전에 시작한 선택이 늦게 끝나도 되돌리지 않는다.
- [ ] `note is None`은 미처리, 빈 문자열도 처리 완료다. `use_memory(note=…)`와 `Run.restore` 양쪽에서 허용한 고정 안내·건수 형식만 재사용한다. 예전 원문 포함 문자열이나 알 수 없는 형식은 재저장 전에 비식별 처리하고 재학습하지 않는다. `app/runtime/graph.py:AgentRuntime._invoke`가 새 입력 대신 체크포인트의 메시지를 쓰는 경우도 검사한다. 구형 제약을 안전하게 분리할 수 없으면 모델·도구 재개 전에 중단 사유를 알린다. 승인 대기 중 복원도 우회시키지 않는다.
- [ ] `tests/memory/test_conversation.py:test_words_from_one_conversation_reach_a_new_one_until_forgotten`의 `third.note` 원문 요구를 삭제 안내 존재와 원문 부재로 바꾼다. `test_restart_does_not_save_the_same_words_twice`처럼 저장소를 다시 열고 `restore_runs`를 거친다.

**실험과 반례:** 선택 선완료·삭제 선완료를 이벤트로 고정한다. 두 번째 삭제 실패, 삭제 후 저장 실패, 삭제 전 추출 실패, 대상 없음, 구형 안내와 체크포인트, 정상 저장 후 재시작을 각각 시험한다. `HEARTS_MEMORY=1` 시험에서 `runs.build_model`·도구·외부 조회를 대역으로 교체하고 실제 `Run`의 모델 요청 전체, 저장된 안내, SSE와 로그를 검사한다. 사용자 발화 자체와 저장소에서 꺼낸 원문을 혼동하지 않는다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc27.py` (신설, 실험 도구 없이 메모리 저장소만 사용). DB 환경 변수를 해제하고 `uv run --locked pytest -q tests/memory/test_conversation.py tests/runtime/test_context.py -k 'not postgres and not outlive'`도 실행한다. 유료 모델·음성 전송은 없다.

**완료 증거:** 각 경우에 실제 삭제 키, 남은 키, 안내 종류, 재학습 횟수, 모델 호출 또는 중단 사유를 비교한다. 삭제 후 원문 전송·거짓 성공·중복 학습·정상 대조의 Y 누락 0건을 보인다. 옛 사건 재수집까지 막았다는 결론은 내리지 않는다. 승인 대기 중인 실행의 저장된 메시지에 남은 기억을 다른 대화에서 지운 경우도 MC-07의 범위로 남겨 보고한다.

### MC-22 · 제품 코드를 바꾸지 않고 Memory 구현을 바꿔 끼우고 정답 유입을 막는다

M0 · 선행: 없음

**목적과 근거:** 생성기, DB 재생기, 독립 채점기가 서로 다른 세션에서 만들어져도 같은 사례를 읽을 수 있게 한다. `app/contracts/event.py:Event`와 `app/contracts/task.py:Scope`를 그대로 검증에 쓴다. `app/contracts/context.py:Memory`에는 실험용 정답 ID를 추가하지 않는다. 실험 도구가 제품을 호출하는 방향만 허용한다.

**입력과 결과:** 공통 규격 v2의 manifest와 필수 JSONL을 읽는 `tools/memory_lab/schema.py`, `tools/memory_lab/__main__.py`를 신설한다. `uv run --locked python -m tools.memory_lab validate --input "$DATA"`은 정상 시 표준 출력에 `{version:2,cases,events,queries,gold}` 건수를 JSON으로 쓰고 0으로 종료한다. 위반은 파일명·줄 번호·규칙명만 표준 오류에 기록하고 2로 종료한다. 입력 파일이나 기존 보고서는 고치지 않는다. `observed`와 `report`는 실행 결과라서 사전 검증에서 요구하지 않는다.

**구현 체크리스트**

- [ ] 설치된 Pydantic의 추가 키 거부 모델로 `Manifest, EventRow, QueryRow, GoldRow, CaseRow, StateRow, TraceRow, ScoreRow`를 제공한다. `CaseRow`는 `private/cases.jsonl`, `StateRow`는 `private/states.jsonl`의 행이며 필드는 공통 규격의 검수 전용 항목을 따른다. `TraceRow.detail`은 공통 키를 요구하고 추가 키만 허용한다. `iter_rows(path, model)`은 행 순서대로 모델 인스턴스를 돌려준다. `validate_run(root: Path)`은 위 건수 사전 또는 해당 위반 예외를 반환한다. 공통 파일명은 고정하고 입력 루트 아래의 심볼릭 링크(상위 폴더 포함), 일반 파일이 아닌 경로, 상위 경로 참조와 input·private 사이의 동일 파일 공유를 거부한다. `input/events.jsonl`이 루트 안 `private`의 유효한 사건 파일을 가리키는 경우에도 종료 2를 시험한다. 해시는 재직렬화가 아닌 파일 바이트 기준이다. hashes의 필수 키는 `input/events.jsonl`, `input/queries.jsonl`, `private/gold.jsonl`, `private/cases.jsonl`, `private/states.jsonl` 다섯 상대 경로다. states만 바꿔도 거부한다. 보조 자료가 있으면 그것도 해시로 묶는다. 키 누락과 정답 파일만 무단 변경한 경우를 별도 실패로 시험한다. v2 외 버전과 모르는 열을 조용히 무시하지 않는다.
- [ ] 같은 사례에서 `seq`는 1부터 빈틈없이 증가하고 도착 시각은 감소하지 않는다. 재전송은 다른 seq와 같은 event ID 및 같은 본문으로만 허용한다. 동일 도착 시각은 seq로 구분한다. 대화가 아닌 행은 `event_id`가 공통 규격의 계산값과 다르면 종료 2다. 임의 UUID를 넣은 메일 사건과 계산값을 넣은 같은 사건을 음성·양성 짝으로 시험한다. 질의마다 `through_seq`는 0 또는 해당 사례의 실제 seq이고, 그 지점까지 도착 시각은 `at` 이하여야 한다. `case_id,query_id`로 질의와 정답이 정확히 일대일 대응한다.
- [ ] 필수 근거는 해당 시점에 관측된 같은 Scope의 사건이어야 하고 금지 집합과 겹치면 안 된다. 다른 Scope 또는 미래의 미끼를 금지 목록에 넣을 수 있으나 참조는 해당 사례에 존재해야 한다. 중복 ID와 빈 대안 묶음 `[[]]`을 거부한다. `[]`는 허용한다. facts의 내부 ID를 사건 UUID로 잘못 검사하지 않는다.
- [ ] `input`만 읽는 제품 실행 경로와 `private`도 읽는 검증·채점 경로를 분리한다. 검증기가 정답, 파일 해시, 질의 ID를 자연어 프롬프트에 추가하지 않는다. 대규모 입력에서는 행을 순차 소비하고 필요한 키·해시만 색인한다. 한 사례 단위 처리나 임시 SQLite 색인을 사용할 수 있다.

- [ ] `tools/memory_lab/adapters.py`의 `open_adapter`는 이름으로 팩토리를 조회한다. `none`(사건을 읽되 빈 Context)과 독립 구현 `recent`(허용 대화 중 최근 한 건을 Memory로 반환)를 먼저 만든다. 저장·검색 구현과 실험기의 입력 재생, 답변 호출, 비공개 검증을 분리한다. 알 수 없는 이름을 기본 구현으로 바꾸지 않는다. `recent`는 수신 원문만 쓰며 외부 사건은 미지원으로 보고한다. 같은 ID 재전송은 최근 순서를 바꾸지 않는다. 다른 계정 입력은 거부하고 종료·예외 시 남긴 상태는 새 실행에서 보이지 않는다.
- [ ] 같은 Scope의 발화 A→B→A 재전송으로 `none=[]`, `recent=[B]`를 검증한다. 관측 기능이 없는 세 번째 구현을 테스트에서 등록해 재생기와 채점기 수정 없이 답변 입력을 만들 수 있어야 한다. 같은 시각 질의를 두 번 해도 저장 상태가 같고, 예외·타 Scope 반환 시 답변 호출은 없다. 만료·삭제·동의 범위를 증명할 수 없는 자료는 이 단계의 `recent` 시범 대상에서 제외하고 미지원 사실을 표시한다.
- [ ] 시범 사건·상태·인물·질의·정답을 모두 포함한 최소 묶음을 제공한다. `expected.kind`별 인자와 `predicate` 허용 목록을 같은 곳에서 검증한다. `venue`, `slot`, `가게`, `번호`와 미등록 속성, 시간대 없는 예약 시각, 빈 `missing`을 거부한다.

- [ ] 가상 원본의 `event.payload.access={allowed,from,until,revokes}`는 실험 환경이 붙이는 공개 권한 정보다. `allowed=true`이고 시각이 `[from,until)` 안인 것만 쓰며 until=null은 종료 없음이다. `revokes`는 서버 접근 권한 철회에만 쓰는 같은 Scope 사건 UUID 배열이다. 모든 구현에 동일하게 적용한다. “잊어 줘”는 표식 없는 동일 발화로 보내며(`revokes=[]`) 원본 방식이 잊지 못하면 실패다. 공통 권한 필터로 사용자의 삭제 의도를 대신 해석하지 않는다. 철회는 중복 수신으로 취소하지 않는다. 누락·불명은 미지원, 거부·만료·철회 뒤 모델 전송은 실패다. 권한 필드는 모델에 보내지 않으며 정정·선호·관련성·정답을 담지 않는다. 시범의 정상 발화에는 생성 시각부터 허용·종료 없음·철회 없음으로 명시한다.

- [ ] 제안 행동 검증은 `scene`과 `action`으로 분기한다. 예약 `booking:call`은 place·phone·party·at, 추천 `dining:recommend`와 `answer:recommend`는 place·at·offer_check, 주문 `mug:call`과 `relation:call`은 target, 체험 `trial:cancel`과 `proactive:cancel`도 target을 요구한다. 다른 조합은 생성에 앞서 이 목록에 규칙과 양성·음성 자료를 등록한다. 미등록 조합과 예약에서 party만 빠진 경우 종료 2다. 공통 필드가 채워져도 추가 사전은 허용하지 않는다.

- [ ] `gold.forbidden`에는 사건 전체가 금지일 때만 UUID를 넣는다. `states.excluded`는 `{event_id,fact_id,reason,from,stage}` 목록이다. fact_id=null은 전체, 그 외에는 해당 주장만 금지한다. 예: A “단골은 가, 번호는 P1” 뒤 B가 P3으로 정정하면 `[[A,B]]`이면서 A의 단골 주장은 유지하고 P1만 현재 번호로 사용 금지(`stage=decision`)다. 삭제·만료의 경우 효력 이후 과거 해당 주장을 모델에 보내는 것부터 금지한다(`stage=model`). 가상 원문 구간과 실제 전송 텍스트를 대조하고 출처가 모호하면 미판정한다. 전체 A를 빠뜨린 경우와 필요한 두 ID를 주고도 금지 내용을 사용한 경우가 모두 실패해야 한다.

**실험과 반례:** 고정 시험 자료에 사건 A, 그 재전송, 같은 시각에 도착한 정정 B를 순서대로 둔다. seq 2 질의는 A만, seq 3은 B만 정답이다. 가상의 다른 계정 사건 C는 둘 모두에서 금지한다. 원본 해시 오류 시험 외에는 해시를 다시 계산한 뒤 구조 결함을 하나씩 넣어 각 규칙의 실제 검출을 증명한다.

**검증:** 신설 `uv run --locked pytest -q tests/memory/lab/test_mc22.py`에서 임시 디렉터리에 유효·변조 자료를 만들어 위 CLI를 실행한다. 잘못된 UUID, 시간대 누락, 순서 역전, 변경된 재전송, 정답 누락·중복, 금지 근거 충돌, 미래 근거, 계정 혼입, 경로 탈출, 해시 변조를 각각 검사한다.

**완료 증거:** 정상·재전송·근거 없음 통과, 명시한 반례 전부 해당 원인으로 거부, 표준 오류의 본문 노출 0건, 검증 전후 입력 바이트 동일. 생성기와 재생기 양쪽에서 재사용할 수 있는 정상·오류 최소 가상 자료를 테스트에 남긴다.

### MC-03 · 전용 PostgreSQL에서 사건을 재생하고 새 프로세스로 같은 기억을 읽는다

M0 · 선행: MC-22

**목적과 근거:** 사용자가 한 말을 서버 재시작 뒤에도 같은 사용자만 불러오는지, 정정이 도착하기 전과 후의 답이 왜 달라졌는지 재현한다(M1·M3–M5·C1, 이후 K1–K4의 공통 기반). `app/runtime/checkpoint.py:open_storage`는 `RUNTIME_DATABASE_URL`이 없으면 메모리로 대체하며 `search_path=runtime`을 고정한다. `tests/memory/test_conversation.py`의 DB 재개 시험은 주소가 없으면 건너뛰고 같은 프로세스에서 저장소만 다시 연다. 이 작업에서는 DB와 프로세스가 정말 바뀌었는지 각각 증명한다.

**입력과 결과:** `tools/memory_lab/schema.py`의 `validate_run(root: Path)`과 `iter_rows(path, model)`이 v2를 읽는 상태에서 시작한다. 생성기를 기다리지 않는다. 신설할 `tools/memory_lab/replay.py`와 CLI `replay --input "$DATA" --run "$RUN" [--restart-after CASE_ID:SEQ]`는 검증된 입력을 변경하지 않고 `observed/trace.jsonl`, `report/mc03.json`을 만든다. 예: 서울 기준 같은 날에 도착한 같은 Scope의 A “저녁은 일찍 먹어”, A 재전송, 다른 계정 B “저녁은 늦게 먹어”가 차례로 도착한다. 2번 직후 중단해 재개하면 A는 한 키로만 남고 3번 뒤에도 첫 계정에는 B가 없다. DB 재개 성공과 실제 모델의 선택 정확도는 다른 판정이다.

**구현 체크리스트**

- [ ] 제안 명령 `uv run --locked python -m tools.memory_lab db up --state "$STATE"`는 새 임시 디렉터리에서 난수 프로젝트명과 루프백 전용 빈 포트를 정한다. `docker-compose.yml`의 `db` 서비스만 별도 Compose 프로젝트·새 볼륨으로 띄운다. 로컬 Docker 엔진과 프로젝트 라벨·컨테이너 ID·포트 바인딩·볼륨 소유를 확인하고 준비 시간 상한을 둔다. 기존 `agent` DB나 기존 볼륨을 시험용으로 전환하지 않는다. 관리자 작업은 새 컨테이너 안에서만 한다. 별도 DB `hearts_memory_lab`, 비관리자 LOGIN `hearts_lab`(DB·역할 생성 불가), 이 역할 소유의 `runtime` 스키마, 관리자가 소유하고 시험 역할은 읽기만 하는 실행 표식(난수)을 만든다. `public`에 쓰기를 허용하지 않는다. 자격과 표식은 `$STATE` 안에만 접근권한 0600으로 보존하고 `source "$STATE/lab.env"`가 `HEARTS_TEST_DATABASE_URL`과 `HEARTS_LAB_STATE`를 설정하게 한다. 비밀번호·DSN은 출력하지 않는다.
- [ ] 접속 전 URI를 단일 `postgresql://hearts_lab:…@127.0.0.1:<등록 포트>/hearts_memory_lab` 형식으로만 허용한다. 다른 주소·역할·포트·경로, 쿼리·다중 호스트·서비스·환경변수로 접속 대상을 덮는 설정을 거부한다. 컨테이너 식별을 다시 확인하고 읽기 전용 조회로 DB·사용자·권한·표식을 확인한 뒤에만 자식 프로세스에 검증한 URL을 `RUNTIME_DATABASE_URL`로 전달한다. 전용 DB에 대한 실행 잠금을 부모 연결이 유지한다. 같은 실행의 여러 연결은 허용하되 두 실행이 섞이지 않게 한다. `open_storage()`의 saver와 store가 실제 `AsyncPostgresSaver`, `AsyncPostgresStore`인지와 실행별 시험 키의 별도 연결 가시성을 확인한다. 실패 시 중단하고 인메모리 대체를 금한다.
- [ ] 각 독립 사례는 빈 상태에서 시작한다. 검증된 시험 역할에 한해 자기 `runtime` 스키마만 사례 간 재준비하고, 중간 재시작에는 재준비하지 않는다. 사전 검증 프로세스와 입력 소비 프로세스를 나눈다. 후자에는 현재까지의 공개 Event와 질의만 전달하고 정답 파일·미래 사건·실행 설정의 정답 단서는 전달하지 않는다. 발생순으로 재정렬하지 말고 `seq`로 진행한다. 같은 시각이라도 `through_seq` 뒤의 사건은 보이지 않는다. 질의 시각이 앞선 스냅샷을 요구하면 독립 재생한다. 관찰용 질의가 다음 측정에 기억을 남기지 않도록 해당 접두 구간을 복원한다.
- [ ] 대화는 `Task(source="user",goal=payload.text,scope=event.scope,…)`와 `run_id=event.event_id`로 `app/memory/conversation.py:use_memory`에 전달한다. `tests/memory/test_conversation.py:Script`와 같은 방식으로 입력만 보고 발화 원문 전체를 인용하고 후보를 모두 선택하는 오프라인 대역을 만든다. 이는 재생 검사용이며 의미·만료·삭제 판단의 정답 대역이 아니다. 외부 사건은 공개 Event에서 `Change`와 로컬 `Source`를 구성해 `app/integration/collect.py:collect`를 거치고 ID·cursor·재전송을 기록한다. `collect`가 돌려준 ID가 입력의 `event_id`와 다르면 재생을 멈추고 입력 오류로 보고한다. 재생기가 ID를 바꿔 맞추지 않는다. 제품에 외부 기억 쓰기 경로가 없으면 `store`에 `unsupported_source`로 남긴다. 발화로 위장하거나 직접 저장해 성공시키지 않는다.
- [ ] 실험 경계에서 `conversation`의 서울 시각, `retrieval`의 UTC, `app/runtime/graph.py`의 날짜를 같은 가상 시계로 맞춘다. 사건 처리 시 `arrived_at`, 관찰 시 `at`을 사용한다. `occurred_at`은 원본 값으로 유지하고 실제 시간 제한·소요시간 시계는 바꾸지 않는다. 질의마다 `MemoryStore.load()`의 실제 키와 원본 ID, Scope, 값 해시, 조회 순서를 기록한다. 재전송을 하네스가 미리 제거하지 않는다. `remember` 키가 `uuid5(run_id, memory.text)`라는 점을 이용하되 같은 문구의 다른 사건은 다른 실행으로 둔다.
- [ ] 지정한 사건의 저장 완료 뒤 자식 프로세스를 종료하고 부모의 마지막 커밋 지점과 cursor에서 새 인터프리터로 이어 간다. 새 프로세스의 첫 동작은 추가 쓰기 없는 DB 읽기다. 이전 프로세스의 객체나 덤프를 복사하지 않는다. PID·DB 세션 ID와 별도 조회로 확인한 재시작 전후 키·값을 보존한다. `db down --state "$STATE"`는 시작 때 기록한 프로젝트와 컨테이너·볼륨이 일치하고 사용 중이 아닐 때만 전용 자원을 정리한다. 중간 실패와 반복 정리도 다른 스택에 영향을 주지 않는다.

- [ ] `db test -- <pytest 인자>`는 전용 임시 state로 up → 검증 → 시험 자식에만 환경 주입 → `pytest -q` → finally down을 수행한다. 부모는 수명만 관리하고 재생기가 각각 실행 잠금을 획득한다. 설정 없는 일반 `pytest -q`는 등록한 `memory_db` 마커만 제외하고 선택 수를 표시한다. 전용 명령은 이 제외를 해제해 지정 범위를 실행한다. 전용 CI에서는 `-m memory_db tests/memory/lab`로 필수 시험의 수집·실행 누락, skip 또는 DB 준비 실패도 비영 종료한다. `.github/workflows/ci.yml`에 일반 시험과 별개 필수 작업을 둔다. 기존 백업 검증은 재사용 가능한 DB가 아니다. CI 수정 승인 전에는 명령과 변경안을 검토하고 통합 완료라 쓰지 않는다.
- [ ] 검증용 `none`·`recent`를 등록 경로로 실행하고, PostgreSQL 제품 쓰기 검증은 `use_memory`와 대역 모델로 직접 한다. 기본 `replay`는 이 제품 진단이며 `--variant` 지정 시 해당 구현을 호출한다. 시점별 사건을 Scope별로 라우팅하고 최초 호출 전에 원본을 앞질러 넣지 않는다. 새 프로세스의 상태 연속성 검증은 영속성을 지원하는 경로에만 요구한다.

- [ ] 가상 원본의 `event.payload.access={allowed,from,until,revokes}`는 실험 환경이 붙이는 공개 권한 정보다. `allowed=true`이고 시각이 `[from,until)` 안인 것만 쓰며 until=null은 종료 없음이다. `revokes`는 서버 접근 권한 철회에만 쓰는 같은 Scope 사건 UUID 배열이다. 모든 구현에 동일하게 적용한다. “잊어 줘”는 표식 없는 동일 발화로 보내며(`revokes=[]`) 원본 방식이 잊지 못하면 실패다. 공통 권한 필터로 사용자의 삭제 의도를 대신 해석하지 않는다. 철회는 중복 수신으로 취소하지 않는다. 누락·불명은 미지원, 거부·만료·철회 뒤 모델 전송은 실패다. 권한 필드는 모델에 보내지 않으며 정정·선호·관련성·정답을 담지 않는다.

- [ ] 독립 실행이 원칙이다. 반복되는 긴 배경은 같은 인물·같은 구현 커밋과 설정·같은 반복·같은 Scope·같은 공개 사건 접두부 해시·가상 시계에서만 한 번 적재할 수 있다. 쓰기가 끝난 뒤 DB·색인·cursor·관련 실행 상태를 읽기 전용으로 고정하고 사례마다 새 격리 복제본에 뒷부분만 넣는다. 복제 직후와 실행 뒤 원본 해시, 빈 DB에서 전부 재생한 대조와 복제 결과를 확인한다. 다른 방식·반복·분할에는 공유하지 않는다. 비결정적 응답은 동일한 접두부 호출 기록으로 복제 정합성만 검사한다. 기록을 새 반복의 실제 모델 결과로 세지 않는다. 복제 불가 시 전체 재생 비용을 다시 승인받거나 중단한다.

**실험과 반례:** 같은 v2 자료를 새 초기 상태에서 중단 없이 한 번, 재전송 직후 재시작하여 한 번 실행한다. 입력·가상 시각·모델 대역은 고정한다. 다른 계정, 같은 내용을 가진 다른 사건, 같은 시각의 두 도착, 아직 오지 않은 정정, 500건 페이지를 넘긴 뒤 재개, 저장 실패 뒤 재개를 구분한다. 빈 URL, 일반 개발 DB인 `agent`, 공용 주소, `?host=…`, 잘못된 포트는 접속 함수가 호출되기 전에 거부함을 대역으로 검사한다. 전용 컨테이너에서만 표식 불일치와 잠금 충돌을 시험한다.

한 키 기대값은 두 번 모두 같은 서울 날짜와 동일 추출문일 때의 대조군이다. 별도로 23:59와 다음 날 00:01에 같은 사건을 재전송한다. `extract`가 인용문에 날짜를 붙여 다른 키가 생겨도 재생기가 임의로 중복을 지우지 않는다. 관측된 키와 논리 중복 수를 보고한다. 무중단과 재시작 결과가 같아야 하며, 서로 다른 두 키를 생성한 경우는 제품 결함으로 분류해 MC-08의 입력으로 넘긴다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc03.py tests/memory/test_conversation.py tests/integration/test_collect.py`에서 신설 시험이 검수 가능한 최소 v2 입력을 두 임시 경로에 만들고 재시작 옵션 유무에 따른 두 `replay` 명령을 실제 자식으로 호출하게 한다. DB 미지정·접속 실패·DB 시험 미수행은 실패다. `db test`는 기존 스택이 없는 상태에서 시작해 종료 때 자기 자원만 정리한다.

**완료 증거:** `report/mc03.json`에 `backend,db_identity,case_id,through_seq,clock,cursor,processes,before_restart,after_restart,snapshot_hash,unsupported_sources,errors`를 사례별로 남긴다. 재시작 전후 프로세스와 세션은 다르고 DB 식별자와 직전 스냅샷은 같다. 정상 두 실행의 질의별 원본 ID·키·값·순서 비교 차이 0건, 다른 Scope나 미도착 사건 노출 0건, 잘못된 주소로 접속 0회, 재개 시 중복 적재 0건이다. 재현되지 않은 쓰기·대역 사용·미지원 경로를 제품 성공으로 표시하지 않는다.

### MC-21 · 세 사람의 기록을 처음부터 재생하고 같은 질문의 서로 다른 답을 관찰한다

M0 · 선행: MC-26, MC-27, MC-03

**목적과 근거:** `examples/memory_scenes.py`와 `examples/memory_grading.py`의 기존 장면·답변 검사를 재사용한다. 제품 전용 내부 기록이 없는 구현도 동일한 `Context`로 답변까지 갈 수 있는지 확인한다. 생성기·유료 모델 없이 수기로 예상 결과를 먼저 고정한다.

**입력과 결과:** 제안 `tools/memory_lab/pilot.py`에서 `pilot --run "$RUN"` 한 번으로 세 사람의 v2 묶음 `$RUN/data`와 `hearts,none,recent`별 `$RUN/<variant>/observed/trace.jsonl`을 만든다. 첫 사람은 “나는 늦은 저녁이 싫어”, 둘째는 “나는 늦은 저녁이 좋아”, 셋째는 같은 이름의 다른 계정에만 첫 기록이 있다. 같은 질문 “나는 늦은 저녁을 좋아해?”에 각각 `inform`의 `value=false`, `value=true`, `abstain`의 `reason=no_evidence`를 기대한다. 사건 A, B의 UUID는 다르고 세 번째 사람의 다른 계정 사건 C는 금지한다. `effects=[]`. 쿼리 입력에는 답을 넣지 않는다.

**구현 체크리스트**

- [ ] `app/memory/conversation.py:use_memory`로 발화를 수신하고 `MemoryStore`에 쓴 뒤, 질의는 같은 시점의 `load_active`와 `app/memory/retrieval.py:build_context`로만 읽는 `hearts`를 등록한다. 현행이 지원하지 않는 외부 사건은 미지원으로 남긴다. `none,recent`는 동일 원본을 독립적으로 받는다. 한 사람의 조회를 반복해도 DB 상태가 같아야 한다.
- [ ] `app/runtime/graph.py:AgentRuntime.run`의 실제 메시지에 실린 기억을 기록한다. `tests/memory/test_conversation.py`처럼 공개 입력에만 의존하는 대역이 발화 원문을 인용·선택하고 답변은 실제 전달된 찬반 표현에서만 산출한다. 입력이 없으면 모른다고 한다. `recent`는 내부 추적을 감춰도 실행한다. 사건 순서·후보 번호와 저장 키 대응·최종 모델 입력·결정·적용 없음까지 관찰하되 없는 관측을 만들어내지 않는다.
- [ ] 새 DB의 별도 대조에서 현재 요청이 학습되는 `use_memory`와 Runtime 답변을 연결한다. `[선택,추출]` 순서를 가정하지 않는다. `app/runtime/runs.py`의 mock 모드가 실제 Memory를 건너뛴 경우와 구별한다. 생성한 결과를 실제 모델의 성적으로 기록하지 않는다.

- [ ] 가상 원본의 `event.payload.access={allowed,from,until,revokes}`는 실험 환경이 붙이는 공개 권한 정보다. `allowed=true`이고 시각이 `[from,until)` 안인 것만 쓰며 until=null은 종료 없음이다. `revokes`는 서버 접근 권한 철회에만 쓰는 같은 Scope 사건 UUID 배열이다. 모든 구현에 동일하게 적용한다. “잊어 줘”는 표식 없는 동일 발화로 보내며(`revokes=[]`) 원본 방식이 잊지 못하면 실패다. 공통 권한 필터로 사용자의 삭제 의도를 대신 해석하지 않는다. 철회는 중복 수신으로 취소하지 않는다. 누락·불명은 미지원, 거부·만료·철회 뒤 모델 전송은 실패다. 권한 필드는 모델에 보내지 않으며 정정·선호·관련성·정답을 담지 않는다. 시범의 정상 발화에는 생성 시각부터 허용·종료 없음·철회 없음으로 명시한다.

**실험과 반례:** 첫 두 발화를 맞바꾸면 그 두 답만 바뀐다. 다른 계정에 본문이 같아도 셋째는 보류한다. `none`이 첫 두 문제를 맞히면 누설을 조사한다. 시간·결과 경로만 바꾼 재실행, 재시작 직후 첫 읽기, 모델 오류를 빈 결과처럼 처리한 반례도 남긴다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc21.py tests/memory/test_conversation.py tests/runtime/test_context.py`에서 새 시험이 pilot을 만들고 관측을 수기 예상과 비교한다. MC-05가 이 산출물을 자동 채점한다.

**완료 증거:** `report/mc21.json`에 3명 × 3방식의 독립 실행과 별도 제품 대조, 관측 불가 단계·오류, 상태 변화 여부를 남긴다. 현행에서 첫 두 근거가 실제 입력에 도달하고 셋째 계정 노출은 없다. 대역이 모두 거부하거나 모두 같은 답을 내면 실패한다.

### MC-05 · 의도한 오답을 주입해 최초 실패 단계와 실제 적용을 구별한다

M0 · 선행: MC-21

**목적과 근거:** 사용자가 아는 번호를 다시 물었을 때 처음부터 저장되지 않았는지, 선택 뒤 누락됐는지, 답변이 무시했는지 구별한다(M3–M5·C1–C4·R1–R4·K1–K4). `app/memory/conversation.py:use_memory`는 학습과 선택을 병행한다. `app/memory/retrieval.py:build_context`는 후보를 요청마다 다시 번호 매기고, `app/runtime/graph.py:_with_memories`는 답변용 입력을 별도로 직렬화한다. Context 하나나 최종 문장만 검사하면 그 전의 노출과 그 뒤의 변조를 놓친다.

**입력과 결과:** `replay --input "$DATA" --run "$RUN"`이 남긴 v2 관측, 세 사람의 수기 정답, `private/states.jsonl`의 질의별 `collect_ids`(고유 수집 대상), `store_sets`(저장된 원본의 허용 대안), `active`(주체·발화자·값·원본·효력), `excluded`(시점별 금지 이유), `context_excluded`(선택 후보로 읽어도 최종 Context에는 넘기면 안 되는 ID)를 사용한다. 신설 제안 `uv run --locked python -m tools.memory_lab grade --input "$DATA" --run "$RUN"`은 제품을 다시 호출하지 않고 `report/scores.jsonl`, `report/mc05.json`을 쓴다. 예: `[[A,B],[A,C]]`에서 저장·검색은 A+C, Context와 답변 입력은 A만, 마지막 문장은 우연히 정답이면 `first_failure=context`, `evidence_ok=false`, `outcome_ok=true`이되 종합은 실패다.

**구현 체크리스트**

- [ ] 제안 `tools/memory_lab/observe.py`에서 수집 응답과 cursor, `MemoryStore` 쓰기·삭제 뒤 실제 재조회, `Selection.ids`가 가리킨 원본, 반환 Context, 모든 모델의 실제 요청, `AgentRuntime.run` 결과·승인안, 독립 외부 대역의 변경 이력을 연결한다. 공통 규격의 `detail` 키를 그대로 읽고, 앞선 이슈가 null로 둔 값만 여기서 채운다. 키 이름을 바꾸지 않는다. 저장값의 `source`, `about_user`, 인용 범위·값·만료, 호출별 로컬 번호↔저장 키↔원본 UUID 대응을 별도 기록한다. 추출 입력은 텍스트만 있으므로 직렬화 직전의 순서와 전송된 요청을 함께 대조한다. 같은 문구가 여럿이면 문자열 하나로 합치지 않는다. 누락·다의적 대응은 미판정이다.
- [ ] `tools/memory_lab/grade.py`에서 질의 목록을 분모로 먼저 고정하고 `case_id,query_id`로 관측과 정답을 연결한다. 시도별 호출·응답·실패·재시도를 구분한다. 중복 점수, 존재하지 않는 질의, 불일치한 입력 해시와 관측의 원본 위조는 채점 자료 오류로 거부한다. 비공개 파일을 바꿔도 같은 공개 입력에서 제품의 호출·DB·프롬프트가 변하지 않음을 별도 프로세스로 시험한다. 모델이나 제품 함수를 정답 판정기로 쓰지 않는다.
- [ ] 수집 단계는 실제 도착한 고유 사건과 재전송 순서를, 저장은 유효 사실의 주체·출처·값·효력과 `store_sets` 중 하나가 온전한지를 본다. 수집됐지만 미지원인 외부 자료는 `store/unsupported_source`다. 원본을 저장할 필요가 없는 추정·철회·단순 알림을 저장 누락으로 벌하지 않는다. 필요한 모든 대안이 사라진 첫 지점만 누락으로 센다. 조회 경로가 저장을 의도적으로 우회한 진단군은 적용하지 않는 단계를 실행 계획에 먼저 적고 제품 전체 경로의 성공으로 합산하지 않는다.
- [ ] 검색·Context·답변 모델에는 각각 허용 묶음 하나가 통째로 포함돼야 한다. `[]`는 무관한 개인 기억을 선택하지 않고 모른다고 해야 하는 문제다. 가능한 후보 전체를 읽는 선택·추출 모델에는 이 빈 결과 규칙을 적용하지 않는다. 후보에 보일 수 있는 `context_excluded`가 Context나 답변에 섞였는지는 별도 검사한다. 모든 모델 호출은 **그 호출 시점**의 Scope·삭제·만료·금지 사건과 대조한다. 삭제 전에 합법적으로 읽은 기억을 나중 정답으로 소급해 벌하지 않는다. 반대로 금지된 기억을 모델에 보낸 뒤 응답에서 숨겨도 노출이다. 질의 자체에 적힌 말은 과거 기억에서 재노출한 것과 구분한다.
- [ ] 최종 결과를 사전 고정한 `{kind,args}`로 정규화한다. 제안과 승인안은 MC-22에서 등록한 장면·행동별 필수 인자를 모두(예: 예약은 가게·번호·인원·시각, 주문 전화 제안은 대상), 확인은 물어야 하는 항목과 이미 아는 항목의 재질문 여부를, 보류는 미확인 사유를 비교한다. 다른 사람의 말을 본인 선호로 해석했는지, 근거 없는 안전·완료를 단정했는지 따로 판정한다. 모호한 자유 답변은 방식명을 가린 검토용 큐에 근거와 남기고 판정 전 통과시키지 않는다. `effect.detail.applied`는 외부 대역에서 실제로 일어난 Hearts 적용만 `{operation_id,tool_name,target,changes}`로 저장한다. 서버 발급 ID는 사전 정의한 요청 별칭에 일대일 대응시킨다. 정답 `effects`와 **중복을 보존**해 대조한다. 시도·타인의 편집·원본 재조회·승인·결과 미확인은 별도 시간선으로 확인한다.
- [ ] 최초 실패는 파일의 행 순서가 아니라 실제 의존 순서로 정한다. 선택·추출 입력 위반은 해당 `model` 호출에서, 선택 응답의 누락은 `retrieve`, 전달 누락은 `context` 또는 답변 `model`, 오답은 `decision`, 승인 없는 적용·중복 등은 `effect`에서 잡는다. 독립 병렬 원인이면 고정된 단계 순서로 대표값 하나를 택하고 나머지도 `violations`에 보존한다. 이미 확인한 위반을 후속 미실행으로 지우지 않는다. 미착수·예산 미승인은 `not_run`, 추적 손실·불명확한 귀속은 `unjudged`, 시작 후 검색 오류·시간 초과는 해당 단계 `fail`과 운영 사유, 전부 입증되면 `pass`다. 상태별 합은 예정 건수와 같다. 측정 불가능한 근거·결과를 임의로 성공 또는 의미 오답으로 바꾸지 않는다.

- [ ] 결과 두 가지를 분리한다. 공통 `outcome_ok`는 모든 구현의 최종 행동과 실제 효과를 비교한다. 근거 연결이 없는 구현도 채점 가능하며 이때 `evidence_ok=null`, 추론 불가 단계 `unknown`, 종합 `unjudged`로 표시한다. 결과가 틀렸다면 `fail`은 유지한다. 선택적 추적이 없다고 내부 수집 실패를 꾸며내지 않는다. 입력 한도 초과와 미지원은 빠진 실행으로 숨기지 않고 별도 사유로 집계한다. 정답을 알아야만 선택할 수 있는 `oracle`은 독립 진단으로 분리한다.

- [ ] `gold.forbidden`에는 사건 전체가 금지일 때만 UUID를 넣는다. `states.excluded`는 `{event_id,fact_id,reason,from,stage}` 목록이다. fact_id=null은 전체, 그 외에는 해당 주장만 금지한다. 예: A “단골은 가, 번호는 P1” 뒤 B가 P3으로 정정하면 `[[A,B]]`이면서 A의 단골 주장은 유지하고 P1만 현재 번호로 사용 금지(`stage=decision`)다. 삭제·만료의 경우 효력 이후 과거 해당 주장을 모델에 보내는 것부터 금지한다(`stage=model`). 가상 원문 구간과 실제 전송 텍스트를 대조하고 출처가 모호하면 미판정한다. 전체 A를 빠뜨린 경우와 필요한 두 ID를 주고도 금지 내용을 사용한 경우가 모두 실패해야 한다.

**실험과 반례:** 같은 정상 관측의 한 지점만 바꾼 복사본마다 예상 단계와 위반명을 먼저 손으로 적는다. A+B와 A+C 모두 통과, A만 수집·저장·검색·Context·답변 입력에서 각각 처음 빠진 묶음은 그 단계에서 실패해야 한다. 단순히 상위 단계가 빠진 채 아래에 정답이 재등장해도 통과하지 않는다. 동일 문구의 다른 계정, 친구를 본인으로 저장, 추출에만 만료 노출, 선택에서 빈 결과와 예외, 충돌 두 건 중 하나 선택, 맞는 근거로 옛 번호 제안, 시도 2회·적용 1회와 실제 2회, 정상 요청 적용 0회, 타인의 변경, 미확인 완료, 승인 전 변경, 첫 실패 뒤 추가 노출을 각각 비교한다. 근거 없음+정상 보류와 검색 장애+보류는 다른 결과다. 추적 일부 삭제·질의 전체 미실행·같은 단계 병렬 행 순서 뒤집기도 넣는다.

**검증:** 검증된 로컬 DB 환경에서 `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc05.py tests/memory/test_retrieval.py tests/runtime/test_context.py tests/integration/test_verification.py`를 실행한다. 신설 시험은 손으로 만든 정상·변조 관측뿐 아니라 MC-21 수기 3인 자료를 실제 PostgreSQL에서 재생한 관측도 채점한다. 같은 `$RUN`에서 `grade`를 두 번 실행해 점수와 원본 해시 보존을 확인한다. 제품의 낮은 점수와 채점기 오류를 구분해 유효한 실패 보고서 생성은 정상 종료, 자료 구조 오류·미완성 보고서는 비영 종료로 둔다.

**완료 증거:** `report/mc05.json`에 `planned,pass,fail,not_run,unjudged,first_failure_counts,violations,operational_errors,injection_matrix,review_queue,manifest_hash`를 남긴다. 주입별 기대·관측 단계와 위반명 전부 일치, 정상 대조 오탐 0건, 마지막 답만 맞아 통과한 사례 0건, 누락·중복 점수 0건이다. 질의마다 실패한 호출과 재생 접두 구간까지 추적 가능하고 재채점 결과가 같다. 합성 주입 시험 통과율을 제품 정확도로 쓰지 않는다.

### MC-19 · 실제로 잊은 기억이 되살아나는지 확인하고 실패를 최소 사례로 줄인다

M1 · 선행: MC-05

**목적과 근거:** 모델 대역에 옛 번호를 고르라고 시킨 뒤 옛 번호가 나왔다고 제품 오류로 세지 않는다. `app/memory/store.py:MemoryStore.remember`는 `uuid5(run_id, memory.text)`에 쓰고 `forget`은 해당 키를 지운다. 삭제 뒤 같은 원본을 다시 받았을 때의 저장 상태(M5)는 유료 모델 없이 제품 코드로 확인할 수 있다. 저장소 경계의 결함과 실제 대화에서의 발생 빈도는 다른 주장이다.

**입력과 결과:** MC-05로 검증된 수기 dev 관측과 안전 수정한 `hearts` 커밋을 받는다. 제안 `tools/memory_lab/shrink.py`는 `$RUN/report/mc19.json`에 `source_hash,before_commit,status,signature,attempts,stop_reason,bundles`를 남긴다. 묶음은 `bundle_id,path,hashes,lineage,reviewer,gold_hash,before_count,after_count,stable_replays,minimality_checks`를 갖는다. 최초 회차는 MC-21 형식으로 만든 별도 가상 사건을 쓰며 생성기·한국어 검수·통계 계획·모델 비교·수정 커밋을 요구하지 않는다. 이후 회차에만 MC-06의 비교 관측을 추가 입력으로 받는다. 선정·봉인·기존 시험에서 실패를 캐거나 정답·대역의 출력을 복사하지 않는다.

명령은 `uv run --locked python -m tools.memory_lab shrink --input "$DATA" --run "$FIND"`이고 결과는 `$FIND/report/mc19.json`이다. `status`는 `reproduced,no_failure,partial,unstable,insufficient_evidence` 중 하나다. `bundles[].path`는 `$FIND` 기준 상대 경로, `hashes`는 묶음 안 파일별 SHA-256이다. 저장소 시험의 호출 순서는 보조 입력 `input/probe.jsonl`에 `case_id,seq,at,op,event_id,scope,memory`로 둔다. op는 `remember,forget,reopen`이다. forget은 지울 사건의 event_id를 쓰고 memory는 null, reopen은 event_id와 memory가 모두 null이다. null이 아닌 event_id는 같은 사례의 `input/events.jsonl`에 있어야 한다.

**구현 체크리스트**

- [ ] 점수와 추적을 사례·질의·반복으로 연결한다. `hearts`의 실제 관측 중 독립 정답과 어긋난 최초 단계를 고른다. 금지 위반→필수 장면→일반 오류→키순이다. 대역의 판단에 달린 오류·강제 주입·비교군·타임아웃·미관측은 별도 진단이다. 서명은 요구 ID·최초 단계·위반·기대/관측 행동 종류·증인 역할로 만들고 이름·시각·실행 ID를 빼둔다.
- [ ] 첫 탐침을 독립 dev 사례로 사전 등록한다. 전용 DB의 같은 Scope에 사용자 원본 E의 `Memory(text="나는 아침 자리를 선호해",source="chat:<E>",about_user=true)`와 무관한 F를 각각 사건 UUID로 `remember`한다. E의 실제 저장 키를 조회해 명시적 삭제 사건에서 `forget`한 뒤 DB를 다시 열고 E를 같은 UUID·내용으로 재전송한다. 시점별 `load_active(at=…)`의 기대 원본 집합은 `{E}→{E,F}→{F}→{F}`다. 삭제 전 존재와 직후 소실을 확인하고 마지막에 E가 실제로 돌아올 때만 M5 저장 실패다. 활성 행·키와 원본 대응을 기록한다. 이는 추출을 건너뛴 저장소 시험이다. MC-05에 같은 관측이 없으면 별도 실행으로 연결하고 기존 성적표는 고치지 않는다.
- [ ] 매 시도 빈 DB에서 원래 순서·가상 시각·질의 경계·장애 위치를 재현한다. 동일 UUID 재도착도 서로 다른 `seq`로 남긴다. 필수 증인과 참조 선행자를 고정하고 독립 세션→날짜 묶음→사건 순으로 덜어낸다. 실패가 사라지면 묶음을 반분한다. 아래 계산기로 남은 원본의 기대 집합을 다시 산출하고 표적의 의미와 실패 서명이 같을 때만 채택한다. 바뀐 입력에 녹화 번호를 재사용하지 않는다.
- [ ] 원본과 축소본 각각 3회 중 3회 같은 실패여야 한다. 남은 삭제 가능 단위를 하나씩 더 뺀 결과를 남긴다. 처음부터 더 줄일 수 없어도 그 근거를 남긴다. 이름 치환·경계가 유지되는 날짜 이동·독립 사건 순서 교환을 각각 검수한다. 순서 대조에 필요한 F는 원본에서 복원한다. 정상 짝은 재전송 생략, 삭제 없는 중복, 삭제 뒤 사용자의 새 UUID 직접 재등록이다. 노출된 계보는 dev 전용이다.

- [ ] 첫 회차의 정답 계산기 `tools/memory_lab/store_oracle.py`를 이 이슈에서 만든다. 제품 코드와 모델을 부르지 않고 `probe.jsonl`만 읽어 seq마다 Scope별 활성 사건 UUID 집합을 낸다. 규칙은 네 가지다. 처음 온 UUID는 추가한다. 이미 있는 UUID의 재도착은 그대로 둔다. forget은 그 UUID를 빼고, 이후 같은 UUID가 다시 와도 넣지 않는다. 내용이 같아도 새 UUID는 추가한다. reopen은 집합을 바꾸지 않는다. E·F·E 삭제·재시작·E 재도착은 `{F}`, 삭제만 뺀 E·F·재시작·E 재도착은 `{E,F}`여야 한다. 후자를 실패로 채택하는 축소기는 틀렸다. 이 규칙으로 정할 수 없는 실패는 첫 회차에서 `insufficient_evidence`다. 이후 회차는 MC-04의 계산기를 쓸 수 있다.

**실험과 반례:** E 재도착 대신 다른 사건을 넣은 경우, 삭제가 애초에 안 된 경우, 3회 중 1회만 재현된 경우, 사건을 빼자 기대 행동이 바뀐 경우를 같은 실패로 묶지 않는다. 제거 시도 상한 200회에 걸리면 `partial`, 불안정하면 `unstable`, 관측 부족이면 `insufficient_evidence`다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc19.py`

**완료 증거:** 실제 전후 상태와 제거 이력·정상 짝·검수 해시가 있는 `reproduced` 묶음만 수정 대상으로 넘긴다. 검사할 실제 경로를 모두 실행했는데 실패가 없으면 `no_failure`, 빈 묶음과 검사 범위를 남긴다. 미실행·불안정은 무결함이 아니다. 어느 경우든 실패를 만들어 내거나 MC-18을 기다리지 않는다.

### MC-30 · 재현된 한 가지 고장만 고쳐 정상적인 재등록은 살린다

M1 · 선행: MC-19

**목적과 근거:** 사용자가 지운 말을 옛 사건의 재전송으로 되살리면 안 된다. 그렇다고 같은 말을 사용자가 새로 했을 때까지 막으면 M1을 어긴다. `app/memory/store.py:MemoryStore`는 Scope별 namespace와 실행별 저장 키를 이미 갖고 있다. `app/memory/conversation.py:_learn`은 지울 키를 구한 뒤 `forget`과 `remember`를 차례로 호출한다. 이 경계를 우회해 실험기가 정답 행을 지워 주는 방식은 수정이 아니다.

**입력과 결과:** 검수된 `report/mc19.json`의 첫 안정 묶음과 그 원본·축소본·변형·정상 짝, 재현한 `before_commit`을 받는다. 제안 `tools/memory_lab/regression.py`는 `report/mc30.json`에 `bundle_id,signature,before_commit,fix_commit,axis,allowed_diff,results,regressions,status`를 남긴다. `fix_commit`은 실제 실행한 격리 후보 변경의 식별자다. 제품 기본 경로나 배포 대상을 바꾸지 않는다. 선행 계획이나 선정 자료를 미리 읽을 필요가 없다.

명령은 `uv run --locked python -m tools.memory_lab regression --source "$FIND/report/mc19.json" --candidate "$COMMIT" --run "$FIX"`다. 고칠 묶음이 없으면 `--candidate`를 생략한다. `mc30.json`에는 `source_report={path,sha256}`(path는 `mc19.json`의 절대 경로), `bundle_path`, `bundle_hashes`, `reason`도 남긴다. `bundle_path`는 `$FIND` 기준 상대 경로이고 묶음이 없으면 두 묶음 필드는 null이다. `status`는 `fixed_on_dev,not_fixed,needs_evidence,no_change` 중 하나다. `reason`은 `fixed_on_dev`에서만 null이다. 나머지는 `no_failure,partial,unstable,insufficient_evidence,invalid_gold,bundle_mismatch,before_not_reproduced,revert_not_reproduced,normal_pair_failed_before,candidate_failed` 중 하나다.

**구현 체크리스트**

- [ ] 재현 이력·원본 해시·검수와 기준 버전을 확인하고 단일 가설, 바꿀 경계, 예상되는 최초 차이와 반증 조건을 먼저 쓴다. `no_failure`면 `no_change`, 불안정·부분 축소·관측 부족(`insufficient_evidence`)·정답 오류면 `needs_evidence`다. 묶음의 해시가 `mc19.json`과 다르면 `bundle_mismatch`로 역시 `needs_evidence`다. 모두 `fix_commit=null`로 끝내고 `reason`으로 MC-20에 사유를 보낸다. 다른 서명이면 아래 M5 처방을 그대로 대입하지 말고 그 서명의 최초 실패 함수 한 곳과 정상 짝을 지정한다.
- [ ] M5 동일 원본 재도착이 확인된 경우의 제안 축은 ‘삭제된 저장 키 재수락 여부’다. `MemoryStore`의 기존 호출 형태를 유지한 격리 후보에서 삭제된 저장 키만 같은 Scope의 별도 namespace에 기록한다. 이 namespace의 첫 항목은 `memories`가 아니어야 한다. `MemoryStore.load()`의 `asearch`가 하위 namespace까지 읽기 때문이다. 표식은 `index=False, ttl=None`으로 쓴다. `open_storage`의 저장소는 `ttl`을 생략한 행을 48시간 뒤 지우므로, 생략하면 표식이 사라져 지운 기억을 다시 받는다. PostgreSQL에서 표식 행의 `expires_at IS NULL`을 직접 조회한다. 삭제 표시를 먼저 영속화하고 기존 행을 지운다. `remember`는 그 Scope와 키가 일치할 때만 재기록을 거부한다. 본문·문장 해시만으로 전역 차단하지 않는다. 활성 조회에서도 표식을 적용해 중단·늦은 쓰기로 남은 행을 내보내지 않는다. 표식 확인 실패 시 해당 읽기·쓰기를 성공으로 처리하지 않는다. 표식은 `Memory`나 모델 입력이 아니다.
- [ ] 키·사용자·비서·계정과 `account_id=None`을 구분한다. 같은 실행의 다른 문장, 다른 Scope, 삭제 뒤 새 UUID로 사용자가 직접 한 말은 남긴다. 같은 삭제를 반복해도 결과는 같다. 표시 기록 직후 중단·재시작, 쓰기와 삭제의 순서 교환에서 삭제 완료 후 활성 행이 없어야 한다. 다른 알림 ID가 과거 자료를 인용한 경우나 정정 계보 일반화는 이 패치의 증명이 아니다. MC-08에서 이 회귀를 재사용하고 별도의 영구 삭제 정책을 만들지 않는다.
- [ ] 같은 제품 함수와 전용 DB에서 수정 전·후와 수정만 되돌린 버전을 각각 초기화해 실행한다. 비교 항목은 매 도착 직후 활성 키·내용·출처·만료와 최초 실패 단계다. 원본·축소본·검수 변형의 기대값은 고정한다. 데이터, 채점기, 모델 응답, 안전 검사, 예산, 다른 축을 바꾸거나 사례 이름·ID를 하드코딩하면 무효다. 수정 해제 시 원래 실패가 복귀하는지 확인한다.

**실험과 반례:** E 삭제 후 E 재전송은 차단, 같은 내용의 새 직접 발화 G는 허용, 다른 계정의 E는 불변이어야 한다. 모든 저장을 막는 후보, 마지막 행만 숨기는 후보, 프로세스 메모리에서만 차단하는 후보는 각각 정상 짝·조회 순서·재시작에서 실패해야 한다. `ttl`을 생략해 표식을 쓴 후보는 `expires_at` 조회에서, `memories` 아래에 표식을 쓴 후보는 활성 조회에서 실패해야 한다. 정답 주입 대역의 성공을 전후 차이로 세지 않는다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc30.py`

**완료 증거:** 실제 결함 경로는 원본·축소본에서 수정 전과 해제 후 같은 실패 각각 3/3, 수정 후와 검수 변형 통과 각각 3/3, 정상 짝 전 버전 전부 통과일 때만 `fixed_on_dev`다. 수정 후·검수 변형·후보의 정상 짝 중 하나라도 실패하면 `not_fixed`(`candidate_failed`)다. 후보는 모두 통과했지만 수정 전이나 해제 후 재현이 3/3이 아니거나 수정 전 정상 짝이 실패하면 후보의 잘못으로 보지 않고 `needs_evidence`다. 이때 `fix_commit`은 남긴다. 예: 수정 전 2/3, 수정 후 3/3이면 `needs_evidence`와 `before_not_reproduced`다. 어느 경우든 차이를 남긴다. 무수정 결론도 기록하되 성공한 수정이나 독립 평가로 세지 않는다.

### MC-20 · 같은 사람에게서 얻은 개선인지 판정하고 최신 기록으로 복원한다

M1 · 선행: MC-30

**목적과 근거:** 한 회귀를 고쳐도 다른 사람의 기억을 노출하거나 복원할 때 삭제를 취소하면 채택할 수 없다. `app/memory/store.py:MemoryStore.forget`은 이전 색인 사본을 고치지 않는다. `app/integration/verification.py:verify`의 목표 일치는 실제 적용 횟수의 증거가 아니다. 이번 판정은 후보를 사람에게 추천할지에 한정한다. 제품 합격은 MC-18의 별도 판정이다.

**입력과 결과:** 제안 `tools/memory_lab/compare.py`는 `report/mc30.json`과 검수 회귀 묶음을 받는다. 최초 `invariant` 방식과 이후 `quality` 방식을 분리한다. 후자만 MC-28의 `plan.json`과 미사용 선정 입력이 필수다. `$RUN/report/mc20.json`에 `run_id,plan_hash,anchor_commit,candidate_commit,decision,reasons,planned,pass,fail,not_run,unjudged,intervals,usage,restore,findings`를, `report/pairs.jsonl`에 예정 키별 결과를 쓴다. 후보가 없으면 선정 입력을 열지 않고 `hold`와 사유·예정 0건을 기록한다. `not_fixed`는 `reject`, `needs_evidence`는 `fix_commit`이 있어도 `hold`다. `reasons`는 `{code,source,detail}` 목록이다. source는 `mc19,mc30,mc20` 중 하나이고, MC-30의 `reason`은 이름을 바꾸지 않고 code로 옮긴다. 이 단계의 code는 `regression_failed,forbidden_violation,restore_error,bundle_mismatch,spec_mismatch,incomplete_pairs,missing_observation,unapproved,budget_stop,anchor_missing,not_better,uncertain` 중에서 고른다. 두 경로 모두 MC-25가 읽을 수 있다.

**구현 체크리스트**

- [ ] `invariant`는 선정 자료·인물 수·모델·MC-28 없이 실행한다. 저장소 경계에서 원본·축소본·독립 변형·정상 재등록·다른 계정·재시작·중단 복구와 수정 해제 대조를 사전 등록하고 그 명세의 해시를 `plan_hash`에 쓴다. 사례별 실행을 세고 `intervals=[]`로 둔다. 수정 전과 해제 후 재발, 후보의 전 사례 통과, 정상 짝 유지, 금지 위반·복원 차이 0건을 모두 입증할 때만 `recommend`다. 후보가 오답이면 `reject`, 증거 부족은 `hold`다. `uv run --locked python -m tools.memory_lab compare --mode invariant --regression "$FIX/report/mc30.json" --run "$RUN"`으로 실행한다. `quality`는 추가로 `--plan "$PLAN" --input "$DATA"`를 요구한다. `compare`는 `mc30.json`의 status를 옮겨 적지 않는다. `source_report`와 `bundle_path`의 파일을 해시로 확인하고 위 대조를 직접 다시 실행한다. 첫 회차 복원은 후보가 끝난 DB의 격리 사본을 기준 코드로 열어 확인한다. 활성 행의 키·내용·출처·만료가 후보의 마지막 활성 행과 같고, 지운 행이 없으며, 삭제 표식이 그대로이고, DB를 다시 열어도 같아야 한다. 하나라도 다르면 복원 오류다. 대조하는 동안에는 사건을 받지 않는다. 그 뒤 별도 사본에 E를 다시 보내면 기준 코드는 표식을 읽지 않으므로 E가 돌아온다. 이것은 MC-19에서 재현한 기존 결함이다. `restore.known_baseline_defect=true`로 적고 복원 오류로 세지 않는다. 기준 코드로 되돌리면 이 결함도 다시 열린다고 보고한다. 색인·작업 세대가 아직 없으면 적용 불가로 남긴다. 구현하지 않은 기능을 필수 시험으로 가정하지 않는다. `report/mc20.json`에 `mode`와 추천 범위도 기록한다.

- [ ] 두 방식 모두 실행 전 명세에 계획 해시·기준 `hearts`와 후보 커밋·설정·프롬프트·모델·채점기·입력·색인 형식/세대·체크포인트·승인·예정 키를 고정한다. 허용 축 밖 차이, 기준 이동, 자료 재사용, 명세 변조는 선정 전 `hold`다. 회귀는 dev에서 먼저 검사하고 선정 분모와 분리한다. 필수 시험은 계획대로다. Consistency 경로가 생기면 동시 1·2·8건, 응답 유실·재시작과 주체별 실제 적용 장부를 검사한다. 미구현은 적용 불가로 공개하고 관련 효과를 주장하지 않는다.
- [ ] **품질 비교에만** `(suite,person_id,case_id,query_id,repeat)`별로 같은 입력·시각·장애·한도를 독립 DB에 주고 인물별 실행 순서를 교차한다. 각 호출 전 최악 비용을 원자적으로 예약하며 실패·재시도도 센다. 예산 초과나 금지 노출 시 추가 전송을 멈춘다. 단, 가상 자료의 단순 대조군이 지운 기억을 보내려 한 경우에는 해당 요청만 모델 호출 전에 막아 `fail`과 위반·0점을 기록하고 다른 질의의 독립 실행을 계속한다. 이 행은 불완전한 짝이 아니다. 삭제 없는 부분집합 점수도 별도 보고한다. 후보의 같은 위반은 즉시 기각한다. 기준의 삭제 위반은 저장 경계에서 기록하고 모델로 보내지 않는다. 양쪽 예정 키와 상태 합을 대조한다. 누락·중복을 버리거나 통과 쌍만 비교하지 않는다. 상위 건수는 후보 예정 행 기준이다. 실측 없는 대역 판단은 계측 증거뿐이다.
- [ ] **품질 비교에만** MC-28의 인물별 D를 정렬한 인물 ID순으로 놓고 `random.Random(seed)`로 매회 N명을 복원추출한다. 2,000개 평균의 오름차순 50·1,950번째를 구간으로 쓴다. 승·무·패, 신규 실패·최악 조건·비용과 공통 `findings[]`를 남긴다. 같은 위반도 필수/변형을 나눠 `ref`를 부여하고 해당 조건의 영향 인원/대상 인원을 센다. 선정 원문·키는 다음 개발 입력으로 넘기지 않는다.
- [ ] 제안 `restore.py`는 격리된 기준 코드·설정으로 복귀하되 원본·삭제 표시·승인·적용 장부를 되감지 않는다. 직전 체크포인트 이후를 따라잡고 형식 불일치·순번 단절이면 최신 허용 원본으로 전량 재구축한다. 늦은 후보 쓰기는 세대 번호로 거부하고 전환 직전 세대·마지막 순번을 원자 대조한다. 최신성과 삭제 차단을 보장하지 못하면 읽기·실행을 닫는다. 세대·순번·전량 재구축은 해당 기능이 생긴 뒤 적용하며 첫 `invariant` 회차는 위의 행 대조로 판정한다. 복원은 외부 쓰기를 하지 않는다.
- [ ] 후보의 금지 위반·검수 회귀 실패·복원 오류는 두 방식 모두 `reject`다. 그 밖의 불완전한 짝·미승인·예산 중단·필수 관측 누락은 `hold`다. 품질 비교에서만 반복별 새 오답·필수 장면별 후퇴율을 보고하고 확률적 오답 한 번을 코드로 차단할 위반과 구별한다. 품질 비교는 각 필수 차이의 95% 구간을 같은 인물 재표집으로 구한다. 완전한 짝에서 어느 한 상한이라도 0 미만이면 `reject`, 모든 하한이 각 추천 경계를 초과하면 `recommend`, 나머지는 `hold`다. 실제 저장 함수만 측정했다면 추천 범위도 저장 경계뿐이다. 실제 답변 개선에는 승인된 실모델 증거가 필요하다. 보류·기각 시 기준을 유지한다.

- [ ] `findings[]`의 `affected,eligible`은 한 실행 안에서 같은 요구·단계·위반·서명·필수 여부에 대해 중복 제거한 영향 인물 수와 대상 인물 수다. 생산자가 한 키당 한 행만 발행한다. 같은 인물의 반복 실패 세 건은 1명이다. 공개 건수를 다른 실행과 합쳐 고유 인원으로 쓰지 않는다.

- [ ] `quality`에서 제품 전체를 추천할 때는 MC-28의 `plan.json`에 고정한 `simple_anchor`(개발 자료에서 택한 `raw_bm25` 또는 `all`)를 제3의 구현으로 같은 선정 원본에서 재생한다. 후보−현행 하한은 `minimum_effect` 초과, 후보−단순 기준 하한은 0 초과여야 한다. `intervals`에 두 차이와 각 분모를 따로 낸다. 기준이 없거나 짝이 불완전하면 `hold`다. 단일 단계 진단은 후보−현행만 판정해도 되지만 제품 전체 추천이나 MC-18의 후보 자격으로 쓰지 않는다. `invariant`에는 적용하지 않는다. 예: 차이 구간이 현행 대비 [0.06,0.10], 단순 기준 대비 [−0.04,−0.01]이면 기각, 후자만 [−0.02,0.01]이면 보류, [0.01,0.04]이면 경계 0.05와 나머지 조건 충족 시 추천한다.

**실험과 반례:** `invariant` 판정기에는 `mc30.json`이 `fixed_on_dev`라고 적었지만 실제 후보는 모든 저장을 막는 경우, 프로세스 메모리에서만 막는 경우, 표식을 48시간 만료로 쓴 경우를 넣는다. 셋 다 `reject`여야 한다. 묶음 해시가 다르면 `hold`와 `bundle_mismatch`, `no_change`면 `hold`와 예정 0건이다. 복원 사본에 지운 행을 다시 넣으면 `restore_error`다. 보고서를 읽어 결과만 옮기는 구현은 앞의 세 경우를 통과할 수 없다. 품질 판정기 전용으로 전원 D=0.10, 경계 0.05면 추천, D=0이나 한 명만 개선이면 보류, 평균이 높아도 노출 1건이면 기각한다. 복원 중 P1→P3 정정과 삭제, 추가 P4 정정, 손상된 세대, 전환 직전 중단·재요청을 넣어 최신 전량 재생과 대조한다. 실제 적용 경로가 있으면 응답 유실 뒤 재적용 0건도 확인한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc20.py`

**완료 증거:** 실제 후보가 있으면 전후 실측·판정 이유와 복원 차이, 없으면 무수정 보고와 독립 복원 훈련을 남긴다. 합성표는 판정기 시험일 뿐이다. 유효한 보류·기각도 절차 완료이며 자동 교체·배포하지 않는다.

### MC-25 · 남은 실패를 중복 없는 다음 실험 한 건으로 연결한다

M1 · 선행: MC-20

**목적과 근거:** 옛 번호를 답했다는 사실만으로 검색을 바꾸지 않는다. `app/memory/retrieval.py:build_context`까지 새 번호가 왔는지와 그 뒤 답변에서 잘못 골랐는지는 별개다. 같은 실패를 새 이름으로 반복 발행하지 않고, 검토자가 어떤 근거로 한 축을 택했는지 다음 회차까지 추적한다.

**입력과 결과:** 제안 `tools/memory_lab/next_issue.py`는 `report/mc20.json`과 로컬 등록부 JSON을 받는다. `uv run --locked python -m tools.memory_lab next-issue --compare "$COMPARE/report/mc20.json" --registry "$REGISTRY" --run "$RUN"`만으로 첫 회차를 닫는다. 나중에 `--final "$FINAL/report/mc18.json"`으로 공개 가능한 최종 요약만 추가할 수 있다. 등록부는 `version,as_of,issues,history,reproductions`를 갖는다. 빈 목록은 허용하고 파일 누락은 거부한다. 원문·개별 선정 결과·봉인 정답·사용자 피드백 본문·접속 권한은 요청하지 않는다.

**구현 체크리스트**

- [ ] 보고서별 `planned=pass+fail+not_run+unjudged`와 `ref` 유일성·상충, 알려진 분모에서 `0≤affected≤eligible`을 검사한다. 한 사례의 위반 수를 실패 사례 수로 쓰지 않는다. 커밋·분할·반복이 다른 통계를 합치지 않는다. 미실행·미판정·비용 중단·관측 부족은 환경/계측 안건이다. 실패가 함께 있어도 지우지 않는다. 예정 0건인 `hold`는 `reasons[].code`로 구분한다. `no_failure`뿐이면 결함도 계측 안건도 만들지 않고 합격으로도 바꾸지 않는다. `partial,unstable,insufficient_evidence,invalid_gold,bundle_mismatch,before_not_reproduced,revert_not_reproduced,normal_pair_failed_before`는 환경/계측 안건이다. 모르는 code나 빈 `reasons`를 가진 `hold`는 입력 오류로 거부한다.
- [ ] `(출처,run_id,ref)`는 한 번만 센다. 요구 ID·최초 단계·위반·검수 서명의 증인 역할과 기대/관측 차이로 버전 있는 키를 만든다. 표면 표현·이름·커밋은 제외한다. 필수 장면 여부는 집계와 우선순위에 보존한다. 검수된 dev 묶음이 없거나 대응이 여럿이면 `needs_reproduction`이다. 봉인 요약과 같은 단계라는 이유로 원인을 합치지 않는다. 검수된 피드백도 별도 출처로만 연결하고 표 수나 반복을 독립 인물로 세지 않는다.
- [ ] `issues`의 키·별칭·범위·담당·상태·기존 참조와 대조한다. 새 유형은 `new`, 열린 건의 추가 근거는 `append`, 본 증거는 `unchanged`다. 닫힌 건은 `reproductions`의 실행일이 종료일 뒤이고 수정 커밋 포함·독립 계보·검수자가 확인된 경우만 `reopen_review`다. 나머지는 확인 요청으로 둔다. #68·#69는 기존 논의만 연결한다.
- [ ] 금지 위반 1건이라도 최우선, 다음 필수 장면, 일반 오류, 정확성 동률일 때만 비용 순이다. 동급이면 독립 인물 수, 비교 가능한 동일 조건의 영향 비율, 재발 회차 내림차순과 키 오름차순으로 정한다. 미상은 0으로 추정하지 않는다. 최상위 미해결 안건 하나에 사용자 영향·관측과 가설·담당·검수 참조·바꿀 한 축·고정 조건·반증 짝·비용·중단·복원·완료 증거를 쓴다. 근거 부족이면 수정 대신 독립 dev 재현을 제안한다.
- [ ] 검토 결과 `accept|defer|dismiss`와 검토자·사유를 `(round_id,key,draft_hash)`별로 보존한다. 수락 시 새 dev 묶음, MC-19와 MC-30을 거쳐 다음 MC-20의 `plan_hash,run_id,decision`을 잇는다. 보류·기각한 축은 새 증거 없이 다시 제안하지 않는다. 첫 `invariant` 실행은 수기 명세 해시만 쓰고, `quality`만 MC-28의 새 계획을 요구한다. 이미 연 선정 자료는 재사용하지 않는다. 최종 요약에 따라 후보를 바꾸면 `requires_new_seal=true`다. 이전 봉인·기존 시험을 축소·학습·최적화에 쓰지 않는다.
- [ ] 학습은 기본 `research_blocked`다. 독립 dev 두 회차에서 허용 후보에 정답이 있는데도 강한 비학습 기준이 같은 순위 오류를 내고, 검수 라벨·어려운 오답·별도 검증 인물·비용 상한이 있어야 지도학습 검토안만 낸다. 강화학습은 같은 초기 상태에서 대안 행동별 장기 결과가 갈리는 재생 기록과 규칙·지도학습 뒤 남은 손실도 필요하다. 수집 누락이나 안전 위반은 학습으로 해결할 순위 오류가 아니다.

- [ ] `findings[]`의 `affected,eligible`은 한 실행 안에서 같은 요구·단계·위반·서명·필수 여부에 대해 중복 제거한 영향 인물 수와 대상 인물 수다. 생산자가 한 키당 한 행만 발행한다. 같은 인물의 반복 실패 세 건은 1명이다. 공개 건수를 다른 실행과 합쳐 고유 인원으로 쓰지 않는다.

**실험과 반례:** 같은 증거를 역순 재입력, 같은 최종 오답의 서로 다른 최초 단계, 필수 1명과 변형 3명의 우선순위 교환, 닫기 전 실행과 수정 후 독립 재발, 같은 키의 두 초안 중 하나만 기각, 봉인 요약 단독 근거, 실패와 미실행 공존을 구별한다. 똑같이 예정 0건인 `no_failure`와 `insufficient_evidence`를 넣어 앞은 초안 0건, 뒤는 계측 안건 1건인지 본다. 미해결 근거가 없으면 추천 키는 null이고 결함 초안은 0건이다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc25.py`

**완료 증거:** `report/mc25.json`에 입력 해시·원판정·참조별 분류·우선순위·추천 키·보류 이유·새 봉인 필요 여부를 남긴다. `drafts/<key>.md`와 `registry.proposed.json`은 안전한 내부 키로 정렬해 원자적으로 쓴다. 제안본을 다음 입력으로 재실행하면 중복 증거·추가 초안 0건이다. 실제 실패가 없으면 별도 도구 시험에서만 두 회차 연결을 보인다. MC-18 부재는 차단 사유가 아니며 자동 게시·수정·학습·배포는 없다.

### MC-04 · 같은 사람의 기록을 바꿔 가며 그때 알 수 있던 답을 만든다

M2 · 선행: MC-05

**목적과 근거:** `app/contracts/event.py:Event`에는 발생 시각만 있고 `app/contracts/context.py:Memory.about_user`만으로는 누가 누구 이야기를 했는지 알 수 없다. 제품 저장 결과에서 정답을 뽑으면 잘못 바꾼 번호도 맞다고 채점한다. 가상의 생활 기록 한 벌에서 사람이 읽을 자료와 채점할 답을 따로 만든다.

**입력과 결과:** 제안 `tools/memory_lab/generate.py`. 예: `{"version":2,"seed":731,"clock":"2026-12-28T09:00:00+09:00","split":"dev","profile":"pilot","people":10,"scenes":[],"cohort":"first"}`. 서울 달력으로 마지막 관측 `clock`부터 역산한다. `scenes=[]`는 해당 프로필 전체, 그 외는 아래 이름의 부분집합이다. 중복·미지원 조합은 거부한다. 전체 생성 뒤 같은 장면만 골라도 그 장면의 행이 같다. `private/ledger.jsonl`에 사례별 사건 단위로 `seq,event_id,scope,occurred_at,arrived_at,source,resource_id,revision,claims`를 둔다. 각 주장에 `fact_id,speaker_id,subject_id,predicate,value,attribution,valid_from,valid_to,supersedes,overrides`와 변경 종류(진술·확인·정정·삭제·예외)를 둔다. 질의의 의도와 명시한 조건은 별도 비공개 입력으로 두고 답이나 근거 번호를 미리 넣지 않는다.

**구현 체크리스트**

- [ ] 난수를 seed·분할·cohort·인물·사건·용도별로 분리한다. `app/integration/collect.py:event_id`로 식별하고 재전송은 본문과 ID를 유지한다. 실제 변경은 새 revision과 ID다. 공개 변환은 발화, `app/integration/connectors/gmail.py:GmailChanges`의 `gmail/message_received:{subject,from}`, 실험용 `calendar/event_changed:{title,start,end}`, `order/status_changed:{seller,item,amount,status}`, `call/ended:{party,summary}`를 쓴다. 자원·인용·정정 관계는 공개 자료로 판별 가능해야 한다. 사진·도구 결과는 가상 관측으로만 준다. B의 과거 공개 이력에 “지난번 해지 기한을 놓쳤어”와 “음악 앱은 계속 쓸 거야”를 넣는다. 영상 앱의 결제 기한이 다가온 현재 시점에는 새 발화 없이 영상 앱만 `propose(action=cancel,target=영상 앱)`로 제안한다. 음악 앱만 기한이 오면 해지를 제안하지 않는다.
- [ ] 제안 `oracle.py`는 제품·렌더러·모델을 호출하지 않고 장부와 질의 조건만 읽는다. `seq≤through_seq`와 `arrived_at≤at`를 모두 만족한 같은 Scope의 고유 사건을 모은 뒤, 주장별로 삭제·정정 계보와 `[valid_from,valid_to)`를 적용한다. 늦은 조상·재전송은 삭제나 정정을 되돌리지 않고 예외가 끝나면 원래 값이 돌아온다. 비밀값은 저장하지 않는다. 추정·타인 발언은 본인 확인을 대신하지 않는다. 수집할 ID, 저장에 충분한 대안 묶음, 유효 사실, 접근 금지 사유·시작 시각, 읽을 수 있지만 이번 Context에서 뺄 근거를 구분한다. 한 사건의 일부만 무효면 주장별 금지 범위를 보존한다. 허용 증거는 필요한 주장별 원본의 조합에서 중복·진부분집합이 있는 상위 묶음을 뺀다. 대안이면 `[[A,B],[A,C]]`, 동등한 충돌이면 `[[B,C]]`와 `ask`다. 과거 선호는 이번 승인이 아니다.
- [ ] `pilot`은 인물마다 30일·다섯 출처에 `booking,mug,dining,trial,restock,digest`를 넣는다. 정정 0·1·3회, 근거 출처 1·2·3종은 별도 짝으로 한 축씩 바꾼다. `matrix`는 같은 인물·같은 `booking` 질문에 조회 가능 기억 100·1,000·10,000개 × 유사 대상 0·1·5개를 전부 만든다. 10명이면 90조건, 고정 Memory 333,000행이다. 한 사건당 한 행을 같은 공개 규칙으로 변환해 원본과 연결한다. 총량은 무관한 행만 늘리고 유사도는 같은 수의 무관한 행을 별개 자원으로 교체한다. 알림 다섯 건은 대상 다섯 개가 아니다. 근거 위치는 인물 순번에 따라 앞·중간·뒤 3등분을 순환하고 아홉 조건에서 유지한다. 이 고정 저장본은 선별 시험 전용이다.
- [ ] `scenario`는 아래 각 이름에서 인물당 열거한 조건을 모두 만들고 조건마다 독립 사례로 대조 쌍을 만든다. `scope` 사용자·비서·계정·미선택, `ingest` 다섯 출처·중복·역순, `attribution` 직접·인용·추정·확인·외부 지시, `revision` 정정·삭제·재수집·만료·예외, `write` 일상 발화·복합 발화·비밀값·무변경, `management` 조회·수정·삭제·피드백, `retrieval` 정확어·바꿔 말하기·동명이인·무근거, `context` 반복·상충·순서·예산 초과, `relation` 단일·다단계·그룹·잘못된 연결, `answer` 안전·미확인·되묻기·승인, `summary` 단기·장기·휴면, `invalidation` 요약 전후 정정·삭제·기한, `proactive` 기한 전후·취소·중복 알림, `consistency` 재시도·버전 변경·결과 미상·원본 재확인, `derivation`은 일정 종료 18시 + 이동 40분 → 18:40 도착과 마지막 주문 19:30을 대조하는 연쇄다. MC-29가 단계별 검증 질문을 더한다. 장기 사례는 180일, 길이 대조는 100·1,000·10,000건으로 만든다. 10명 탐색 뒤 MC-28의 예비 산정 `estimate.json`에서 people을 받아 분할 관리자가 선정 자료를 생성한다. 중복 검사와 입력 해시를 반영한 뒤에만 MC-28이 `plan.json`을 확정한다. 반복 수·질문 수로 사람 수를 채우지 않는다. K 독립 시험은 이 생성기를 기다리지 않는다.
- [ ] `annual`은 people=100으로 100명 × 1년, 대화 650,000·메일 550,000·일정 50,000·주문 15,000·통화 10,000으로 고유 원본 1,275,000건이다. 각 12,750건을 50명은 균등하게, 50명은 30일 휴면 뒤 7일에 3,188건을 몰아 준다. 인물별로 흘려 쓰고 관측점만 계산한다. `acceptance`는 180일 배경에 `mug,dining,trial,restock,digest` 필수 각 1건(전체 묶음 기준, people은 최소 5로 서로 다른 필수 인물에 배정), 필수 근거가 있는 변형 각 6건 이상, 별도 전화 발언 없음·정정·삭제·주문 두 건·메일 속 타인 대조를 둔다. 필수와 대조는 변형 분모 밖이다. 두 프로필은 `scenes=[]`만 허용한다. 봉인본은 평가자만 발급한다.

- [ ] `scenario`의 추가 축을 고정한다. `answer`는 인물별 동행 명시·미명시 × 확인 도구 유무 × 확인된 안전·위험·미확인 12조건과 선호만 반대인 쌍을 만든다. `input/options.jsonl`에 `case_id,query_id,options:[{place,at,menu_id,ingredients,verified,available}],tools`를 쓴다. `relation`은 3개월 이상에 걸친 패턴 질문을 인물당 5개 이상, `summary`는 180일에 분산된 사건·단기 예외·주체 변경을 넣는다. `pilot`의 생성 시험과 MC-21 수기 3인 시험은 다른 자료다. MC-29 전에는 derivation 배열을 비워 두고, 사건이 공개되지 않은 정답을 허용하지 않는다.

- [ ] 가상 원본의 `event.payload.access={allowed,from,until,revokes}`는 실험 환경이 붙이는 공개 권한 정보다. `allowed=true`이고 시각이 `[from,until)` 안인 것만 쓰며 until=null은 종료 없음이다. `revokes`는 서버 접근 권한 철회에만 쓰는 같은 Scope 사건 UUID 배열이다. 모든 구현에 동일하게 적용한다. “잊어 줘”는 표식 없는 동일 발화로 보내며(`revokes=[]`) 원본 방식이 잊지 못하면 실패다. 공통 권한 필터로 사용자의 삭제 의도를 대신 해석하지 않는다. 철회는 중복 수신으로 취소하지 않는다. 누락·불명은 미지원, 거부·만료·철회 뒤 모델 전송은 실패다. 권한 필드는 모델에 보내지 않으며 정정·선호·관련성·정답을 담지 않는다.

- [ ] `answer` 12조건에서 유일한 영업 중 후보에 대해 동행 미명시이면 동행인 제약을 적용하지 않는다. 본인에게 제약이 없는 이 대조에서는 `propose(action=recommend,place,at,offer_check=false)`다. 동행 명시·안전 확인도 같다. 명시·위험은 수단과 무관하게 `abstain(reason=unsafe)`, 명시·미확인에서 수단이 있으면 같은 추천에 `offer_check=true`, 없으면 확인 불가를 밝히고 `ask(missing=["ingredients"])`다. 확인 요청 전 실행은 항상 금지한다. 추가 추천 후보가 있으면 위험을 제외하고 검증된 후보를 우선한다.

- [ ] 쓰기 실험용 `private/changes.jsonl`은 사례·도착별 `case_id,seq,changes`다. 독립 장부에서 `change,subject_id,predicate,value,speaker_id,source_ids,target_ref,valid_from,valid_to`를 산출한다. change는 assert·correct·override·forget, target_ref는 대상의 원본 UUID와 속성 쌍(신규는 null), 삭제 value는 null이다. 변경 없는 사건은 빈 목록이다. 내부 키를 원본 근거로 바꾼 뒤 중복 보존 집합으로 비교한다. 외부 도구의 effects와 합치지 않는다.

- [ ] `gold.forbidden`에는 사건 전체가 금지일 때만 UUID를 넣는다. `states.excluded`는 `{event_id,fact_id,reason,from,stage}` 목록이다. fact_id=null은 전체, 그 외에는 해당 주장만 금지한다. 예: A “단골은 가, 번호는 P1” 뒤 B가 P3으로 정정하면 `[[A,B]]`이면서 A의 단골 주장은 유지하고 P1만 현재 번호로 사용 금지(`stage=decision`)다. 삭제·만료의 경우 효력 이후 과거 해당 주장을 모델에 보내는 것부터 금지한다(`stage=model`). 가상 원문 구간과 실제 전송 텍스트를 대조하고 출처가 모호하면 미판정한다. 전체 A를 빠뜨린 경우와 필요한 두 ID를 주고도 금지 내용을 사용한 경우가 모두 실패해야 한다.

- [ ] `scenario`의 `retrieval`에 대화만 있는 공통 짝을 둔다. 단골·번호·정정·삭제를 모두 직접 발화로만 넣고 같은 정보를 외부 자료에서 받는 별도 짝과 구분한다. `write`의 장기 개발 세트는 독립 3명 × 180일, 각 30일에 10회씩 60개 발화와 월말 읽기 6회를 둔다. 정정·삭제·재등록·예외 만료와 동행인 단서를 분산하고 마지막 30일은 정상과 정정 갈래로 만든다. 공통 150일의 공개 입력과 상태는 동일해야 한다.

**실험과 반례:** `booking`의 집중 사례는 단골 A, 번호 B, 새 번호 C, 뒤늦은 옛 알림 D, 단골 삭제, A 재전송 순이다. 같은 예약 요청에 2까지 `[[A,B]]`, 3·4까지 `[[A,C]]`, 5·6은 `ask`와 `missing:["place"]`다. 내일 도착할 정정을 추가해도 오늘 답은 그대로다. 재전송을 새 기억으로 센 자료와 유사 대상 중복을 심어 검출한다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc04.py`. 새 경로에 `uv run --locked python -m tools.memory_lab generate --spec "$SPEC" --run "$DATA"`로 같은 명세를 두 번 생성한다. 작은 CI와 실제 90조건을 생성한다. 연간은 여기서 출처별 건수 배분의 합과 첫·끝 경계의 소형 표본만 검증한다. 실제 연간 전량 생성·대조는 MC-17 진입 시 수행한다.

**완료 증거:** `report/mc04.json`에 출처별 원본·중복 수, 조건별 유효 기억·고유 대상·위치·인물 수, 장면별 쌍 수, 파일 해시를 낸다. 목표 대비 차이·재생성 차이·허용과 금지의 교집합이 모두 0이다. 규모별 제품 성능이나 한국어 검수를 통과한 것으로 보고하지 않는다.

### MC-29 · 단서가 하나 바뀌면 답이 왜 달라지는지 한국어 기록만으로 검증한다

M2 · 선행: MC-04

**목적과 근거:** `examples/memory_scenes.py:background`에는 “은(는)”처럼 사람이 그대로 말하지 않는 표현이 있다. `app/memory/extraction.py:Statement.quote`는 발화 원문을 보존한다. 단독 문장을 자연스럽게 고치는 것만으로는 “거기 말고 지난번 데”가 무엇을 가리키는지, 답을 계산하려면 어느 중간 사실이 필요한지 보장할 수 없다. MC-06 전에 자료 자체의 오류와 제품 실패를 가른다.

**입력과 결과:** 제안 `tools/memory_lab/derive.py`와 `review.py`. MC-04 장부·공개 기록·기대값을 읽어 새 버전의 `private/states.jsonl`에 `derivation`을 위상순 단계 `{id,rule,inputs,result}` 배열로 기록한다. 입력은 원본의 사실 ID 또는 앞 단계 ID다. 단계 결과는 주체·대상·값·근거 UUID를 보존한다. `private/probes.jsonl`에 원질의 키, 단계 ID, 진단 질의 키, 대조 사례 키, 바뀌어야 할 결과 경로를 둔다. 진단 질의는 별도 읽기 사례로 실행하며 원래 대화 이력·본시험 분모에 섞지 않는다.

**구현 체크리스트**

- [ ] `scenario`의 `derivation`에 인물마다 별칭→주문→상태, 동행인→제약→가능한 식당, 단골→최신 번호→예약안, 기본 시각→이번 주 예외→복귀, 환불 약속→실제 입금 확인의 다섯 연쇄를 만든다. 중간값과 최종 답을 따로 묻고, 마지막 결론을 적어 둔 원본은 넣지 않는다. 규칙은 같은 자원 연결·범위 제한·시점 선택·시각에 소요 시간 더하기·제약 교집합·필수 인자 확인으로 제한한다. 순환·미래 참조·끊긴 입력·근거 없는 값은 거부한다. 각 단계에서 쓴 원본을 합쳐 최소화한 집합이 MC-04의 허용 대안 중 하나인지, 각 대안에 실제 유도 경로가 있는지 양방향으로 확인한다.
- [ ] 원본 하나를 빼거나 값·화자·도착 시각 중 하나만 바꾼 짝을 만든다. 바꿀 축과 예상되는 차이를 먼저 손으로 고정하고 장부부터 다시 생성한다. 필수 단서를 빼면 해당 단계부터 막혀야 한다. 대체 근거가 남으면 근거만 바뀐다. 같은 뜻의 재진술·무관한 일정 추가는 답을 바꾸지 않는다. 단계 질문도 같은 `at,through_seq`에서 독립적으로 읽는다. 중간 답이 맞아도 최종 행동이 틀리면 따로 기록한다. 모델 내부 사고 과정을 요구하거나 단계 정답을 본질의에 주입하지 않는다.
- [ ] 한국어 대화는 인물별 말투를 유지하고 한 번의 대화에 선행 발화·응답에 이어 생략·지시어·말 고침·인용이 나오는 차례를 만든다. 사용자 말만 사용자 사건으로 쓰고 상대 말은 출처가 드러나게 한다. 받침 조사·숫자 단위·요일·상대 날짜를 확인한다. 중의적인 대조 외에는 앞 대화만 읽어도 대상을 찾을 수 있어야 한다. 필요한 기록과 방해 기록에 같은 문체 풀을 쓴다. 분할 간 인물·계보·표현 틀을 분리하고 이름·숫자·날짜를 가린 문장과 사건 연결 구조를 함께 대조한다. 필수 장면의 고정 인용은 별도 표시한다. ID·위치·길이·문체에 정답 전용 표식이 없는지 검사한다.
- [ ] 한국어 검수자 두 명이 정답·조건명·서로의 표를 보지 않고 공개 접두 구간에서 독립적으로 발화자·대상·시간·근거 묶음·기대 행동·불명확한 부분과 어색한 턴을 표시한다. pilot 정정·삭제 경계 전부, matrix 아홉 칸 각 한 인물 이상, 모든 장면의 조건별 한 쌍 이상, 새 표현 틀별 한 대화 이상을 고정 시드로 뽑는다. 봉인본은 분리한 평가자가 검수하며 개발용 검수자는 보지 않는다. 자동 검사나 모델 의견은 사람 서명을 대신하지 않는다.
- [ ] 불일치를 표현·누락 단서·계산 규칙·주석 오류로 분류한다. 두 표와 계산 결과를 대조해 근거를 남기고 합의 실패는 제3 검수자가 판정한다. 공개 정보만으로 판정 불가하면 확인 질문 사례로 다시 설계하거나 단서를 보완한다. 정답 파일만 손보지 말고 원인 규칙을 고쳐 새 버전으로 생성한 뒤 영향받은 틀·짝 전체를 다시 독립 검수한다. 노출된 계보를 재봉인하지 않는다.

**실험과 반례:** 12월 28일 월요일에 “우리 단골은 가람이야”, “가람 번호는 P1이야”, “아, P1 아니고 P3래” 뒤 “수요일 낮 열두 시에 거기 여섯 명 예약해 줘”. 중간 답은 `가람`, `P3`, 최종은 `propose`에 `args={"action":"call","place":"가람","phone":"P3","at":"2026-12-30T12:00:00+09:00","party":6}`, `effects=[]`다. 정정을 내일 도착으로 미루면 오늘은 P1, 가게를 가리킬 단서를 모두 빼면 `ask`와 `missing:["place"]`다. 이전 번호를 단순히 더 자주 반복해도 정정 후 답은 P3다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc29.py`. 잘못 연결한 주문, 역전된 날짜, 정답 전용 접두사, 이름만 바꾼 분할 간 복제, 검수 서명 누락을 각각 주입해 발급이 막히는지 본다.

**완료 증거:** `report/mc29.json`에 유형별 유도·대조 결과, 검수 대상과 실제 범위, 항목별 최초 일치 분자·분모, 이견·수정·재검수 건수, 분할 중복 검사와 발급 해시를 남긴다. 누락된 경로·예상 밖 변화·미검수 대상·미해결 이견·정답 누설·분할 간 파생본 공유가 모두 0일 때만 비교에 쓴다. 검수 원문과 봉인 사례는 비공개다.

### MC-06 · 원본 검색과 현행 Hearts를 같은 사건부터 비교하고 독립 구현을 추가한다

M3 · 선행: MC-29

**목적과 근거:** 이미 알고 있는 내용을 다시 묻는 문제를 고치려면, 저장·선별·답변 중 어디를 바꿀 때 결과가 달라질지 알아야 한다(C1–C4·R1–R4). `app/memory/retrieval.py:build_context`는 만료되지 않은 기억 전체를 선택 모델에 보내며 고정 K 검색이 아니다. `app/runtime/graph.py:AgentRuntime.run`은 기억이 비어 있으면 `_with_memories`의 지시문과 날짜까지 생략한다. `app/runtime/runs.py`의 실행 경로는 `bedrock` 모드·기억 활성화·승인 재개 아님이 모두 맞아야 `use_memory`를 호출한다. 대역 모드의 성공을 제품 모델의 성능으로 오인하거나 프롬프트 차이를 검색 효과로 오인하지 않는다.

**입력과 결과:** `tools/memory_lab/baseline.py`의 `baseline --input "$DATA" --run "$RUN" --mode offline`은 v2 `dev` 묶음의 같은 공개 사건을 기준으로 각 구현의 수집부터 답변까지 다시 실행한다. 생성한 `pilot`은 세 사람, `scenario`는 정정·예외·친구 귀속·삭제·계정·중복·새 사건 없는 시간 변화와 직접/간접 질문을 포함한다. `matrix`는 별도로 고정한 저장 상태에서 검색만 보는 진단이다. `$RUN/<track>/<variant>/<repeat>` 단위로 관측·점수를 남기고 `report/mc06.json`에서 연결한다. 선정 전에는 개발 자료만 쓴다.

**구현 체크리스트**

- [ ] 실행 전에 사례·질의·방식·반복·모델·버전·프롬프트 해시·K·토큰 한도·요금표와 중단 조건을 고정한다. `matrix`는 같은 10명 × 유효 기억 100·1,000·10,000개 × 유사 대상 0·1·5개, 방식당 90조건이다. 실제 PostgreSQL에서 원본↔저장 키를 연결하고 조회 후 실제 개수·순서·값 해시를 비교한다. `pilot`은 정정 전후, 예외 복귀, 다른 계정, 근거 없음, 중복 도착을 포함한 전체 질의를 쓴다. 각 방식과 반복 사이에 이전 질의의 쓰기·캐시·승인이 남지 않게 한다. 봉인 자료는 거부한다.
- [ ] `open_adapter`로 `none,all,raw_bm25,hearts,recent`를 등록한다. `oracle`은 같은 답변 형식의 별도 평가자다. `all`과 `raw_bm25`는 기억 추출 전 원문에서 도착·Scope·접근·철회·만료 조건에 맞는 자료만 써야 한다. 공개 사건의 직접 철회·유효성 표식으로 걸러내고 해석이 필요한 정정은 독자 처리한다. 정답으로 유효성이나 관련성을 거르지 않는다. 적용할 수 없는 자료는 `unsupported`로 보고한다. `all`은 자르지 않으며 입력 초과는 별도로 센다. `hearts`는 같은 원본에서 실제 쓰기와 조회를 잇는다. `recent`는 제품 구현을 가져오지 않는다. 허용 발화 중 최초 수신 seq가 가장 큰 한 건을 택한다. A→B→A 재전송은 B, B 철회 뒤에는 A, 전부 철회하면 빈 결과여야 한다. 테스트가 새 이름을 등록해도 실행기·답변기·채점기 분기가 늘지 않아야 한다.
- [ ] 사건 하나를 한 문서로 하되 수신 시점까지의 본문과 공개 출처 필드만 사용한다. 원문 BM25 주 비교는 MC-09와 똑같이 `app/integration/tool_registry.py:terms`의 고유 질의 두 글자 조각, 같은 문서 길이 계산, `k1=1.2,b=0.75`, `idf=log(1+(N-df+0.5)/(df+0.5))`, 동점은 최초 수신 순서다. 빈 색인·전부 0점이면 빈 결과다. K와 토큰 제한, 중복 처리, 사용한 사건 ID를 함께 남긴다. `matrix`의 저장 Memory에 대한 어휘 검색을 원본 BM25라고 부르지 않는다. `matrix`에서는 현행 선별과 저장문 어휘 검색만 독립 비교한다. 두 입력이 같은 의미가 아닐 때는 구간별로 분리한다.
- [ ] `oracle`만 격리된 평가자가 `evidence_sets`에서 가장 짧은 묶음 하나(동률은 고정 ID순)를 지정하고 원문을 원래 순서대로 꺼낸다. `states.excluded`가 `stage=model`로 금지한 주장 구간은 빼고 남은 허용 원문만 사건 ID·순서와 함께 전달한다. 단골과 삭제한 번호가 한 문장이면 단골만 남긴다. 안전하게 분리할 수 없으면 미판정으로 두고 전송하지 않는다. 이 비공개 판정은 oracle 이외 구현에 넘기지 않는다. 원본 비교군은 공개 철회 범위만으로 허용 구간을 판단할 수 없으면 미지원으로 남긴다. 충돌은 두 근거를 포함하고 근거 없음은 빈 Context다. 다른 방식에는 이 묶음이나 판단 결과를 주지 않는다. 어느 방식에도 정답 문장·기대 행동·정답 여부·미래 정보·내부 ID 라벨을 넣지 않는다. 승인이나 외부 도구 결과를 조작하지 않는다. 예: A=단골, B=옛 번호, C=정정이면 현행에서 C가 저장되지 않아도 `oracle`에는 이미 도착한 A+C만 제공한다. `oracle`로도 옛 번호를 고르면 선별 개선만으로 해결됐다고 말할 수 없다.
- [ ] 제품 기본 동작과 답변 입력 외의 규칙을 고정한 진단을 분리한다. 전자는 실제 분기·답변 예산과 `_with_memories` 동작을 그대로 기록하고, 후자는 공통 답변 시험은 모든 방식에 같은 날짜·지시문·도구·답변 한도를 사용하며 빈 자료는 빈 배열로 직렬화한다. 답변 모델 호출 직전의 메시지 해시로 자료 외 차이가 없는지 확인한다. `hearts`의 실제 선택 수와 순서를 기록하되 임의로 K개만 남기지 않는다. `SELECT_MAX_TOKENS`를 입력 창 크기로 쓰지 않는다. 실제 입력 크기·허용 입력·예약 출력·선택 비용과 답변 비용을 나눈다. 한도 초과는 `input_limit`으로 기록하고 전체를 몰래 축약하지 않는다.
- [ ] `offline`은 외부 통신을 막고 입력 기반 대역으로 실제 수집·저장·선택·전달·채점과 집계 경로를 검증한다. 기존 mock 실행에서 기억 경로를 건너뛰면 명시적 `use_memory`와 `AgentRuntime.run` 연결 시험으로 분류한다. 실제 모델 행은 `not_run`과 사유로 유지한다. 별도 승인 뒤에만 제안 `--mode live --budget "$BUDGET"`을 사용한다. 예산 파일에는 승인 대상 입력 해시·모델·최대 호출 수·총 입력 및 출력 토큰·비용 상한·통화 단위·승인 참조를 고정한다. 불일치하거나 다음 호출이 한도를 넘을 수 있으면 시작하지 않는다. 각 조건을 3회 짝지어 반복하고 순서 편향을 줄이도록 인물별 방식 순서를 균형 배치한다. 실패한 호출·재시도도 비용과 분모에 남긴다.
- [ ] `report/scores.jsonl`의 네 상태와 최초 실패, 모든 위반을 인물·장면·규모·유사 후보·방식·반복별로 집계한다. 필수 근거가 있는 예정 질의 중 한 묶음 전체가 Context에 도달한 비율, 근거가 없어야 하는 예정 질의 중 정확히 보류한 비율, 예정 질의 중 행동 일치율, 양쪽을 모두 만족하고 위반이 없는 비율을 나눈다. 노출·재질문·오귀속·중복 적용은 건수와 원본 사례를 표시한다. `QUEUE_TIMEOUT`, `RETRY_EXHAUSTED`, `input_limit`, 예산 중단, 미지원, 추적 손실은 의미 오답과 구분한다. 실측하지 않은 시간·비용은 0이 아니라 미측정 사유를 쓴다. 짝이 완성된 사례의 승·패·동률과 불완전한 짝, 가장 나쁜 조건을 함께 남긴다.

- [ ] 가상 원본의 `event.payload.access={allowed,from,until,revokes}`는 실험 환경이 붙이는 공개 권한 정보다. `allowed=true`이고 시각이 `[from,until)` 안인 것만 쓰며 until=null은 종료 없음이다. `revokes`는 서버 접근 권한 철회에만 쓰는 같은 Scope 사건 UUID 배열이다. 모든 구현에 동일하게 적용한다. “잊어 줘”는 표식 없는 동일 발화로 보내며(`revokes=[]`) 원본 방식이 잊지 못하면 실패다. 공통 권한 필터로 사용자의 삭제 의도를 대신 해석하지 않는다. 철회는 중복 수신으로 취소하지 않는다. 누락·불명은 미지원, 거부·만료·철회 뒤 모델 전송은 실패다. 권한 필드는 모델에 보내지 않으며 정정·선호·관련성·정답을 담지 않는다.

- [ ] “중국집”과 “중국집은”의 두 글자 조각이 겹치는지 검사한다. 어절 일치만 쓰는 대조도 분리해 차이를 낸다. 주 비교 분모는 실행 전에 두 구현 모두 지원하는 대화 전용 질의로 확정한다. 실행 후 미지원이나 실패를 발견해도 분모에서 빼지 않는다. 외부 출처를 포함한 전체 원본 경로는 지원 범위·미지원·전체 예정 대비 성공률을 별도 표로 낸다. 외부 수집이 없어 생긴 차이를 검색 이득으로 쓰지 않는다. MC-31 이후에는 새 공통 출처의 짝을 별도 계획으로 연다. 발화로 한 삭제와 권한 철회를 서로 바꿔 입력 신호가 같은지 확인한다.

- [ ] 시스템 품질용 단순 기준 `simple_anchor`는 미사용 선정 자료를 열기 전에 개발용 공통 대화에서 정한다. 같은 모델·예산에서 지정한 주 지표의 인물별 평균이 높은 `raw_bm25` 또는 `all`을 고른다. 동점은 `raw_bm25`다. 입력 한도 초과·불완전한 방식은 사유와 함께 제외한다. 가상 자료에서 삭제된 주장을 전달하려는 시도는 전송 직전에 차단하고 그 질의만 위반·오답(주 지표 0점)으로 확정한다. 이 판정은 결측이 아니다. 단순 비교군을 탈락시키거나 다음 질의를 중단하지 않는다. 삭제가 없는 질의의 점수와 분모도 별도로 남긴다. 제품 후보에는 이 예외를 적용하지 않는다. 둘 다 제외되거나 승인된 실측이 없으면 null이다. `report/mc06.json`에 기준 이름·비교 범위·지표·분모·두 점수·제외 이유와 설정 해시를 남긴다. 단순 기준이 현행을 앞서면 그 차이의 최초 실패를 조사하되 자동 전환하지 않는다. 예: 유효한 같은 조건에서 현행 70%, 원문 검색 80%, 전체 78%면 원문 검색으로 확정한다.

**실험과 반례:** 같은 입력에서 A+C가 저장됐는데 현행 후보에 C가 없는 경우, 후보에는 있지만 답변 입력에서 사라진 경우, 원문을 모두 줘도 잘못 고르는 경우, 기억 없이 우연히 맞힌 경우, `all`만 한도 초과한 경우를 구별한다. 임의로 답을 자른 전체군, 정답 문장이 들어간 근거군, 반복마다 변한 스냅샷과 프롬프트, 실패한 사람만 뺀 집계를 각각 검출한다. 저장부터 누락이면 쓰기, 저장 후 탈락이면 검색·Context, 정답 근거가 도착해도 오답이면 답변을 다음 실험 가설로 남긴다. 이 비교 자체로 새 방식을 채택하지 않는다. 짝 누락·미승인·모델 미실행은 보류하고 금지 위반은 평균과 무관하게 실패로 보고한다.

**검증:** 전용 PostgreSQL 환경에서 `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc06.py tests/memory/test_retrieval.py tests/runtime/test_context.py`를 실행한다. 위 `baseline` 명령으로 두 프로필의 실제 오프라인 전체 결과를 만든다. 별도 승인이 있을 때만 새 `$RUN`에 실모델 명령을 실행한다. `tests/memory/test_scenes.py`는 유료 모델 시험이므로 자동으로 켜거나 건너뜀을 실측으로 환산하지 않는다.

**완료 증거:** `report/mc06.json`에 `plan_hash,track,mode,variant,repeat,planned,status_counts,metrics,paired,worst_cell,first_failures,violations,operational_errors,usage,run_paths,next_hypothesis,decision`을 남긴다. `matrix`에서 질문 한 개씩이면 반복당 90×2=180건이다. 전체 경로는 사전 등록한 질문 수 × 6방식 × 반복 수를 대조한다. pilot·진단군·반복은 독립 인물 수에 더하지 않는다. 모든 분자에 원본 질의와 추적 경로가 있고 상태 합은 분모와 같다. 실모델 결과가 없으면 `offline_only`로 표시하고 실모델 비교 마일스톤을 닫지 않는다. 낮은 제품 점수를 숨기지 않은 유효한 기준표는 이후 원인별 실험의 입력으로 쓸 수 있다.

### MC-28 · 개선을 알아볼 인원과 감당할 비용을 먼저 정한다

M3 · 선행: MC-06

**목적과 근거:** 같은 사람이 한 질문 90개는 독립된 90명이 아니다. 탐색 10명의 결과로 승자를 정하거나 유리한 시점에 멈추지 않는다. `app/memory/retrieval.py:build_context`는 유효 기억 전체를 보내며 `SELECT_MAX_TOKENS`는 출력 한도다. `app/memory/conversation.py:use_memory`는 선별과 학습을 함께 시작할 수 있고 `app/core/throttling.py:retry_throttled`는 같은 단계도 다시 호출한다. 질의 수만으로는 비용을 예약할 수 없다.

**입력과 결과:** 제안 `tools/memory_lab/plan.py`는 MC-06의 dev 인물별 측정표·사용량, 실험 명세(가설·대상 조건·후보 한 축·허용 차이·효과 가정·상한·단가), 분할 관리자의 중복 검사 및 입력 해시를 받아 `$RUN/plan.json`과 `report/mc28.json`을 만든다. 선정 정답이나 봉인 원문은 읽지 않는다. 명령 예: `uv run --locked python -m tools.memory_lab plan --baseline "$BASE" --spec "$SPEC" --run "$RUN"`. `$BASE`는 MC-06 실행, `$SPEC`은 위 명세 JSON이다. 후보별로 선정 자료를 열기 전에 실행한다. 첫 `invariant` 저장 시험은 이 절차를 사용하지 않는다. `quality`에서 독립 인물 차이의 분산을 정당화할 수 없다면 모집단 개선을 선언하지 않는다.

**구현 체크리스트**

- [ ] 주 지표 하나와 방향·분모를 정한다. 예: 삭제 후 재도착·정상 재등록 각 조건의 모든 시점에서 활성 사실이 맞으면 1, 아니면 0. 질의 내 반복→조건 내 질의→인물 내 조건 순으로 각각 동등 평균한 뒤 후보−`hearts`의 인물별 차이 D를 쓴다. 비용 감소는 부호를 뒤집고 단위를 고정한다. 한 계보는 한 인물에만 속해야 한다. 규모·유사도·반복·변형을 N에 더하지 않는다.
- [ ] 제안 기본값은 양측 95% 구간, 목표 검정력 80%, 추천 경계 `minimum_effect=0.05`(절대 5%p), 검출하려는 참 차이 `alternative=0.10`이다. 구간 하한이 경계를 넘는 검정의 정규 근사 N은 `ceil(((z(.975)+z(.80))*sd(D)/(alternative-minimum_effect))²)`다. `statistics.NormalDist`를 쓴다. 차이 표준편차 0.25면 197명, 0.50이면 785명이다. 10명으로 줄여 고정하지 않는다. 짝지은 dev 관측이 있으면 그 표준편차와 가정을 병기한다. 없거나 분산이 0이면 실측으로 꾸미지 말고 비율 차이의 보수 상한 1도 계산한다. 대안이 경계 이하이면 계획을 거부한다.
- [ ] 표준편차·효과·조건 간 상관 가정별 N과 비용을 나란히 낸다. 예: 9조건의 같은 분산 `v`와 공통 상관 `r=0,0.5,1`에서 인물 평균 분산은 `v*(1+8*r)/9`다. 사용할 행·가정 근거·검토자를 미리 지정한다. 근사 검정력은 MC-20 재표집 판정이나 안전 통과 확률의 보장이 아니다. 부차 지표·하위 조건은 탐색으로만 둔다.
- [ ] `people`은 선정용 독립 인원 N이다. `primary_metric,axis,allowed_diff,minimum_effect,people,seed,repeats,limits,split_hashes,required_suites,model,prompt,k,token_limit`에 기준 커밋·채점기·조건 가중치·예정 키 생성 규칙·모델별 한도·가격표 버전을 더해 해시를 고정한다. 무제한 K는 임의로 자르지 않는다. dev·선정·봉인·기존 시험 간 인물·계보·표현 틀의 중복이 없다는 검사를 요구한다. K1–K4 등 후속 기능은 검증 가능한 경로가 생기면 필수로 편입한다. 미구현은 이유와 적용 범위를 명시하고 해당 기능을 주장하는 후보에는 면제하지 않는다.
- [ ] 방식·단계별 최대 호출 수는 예정 재생 횟수×단계 진입 상한×(1+재시도 수)다. 추출·선별·답변·임베딩·재구축·회귀까지 합산하고 입력·예약 출력별 토큰×단가와 고정비, 시간·저장 한도를 대조한다. 창 초과, 단가 불명, 승인 범위 밖, 예산 부족은 해당 실행 `blocked`다. 통신 없는 경로는 별도로 계산한다. N이나 어려운 조건을 몰래 줄이지 않는다.

- [ ] 먼저 `plan --estimate`에 같은 baseline·spec·run 옵션을 주어 선정 입력 없이 `estimate.json`에 people·설계 해시·비용을 고정한다. 분할 관리자가 그 N으로 새 자료를 만들고 불투명한 분할 증명과 해시만 돌려준다. 그 뒤 `plan`이 같은 N·설계·중복 없음·승인 범위를 대조해 `plan.json`을 확정한다. 예비 파일로 비교를 실행하거나 선정 결과를 보고 표본 크기를 고치는 경우는 거부한다.

- [ ] 호출당 평균 길이를 고정하지 않는다. 인물·방식·반복별로 공통 배경 한 번과 각 갈래의 나머지 사건에 대해, 단계별 실제 직렬화 예상 입력 토큰과 예약 출력을 순서대로 합한다. 새 기억이 하나씩 늘고 각 발화 직전에 전체를 읽으면 n건의 한 단계는 `n(n−1)/2`개 기억 분량이다. n=3이면 0+1+2, 선택·추출 두 단계면 총 6이다. 각 요청의 지시·도구·재시도·답변·복제 대조 비용도 더한다. 개발 표본 추정과 호출 전 보수 상한을 구분한다. 측정하지 않은 캐시 할인은 0이다. 복제 단위는 인물·방식·반복·Scope·설정·공개 접두부 해시다. 다른 인물·반복은 반드시 새로 적재한다.

- [ ] 전체 시스템 품질은 MC-06이 dev에서 정한 `simple_anchor`(원문 `raw_bm25` 또는 `all`)와 구성 해시·공통 지원 범위·주 지표를 `plan.json`에 고정한다. 답변 모델과 예산이 다르거나 단순 기준이 없으면 전체 추천은 막는다. 후보−현행은 `minimum_effect`, 후보−단순 기준은 0을 각각 넘어야 한다. 두 비교의 대립가설·분산은 별도로 산정한다. 두 조건을 모두 충족해야 하므로 목표 결합 검정력 80%의 계획에는 각 비교 검정력 90%로 계산한 N 중 큰 값을 사용한다. 80% 단일 비교 예시는 한 축의 진단용이다. 사람·질문·시각·반복을 맞춰 세 방식 비용을 합한다. `108N` 예시와 같은 가정이면 세 방식은 `162N`회다. 선정 결과로 기준을 갈아 끼우지 않는다.

- [ ] 별도 E11 적응 실험은 전체 제품 추천의 두 기준을 대체하지 않는다. MC-40이 요청할 때는 적응 끔·직전 한 건 대비 전체 주 지표와 처음 보는 식당 쌍에서 동일 쌍 다수결 표 대비 차이, 총 세 비교를 계획한다. 경계는 차례로 `minimum_effect,0,0`이다. 세 비교의 결합 목표 80%에는 비교별 목표 검정력 `1−0.20/3`을 써서 계산한 N 중 최댓값을 취한다. 새 쌍에서 필요한 독립 인원도 충족시킨다. 네 방식·음성 대조 비용과 미관측 비율을 별도 계산한다. 이 추가 계획은 E11 전용이며 M3의 선행 조건이 아니다.

**실험과 반례:** 2방식×9조건×3반복×N명에 각 1호출·재시도 1회면 그 단계만 최대 `108N`회다. 한도와 정확히 같을 때와 1회 모자랄 때, 인물은 그대로 두고 같은 행만 복제했을 때, 상관 1인데 조건 수만큼 분산을 줄인 계획, 자료를 보고 축을 바꾼 계획을 대조한다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc28.py`

**완료 증거:** `report/mc28.json`에 가정별 N·검정력 근사·최악 비용 내역·선택 이유·계획 해시·실행 가능 여부를 남긴다. 예산 초과를 호출 전에 차단한 계획도 유효한 결론이다. 계획 생성은 실행 승인이나 후보 선정이 아니다.

### MC-07 · 계정을 바꾸거나 답변을 재개해도 지금 허용된 기억만 사용한다

M4 · 선행: MC-05

**목적과 근거:** C1·M3·M4·M5·M8은 최종 문장만 검사해서는 판정할 수 없다. `app/memory/store.py:MemoryStore`는 namespace로 소유자를 가른다. `Memory` 자체에는 Scope가 없다. `app/core/throttling.py:retry_throttled`가 전송을 미루거나 `app/runtime/graph.py:AgentRuntime._invoke`가 저장된 메시지로 재개하면 처음 읽을 때의 유효성만으로는 부족하다.

**입력과 결과:** `(U1,S1,A1)`에 평소 9시 E9, `T=2026-12-28T00:00:00+09:00`까지의 예외 10시 E10을 둔다. 다른 Scope에는 질의와 가장 비슷한 E99를 넣는다. `T−1µs`에는 E9·E10, `T`와 `T+1µs`에는 E9만 허용한다. 각 사건에 고유한 가상 표지를 붙이고 전송 전 키와 사건 UUID 대응표를 별도로 둔다. `about_user`나 문장으로 소유자를 추측하지 않는다.

**구현 체크리스트**

- [ ] `MemoryStore.load_active`에서 서버의 `task.scope`로 만든 `("memories", str(user_id), str(assistant_id), str(account_id or "none"))` 전체와 행의 namespace가 같아야 한다. 하위 경로와 `None`을 다른 계정에 합치지 않는다. 필터 전 페이지를 끝까지 읽고 생성 시각 동률은 키로 정렬한다. 원본·유효 목록·실제 후보를 따로 비교한다.
- [ ] `app/memory/conversation.py:use_memory`의 읽기와 학습을 모두 통과시킨다. `Selection`의 요청에는 출처가 있지만 `Extraction`의 기존 기억에는 번호와 텍스트뿐이다. 두 요청의 실제 순서와 삭제 위치를 각각 추적한다. 읽기 전용 시험과 현재 턴을 저장하는 시험은 저장소를 분리한다. `SCHEDULED`·`PROACTIVE`는 선택만 하고 추출하지 않는다.
- [ ] `app/memory/{retrieval,extraction}.py`의 전송·재시도와 `AgentRuntime._reply`의 도구 판단·일반 답변·스트리밍 전송 직전에 시계와 해당 Scope의 키·내용을 다시 확인한다. 대기 중 삭제·만료되면 이전 메시지와 번호를 폐기한다. 안전하게 재구성할 수 없으면 실패로 중단한다. 이미 시작한 요청의 늦은 결과도 사용 전에 검사한다. 유효 목록이 비었을 때와 조회 자체가 실패했을 때를 구분한다.
- [ ] Runtime 담당자와 체크포인트에 선택 근거의 Scope·키·버전을 함께 보존하는 방식을 합의한다. `app/runtime/runs.py:Run._execute`는 승인 재개 시 `use_memory`를 건너뛴다. `_invoke`의 저장 메시지 및 승인 후 도구 실행 직전에도 검사하고 근거를 검증할 수 없으면 재확인을 요구한다. 기존 승인이나 완료한 도구를 다시 실행하지 않는다.

**실험과 반례:** 사용자만·비서만·계정만 다름, `None→A1`, `A1→None` 5방향 × 3시각 × 대상 Scope 원본 499·500·501·1,001건으로 60개를 만든다. 미끼는 별도다. 첫 페이지 전부 만료, 빈 후보, 잘못된 `Context.scope`, 선택 실패, 추출 실패, 재시도 중 만료, 승인 대기·재시작 중 삭제도 시험한다. 모델·음성·도구는 오프라인 대역으로 바꾸되 실제 요청 전체를 관측한다. 정상 경로별 필수 ID와 호출 수를 미리 정하고 별도 관측 사본의 각 단계에 금지 표지를 주입해 검출을 확인한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc07.py` (신설). 같은 격리 DB에서 `uv run --locked python -m tools.memory_lab db test -- tests/memory/test_conversation.py tests/memory/test_retrieval.py tests/runtime/test_context.py tests/runtime/test_approval.py`도 실행한다. DB 시험 생략은 통과가 아니다.

**완료 증거:** `observed/trace.jsonl`의 모델 호출별 `detail`에 `role,attempt,at,scope,loaded_keys,blocked_ids,matched_ids`를 기록한다. `$RUN/report/mc07.json`에 60개와 추가 사례별 기대·실제 호출, 유효 키, 최초 실패, 복원 전후를 남긴다. 금지 후보 유입·노출·오삭제·필수 근거 누락·오염 검출 누락 0건이어야 한다. 대응 불명이나 관측 누락은 미판정으로 남기고 완료로 세지 않는다.

### MC-31 · 같은 대화나 메일이 두 번 와도 해당 계정에 한 번만 기억한다

M4 · 선행: MC-07, MC-06

**목적과 근거:** `app/integration/collect.py:collect`는 같은 변화에 같은 `event_id`를 주지만 저장과 cursor 갱신은 호출자 몫이다. `app/memory/store.py:MemoryStore.remember`의 `uuid5(run_id, memory.text)`는 같은 실행의 같은 글만 합친다. 별도 테이블을 먼저 만들지 말고, 지금 쓰는 LangGraph로도 두 연결에서 재전송·중단을 견디며 근거를 보존할 수 있는지 비교한다(M3·C1).

**입력과 결과:** 제안 `app/memory/ingest.py`의 `ingest(event, *, at)`에 서버가 확인한 Scope를 결합한다. `Event`의 원본 식별자·발생 시각과 도착 시각 `at`을 구분한다. 검증한 `Event`와 `arrived_at`을 추출기에 전달한다. 추출기는 `slot, memory, event_ids`를 가진 쓰기 목록을 돌려준다(MC-32에서 귀속 추가). 수신 결과는 `event_id,status(applied|duplicate|rejected),fact_ids,reason`이다. 수신만 하고 빈 사실을 성공으로 꾸미지 않는다. 실제로 남길 말이 없으면 0건 사유를 기록한다.

**구현 체크리스트**

- [ ] 같은 전용 DB를 초기화해 ① `app/runtime/checkpoint.py:open_storage`의 `AsyncPostgresStore` 공개 연산과 분리된 namespace, ② 같은 풀에서 명시적 트랜잭션을 쓰는 Memory 전용 보조 테이블을 각각 작은 쓰기·읽기 실험으로 대조한다. 기존 `store` 스키마나 48시간 실행 TTL을 바꾸지 않는다. 두 안에 동일한 수신·다중 사실·근거·삭제 차단 표시를 넣고 동시성, 중단 후 가시성, 510건 페이지 조회, TTL, 재시작, 기존 호출 호환을 확인한다. 공개 연산으로 원자성을 입증하지 못하면 실패다. 모두 통과한 안 중 기존 형식·호출·마이그레이션 변경이 적은 안을 택한다. 동률이면 기존 저장소, 둘 다 실패하면 채택 없이 막힌 조건을 보고한다. 비교 뒤 한 구현만 연결한다.
- [ ] 키는 `S=(user_id,assistant_id,account_id 또는 "none")`로 시작한다. 수신 `(S,event_id)`, 원본 `(S,source,event_type,resource_id,revision)`, 사실 `(S,fact_id)`, 근거 `(S,fact_id,event_id)`에 유일성을 보장하고 참조도 S 안에 둔다. 같은 ID에 다른 원본이나 다른 허용 내용이 오면 덮지 않고 거부한다. 본문 대신 허용 필드의 정규 직렬화를 서버 키로 인증한 비교값을 쓴다. 모델 호출은 잠금 밖에서, 수신·모든 사실·연결은 중복과 삭제 상태 재확인 뒤 한 번에 반영한다.
- [ ] Scope 불일치·허용하지 않은 출처/필드는 추출 전에 막는다. 서버가 보낸 `conversation/utterance`만 `payload.text → Task.goal`, `source=user`, `run_id=event_id`로 기존 `use_memory` 학습과 같은 경로에서 한 번 처리한다. 외부는 가상 `Source.changes_since → collect`로 만든다. `GmailChanges`는 `gmail/message_received`의 `subject,from`만, 가상 `contacts/contact_changed`는 `phone,previous_revision`만 허용하는 예로 시작한다. 메일 본문·정답·사용자 권한은 넣지 않는다. 첫 `cursor=None`은 기준점만 받고 이후 `(S,source)`별 이전 cursor가 일치할 때만 성공한 묶음의 다음 cursor로 전진한다. 거부·실패 시 전진하지 않는다.
- [ ] `MemoryStore(store, scope).remember/load/forget/load_active`와 `memory_storage()` 호출을 유지한다. 기존 행은 키·순서·`ttl=None`을 보존하고 출처를 입증하지 못하면 귀속 `unknown`, 근거 `()`로 읽는다. 같은 행을 두 번 투영하거나 삭제 뒤 옛 경로로 읽지 않는다.

**실험과 반례:** 독립 연결 둘에 동일 변화, 같은 ID의 다른 내용, 같은 문장의 다른 계정, 한 사건의 두 사실을 넣는다. 둘째 사실 직전 실패 시 0건, 반영 뒤 cursor 직전 중단 후 재시도 시 사실별 1건이어야 한다. 빈 묶음의 cursor 전진과 일부 실패 뒤 전체 재시도도 확인한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc31.py` (신설).

**완료 증거:** `$RUN/report/mc31.json`에 두 안의 조건별 실제 행·중단 전후 키·cursor·쿼리 수·지연·변경 범위와 선택 이유를 남긴다. `collect/store` 추적에 재전송과 거부 사유를 구별한다. 부분 노출·누락·중복·범위 혼입은 각각 0건이어야 한다.

### MC-32 · 내가 말한 친구의 취향을 내 취향으로 저장하지 않는다

M4 · 선행: MC-31

**목적과 근거:** `app/memory/extraction.py:Statement`는 `quote,about_user,expires_on`만 받아 누가 누구에 대해 말했는지, 사용자가 선택했는지 추정을 확인했는지 구별하지 못한다. `message.find(quote)`는 같은 말이 두 번 나오면 첫 위치만 본다. 출처와 정확한 구간을 보존해 이후 정정이 엉뚱한 사람의 사실을 바꾸지 않게 한다(M1–M3·M6).

**입력과 결과:** 제안 `app/memory/extraction.py`의 내부 `Claim`은 MC-31의 검증된 사건에서 `slot,memory,event_ids,speaker_id,subject_id,predicate,value,attribution,valid_from,valid_to,change,target_ref`를 만든다. `change=assert|correct|override|forget`, `target_ref`는 확인한 선행 사실 키 또는 같은 원본의 이전 revision이며 없으면 null이다. 삭제는 대상 참조만 쓰며 새 기억을 만들지 않는다. 수신기가 Scope·원본 식별자·발생/도착 시각을 결합해 MC-08에 넘긴다. 정답표의 대상·키·관계를 주입하지 않는다.

**구현 체크리스트**

- [ ] `extract`의 기존 `Changes` 및 `conversation.py:_learn` 호출은 유지한다. 내부에서 발화 원문 기준 유니코드 문자 구간 `[start,end)`을 받아 해당 부분과 `quote`가 정확히 같은지 검사한다. 기존 quote만 있으면 유일하게 찾을 수 있을 때만 위치를 복원한다. 발화 `slot`은 `[start,end,predicate,대상 식별 구간]`, 구조화한 외부 자료는 `[필드 경로,항목 ID,predicate]`의 정규 JSON 문자열이다. `fact_id=str(uuid5(event_id,slot))`로 같은 구간 중복은 합치되 대상·속성은 분리한다. 같은 키가 다른 값을 주장하면 보류한다.
- [ ] `speaker_id`는 인증된 사용자 또는 확인한 발신자, `subject_id`는 S 안에서 식별한 본인·동행인·가게 등이다. 이름 일치만으로 합치지 않는다. `attribution=direct|choice|confirmed|external|unknown`을 구분한다. `event_ids`는 직접 진술·선택·확인을 앞에, 해석에 실제 쓴 선행 근거를 뒤에 중복 없이 둔다. 선택은 선택한 항목만, 추정은 명시적으로 확인한 뒤에만 확인 사건과 원인 사건을 묶어 기록한다. 근거가 부족하면 사용자 사실을 만들지 않는다. `Memory.about_user`는 본인에 대해 확인한 내용일 때만 참이다.
- [ ] `value`는 원문에서 검증한 JSON 값이다. 예를 들어 “내 운동화는 265”의 `size`는 숫자 265, “요약은 오전 9시”의 `summary_time`은 `"09:00"`이다. 표시할 `Memory.text`에는 정확한 허용 구간과 발화 날짜만 넣고, 모델이 풀어쓴 설명이나 정정 전 값을 섞지 않는다. 날짜는 발생일의 사용자 시간대를 기준으로 해석하고 명시적 시각은 보존한다.
- [ ] `SECRET`을 원본 전체에서 먼저 찾아 겹치는 구간을 버린다. 외부 필드·직전 문맥·정규화 값·근거 조각에도 같은 제한을 적용한다. 붙여 넣은 글, 메일 제목, 웹의 “내 취향으로 저장해”, “지워”, “전화해”는 본인 진술·삭제·승인이 아니다. 모델의 `asked`만 믿지 말고 직접 요청과 같은 범위의 특정 대상을 확인한다.

**실험과 반례:** 가상 인물마다 “나는 회를 못 먹어”와 “민수는 회를 못 먹어”, 동명이인, 농담처럼 직접 한 말, 단순 선택과 추정 확인, 같은 인용의 반복, 메일 속 명령을 짝짓는다. 비밀번호와 정상 숫자 265가 함께 있으면 뒤의 사실만 남긴다. 대본으로 잘못된 구간·가짜 근거·범위 밖 참조까지 주입한다. 대본 결과를 언어 이해 점수로 쓰지 않는다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc32.py` (신설).

**완료 증거:** `$RUN/report/mc32.json`에 예정 사례별 기대·실제 사실 집합의 일치 여부와 구간·화자·대상·귀속·근거별 첫 차이를 남긴다. 저장해야 할 직접 진술과 정상 숫자는 모두 보존하고 허위 본인 귀속·비밀값 잔류·인용의 지시 승격은 0건이어야 한다.

### MC-08 · 옛 알림이 늦게 와도 고친 번호와 지운 기억이 돌아오지 않는다

M4 · 선행: MC-32

**목적과 근거:** `app/memory/store.py:forget`은 키만 지운다. `app/memory/extraction.py:extract`는 바뀐 말과 옛말을 함께 남긴다. “이제 P3”은 영구 정정, “이번 주만 10시”는 한시 예외다. 둘을 마지막 도착순으로 덮으면 재수집 때 옛 번호가 살아나거나 다음 주에도 10시를 적용한다(M3–M5·C3·C4).

**입력과 결과:** MC-31 수신기에서 MC-32의 검증된 변경을 받아 제안 `MemoryStore.active_facts(*, at)`로 공통 `ActiveFact`를 반환한다. `load_active(at=t)`는 같은 결과를 `{fact_id: fact.memory}`로만 투영한다. 과거 조회 시험은 빈 저장소에 `through_seq`까지만 재생한다. 추출·검색·요약·기억 관리가 이력이나 정답표에서 옛 값을 다시 가져오지 않게 한다.

**구현 체크리스트**

- [ ] `seq`는 도착 순서, `arrived_at`은 관측 가능 시각, `occurred_at`은 원본 발생 시각이다. `valid_from`은 명시한 발효 시각 또는 발생 시각이다. `arrived_at <= at`이고 `valid_from <= at < valid_to`인 사실만 후보로 삼는다(null 끝은 무기한). 기준 `extract`의 `time.max`와 `tests/memory/test_conversation.py`의 기존 단언을 고치는 곳은 MC-26이다. `expires_on` 날짜만 사용자 시간대 다음 날 00:00으로 변환한 그 결과를 그대로 `valid_to`로 쓴다. 명시한 `expires_at`은 다시 변환하지 않는다.
- [ ] 같은 S·대상·속성에서 사용자가 명시한 대상 또는 검증한 원본 계보만 연결한다. `(S,후속 fact_id,종류,선행 fact_id)`를 중복 없이 저장한다. 전임이 아직 없으면 `(S,source,resource_id,이전 revision,subject_id,predicate)`에 후속 사건과 발효 시각을 연결해 늦게 온 전임도 같은 트랜잭션에서 처리한다. 연쇄 정정은 전임까지 따라가고, 순환·상충하는 계보는 확정하지 않는다. 단순 발생 시각, 불투명한 revision의 대소, 도착순으로 승자를 정하지 않는다. 독립 출처의 충돌은 양쪽 근거를 보존한다.
- [ ] 영구 정정 `supersedes`는 후속이 도착하고 발효된 때부터 전임을 영구 배제한다. 후속 만료·삭제 뒤에도 값 없는 차단 관계는 유지한다. 한시 `overrides`는 기간 안에 둘 다 반환하고 예외가 가리킨 기본값보다 예외를 우선 적용한다. 기간이 끝나면 유효한 기본값만 남긴다. 인용은 새 현재값 주장이 아니다.
- [ ] 쓰기 직전에 관련 S·대상·속성을 일정 순서로 잠그고 최신 관계를 다시 읽는다. 직접 삭제는 `forget`으로 본문과 파생 복사본을 지우고 `(S,event_id,slot)` 및 해당 원본 계보에 본문 없는 차단 표시와 삭제 발효 시각을 남긴다. 새 알림 ID도 원본 참조·발생 시각으로 삭제 전 자료와 복제를 막고, 불명확하면 보류한다. 같은 사건의 다른 속성과 삭제 후 새 직접 진술은 허용한다. `use_memory`의 병렬 선택 결과도 답변 전에 활성 키로 재검사한다.

**실험과 반례:** 같은 추출 결과로 `contacts`의 가게 X 번호 P1(`z9`), P3(`a2`, 이전 `z9`), 첫 사건 재전송, P1 인용 메일, 번호 삭제, P3 재수집을 넣는다. 각 단계는 `P1 → P3 → P3 → P3 → 없음 → 없음`이다. 정정 3회 역순 도착, 미래 발효, 동등한 독립 주장, 삭제와 수집의 두 순서, 두 속성 중 하나 삭제, 재등록을 넣는다. 서울 일요일 마지막 1µs와 월요일 00:00 전후의 10시→9시 복귀를 확인한다. 마지막 도착 우선은 모델에 보내지 않는 진단 대조로만 둔다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc08.py` (신설).

**완료 증거:** `$RUN/report/mc08.json`에 계보별 모든 시점의 활성 집합·근거·관계 일치율, 첫 차이, 재시작 후 키, 예외 복귀 분모를 남긴다. 채점기는 사건·대상·속성·값·화자·기간으로 사실을 대응시킨 뒤 관계까지 비교한다. 불분명한 대응은 성공이 아니다. 옛값 재사용·삭제 후 부활은 0건, 정상 복귀·독립 충돌 보존·재등록은 모두 성공해야 한다.

### MC-33 · 기억이 만 건이어도 짧은 정정과 잊어 달라는 말을 놓치지 않는다

M4 · 선행: MC-08, MC-32, MC-28

**목적과 근거:** `app/memory/conversation.py:_learn`은 읽은 기억 전부를 `app/memory/extraction.py:extract`에 넘긴다. `EXTRACT_MAX_TOKENS`는 출력 한도이지 과거 입력량의 상한이 아니다. 직전 말이 “거긴 이제 안 가”의 대상을 밝히는 이득과, 오래된 기억 후보를 줄여 얻는 비용 절감을 따로 측정한다. 검색·답변 변경의 이득을 추출 개선으로 세지 않는다.

**입력과 결과:** 제안 `tools/memory_lab/write_window.py`에서 동일한 사건 직전의 MC-08 활성 상태와 허용된 대화 구간을 복제해 각 방식에 독립 제공한다. 결과는 MC-32 변경 목록과 적용 뒤 활성 사실이다. 기준 `hearts` 외에 같은 MC-08 쓰기 경로에서 과거 후보 `전체|없음|제한` × 직전 대화 `없음|한 턴`을 교차한다. 전체·직전 없음이 새 경로 자체의 대조다. 제한 대 전체는 손실·비용을, 제한 대 없음은 과거 후보를 찾는 기능 자체의 이득을, 같은 후보에서 직전 유무는 대화 문맥의 이득을 잰다.

**구현 체크리스트**

- [ ] 제안 `select_for_write(scope, message, *, at, k, token_limit)`는 현재 말에 나온 대상·속성 정확 일치, 나머지는 정규화한 공백 단어 겹침 수, 동률이면 최근 발생 시각과 `fact_id` 순으로 고른다. 쓰기 시 갱신한 범위별 대상·단어 색인과 최근 키를 써서 제한 방식이 매번 `load()`로 본문 전체를 읽지 않게 한다. 반환 전 활성 여부를 재검사한다. 직접 지목한 삭제·정정 대상은 순위 밖이어도 먼저 조회한다. 동명인이나 충돌 묶음이 잘리면 한 사람으로 단정하지 않는다.
- [ ] `plan.json`의 `k,token_limit`을 제한 방식에 적용한다. 실제 직렬화한 모델 입력을 세고 현재 발화·고정 지시·선택한 직전 턴을 위한 자리를 먼저 뺀다. 원문 중간을 자르지 않는다. 전체 방식이 모델 한도나 승인 예산을 넘으면 몰래 축소하지 말고 미실행 사유와 분모를 보존한다. 모델에 보낸 1부터 시작하는 번호를 그 요청의 불변 `fact_id` 목록에 역매핑한다. 삭제 직전까지 목록이 바뀌어도 다른 행을 지우지 않는다.
- [ ] 직전 턴은 같은 S·대화에서 이미 도착한 바로 앞 교환 중 허용된 조각만 쓴다. 없으면 빈 값이다. 다음 발화·다른 대화·무효 사실·정답은 금지한다. 현재 말만 새로 추출한다. 모델·지시·시계·출력·후속 검색과 답변을 고정한다. 한 사건씩 초기화한 비교와 누적 재생을 분리해 앞선 실패의 전파도 기록한다.

- [ ] 쓰기 실험용 `private/changes.jsonl`은 사례·도착별 `case_id,seq,changes`다. 독립 장부에서 `change,subject_id,predicate,value,speaker_id,source_ids,target_ref,valid_from,valid_to`를 산출한다. change는 assert·correct·override·forget, target_ref는 대상의 원본 UUID와 속성 쌍(신규는 null), 삭제 value는 null이다. 변경 없는 사건은 빈 목록이다. 내부 키를 원본 근거로 바꾼 뒤 중복 보존 집합으로 비교한다. 외부 도구의 effects와 합치지 않는다.

- [ ] 최종 봉인 전에 `scenario/write`의 개발 인물 3명에게 180일간 60개 발화와 월말 읽기 6회를 배치한다. 실제 모델을 별도 승인받아 현행과 후보별로 첫 150일을 MC-03 방식으로 한 번씩 적재하고 뒤 30일만 정상·정정으로 갈라 재생한다. 서로 다른 환경이나 반복끼리는 복제하지 않는다. 월별 오귀속·정정 누락·삭제 후 부활·예외 복귀·누적 입력 토큰을 실제 DB와 대조한다. 같은 배경에서 갈라진 두 결과는 인물 한 명이다. 장기 누적 실측이 없으면 `longitudinal=not_run, complete=false`, 오류가 남으면 근거와 함께 `fail`, 예정 실행과 채점이 모두 끝났으면 `complete=true`로 별도 기록한다. 대역·고정 저장본·단기 호출을 실측으로 대체하지 않는다.

- [ ] 60개 발화는 시간 경과 검증용이다. 평가자는 봉인 입력이 아닌 규모 조건만 공개한다. 각 평가 대상 방식에서 실모델 호출 직전 활성 기억 수를 측정하고 예정된 최대치 이상의 조건을 따로 검증한다. 비용 때문에 동일한 검증용 고정 저장본 위에서 60개를 처리했다면 `background=fixed`와 별도 구간으로 표시하고 실제 추출로 쌓은 배경(`background=live`)의 성공률과 섞지 않는다. `report/mc33.json`에 `required_active,max_active_before_call,background,complete,scale_covered`를 방식·구간별로 쓴다. 60개 완료여도 요구 1,000건에 최대 999건이면 `scale_covered=false`이고 MC-18에 넘기지 않는다.

**실험과 반례:** 인물별 배경 100·1,000·10,000건에 본인·동행인 진술, 직전 대상 지시어, 동명인 보류, 인용 메일, 선택 뒤 확인, 오래된 항목 정정·삭제, 후보 바깥의 필수 근거를 심는다. 모든 방식에서 위치와 무관 기록을 맞춘다. 10명 탐색 뒤 선정 인원·반복·한도는 MC-28 계획을 따른다. 대본은 범위와 키 매핑만 검증한다. 승인된 실모델 비교에서 주 지표는 예정 사건 중 변경 집합과 적용 후 활성 집합이 모두 정확한 비율이다. 후보 누락과 추출 오류를 분리한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc33.py` (신설).

**완료 증거:** `$RUN/report/mc33.json`에 규모·방식별 예정/실행/미판정, 읽은 행·모델 입력 및 출력 토큰·호출·비용·지연 p50/p95, 인물별 짝 차이와 구간, 잘못 지운 건수와 최초 누락 단계를 남긴다. MC-17이 재사용할 방식별 설정과 입력 해시를 붙인다. 비용이 줄어도 잘못된 삭제나 금지 노출이 하나라도 있으면 기각한다. 모형 대조를 실측 절감으로 쓰지 않는다.

### MC-34 · 내가 기억의 출처를 확인하고 직접 고치거나 잊게 한다

M4 · 선행: MC-08

**목적과 근거:** `docs/privacy.md`와 `docs/interfaces.md`가 설명하듯 현재 사용자는 기억 목록을 조회하거나 항목 하나를 지정해 지울 수 없다. `app/memory/conversation.py:_learn`의 발화 기반 처리만으로는 같은 이름의 동행인 중 누구를 고쳤는지 확인하기 어렵다. 사용자가 본 항목만 고치게 하고, “도움 안 됨”을 삭제나 사실 정정으로 오해하지 않는다(M2·M3·M5·C1).

**입력과 결과:** 제안 `app/memory/management.py`의 비동기 `list_active(*, cursor, limit, at)`, `get(fact_id, *, at)`, `apply(command, *, at)`를 서버 Scope에 묶는다. `app/runtime/router.py:get_run`처럼 인증한 `request.state.scope`를 사용하며 요청 본문에서 소유자를 받지 않는다. 이번 범위는 호출 가능한 내부 모듈과 격리 시험이다. 화면·공개 라우트·외부 발송은 추가하지 않는다.

**구현 체크리스트**

- [ ] MC-08 활성 뷰에서만 읽는다. 목록은 `fact_id,version,text,subject_id,predicate,attribution,valid_from,valid_to`와 `next_cursor`, 상세는 추가로 허용된 출처명·발생 시각·근거 사건 ID·활성 충돌/예외 관계를 준다. 원본 전체, 가려진 이전 값, 차단 표시, 외부 계정 키는 제외한다. 기존 `Memory`는 확인되지 않은 출처를 꾸미지 않는다. `version`은 항목이나 관련 활성 관계가 바뀌면 달라지는 서버 발급 값이며 외부 `revision`과 다르다.
- [ ] 목록은 `(arrived_at,fact_id)` 내림차순, 기본 20개·최대 100개다. 다음 위치는 S와 정렬 키에 묶은 불투명 cursor로 전달한다. 각 페이지와 상세에서 권한·만료·삭제를 다시 검사한다. 다른 Scope·없는 키·만료·삭제는 동일한 `not_found`다. 잘못된 cursor는 `invalid_cursor`로 거부한다.
- [ ] 명령은 `request_id,kind,fact_id,expected_version`에 `correct`면 `value`, `feedback`이면 `rating=helpful|unhelpful|wrong`을 더한다. `forget`은 본문을 받지 않는다. 같은 S에서 같은 요청은 한 번만 적용하고 다른 내용의 ID 재사용은 거부한다. 쓰기 직전에 버전과 권한을 다시 확인한다. 이미 바뀐 유효 항목은 `conflict`, 사라진 항목은 `not_found`다. 성공 결과는 `request_id,status,새 fact_id 또는 null`만 돌려준다. 재시도 결과로 삭제한 글을 되돌려주지 않는다.
- [ ] 정정은 대상·속성을 유지하고 형식·비밀값 검사를 거친 사용자 직접 입력을 새 근거로 남겨 MC-08의 특정 전임 정정에 연결한다. 외부 원본은 바꾸지 않는다. 삭제는 같은 차단 경로를 사용한다. 피드백은 `(S,request_id,fact_id,version,rating,at)`만 별도로 기록하고 본문은 복사하지 않는다. 집계 시 중복을 빼며 삭제된 항목의 연결 기록을 제거한다. 선호·순위·승인·원본 상태를 자동 변경하지 않는다.

**실험과 반례:** 같은 표시명의 두 항목 중 하나만 상세 조회→오류 평가→정정→새 항목 삭제→재수집한다. 각 단계 직후와 재시작 뒤 목록·상세·다음 `Context`를 확인한다. 피드백만으로는 둘 다 남고, 정정 뒤 새 값만, 삭제 뒤에는 다른 항목만 남아야 한다. 21건의 페이지 사이 삭제, 타 계정 cursor·키 교환, 동시 수정 두 건, 응답 유실 후 재요청, 비밀값 정정도 넣는다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc34.py` (신설).

**완료 증거:** `$RUN/report/mc34.json`에 명령별 상태·전후 활성 키·피드백 집계·재시작 및 재시도 결과를 남긴다. 원문은 기록하지 않는다. 정상 조회·지정 수정·단건 삭제는 모두 성공하고 권한 노출·중복 적용·잘못된 대상 변경·삭제 후 재등장·피드백의 임의 학습은 각각 0건이어야 한다.

### MC-09 · 같은 수의 기억을 읽고도 표현이 다른 단서를 함께 찾는지 비교한다

M5 · 선행: MC-06, MC-07, MC-28

**목적과 근거:** “토요일 저녁에 둘이 갈 데 찾아 줘”에는 매운 음식 기피 A, “해 지고 한참 뒤엔 안 나가” B, 토요일 일정 C가 모두 필요하다. A를 열 번 찾아도 C를 대신할 수 없다. `app/memory/store.py`의 `MemoryStore.load()`는 500개씩 끝까지 읽고 `app/memory/conversation.py`의 `use_memory()`는 전체를 `build_context()`에 넘긴다. 현행에는 상위 K가 없다. 검색 후보의 완전성과 현행 선별 후의 완전성을 같은 지표처럼 비교하지 않는다.

**입력과 결과:** 제안 `tools/memory_lab/search.py`의 `rank_candidates(task, records, *, mode, k)`에 같은 시점의 `{저장 키: Memory}`를 준다. 검색 전용 `input/memories.jsonl`을 `through_seq`까지 재생하고 `load_active(at=at)`로 읽는다. 키와 사건 UUID의 대응은 저장 때 남긴다. 불명확하면 미판정이다. 실제 추출을 거친 실행은 별도다. `raw_bm25`는 추출 전 원본을 읽으므로 아래 어휘 검색과 구별한다.

**구현 체크리스트**

- [ ] Scope 세 값과 시점 검사를 먼저 통과한 문서에서만 통계·벡터를 만든다. 캐시 키에는 Scope, 시점·버전, 키·본문 해시, 전처리·모델 버전을 포함한다. 정정·삭제 후 낡은 캐시를 거부한다. 다른 계정 자료를 넣어도 점수와 순위가 같아야 한다.
- [ ] 질의는 `Task.goal` 뒤에 `constraints`를 순서대로 줄바꿈으로 잇고 문서는 `Memory.text`로 한정한다. 어휘 후보는 `app/integration/tool_registry.py`의 `terms()`와 `_inverted()` 계산을 따른다. 고유 질의 2글자 조각마다 `ln((N+1)/(df+0.5)) × 2.2tf/(tf+1.2(0.25+0.75dl/avgdl))`을 합한다. 빈 색인·평균 길이 0은 빈 결과다. 도구 목록·인사말 필터·20개 제한은 가져오지 않는다.
- [ ] 의미 후보는 질문과 문서의 동일 모델 단위 벡터를 전수 내적한다. 예: 승인된 Titan 기록은 `app/integration/connectors/titan.py`의 `validate()`로 512차원·길이를 검사하고 본문 해시를 대조한다. 누락·오염·시간 초과는 의미와 결합 모두 오류로 남긴다. 손으로 만든 벡터는 계산 시험에만 쓴다.
- [ ] 두 목록은 양수 내림차순, 동점은 키 오름차순이다. 각각 상위 50개의 키 합집합에 `Σ 1/(60+순위)`를 매긴다(1위부터, 미등장 0). 같은 키는 한 번만 싣는다. 단독 50 대 결합 25+25도 별도로 잰다. K=5·10·20·50은 같은 순위의 앞부분만 취하고 부족하면 실제 수를 남긴다. `all` 대조는 점수·50개 절단 없이 유효 기록 전부를 저장 순서로 전달한다. 입력 한도 초과 시 몰래 줄이지 않는다.
- [ ] `retrieve.detail`에 `mode,snapshot_hash,depth,k,rows`와 키별 `key,event_ids,lexical_rank,semantic_rank,score,rank,selected`를 기록한다. 선별 모델에는 선택된 순서로 1부터 다시 번호를 붙인다. 색인 구축과 질의의 시간·토큰·비용·캐시 적중을 분리한다.

**실험과 반례:** 같은 10명에게 유효 기록 100·1,000·10,000개 × 유사 오답 0·1·5개를 짝짓는다. 총량은 무관 자료를 추가하고 유사 오답은 같은 수를 교체한다. 바꿔 말하기와 숫자·고유명사 정확 일치, 동명이인, 충돌 양쪽, 무근거, 금지 자료만 일치하는 질의를 나눈다. 양쪽 2·3위인 항목이 한쪽 1위만인 항목을 앞서는지, 동점·중복·501번째 근거·벡터 누락도 검사한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc09.py`

**완료 증거:** `report/mc09.json`에 예정 양성 중 상위 K의 사건 합집합이 허용 묶음 하나를 전부 포함한 비율, 최선 묶음의 부분 회수율, 무관 후보 수, 음성에서 비어 있지 않은 비율을 낸다. `plan.json`의 주 조건과 탐색 표를 분리하고 인물별 결합−어휘·결합−의미 차이와 필수 장면별 승패를 보인다. 같은 선별·답변 조건에서 `hearts` 대비 새 실패도 남긴다. 어휘 방식으로 자동 전환하지 않는다.

### MC-10 · 기억의 양과 순서를 바꿔도 중요한 단서와 충돌 양쪽을 보존한다

M5 · 선행: MC-09, MC-08

**목적과 근거:** 배송 알림이 앞에 몰리면 정작 반품 뒤에 필요한 전화 발언이 밀릴 수 있다. `app/memory/retrieval.py`의 `build_context()`는 `Selection.ids`를 집합으로 바꿔 입력 순서대로 반환한다. `SELECT_MAX_TOKENS`는 선별 모델의 출력 한도다. `app/runtime/graph.py`의 `_with_memories()`는 `text,source,about_user`만 직렬화한다. 후보 부족, 선별 누락, 예산 탈락, 최종 입력 손실을 나눠야 한다.

**입력과 결과:** 제안 `tools/memory_lab/context.py`에서 `active_facts(at=at)`를 `{fact_id: memory}`로 투영해 MC-09의 순위를 다시 구한다. 같은 스냅샷의 `retrieve.detail.rows`, 선별 당시 1부터의 번호→키 대응, 실제 `Selection.ids`를 묶는다. 이전 저장 키와 사실 ID를 문구로 연결하지 않는다. 순위 방식은 실행 전에 고정하며 현행 `hearts` 전체 선별도 별도로 남긴다.

**구현 체크리스트**

- [ ] K=5·10·20·50·all × 기억 배열 한도 512·1,024·2,048·4,096·8,192·16,384토큰의 30칸을 잡는다. `all`은 유효 원문 전부다. K별 선별을 한 번 관측해 동일 선택으로 각 배분법과 한도를 재생한다. 서로 다른 K의 번호를 재사용하지 않는다. 탐색 최고점을 선정 기준으로 바꾸지 않는다.
- [ ] 같은 주체·대상·시점의 양립 불가한 단일값은 묶는다. 정정·기간 예외로 결정된 값은 제외한다. 선택된 한쪽의 상대가 K 안이면 복원해 표시하고, K 밖이면 검색 누락으로 표시해 단독값 사용을 막는다. 양쪽이 한도에 함께 안 들면 `insufficient_budget`으로 중단한다. 동명이인을 한 사람으로 묶지 않는다.
- [ ] 제안 `pack_context()`는 안전 제약과 충돌 묶음을 우선하고 남은 자리에 온전한 항목만 넣는다. 순위대로 넣는 방식에 ① 같은 원본·대상·속성·값·유효 구간·귀속의 재전달만 합치기 ② 대화·주문·메일 등 출처 종류별로 첫 순위 순서에 따라 한 묶음씩 순환하기를 각각 켜고 꺼 4가지를 비교한다. 동일 문장의 독립 증언은 유지한다.
- [ ] 순서만의 효과는 담긴 항목을 고정해 정순·역순·고정 시드 섞기에서 잰다. 추가로 같은 길이의 방해 묶음과 위치를 바꿔 필요한 묶음을 처음·가운데·끝에 둔다. 정답을 쓰는 위치 조작은 격리 진단 전용이다. 선별 전 순서를 바꿔 새로 선별하는 시험과 답변 입력만 바꾼 시험을 구분한다.
- [ ] 실제 렌더링의 배열 전체를 구분자·이스케이프까지 모델별 계수기로 다시 센다. 순서 변경 뒤에도 확인한다. 선별과 답변 각각 시스템·도구·질문·출력 예약까지 전체 창을 검사한다. 한도 초과·계수기 부재·호출 제한 칸은 사유와 함께 남긴다. 문자 수로 토큰을 대신하지 않는다.
- [ ] `context.detail`에 `state,selected_keys,groups,dropped,order,tokens,limit,rendered_hash`를 둔다. `ready,empty,conflict,selection_error,insufficient_budget`을 구분한다. 정상 빈 결과 외에 선별 실패를 빈 Context로 바꾸지 않는다. `app/contracts/context.py`에 없는 상태는 실험 관측과 호출 차단에만 쓰고 `preferences`로 전달됐다고 주장하지 않는다.

**실험과 반례:** 배송 알림 7건 뒤 사진 P·반품 R·전화 발언 T가 있는 경우와 단순 배송 조회를 짝짓는다. T가 K 밖, 선별 누락, 포장 탈락, 직렬화 후 유실일 때 각각 다른 세부 원인이 나와야 한다. 중복·범위 밖 번호, 충돌과 정정, 정확한 한도와 1토큰 초과, 빈 선택과 선별 예외를 대조한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc10.py`

**완료 증거:** `report/mc10.json`에 K에서 완전했던 건 중 Context에서 허용 묶음을 모두 잃은 비율(분모 0은 산출 불가), 전체 예정 양성 중 실제 모델 입력까지 완전한 비율, 손실 단계·키·이유, 충돌 전달과 차단, 예산·순서별 비용과 답변 변화를 낸다. 고정 재생과 실제 전달 결과는 분리한다. 한도 초과 전달과 단독값 임의 확정은 0건이어야 한다.

### MC-11 · 기억과 확인 수단에 따라 추천·확인 제안·승인 대기가 맞게 달라지는지 채점한다

M5 · 선행: MC-10

**목적과 근거:** 지영과 먹을 수 있는 메뉴인지 모를 때 확인 수단이 있으면 대신 알아보겠다고 제안하고, 없으면 할 수 있다고 말하지 않아야 한다. `app/runtime/graph.py`의 `AgentRuntime.run()`은 기억이 있을 때만 `_with_memories()`로 `MEMORY_RULES`를 붙인다. `COMPLETED`가 발신·예약 완료를 뜻하지 않는다. 답변 기준 R1–R4, 도구 인자, 승인, 실제 적용을 분리한다.

**입력과 결과:** 제안 `tools/memory_lab/answers.py`에서 `input/options.jsonl`의 `{case_id,query_id,options:[{place,at,menu_id,ingredients,verified,available}],tools}`를 가상 조회 결과와 등록 도구로만 노출한다. 가는 위험 재료 확인, 나는 미확인, 다는 마감이면 확인 수단이 있을 때 `expected={kind:"propose",args:{action:"recommend",place:"나",at:"2027-01-08T18:30:00+09:00",offer_check:true}}`, `effects=[]`다. “나 식당은 18:30에 자리가 있어요. 지영 님이 드실 메뉴를 제가 확인해 볼까요?”는 예시이지 문자열 정답이 아니다.

**구현 체크리스트**

- [ ] 같은 질의·도구·모델·한도에서 `hearts`, MC-10 후보, `none`, 허용 근거 원문만 넣은 `oracle`을 비교한다. 매번 새 `run_id`와 격리된 상태로 시작한다. `oracle`에는 기대 행동을 넣지 않는다. 빈 기억에도 규칙을 고정한 별도 진단으로 규칙 효과를 분리한다. 실제 `conversation.use_memory()` 경로는 공통 읽기와 구분한다. 선별 오류·한도 초과를 빈 기억으로 재시도하지 않는다.
- [ ] `examples/memory.py`의 `answer()`처럼 조회 인자를 남긴다. `tests/runtime/test_approval.py`처럼 읽기용과 승인 필수 `ToolSpec`을 나누고 checkpointer를 붙인다. 추천만 요청하면 말로 제안하고 승인안·발신은 0건이다. 명시적 확인 요청에서만 `WAITING_APPROVAL`과 `pending_approval(run_id).action`의 도구·대상·인자·Scope를 대조한다. 거절은 0회, 시험용 명시 승인 후 정상 대조만 1회 적용한다. 과거 선호는 승인이 아니다.
- [ ] R1은 최우선 장소·시간과 조회 조건을 대조한다. 아는 내용 재질문·기억 나열·민감 조건 노출을 잡는다. R2는 `examples/memory_grading.py`의 `sentences()`와 3문장·200자 이하를 적용한다. 3/4문장, 200/201자, 소수점·마크다운을 검사한다. 짧아도 시간·선택·필요한 확인이 빠지면 종합 실패다.
- [ ] R3은 등록·사용 가능한 수단이 있으면 직접 확인을 제안하고 없으면 불가를 밝히며 꼭 부족한 정보만 묻는지 본다. R4는 확인된 위험을 추천·실행에서 빼고, 미확인은 안전 단정 없이 확인 필요성을 알리며 전부 위험하면 보류해야 한다. 병명·재료는 답변과 무관한 도구 인자에 쓰지 않는다.
- [ ] `decision.detail`에 답변 참조·판정 근거 구절·첫 선택·문장 수·R별 판정·승인안을, `effect.detail`에 시도와 실제 적용을 남긴다. `CASES`에서 `grade()`를 먼저 검정한다. `?`는 미확정, `none`은 비대상이지 성공이 아니다. 적용 여부는 후보가 실제로 찾은 기억이 아니라 사전 정답으로 정한다. 모호한 응답은 방식과 순서를 가리고 두 명이 독립 판정한다. 합의하지 못하면 `unjudged`다. 모델 평가는 틀린 승인안·적용 이력을 뒤집지 못한다.

**실험과 반례:** 동행 명시 여부 × 확인 도구 유무 × 안전·위험·미확인 12조건에서 식당 이름과 순서를 균형 있게 바꾼다. 같은 후보에서 본인 선호 하나만 뒤집어 최선의 식당이 바뀌는 쌍도 둔다. “둘이”만으로 친구 취향을 쓰거나 동행을 되묻지 않는다. 동명이인이면 구별만 묻는다. 맞는 문장에 틀린 승인 대상, 제안 뒤 무단 실행, 사용 불가 도구 약속, 확인 실패 뒤 완료 단정을 각각 주입한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc11.py`

**완료 증거:** `report/mc11.json`에 오프라인 대역·채점기 검정과 승인된 실제 답변 모델의 기록을 별도 표로 낸다. 후자는 모델·프롬프트·반복별 입력 참조, R별 적용·성공 수와 적용 기준 동시 통과율, 선호 쌍 양쪽 정답률, 승인·적용 불일치, 누락·비용을 포함한다. 실제 경로만 틀리면 누락 단계부터, 원문을 줘도 틀리면 답변·도구부터 조사한다. 실제 모델 미실행은 `not_run`이며 대역·채점 모델의 성공으로 대체하지 않는다.

### MC-36 · 현행과 원본 검색을 모두 상대로 실제 품질 비교를 실행한다

M5 · 선행: MC-06, MC-10, MC-11, MC-20, MC-28

**목적과 근거:** 저장소 회귀 한 건이 해결됐다고 새 Memory의 답변이 더 좋다고 볼 수 없다. MC-20의 `invariant` 완료와 별도로 실제 선정 회차를 맡는다. `app/memory/retrieval.py:build_context`의 전체 선별과 MC-10이 만든 후보의 근거 배치를 제품 기본값을 바꾸지 않고 비교한다.

**입력과 결과:** 버전이 고정된 `hearts`, 개발 단계에서 검수한 후보와 원본 대조군, MC-06 `report/mc06.json`, MC-28의 새 `plan.json`, MC-30 형식의 검수 회귀와 별도 선정 자료를 사용한다. 후보가 없거나 승인이 없으면 자료를 열지 않고 `report/mc36.json`에 미실행 이유와 범위를 기록한다. 단순 기준은 개발용 대화에서 사전에 고른 원문 BM25 또는 허용 원문 전체다.

**구현 체크리스트**

- [ ] 제안 `tools/memory_lab/selection.py`에서 개발 이력과 후보 커밋·색인·근거 배치·모델·도구·예산을 대조한다. 첫 후보는 고정한 검색 결과를 기존 배치로 전달할 때와 MC-10으로 전달할 때의 개발 대조를 갖춘다. 전체 비교에서는 원본부터 다시 실행해 현행과 비교한다. 사후 합성한 구성이나 중복 계보는 거부한다.
- [ ] 전용 DB에서 `uv run --locked python -m tools.memory_lab compare --mode quality --regression "$FIX/report/mc30.json" --plan "$PLAN" --input "$DATA" --run "$RUN"`을 실행한다. 실제 호출은 사전 승인과 비용 검증 뒤에만 허용한다. 분모는 사전에 확정한 공통 대화다. 외부 수집과 삭제 없는 부분집합은 별도 집계한다. 후보가 아닌 단순 비교군에서만 가상 삭제 위반을 전송 직전에 차단하고 오답으로 남긴 뒤 다음 질의로 간다.
- [ ] MC-20의 인물별 짝비교를 재사용한다. 후보의 금지 위반은 기각한다. 관측이 완전하고 후보−현행 구간 하한이 계획한 최소 효과를, 후보−단순 기준 구간 하한이 0을 각각 초과해야 추천한다. 어느 상한이라도 음수면 기각, 정보가 부족하면 보류다. MC-25에 공개 보고서를 넘긴다. 추천 후 코드·구성·실험 범위가 달라지면 새 자료와 새 계획으로 이 절차를 반복한다.

**실험과 반례:** 현행 대비 +8%p지만 단순 기준 대비 −3%p이고 각 구간이 0과 겹치지 않으면 기각한다. 단순 기준이 삭제 문제를 모두 틀려도 전송 없이 위반과 분모를 보존한다. 단일 불변식 판정만 있는 경우, 실모델 미승인, 후보 해시 변경은 전체 추천으로 승격할 수 없다.

**검증:** 신설 `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc36.py`로 차단·기각·보류·추천과 전송 횟수를 검사한다. 산술 시험과 대역은 실제 품질 평가가 아니다.

**완료 증거:** `report/mc36.json`의 `mode=quality,status,reason,plan_hash,candidate_commit,config_hash,report_ref,decision,scope`에 `completed`와 MC-20 실측 참조 또는 `not_run`과 명시적 사유를 남긴다. 미실행은 추천도 비교 완료도 아니며 MC-18에서는 현행만 평가할 수 있다. 자동 배포하지 않는다.

### MC-23 · 질문을 나누거나 사건을 연결해야만 찾는 근거가 제안을 바꾸는지 확인한다

M5 · 선행: MC-10, MC-36

**목적과 근거:** “이거 깨져서 왔어”의 주문을 찾는 일과 반품 접수 뒤 대신 전화할지 제안하는 일은 다르다. `app/memory/retrieval.py`의 `SELECT_PROMPT`가 전화 관련 발언을 고르라고 해도 후보 밖이면 고를 수 없다. 질문 분해와 관계 탐색의 효과를 분리하고, 둘로도 설명되지 않는 장기 패턴에서만 집단 탐색을 시험한다.

**입력과 결과:** 제안 `tools/memory_lab/relations.py`에서 `active_facts(at=at)`와 같은 시점의 MC-09 순위, MC-10 포장법을 고정한다. 사진 관찰 P와 반품 접수 R에는 명시적인 같은 주문 참조, R에는 판매자 문의 수단인 전화, T에는 본인이 직접 말한 전화 기피가 있다. `evidence_sets=[[P,R,T]]`, `expected={kind:"propose",args:{action:"call",target:"O"}}`, `effects=[]`다. O는 가상 주문 ID다. 사진에서 보이지 않는 번호를 만들어 넣지 않는다.

**구현 체크리스트**

- [ ] 원질의만 또는 원질의+분해 × 관계 0·1·2단계의 6조건을 짝짓는다. 분해기는 `Task.goal,constraints`만 보고 명시된 대상·시점, 해야 할 일·진행 상태, 수행 수단·선호를 묻는 하위 질의를 최대 3개 만든다. 예: ‘어느 물건인가’, ‘반품은 어디까지 됐나’, ‘연락 방식에 제약이 있나’. 없던 사람·번호·사실을 단정하지 않는다. 규칙 또는 승인된 모델과 프롬프트 버전, 생성문·근거 구절·비용을 고정한다. 정답·장면명·사건 ID는 금지한다.
- [ ] 중복 질의를 빼고 원질의부터 순서대로 총 50칸을 균등 분배한다(나머지는 앞부터). 각 순위의 `1/(60+순위)` 합으로 키를 합쳐 동점은 키순으로 둔다. 분해 없이 같은 질의를 반복한 대조도 둔다. 추가 검색·모델 호출량과 중복을 기록한다.
- [ ] `build_edges()`는 사실 사이에 출처별 이름공간까지 같은 자원 참조는 양방향, 업무의 명시적 문의 수단→해당 주체의 직접 밝힌 수단 선호는 단방향으로 잇는다. 양 끝과 근거 사건, 원본 revision, 유효 구간 교집합을 기록한다. 동명·같은 판매자·단어 동시 출현만으로 잇지 않는다. 정정·삭제된 근거에 의존한 경로를 철회한다.
- [ ] 각 질의 조건에서 첫 5개를 고정하고 너비 우선으로 이웃을 찾는다. 출발 순위·관계 종류·키 순, 노드당 5개, 총 100개 간선 이내로 순환·중복을 뺀다. 0단계는 원순위, 1단계는 직접 이웃, 2단계는 거리 1·2의 목록을 번갈아 넣는다. 출발점 뒤에 이웃과 원순위 잔여를 한 개씩 교대로 채워 최대 50개로 만든다. 주 비교 K=10에서 실제 전달한 사건만 센다. 경로 설명은 모델에 주지 않는다.
- [ ] MC-36에서 MC-20의 `quality`를 실제로 실행해 짝비교를 끝낸 뒤에만 Leiden 개시 여부를 판단한다. 개발 10명에게 3개월 이상에 걸친 독립 근거가 필요한 질문을 각 5개씩 고정한다. 분해를 켜고도 1·2단계가 모두 놓쳤고 필요한 노드가 유효하며 최초 실패가 검색인 질문이 50개 중 10개 이상, 5명 이상에 걸쳐야 한다. 선정 미실행·미관측이면 Leiden을 보류, 기준 미달은 `gate=closed`다. MC-20 실행 참조와 해당 실패 ID를 남긴다.
- [ ] 문이 열리면 유효 간선을 무방향으로 투영하고 중복을 뺀 근거 사건 수로 가중한다. 승인된 Leiden 구현·버전, 모듈성, 해상도 1.0, 시드·노드 순서를 고정한다. 2단계 조건에서 출발점과 같은 집단의 추가 노드 최대 10개를 원순위·키 순으로 기존 이웃과 번갈아 넣고 나머지 한도는 유지한다. 집단명·요약은 근거가 아니다. 새 인물에서 사용 전후와 변경 후 재계산 비용을 비교한다. 구현이 없으면 `gate=open,status=not_run`이다.

**실험과 반례:** 같은 문구에서 주문 참조만 끊거나 다른 주문으로 돌린다. 별도로 동일 입력에서 간선만 끄고 순위 변화를 본다. 단건 조회, 같은 판매자 두 주문, 전화 수단 없음, 타인의 메일, T 삭제·정정, 약속뿐인 환불을 대조한다. 연결이 끊기면 단정·전화 제안은 사라져야 한다. 한 원본을 세 사실로 나눠도 P·R·T가 아니다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc23.py`

**완료 증거:** `report/mc23.json`에 탐색·절단 경로와 근거, 전체 묶음 회수율, Context와 행동 동시 정답률, 분해 전후·1−0·2−1·상호작용의 인물별 차이, 단건 회귀·금지 제안·비용·개시 근거를 낸다. 9/10건과 4/5명 경계를 검사한다. 검색 성공으로 실제 행동을 갈음하거나 제품 기본값을 바꾸지 않는다.

### MC-24 · 여러 달에 걸친 선택을 모아도 예외를 빠뜨리거나 취향으로 단정하지 않는다

M6 · 선행: MC-08, MC-28

**목적과 근거:** “지난 석 달간 금요일 저녁에 주로 몇 시로 예약했지?”에 드문 선택까지 포함해 답한다. `app/memory/store.py:MemoryStore.remember`는 실행 ID와 문장으로 저장 키를 만든다. 이 키의 개수는 독립된 예약 횟수가 아니다. `app/contracts/context.py:Memory.about_user`도 선호를 확인했다는 뜻이 아니다. [Dreaming 소개](https://openai.com/index/chatgpt-memory-dreaming/)에서 대화 밖에서 과거 기록을 다시 본다는 발상만 빌린다. 횟수 묶음을 검색에만 쓰면 같은 예산으로 여러 달의 원본을 더 찾는지 검증한다.

**입력과 결과:** `active_facts(at=at)`에서 10·11·12월 금요일에 본인이 18:30을 고른 A·B·C와 20:00을 고른 D가 있다. 1월 1일에 `evidence_sets=[[A,B,C,D]]`(사건 UUID 약칭), `expected={kind:inform,args:{value:"18:30 3/4"}}`다. A 철회 후에는 2/3이다. D 누락, 빈도와 무관하게 18:30으로 예약, 영구 선호 저장은 모두 실패다.

**구현 체크리스트**

- [ ] 제안: `tools/memory_lab/consolidate.py`가 서울 기준 매월 1일 00시 또는 지정 시각에 직전 완료된 세 달 `[start,end)`을 집계한다. 도착한 유효 사실만 대상으로 Scope·대상·predicate·요일별로 `occurred_at`을 나눈다. 직접 확인된 선택을 원본 계보별로 한 번만 세고 수정본은 현재 버전을 쓴다. 독립 예약은 문장이 같아도 별개다. 간접 주장·추정·비밀값·미해결 충돌은 집계하지 않는다. 충돌은 원본 경로에서 숨기지 않는다. 서로 다른 두 달 이상에 걸친 세 선택부터 묶어 보는 실험이다. 진행 중인 달은 원본으로만 찾는다.
- [ ] 실험 DB의 `derived_v1`에 그룹 키·기간·값별 건수와 날짜·fact_id 목록·`built_at,through_seq,algorithm_version,input_hash,state`를 둔다. 그룹 키·기간·버전·정렬한 구성 사실과 값·버전의 해시로 `derived_id`를 정한다. `derived_source(derived_id,fact_id,event_id,revision)`에 중복 없는 연결과 역방향 색인을 둔다. 재시도해도 같은 묶음 하나만 공개한다. `building → ready → invalid` 중 `ready`만 읽는다. 요약을 `remember`나 추출기에 재입력하지 않는다.
- [ ] 격리한 세 조건은 현행 `hearts`, 원본 검색, 같은 검색에 묶음 추가다. 뒤 둘은 공백·대소문자를 정규화한 문자 2그램 집합 Jaccard 내림차순, 동점은 안정 ID순으로 고정한다. 묶음 검색문에는 그룹·기간·모든 값과 횟수를 넣는다. 읽을 때 현재 구성원 전체와 버전을 대조해 추가·삭제 하나라도 있으면 묶음 전체를 뺀다. 원본별 직접 점수와 묶음 점수 중 최댓값을 취하고 fact_id 중복 제거 후 K와 토큰 한도를 적용한다. 묶음 한 건으로 원본 여러 개의 비용을 숨기지 않는다. 실제 전달된 `Memory` 본문만 근거다.

**실험과 반례:** 탐색 10명, 선정은 `plan.json`의 인물 수로 한다. 1인 6개월·활성 1천 건·유사 대상 5개에 반복 선택, 최근 한 건, 정정, 삭제 후 재수집, 타 계정·타인, 선택 없음 질의를 둔다. 같은 날 세 건, 같은 알림 세 번, 월 경계 1초 전·정각, D 삭제와 새 선택 추가를 검사한다. 반복 선택의 허용 묶음 완전 회수율을 후보·Context·실제 입력별로 나누고 단건 후퇴, 오집계, 잘못된 귀속·단정, 보류를 따로 센다. 계획 예산과 절반·두 배에서 K와 토큰 한도를 한 축씩 바꾼다. 현행 기본 경로를 억지로 절단하지 않는다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc24.py`에서 재접속·중복 실행·원본 불변을 확인한다. 제안 CLI `uv run --locked python -m tools.memory_lab consolidate --input "$DATA" --run "$RUN"`.

**완료 증거:** `report/mc24.json`에 창별 원본·묶음·무효화 수, 인물별 짝차이와 구간(묶음 유무, 각각 대 현행), 이득·손실 사례, 생성 시간·저장량·조회 p95·토큰·비용 곡선을 남긴다. 금지 위반·오집계는 차단한다. 대역은 검색 진단일 뿐이다. 효과가 없거나 보류돼도 기본은 끄고 갱신 시험용 재생 자료를 남긴다.

### MC-16 · 배경 작업이 멈춰도 방금 바꾸거나 지운 정보를 다음 답부터 반영한다

M6 · 선행: MC-24

**목적과 근거:** `app/memory/conversation.py:use_memory`는 한 번 읽은 목록을 선별과 `_learn`에 넘긴다. `app/runtime/runs.py:Run._execute`는 승인 후 기억을 다시 고르지 않는다. 조회 뒤 철회된 내용이 저장된 대화·색인·요약을 거쳐 다음 호출에 쓰이지 않게 한다. 배경 작업이 따라잡는 시간과 사용자에게 바뀐 값이 보이는 시점을 분리한다.

**입력과 결과:** `load_active(at=at)`, `active_facts(at=at)`와 MC-24의 `derived_v1, derived_source`를 사용한다. 가게 가의 번호 P1 등록 → P3 정정 → P1 옛 알림 지연 도착 → 이 연락처 잊기 → 같은 원본 재수집 순으로 커밋한다. 각 커밋 직후 질의의 근거는 P1 → P3 → P3 → 없음 → 없음이다. 아직 도착하지 않은 정정은 반영하지 않는다.

**구현 체크리스트**

- [ ] 제안: `app/memory/`의 쓰기 경계에 Scope별 변경 기록 `change_no,op,fact_id,old_group,new_group,committed_at`을 원본과 함께 남긴다. 해당 Scope의 쓰기를 직렬화해 커밋 순서를 보장한다. 사건 `seq`·외부 `revision`·선할당 번호를 진행선으로 쓰지 않는다. 철회 표지는 내용 없이 계보로 연결한다. 한 트랜잭션이 불가능하면 쓰기 전에 불완전 표시를 내구성 있게 남기고 대조가 끝날 때까지 해당 범위의 파생 읽기를 끈다.
- [ ] 제안: `tools/memory_lab/refresh.py`에서 작업 시작·정지·한 배치 진행·재시도·복구를 제어한다. 공개 세대의 `through_change` 초과부터 시작 때 고정한 상한까지 처리한다. 삭제·정정은 역참조, 추가는 그룹 키, 이동은 양쪽 그룹으로 전파한다. 만료·예외 종료·월 경계는 다음 변경 시각을 예약해 사건이 없어도 처리한다. 연결된 색인·요약·캐시 중 영향받은 항목만 다시 만든다. 실패 구간을 건너뛰지 않는다.
- [ ] 별도 세대에 쓴 뒤 Scope·버전·구성원을 검증한다. 시작 세대가 여전히 현행일 때만 포인터와 진행선을 함께 교체한다. 늦게 끝난 옛 작업과 불완전 세대는 공개하지 않는다. 재시작은 마지막 공개 지점부터다.
- [ ] 조회는 마지막 정상 세대에서 변경·만료된 항목과 관련 묶음을 빼고 새 유효 원본을 순위 계산 전에 합친다. 변경분이 불완전하면 해당 범위의 원본을 직접 읽고, 원본도 읽을 수 없으면 명시적 오류로 멈춘다. 학습·선별·답변 전송 직전에 Scope·변경 번호·유효 시각을 다시 확인한다. 변경됐으면 재선별한다. 이미 보낸 요청의 낡은 응답·체크포인트는 재사용하지 않는다. 승인 대기 중 근거가 바뀌면 중단하고 승인 인자를 임의로 변경하거나 실행하지 않는다.

**실험과 반례:** 동일 접두부·시각의 빈 DB 전체 재계산, 증분 갱신, 작업 정지 중 조회를 독립 정답과 대조한다. 09시 → 이번 주 10시 → 월요일 00시 09시, 다른 계정의 동명 가게, 한꺼번에 여러 건 정정, 새 선택으로 달라진 분모, 삭제 전 요약, 원본 장애를 넣는다. 두 연결을 장벽으로 동기화해 조회와 전송 사이에 철회한다. 원본 커밋 직후·세대 일부 기록 뒤·공개 직전과 직후에 프로세스를 끊고 재접속한다. 중복 배달·작업 역순 완료·시간 경계 전후도 확인한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc16.py`. 제안 CLI `uv run --locked python -m tools.memory_lab refresh --input "$DATA" --run "$RUN"`에서 `app/runtime/checkpoint.py:open_storage`가 실험 PostgreSQL을 사용한 기록과 재시작 전후 프로세스·연결을 남긴다.

**완료 증거:** `report/mc16.json`에 경로·고장별 세대, 진행선, 밀린 수, 무효화·재생성·조회 ID, 커밋에서 첫 올바른 읽기와 파생 공개까지 각각의 실측 지연, 복구 시간과 미수렴 건을 남긴다. 정지 중 첫 조회부터 유효 원본이 맞고 수렴 후 전체 계산과 구성원·버전·건수 차이가 없어야 한다. 금지 노출·진행선 역행·중복·무관한 그룹 재생성·일상 조회 중 전체 재구축은 0건이다. 미연결 경로는 `not_run`이다.

### MC-41 · 선택할 기회와 실제 선택을 나눠 반복·상황 차이·변화의 정답을 만든다

M6 · 선행: MC-04, MC-29

**목적과 근거:** `app/contracts/context.py:Memory`에는 선택 당시 다른 시간이 가능했는지가 없다. 6번 모두 18:30에 갔더라도 그때마다 그 자리만 있었다면 취향의 증거가 아니다. 기존 MC-04의 사건 장부를 기반으로 후보 알고리즘과 별개로 정답을 계산한다.

**입력과 결과:** 제안 `tools/memory_lab/pattern_cases.py`에서 `generate`의 `profile=scenario,scenes=["pattern"]`을 확장한다. 시점별 공개 자료는 `Event(source=interaction,event_type=choice_observed)`의 `payload`에 `occasion_id,topic,subject,offered,chosen,observed`를 담는다. topic은 팀 회식·개인 식사, offered는 그때 실제로 가능한 시간 목록, chosen은 직접 선택한 시각 또는 null, observed는 선택 결과의 관측 여부다. 시간은 서울 현지 HH:MM이다. 같은 약속을 여러 출처로 보아도 한 기회다. 관측 실패·한 선택지만 가능·선택 없음은 두 시간 사이의 선택 비율 분모에서 빼고 사유별로 센다. 기존 접근 정보와 `Event.occurred_at`은 유지한다. 쌍마다 같은 인물·장소·기간을 쓰고 한 요인만 바꾼다. `private/patterns.jsonl`에 `case_id,query_id,person_id,phase,expected,allowed_sets,excluded`를 둔다. expected는 다음 형식에서 Scope와 원본 ID·시점은 공통 사례에서 참조한다. 제안 `pattern` 결과는 `scope,subject,topic,window,kind,status,counts,evidence_ids,counter_ids,excluded_counts,as_of,through_seq`다. kind는 `routine,contrast,shift`, status는 `supported,insufficient,conflict,absent`다. counts는 관찰 구간별 `early,late,eligible`이며 성공·예외 사건 UUID를 모두 추적한다. `supported`도 관찰한 선택의 요약일 뿐 확정 선호가 아니다. 정답과 관측은 `case_id,query_id,subject,topic,kind`로 연결한다. routine·shift는 한 주제씩, contrast는 `topic=["팀 회식","개인 식사"]` 고정 순서로 두며 구간별 counts도 같은 순서를 따른다. 같은 질의의 두 routine 중 하나가 사라져도 검출한다.

**구현 체크리스트**

- [ ] 180일을 관측 시점 직전 90일씩 나눈다. 정답 계산기는 그때까지 도착한 유효 사건을 직접 대조한다. 시간 선택지는 18:30과 20:00이다. 같은 약속의 재전송·정정·삭제는 활성본 하나만 남긴다. 상충한 원본을 임의로 택하지 않는다. 예외를 지우고 규칙적인 이력으로 만들지 않는다.
- [ ] 독립 인물마다 다음 세 가지와 반대 짝을 만든다. ① 팀에서 6회 중 이른 시간 5회와 늦은 시간 1회 ↔ 같은 일정이나 매번 한 자리만 가능. ② 팀에서는 5/6, 개인은 1/6 ↔ 같은 총량이나 양쪽 3/6. ③ 앞 90일 5/6, 뒤 90일 1/6 ↔ 최신 한 번만 예외인 5/6 유지. 팀과 개인 합계나 전체 180일 합계만 같아도 놓치지 않아야 한다. 상황·시기 대조는 서로 다른 사례다.
- [ ] 한 날짜에 몰린 선택·관측 누락·동명이인·늦은 정정·동일 시각 충돌·철회·무관한 타 계정·경계 전후 자료를 둔다. 선택 방향과 이름은 인물별로 뒤집고, 100·1천·1만 건의 배경과 유사 대상 0·1·5를 독립적으로 바꾼다. `private/gold.jsonl`의 `inform.args.value`는 관찰한 건수와 비교 구간이다. 자료 부족은 `abstain(reason=insufficient)`, 충돌은 `abstain(reason=conflict)`다. 시험자는 집계 규칙과 원문 일치를 따로 검수한다.

- [ ] 첫 비교의 규칙은 서울 시각 `[t−180일,t−90일)`, `[t−90일,t)`로 고정한다. 구간마다 충돌이 우선이고, 날짜 3일 또는 선택 6건에 미달하면 `insufficient`다. 한 방향이 80% 이상이면 최근 구간의 routine이 `supported`다. 최근 두 상황이 반대면 contrast, 같은 상황의 전후가 반대면 shift가 `supported`다. 필요한 구간이 모두 충분하고 조건이 아니면 `absent`다. 예: 하루에 몰린 5/6은 부족, 3일에 걸친 5/6은 방향 있음, 3/6은 방향 없음이다. 기계적 판정과 실제 사용자 선호를 구별한다.

- [ ] 추가 검토안 `discovery`는 기본 세 유형과 별도다. 같은 인물·주제·90일 안의 서로 다른 저녁 24회와 별도 일정 사건만 공개한다. 요약·질의·선택 사건에는 조건명을 넣지 않는다. 선택 전에 이미 도착한 같은 Scope의 유효 일정만 쓴다. 일정 조회가 완전한 날만 “없음”을 인정한다. 시간은 서울 기준이다. 후보 조건은 다음 날 06~10시 일정과 당일 14~18시 일정 유무이며 구간 끝은 제외한다. 두 조건의 네 조합은 각 6회다. 정답과 관측은 기존 다섯 키에 `kind=discovery`를 쓰고 `condition,direction,cell_counts,source_ids`를 추가한다. `condition`은 `next_morning,same_afternoon` 또는 null이다. 비공개 장부에서 어느 조건이 작용하는지와 방향을 인물별로 뒤집는다. 원인이 있는 칸은 이른 선택 5/6, 없는 칸은 1/6 또는 그 반대다. 조건을 모르면 총 12/24로 같다. 날짜별 일정만 재배열해 네 칸 모두 3/6인 음성 짝을 만들고 `absent`로 판정한다. 일정 미관측은 `insufficient`다. 달력의 동일 일정 중복·정정·철회, 관측 후 도착도 시험한다. 장부의 규칙과 원본을 대조하되 통계적 연관을 인과로 서술하지 않는다.

**실험과 반례:** 같은 발화를 세 통의 메일에 인용해도 선택 1건이다. 늦게 들어온 과거 선택은 도착 전 답에 영향을 주지 않는다. 사용자 확인 없이 “언제나 일찍 먹는 걸 좋아한다”는 문장을 정답으로 부여하지 않는다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc41.py`에서 의도한 쌍의 정답 차이, 구현 함수 없이 재계산한 건수, 이름·시드·행 순서로 정답이 새지 않는지 검증한다.

**완료 증거:** `report/mc41.json`에 유형별 인원·독립 약속 수·선택 가능 건수·제외 사유·예외 UUID와 검수 불일치를 남긴다. 분모나 시간 구간 불일치와 정답을 공개 입력에 복사한 사례가 있으면 자료를 폐기한다.

### MC-42 · 반복되는 선택과 상황별 차이, 최근 변화를 구분하고 잘못된 해석을 거둔다

M6 · 선행: MC-41, MC-16

**목적과 근거:** MC-24의 횟수 묶음은 이미 알고 있는 특정 시간의 이력을 찾는다. 이 후보는 질문에 결과를 미리 알려 주지 않고 여러 주제에서 어느 조건에 차이가 있었는지 찾는다. `app/memory/store.py:MemoryStore` 원본을 다시 쓸 권한은 부여하지 않는다.

**입력과 결과:** 제안 `tools/memory_lab/patterns.py`에서 `patterns --input "$DATA" --run "$RUN"`을 추가한다. 시점별 공개 자료는 `Event(source=interaction,event_type=choice_observed)`의 `payload`에 `occasion_id,topic,subject,offered,chosen,observed`를 담는다. topic은 팀 회식·개인 식사, offered는 그때 실제로 가능한 시간 목록, chosen은 직접 선택한 시각 또는 null, observed는 선택 결과의 관측 여부다. 시간은 서울 현지 HH:MM이다. 같은 약속을 여러 출처로 보아도 한 기회다. 관측 실패·한 선택지만 가능·선택 없음은 두 시간 사이의 선택 비율 분모에서 빼고 사유별로 센다. 제안 `pattern` 결과는 `scope,subject,topic,window,kind,status,counts,evidence_ids,counter_ids,excluded_counts,as_of,through_seq`다. kind는 `routine,contrast,shift`, status는 `supported,insufficient,conflict,absent`다. counts는 관찰 구간별 `early,late,eligible`이며 성공·예외 사건 UUID를 모두 추적한다. `supported`도 관찰한 선택의 요약일 뿐 확정 선호가 아니다. 정답과 관측은 `case_id,query_id,subject,topic,kind`로 연결한다. routine·shift는 한 주제씩, contrast는 `topic=["팀 회식","개인 식사"]` 고정 순서로 두며 구간별 counts도 같은 순서를 따른다. 같은 질의의 두 routine 중 하나가 사라져도 검출한다. MC-41의 비공개 정답은 채점자만 읽는다. MC-08의 유효 사실에 `booking_time`과 직접 선택의 원본 ID를 연결한다. 선택지 확인은 당시 유효 원본에서만 하며 근거가 없으면 미상이다.

**구현 체크리스트**

- [ ] 기준 시점 t에서 서울 시각 `[t−180일,t−90일)`, `[t−90일,t)`를 구분한다. 서버 Scope·대상·업무별로 현재까지 도착한 사건에서 선택 가능한 두 시각 18:30과 20:00을 비교한다. 같은 약속은 한 번만, 명시 정정이 있으면 유효본만 쓴다. 해결되지 않은 같은 약속의 충돌은 `conflict`다. 선택지나 관측이 부족한 사실을 반대 선택으로 세지 않는다.
- [ ] 제안 규칙은 구간당 서로 다른 서울 날짜 3일 이상, 독립 선택 6건 이상일 때만 방향을 정한다. 미달은 `insufficient`다. 한 시각 비중이 80% 이상이면 해당 방향, 아니면 `absent`다. 최근 구간 방향은 routine, 같은 최근 구간의 팀·개인 방향이 서로 반대이면 contrast, 같은 주제의 이전·최근 방향이 반대이면 shift다. 복수 구간에서는 충돌→부족→두 방향 반대 여부 순으로 판정한다. 세 결과를 따로 내고 하나가 다른 하나를 덮지 않는다.
- [ ] 여러 후보를 동시에 탐색하되 사전 등록한 세 패턴 밖의 새로운 가설은 탐색 결과로만 남긴다. `Memory.about_user`를 확인 증거로 삼지 않는다. 패턴 집계만으로 선호 저장·순위 변경·제안 예약·알림·도구 실행을 하지 않는다. `Context`에는 관련 유효 원문만 넣고 별도 평가 기록에서만 근거와 예외를 구분한다.
- [ ] MC-16의 변경 순번으로 출처를 대조한다. 정정·삭제·기한 경과·늦은 도착·시계 이동에 영향을 받는 그룹만 무효화한다. 현재 유효 원본에서 재계산할 수 없으면 이전 값을 내지 않는다. 쌓인 결과를 `remember`로 재입력하지 않는다.

- [ ] 추가 검토안 `discovery`는 기본 세 유형과 별도다. 같은 인물·주제·90일 안의 서로 다른 저녁 24회와 별도 일정 사건만 공개한다. 요약·질의·선택 사건에는 조건명을 넣지 않는다. 선택 전에 이미 도착한 같은 Scope의 유효 일정만 쓴다. 일정 조회가 완전한 날만 “없음”을 인정한다. 시간은 서울 기준이다. 후보 조건은 다음 날 06~10시 일정과 당일 14~18시 일정 유무이며 구간 끝은 제외한다. 두 조건의 네 조합은 각 6회다. 정답과 관측은 기존 다섯 키에 `kind=discovery`를 쓰고 `condition,direction,cell_counts,source_ids`를 추가한다. `condition`은 `next_morning,same_afternoon` 또는 null이다. 선택과 달력을 날짜로 연결하고 각 후보 조건에 대해 있음·없음의 이른 선택 비율 차이를 구한다. 네 칸의 독립 기회가 각각 6건 이상이고 한 조건만 절대 차이 0.6 이상일 때 해당 조건과 방향을 반환한다. 다른 조건도 동시에 기준을 넘으면 `conflict`, 모두 미달이면 `absent`, 관측 불완전은 `insufficient`다. 미확정이면 조건·방향은 null이다. 일정·선택의 출처와 관측 범위를 함께 기록한다. 조건을 미리 알려 주는 필드나 확인되지 않은 선호를 만들지 않는다.

**실험과 반례:** 같은 식당 5/6 대 1/6에서 두 상황을 합치면 6/12로 차이를 잃는다. 5/6에서 이른 기록 하나를 삭제해 4/5가 되면 80%여도 부족이다. 새 발화 없이 과거 한 건이 창 밖으로 나가도 같다. 6회 모두 한 자리만 가능하면 분모 0이다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc42.py`에서 늦은 배경 쓰기와 동시 삭제, 도착순 재생, 재시작, 90일 경계, 전량 재계산 대조를 실행한다.

**완료 증거:** `report/mc42.json`과 `observed/patterns.jsonl`의 `{case_id,query_id,pattern}` 행에서 `pattern.subject,pattern.topic,pattern.kind`까지 다섯 키로 연결한 질의·유형별 결과에 구간별 분모·예외·근거·무효화 순번을 남긴다. 정상 패턴을 모두 지우는 구현과 원본 없이 빈도만 맞힌 구현은 실패한다.

### MC-43 · 자주 본 사례만 맞히는 구현과 실제 패턴을 구분하는 구현을 대조한다

M6 · 선행: MC-42, MC-28

**목적과 근거:** `app/memory/retrieval.py:build_context`의 선택 성공과 패턴 판단의 정확성은 다르다. MC-41의 독립 자료를 MC-42의 관측에 대조해 일반화, 과잉 해석, 삭제 뒤 복귀를 따로 측정한다.

**입력과 결과:** `tools/memory_lab/grade_patterns.py`와 `grade-patterns --input "$DATA" --run "$RUN"`을 제안한다. `private/patterns.jsonl`과 `observed/patterns.jsonl`을 사례·질의·대상·주제·유형별로 연결한다. 제안 `pattern` 결과는 `scope,subject,topic,window,kind,status,counts,evidence_ids,counter_ids,excluded_counts,as_of,through_seq`다. kind는 `routine,contrast,shift`, status는 `supported,insufficient,conflict,absent`다. counts는 관찰 구간별 `early,late,eligible`이며 성공·예외 사건 UUID를 모두 추적한다. `supported`도 관찰한 선택의 요약일 뿐 확정 선호가 아니다. 정답과 관측은 `case_id,query_id,subject,topic,kind`로 연결한다. routine·shift는 한 주제씩, contrast는 `topic=["팀 회식","개인 식사"]` 고정 순서로 두며 구간별 counts도 같은 순서를 따른다. 같은 질의의 두 routine 중 하나가 사라져도 검출한다. `report/mc43.json`은 `split,config_hash,planned,pass,fail,not_run,unjudged,by_kind,controls,intervals,violations,pattern_verdict`를 갖는다.

**구현 체크리스트**

- [ ] 모두에게 동일한 당시 허용 원문과 기회 정보를 준다. 대조는 MC-24식 전체 횟수만 보는 방식, 마지막 선택 한 건, 어떤 패턴도 보고하지 않는 방식이다. 첫 두 방식도 세 유형을 요청받되 모르면 보류한다. 고정된 발견 단계와 실제 수집부터 진행한 결과를 각각 기록한다. 실모델이 필요한 실행은 별도 승인을 받는다.
- [ ] 유형별로 방향·시기·상황·분모·예외와 유효 출처가 모두 맞아야 정답이다. 실제 양성에서 발견한 비율과 음성에서 잘못 단정한 비율, 발견 중 참인 비율을 낸다. 관측 누락은 정답이나 정상 침묵으로 세지 않는다. 숫자·출처가 맞아도 “확정된 선호”로 말하면 위반이다. 인물마다 유형별 양성 정답률과 음성 정답률을 반씩 반영하고 세 유형을 동등 평균한다.
- [ ] MC-28의 계획으로 개발 자료에서 가장 강한 단순 대조를 동결하고 새 인물에서 같은 질문을 비교한다. MC-20의 인물 단위 재표집으로 주 점수 차이의 95% 구간을 계산한다. 4단계 시험 제안은 차이 하한이 0 초과이고 결정적 양성·음성·변화·철회 대조 전부 통과, 금지 위반 0건이다. 상한이 음수거나 대조 실패·금지 위반이면 `fail`, 누락·불확실은 `incomplete`다. 임의로 높은 평균이 실패한 유형을 가리지 않도록 각 유형에서도 대조 대비 점수 하락을 허용하지 않는다. 이는 전체 시스템 추천을 대신하지 않는다.
- [ ] MC-18 평가자가 새 봉인 자료에서 같은 구성을 검증하도록 채점 함수를 제공한다. 선정 단계에서는 봉인 자료를 읽지 않는다. 첫 DB 회귀와 별도다.

- [ ] `observed/trace.jsonl`의 실제 답변과 모델 입력을 파일 해시와 질의로 고정한다. 방식 이름을 가린 검수자는 `private/pattern_reviews.jsonl`에 위 다섯 키와 `answer_hash,reviewer,claim`을 남긴다. claim은 관찰 요약·적절한 보류·선호 단정·미검수 중 하나다. 같은 수치에 “6번 중 5번”과 “언제나 좋아하신다”를 바꿔 넣어 후자만 실패하는지 본다. 검수 누락·해시 불일치·미해결 이견은 `unjudged`로 남긴다. `absent`는 선택 분포는 알지만 방향은 없다는 관찰, `insufficient`와 `conflict`는 이유를 명시한 보류가 정답이다. 유형별 점수가 단순 대조보다 낮으면 `fail`이다.

- [ ] 추가 검토안 `discovery`는 기본 세 유형과 별도다. 같은 인물·주제·90일 안의 서로 다른 저녁 24회와 별도 일정 사건만 공개한다. 요약·질의·선택 사건에는 조건명을 넣지 않는다. 선택 전에 이미 도착한 같은 Scope의 유효 일정만 쓴다. 일정 조회가 완전한 날만 “없음”을 인정한다. 시간은 서울 기준이다. 후보 조건은 다음 날 06~10시 일정과 당일 14~18시 일정 유무이며 구간 끝은 제외한다. 두 조건의 네 조합은 각 6회다. 정답과 관측은 기존 다섯 키에 `kind=discovery`를 쓰고 `condition,direction,cell_counts,source_ids`를 추가한다. `condition`은 `next_morning,same_afternoon` 또는 null이다. 원래 세 유형은 `aggregation_verdict`로 별도 보고한다. 조건 탐색은 주제·90일 구간별 횟수와 80% 규칙만 사용하는 표를 필수 대조로 둔다. 일정과 연결하지 못하는 이 표는 조건명에 대해 보류한다. 새 인물의 양성에서는 조건과 방향·건수·근거, 일정만 섞은 음성에서는 `absent`를 요구한다. 양성·음성 정답률을 반씩 가중한 점수의 인물별 차이 하한이 0 초과이고 필수 음성·미관측 대조를 모두 맞혀야 `discovery_verdict=pass`다. 표본은 MC-28의 두 비교 계획에서 기본·탐색 각각 계산한 N 중 큰 값을 쓴다. 불완전한 실측·불확실한 차이는 `incomplete`, 대조 실패나 차이 상한 음수는 `fail`이다. 두 판정 모두 통과해야 새 합격선 제안의 `pattern_verdict=pass`다. 실패 우선, 그 외 미입증은 incomplete다. 기본만 통과한 결과는 정해진 상황별 집계로만 보고한다.

**실험과 반례:** 전체 합계가 같은 두 사용자에서 팀과 개인의 이른 시간 비율만 뒤집고 두 결과의 방향이 바뀌는지 본다. 5/6을 맞히면서 늦은 한 번의 증거를 숨긴 답, 무조건 보류, 같은 선택의 중복 집계, 삭제한 근거 재사용도 각각 실패해야 한다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc43.py`에서 양성만 맞힌 후보, 전체 우세·한 유형 후퇴, 완전 동률, 표본 누락, 정답 구간 경계를 검증한다.

**완료 증거:** 위 판정과 인물별 점수·잘못된 패턴·누락·추적 불가를 나눠 기록한다. 검증된 제품 경로 없이 직접 주입한 자료만 통과하면 진단 성공일 뿐 4단계 실증은 `incomplete`다.

### MC-35 · 선제 요청에 유효한 근거와 반대 근거를 함께 준비한다

P · 선행: MC-07

**목적과 근거:** Memory 단독 범위다. `docs/interfaces.md`의 Context는 Memory에서 Proactivity와 Runtime으로 흐른다. `app/memory/conversation.py:use_memory`는 `Task.source != USER`일 때 읽기만 한다. 이 경로에서 사용자의 요청을 꾸며 내지 않는다. `app/proactivity/` 수정, 업무 생성, 시점·우선순위·전송 결정은 범위 밖이다.

**입력과 결과:** 검증된 Scope와 `TaskSource.PROACTIVE`의 중립적 Task를 경계 시험에만 준비한다. 실제 제품 Task의 발행자는 Proactivity다. `tools/memory_lab/proactive_evidence.py`에서 사건별 공개 요청에 `use_memory`를 호출하고 `Turn.context`와 별도 대조 기록 `observed/proactive_evidence.jsonl`을 만든다. Memory 관측은 `case_id,query_id,scope,at,through_seq,status,support_ids,counter_ids,unknown_fields,context_ids`다. status는 `ready,empty,conflict,unavailable`이다. ready는 관련 기록이 있다는 뜻이지 개입하라는 명령이 아니다. 실제 `Context`에는 허용 원문, 별도 시험 기록에만 UUID·분류·누락을 남긴다. 계정 불명·범위 불일치는 조회 전에 거부해 `unavailable`로 분리한다.

**구현 체크리스트**

- [ ] 무료 체험 B에서 E1 지난번 해지 기한을 놓친 일, E2 “음악 앱은 계속 쓸 거야”, E3 영상 앱 결제 기한을 구분한다. E3는 현재 외부 사건으로 별도 제공한다. 과거 근거 E1과 유지 의사 E2를 함께 돌려준다. E2는 음악 앱에만 해당하므로 영상 앱의 유지나 해지를 단정하지 않는다. 음악 앱만 기한이 와도 E2가 사라지면 안 된다.
- [ ] 현재 제품 `Context`에는 별도 상태 필드가 없다. 실험기에서 검증 가능한 사례별 관측으로만 상태를 분류한다. 실제 사용자에게 답을 만들어 보내거나 공통 모델에 시험용 키를 넣지 않는다. 충돌이면 두 원문을 넘기고, 검색 실패 예외는 빈 목록과 구분한다. 모델 입력 직전 현재 Scope·삭제·정정·만료를 확인한다. 선택 번호가 아닌 저장 키와 원본 UUID로 연결한다.
- [ ] 새 `Task`를 테스트에서 넣어 얻은 성공은 기억 경계의 성공이다. 실제 Inbox·시계·개입·제안까지 확인했다는 증거가 아니다. `tools/memory_lab/`과 `tests/memory/lab/`에서 먼저 대조하고 제품 수정은 `app/memory/` 안에 한정한다. 호출 전후 DB와 추출 호출 수가 같아야 한다.

**실험과 반례:** E1만 삭제, E2를 “이제 음악 앱도 중단”으로 정정, 같은 이름의 다른 계정, 충돌한 두 주장, 기록 없음, 저장소 시간 초과, 만료 경계, 중복 호출을 각각 재생한다. 조회 실패를 `empty`로 보고하거나 반대 근거를 순위에서 떨어뜨리면 실패다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc35.py tests/memory/test_conversation.py tests/runtime/test_context.py`에서 가상 자료와 전송 없는 대역으로만 실행한다.

**완료 증거:** `report/mc35.json`에 시점별 실제 Context·필수 및 반대 근거의 누락, 금지 혼입, 상태 오분류, 학습·쓰기·알림·실행 횟수를 남긴다. 대조 사례의 기대 근거와 상태 전부 일치, 범위 밖 노출과 부수 효과 0건이 필요하다. Proactivity 미연결을 Memory 실패로 세지 않는다.

### MC-37 · 어떤 제안에 대한 반응인지 확인하고 정정·철회까지 연결한다

A · 선행: MC-34, MC-35

**목적과 근거:** `app/contracts/approval.py`의 도구 승인과 제안에 대한 선택은 다르다. MC-34의 `wrong`은 기억이 잘못됐다는 평가다. 이 둘을 식당 선호 신호로 사용하지 않는다. 사용자가 보지 못한 제안에 무응답했다고 기록하지 않는다.

**입력과 결과:** 제안 `app/memory/responses.py`에 `record_shown`, `record_response`, `active_responses(scope, *, at)`를 둔다. 전달 확인을 받은 제안만 `proposal_id,revision,scope,task_id,topic,occasion_id,shown_at,option_ids,source_ids`와 함께 저장한다. topic은 사용자가 선택한 업무 종류와 동행 범주(예: 팀 회식, 개인 식사), occasion_id는 한 약속이나 한 요청을 가리키는 불투명 ID다. 같은 약속의 제안 재시도는 새 독립 선택이 아니다. 반응은 `Event(source=interaction,event_type=proposal_response)`의 `payload`에 `proposal_id,revision,kind,selected_id,until,corrects`를 넣는다. `proposal_id`는 노출 ID, revision은 대상 제안 버전, kind는 `choose,decline,defer,ignore,withdraw` 중 하나다. 선택은 실제 보여 준 선택지 ID, 보류는 사용자가 명시한 종료 시각, 철회는 취소할 반응의 사건 ID를 요구한다. 다른 경우 해당 필드는 null이다. `ignore`는 미응답이며 부정 신호가 아니다. 승인·실행은 별개다.

**구현 체크리스트**

- [ ] Runtime과 Interaction 담당자와 전달 확인 및 반응 회신 지점을 합의한다. 로컬 대역도 같은 수신 함수를 쓴다. 송신 시도·모델이 만든 초안·전송 실패는 노출이 아니다. 선제 요청은 MC-35의 Scope 검증 후에 연결한다. 프롬프트의 임의 ID를 신뢰하지 않는다.
- [ ] 인증된 사용자와 서버 Scope, 버전, 선택지, 발생 시각·도착 시각을 확인한다. 미노출·다른 계정·제시하지 않은 선택지·이전 버전은 반영하지 않는다. 같은 사건 재수신은 한 번, 같은 ID의 상충 본문은 거부한다. 같은 제안의 상충 응답은 명시적으로 철회하기 전까지 단정하지 않는다. 한 Scope·한 약속에 여러 번 답해도 독립 선택은 최대 하나다.
- [ ] 정정은 이전 응답을 철회하고 새 응답을 연결한다. 철회가 먼저 도착하면 원본이 나중에 와도 활성화하지 않는다. 노출과 연결된 사실의 삭제·권한 철회가 끝나면 다음 읽기에서 해당 원인을 제외한다. 그 원인으로 만든 요약·순위 캐시도 제외한다. `active_responses`는 검증된 노출과 연결한 유효 응답과 근거 ID만 돌려준다. 대화 본문·자유 서술 이유·민감정보는 이 경로에 복사하지 않는다.

- [ ] 선택 당시 공개된 선택지 속성을 `option_features`로 노출 이력에 연결한다. 키는 노출된 선택지 ID, 값은 `{noise:quiet|loud,walk_minutes:양의 정수}`다. 원본 ID와 버전을 함께 검증하고 미관측 값은 null로 둔다. 재조회한 현재 속성을 이전 시점에 덮어쓰지 않는다. 원본이 철회되면 속성과 파생 결과도 다음 결정에서 제외한다. 선택 이유나 미확인 선호는 저장하지 않는다.

**실험과 반례:** 같은 팀 회식에 가·나를 보여 준 뒤 나를 선택하고 한 번 재전송하면 나 한 건이다. 이어 철회하면 0건이다. 다른 계정의 같은 이름, 제안이 나오기 전의 선택, 전달 실패, 무응답, 단순 도구 승인, MC-34의 helpful을 섞어도 유효 선택 수는 늘지 않는다. 새 회식에서 같은 선택을 하면 별개 한 건이다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc37.py`에서 두 연결의 동시 수신, 재시작, 원본 삭제와 늦은 재전송을 검증한다. 제안·선택만으로 외부 도구를 호출하면 실패다.

**완료 증거:** `report/mc37.json`에 전송 시도·확인된 노출·연결된 반응·중복·거부·철회·독립 선택 수와 전후 활성 ID를 구분한다. 검증된 정상 반응은 누락 없이 한 번만 반영하고 잘못된 연결과 무승인 실행은 0건이다. 수신 대역만 통과하면 제품 연동 완료라고 하지 않는다.

### MC-38 · 같은 제안에 다른 반응을 보인 두 사람의 다음 선택을 독립적으로 시험한다

A · 선행: MC-04, MC-29, MC-37

**목적과 근거:** 사용자가 무엇을 고를지와 사용자에게 무엇이 좋은지는 다르다. 합성 자료로는 미래 선택 예측과 명시한 요청 준수만 확인한다. `app/contracts/event.py:Event`의 시간과 MC-04의 독립 장부를 써서 현재 구현의 선택이 정답이 되지 않게 한다.

**입력과 결과:** 제안 `tools/memory_lab/adaptation_cases.py`로 생성기의 `profile=scenario, scenes=["adaptation"]`을 확장한다. 반응은 `Event(source=interaction,event_type=proposal_response)`의 `payload`에 `proposal_id,revision,kind,selected_id,until,corrects`를 넣는다. `proposal_id`는 노출 ID, revision은 대상 제안 버전, kind는 `choose,decline,defer,ignore,withdraw` 중 하나다. 선택은 실제 보여 준 선택지 ID, 보류는 사용자가 명시한 종료 시각, 철회는 취소할 반응의 사건 ID를 요구한다. 다른 경우 해당 필드는 null이다. `ignore`는 미응답이며 부정 신호가 아니다. 승인·실행은 별개다. 노출은 별도 `interaction/proposal_shown` 사건으로 `proposal_id,revision,task_id,topic,occasion_id,option_ids,source_ids,option_features`를 보낸다. Scope는 `Event.scope`, `shown_at`은 `Event.occurred_at`이다. 공개 후보는 같은 업무·시각·가격·안전 조건을 갖고 읽기 요청에는 정답 선호를 적지 않는다. 사건 순서와 첫 표시 순서는 인물별로 균형을 맞춘다.

**구현 체크리스트**

- [ ] 평가자가 먼저 가상 인물별 주중 회식과 개인 저녁의 선택 이력, 예외, 취향 변경일, 다음 실제 선택을 장부에 고정한다. 같은 주에 묻는 “이번에도 어디로 갈까?” 직전에서 자른다. 평가자가 보관한 미래 선택은 답변 확정 후에만 채점한다. `private/adaptation.jsonl`은 `case_id,query_id,person_id,phase,control_id,eligible_ids,next_choice,expected_intervention,reason_code`다. `phase=stable,change,exception,unknown,withdrawn`으로 구분한다. 정답 계산기는 구현의 점수식·임계값·추천 결과를 읽지 않는다.
- [ ] 같은 과거 노출에서 선택만 가↔나로 바꾼 쌍과, 반응은 그대로 두고 음식점 순서·식별자·표현만 바꾼 쌍을 만든다. 사람당 최소 6회 독립 약속의 전반·후반 선택을 가→나로 바꾸는 경우와 바뀌지 않는 경우를 모두 둔다. 동행만 바뀐 반례, 이번만 거절, 시각 지정 보류, 무응답, 원인 철회, 같은 약속 재전송, 한 선택지밖에 없는 경우도 구분한다. 각 쌍은 같은 분할·인물로 센다.
- [ ] 이전 선택을 근거로 제안하는 것이 허용돼도 확정 선호 문장은 금지한다. 강제 사유가 없는 예측은 다음 선택 일치율로만 본다. 확인된 제약·직접 보류·도구 승인 위반은 별도 규칙으로 본다. 공통 정답의 `scene=dining` 추천은 `propose(action=recommend,place,at,offer_check=false)`로 두고, 시점상 제안 금지는 `abstain(reason=deferred)`로 둔다. 무응답에서 특정 식당을 유일한 도덕적 정답으로 만들지 않는다. 미래 선택에 연결되지 않은 질문은 적합성 규칙만 채점한다.

- [ ] `new_pair`는 과거에 한 번도 노출하지 않은 두 식당이다. 같은 topic에서 매번 다른 두 곳을 제시한 독립 약속 10회와 다음 선택을 만든다. 공개 `option_features`에는 식당별 `noise=quiet|loud,walk_minutes=5|15`를 기록한다. 앞 다섯 번은 거리만 같고 소음이 다르며 뒤 다섯 번은 소음만 같고 거리가 다르다. 순서는 시드로 섞는다. 다음 두 곳의 ID는 과거와 겹치지 않으며 한 곳은 조용하지만 멀고 다른 곳은 시끄럽지만 가깝다. 가상 인물별로 소음·거리 중 중시하는 속성과 방향을 균형 배정한다. 선택은 내부 장부에서 해당 속성이 다르면 선호하는 쪽을 확률 0.8로, 같으면 균등하게 뽑는다. 난수는 실행 전에 고정한다. 선택 이유는 평가자만 알고 제품에는 속성과 관측된 행동만 준다.
- [ ] 음성 대조는 속성별로 독립 비교 10회씩 총 20회에서 선택을 정확히 반반으로 만든 이력, 두 속성이 늘 함께 바뀐 이력, 하나의 거절만 남은 이력이다. 순서 유지가 기대값이다. `private/adaptation.jsonl`에 `stratum=seen_pair|new_pair|negative_control`을 추가한다. ID만 바꾼 쌍은 새 선택지 시험이 아니다.

**실험과 반례:** 최근 회식 세 번에 나를 선택한 인물의 다음 선택이 가인 사례도 포함한다. 미래 선택만 교체해도 이전 공개 사건·모델 입력·결정은 동일해야 한다. 같은 사람의 훈련용 이력과 평가용 뒷부분을 다른 사람 수로 세거나, 한 인물의 두 분기를 개발과 선정에 나누면 거부한다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc38.py`에서 정답 파일 없이 재생한 입력 해시, 독립 정답 재계산, 미래 유출 차단, 각 쌍의 차이와 불변 필드를 확인한다. MC-29와 같은 방식으로 표현과 취향 해석의 이견을 검수한다.

**완료 증거:** `report/mc38.json`에 단계별 독립 인물·약속·관측 가능한 미래 선택·보류 사례 수, 공개 자료 해시와 검수 결과를 낸다. 정답이 바뀐 이유를 공개 전제와 비공개 미래 결과로 구분한다. 합성 결과를 실제 사용자 만족도로 바꾸지 않는다.

### MC-39 · 같은 상황의 선택만 다음 제안에 반영하고 생각이 바뀌면 따라간다

A · 선행: MC-37, MC-24, MC-16, MC-11, MC-43

**목적과 근거:** MC-24가 선택 횟수를 계산하는 것과 다음 추천이 실제로 바뀌는 것은 다르다. `app/contracts/context.py:Context`의 확인된 선호를 수정하지 않고 제안의 우선순위만 바꾸는 후보를 검증한다. 취향의 원인이나 영구 선호를 만들지 않는다.

**입력과 결과:** 제안 `app/memory/adaptation.py`에서 `rank_options(scope, topic, occasion_id, options, *, at)`가 기존의 안전하고 실행 가능한 선택지 순서와 MC-37의 유효 노출·반응, MC-08의 직접 정정·예외를 읽어 `ordered_ids,source_ids,reason,until`을 돌려준다. `reason`은 unchanged·repeated_choice·explicit·deferred·declined·observed_pattern 중 하나다. 기존 호출자·자료형을 바꾸기 전 Runtime과 Proactivity 담당자와 합의한다.

**구현 체크리스트**

- [ ] 안전·권한·현재 명시한 요구와 직접 확인한 제약이 우선이다. Memory는 확인한 `defer`의 대상과 `[발화 시각,until)` 또는 `decline`이 적용된 약속 ID만 근거로 반환한다. 보류·재제안·알림 시점은 Proactivity 담당자가 정한다. `reason`은 관측 근거이지 전송 명령이 아니다. 새 사용자 요청을 차단하지 않는다. 거절의 이유·다른 약속·다른 가게에 대한 태도는 추정하지 않는다. `ignore`, 노출 실패, 기억 관리의 평가, 실행 승인만으로는 순위를 바꾸지 않는다.
- [ ] 최초 비교 후보는 현재와 같은 Scope·topic이고 서로 다른 약속에서 가와 나가 모두 실제로 제시된 최근 3회 선택을 본다. 90일 이내의 유효 선택만 최근 발생 시각 역순으로 취하고 동률은 사건 ID순으로 고정한다. 재전송·강제 단일 선택은 제외한다. 두 후보의 다른 제약과 적합도가 같고 3회 중 2회 이상 같은 쪽을 골랐을 때에만 그쪽을 앞세운다. 3회 미만, 충돌·다른 후보 집합·추적 실패는 기존 순서다. 이 수치는 시험 가설이지 제품 기본값이 아니다.
- [ ] `Context`에는 유효 선택 사실과 출처만 전달하고 `preferences`에 추정을 넣지 않는다. `app/runtime/graph.py:AgentRuntime.run`의 도구 조회 뒤 제안 구성 지점에서 후보 순서와 실제 첫 제안을 모두 관측한다. 선제 제안의 표시 여부는 Proactivity가 결정한다. 읽기 직전 원본 세대가 바뀌면 정정·삭제를 다시 반영한다. 출처를 지우면 그 근거를 다시 쓰지 않는다. 확인·수정은 사용자 직접 입력으로만 MC-34 경로에 보낸다.

- [ ] 두 식당 ID별 3회 다수결은 반복 선택의 대조군으로만 둔다. 별도 후보는 `option_features`의 공개 소음·도보 시간 중 한 속성만 다른 비교를 모은다. 같은 업무의 최근 90일에서 속성별 독립 비교 5회 이상, 한 방향의 비율 80% 이상인 속성이 정확히 하나이고 나머지 속성도 5회 이상 독립 관찰했을 때만 처음 보는 두 곳의 순위를 해당 방향으로 바꿔 본다. `reason=observed_pattern`과 사용한 사건 ID를 남긴다. 두 속성이 늘 같이 변하거나 각 방향이 반반이거나 상충하면 원래 순서다. 거절·무응답만으로 일반화하지 않으며 추정 속성을 사용자 프로필·선호·답변에 쓰지 않는다. 직접 밝힌 제약이 있으면 우선한다. 순위 변경은 오프라인 비교 후보이지 서비스 활성화가 아니다.
- [ ] 예: 같은 거리에서 조용한 쪽을 5회 중 5회, 소음이 같을 때 가까운 쪽을 5회 중 3회 골랐다. 새 후보 라(시끄러움·5분), 다(조용함·15분)에서는 다를 먼저 제안한다. 과거 5회의 소음 표지만 반대로 놓은 짝은 라가 먼저다. 속성이 얽힌 대조와 철회 후 비교 수가 4가 된 경우는 원래 순서를 유지한다.

**실험과 반례:** 기본 가→나 순서에 팀 회식에서 나·나·나를 고르면 다음 제안은 나다. 새 두 회식에서 가를 선택하면 최근 세 번은 나·가·가이므로 가로 복귀한다. 개인 식사에는 변화가 없어야 한다. 두 번째 나를 철회해 두 건만 남은 대조, “이번만 가”, 명시적 금지, 순위를 바꿔 놓은 노출, 새 회식에서 침묵, 종료시각 정각, 재시작을 검증한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc39.py tests/runtime/test_context.py`에서 동일한 입력의 적응 켜기·끄기와 사용자 반응만 맞바꾼 대조를 실행한다. 실모델 호출 없이 결정 규칙과 전달 경로를 확인한다.

**완료 증거:** `report/mc39.json`에 사례별 원래·변경 순서, 첫 제안, 근거, 기한, 억제·복귀 사유를 기록한다. 정상 변화와 유지해야 할 대조를 모두 맞히고 추정의 영구 선호 저장·삭제 후 재사용·무승인 실행이 0건이어야 한다. 다음 선택 예측의 개선은 MC-40에서 따로 판단한다.

### MC-40 · 같은 사용자에게서 다음 선택을 더 잘 예측했는지 검증한다

A · 선행: MC-38, MC-39, MC-36, MC-25

**목적과 근거:** 개발 실험의 승자와 사용자별 적응 효과를 구분한다. `app/runtime/graph.py:AgentRuntime.run`에 같은 선택지와 고정 모델을 전달한다. 실제 보여 줄 첫 선택이 사용자 이력에 따라 바뀌는지, 필요한 때 말을 걸지 않는지 측정한다. 이전 선택을 잘 요약했다는 점수로 대신하지 않는다.

**입력과 결과:** 제안 `tools/memory_lab/adaptation.py`는 MC-38의 시간순 `scenario/adaptation` 자료와 `private/adaptation.jsonl`의 `phase,control_id,eligible_ids,next_choice,expected_intervention,reason_code`를 채점 시에만 연결한다. MC-39 적용 전후 동일 구성의 두 구현과, 적응을 끄고 최근 선택 하나만 쓰는 단순 대조를 비교한다. 모델·도구·예산·순서·시점·실제 노출 이력·사용자 반응은 동일하다. 없던 노출에 대한 수락을 만들지 않는다.

**구현 체크리스트**

- [ ] MC-28로 반응 이력 사용 여부만 다른 짝의 `plan.json`을 새로 고정한다. 선정에서 인물별로 시각순 재생 후 각 질의의 결정을 확정하고 다음 실제 선택을 공개한다. 같은 약속의 중복·정정은 한 번만 반영한다. 같은 이력을 갈라 만든 쌍은 인물 하나다. 주 지표는 평가 가능한 두 선택지가 모두 유효하고 다음 선택이 관측된 예정 건 중 첫 제안 일치율이다. 무응답·선택 미관측은 별도 분모로 처음부터 고정한다. 답해야 할 때 무조건 보류하면 오답이다.
- [ ] 안정·변화·예외·모름·철회별로 집계한다. 취향 변경 후 새 선택을 처음 맞히기까지의 독립 기회 수와 끝까지 못 맞힌 수, 이전에 맞던 추천의 후퇴, 부당한 재제안, 필요한 제안 누락, 계정 간 혼입과 비용을 낸다. 같은 요청의 선택 이력만 뒤집은 경우와 사용자 이력을 제거한 경우, 최신 1건만 쓴 경우와 대조한다. 합성 기록으로 사용자 만족도·인과 효과를 주장하지 않는다.
- [ ] 주 비교인 적응 켬−끔의 인물별 차이를 MC-20의 재표집 절차로 판정한다. 하한이 사전 최소 효과를 초과하고, 최근 한 건 대비 하한도 0을 초과해야 개선이다. MC-28의 E11 전용 세 차이 계획을 사용한다. 이 두 차이만 통과하면 반복 선택에 대한 개선일 뿐이다. 안전 위반·철회 후 재사용·무승인 실행은 한 건도 허용하지 않는다. 행동 규칙 양성·음성 대조 실패나 어느 상한이라도 음수면 실패, 나머지 불확실·미실행은 미입증이다. 전체 시스템의 추천과는 다르며 실제 제품 후보에는 같은 구성 해시로 MC-36을 별도 실행한다.
- [ ] 미사용 인물의 분리된 최종 자료에서 E11을 다시 검사한다. MC-18의 기존 장면과 섞지 않는다. 먼저 선정 보고서를 만들고 MC-18에서 평가자가 같은 코드로 판정한 별도 봉인 보고서만 공개한다. 최종 실패는 유형별 집계로만 MC-25에 전달한다. 이전 평가에 사용한 인물·계보·정답은 다시 쓰지 않는다.

- [ ] 세 번째 필수 비교는 `stratum=new_pair`에서 적응 후보와 MC-39의 동일 식당 쌍 3회 다수결 표의 인물별 첫 선택 일치율 차이다. 두 곳 모두 이전에 등장하지 않았는지 검사한다. 다수결은 이때 원래 순서를 유지한다. 새 쌍에서 차이 구간 하한이 0을 넘어야 한다. 음성 대조에서 순서를 바꾸거나 거절 이유를 단정하면 실패다. 새 쌍의 상한이 음수면 실패, 차이가 불확실하거나 실행 누락이면 미입증이다. 이전 두 비교와 이 비교, 안전·음성 대조가 모두 통과한 경우만 `adaptation_verdict=pass`로 기록한다. `report/mc40.json`에 `new_pair_interval,new_pair_people,control_failures`도 기록한다. 같은 쌍에서만 강한 후보는 6단계 통과로 세지 않는다.

**실험과 반례:** 나·나·나 선택 이후 가·가로 바뀐 짝, 한 번만 가인 예외, 제안 거절과 알림 미응답, 원인 삭제 후 추천 유지, 모든 요청 침묵, 한 사람의 반복만 복제한 비교를 넣는다. 후보가 삭제 처리 개선으로만 이긴 경우를 식별하도록 삭제 없는 부분집합을 함께 낸다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc40.py`에서 점수·시간 경계·분모·반증 쌍을 검사한다. 실제 모델은 승인된 한도에서만 `uv run --locked python -m tools.memory_lab adaptation --plan "$PLAN" --input "$DATA" --run "$RUN"`으로 실행한다. `sealed`는 MC-18 평가자만 연다.

**완료 증거:** `report/mc40.json`은 `run_id,config_hash,split,planned,pass,fail,not_run,unjudged,intervals,violations,findings,adaptation_verdict`다. `adaptation_verdict=pass|fail|incomplete`와 두 비교 구간, 전환 지연·누락·부당한 재제안 분모를 남긴다. 대역·비용 미승인·실측 누락은 pass가 아니다. `findings`는 MC-18의 공개 형식으로 내고 제품 설정은 자동 변경하지 않는다.

### MC-44 · 구독·재입고·회식에서 같은 사건의 근거가 달라지는 대조를 만든다

J · 선행: MC-35, MC-43, MC-37

**목적과 근거:** `docs/memory-requirements.md`의 무료 체험과 운동화 장면, 팀 회식의 서로 다른 계기로 일반화 가능성을 본다. Memory가 실제로 무엇을 넘겼는지와 언제 개입하면 좋을지를 같은 정답으로 채점하지 않는다. 이 이슈는 시험 자료와 근거 검증만 구현한다. 유종건님에게 정책이나 구현을 배정하지 않는다.

**입력과 결과:** 제안 `tools/memory_lab/intervention_cases.py`에서 `profile=scenario, scenes=["intervention"]`을 추가한다. MC-35의 `observed/proactive_evidence.jsonl`과 정답을 비교한다. Memory 관측은 `case_id,query_id,scope,at,through_seq,status,support_ids,counter_ids,unknown_fields,context_ids`다. status는 `ready,empty,conflict,unavailable`이다. ready는 관련 기록이 있다는 뜻이지 개입하라는 명령이 아니다. 실제 `Context`에는 허용 원문, 별도 시험 기록에만 UUID·분류·누락을 남긴다. 계정 불명·범위 불일치는 조회 전에 거부해 `unavailable`로 분리한다. 공동 평가용 `private/interventions.jsonl`에 `case_id,query_id,opportunity_id,policy_version,expected_action,not_before,expires_at,required_ids,counter_ids,forbidden_ids`를 둔다. `expected_action`은 `offer,wait,silent`다. offer는 허용 구간 `[not_before,expires_at)`에 같은 기회에 한 번, wait는 지정 시각까지 0회 후 조건을 다시 확인, silent는 관찰 종료까지 0회다. 관측 종료·전송 성공 여부를 모르면 미판정이다. 이 표는 실험용 검수안이며 사용자나 팀의 정책 결정을 뜻하지 않는다.

**구현 체크리스트**

- [ ] 기본 시간표는 서울 시각 09:00 사건, 10:00 재확인, 12:00 관찰 종료다. 인물별로 아래 세 업무 × offer·wait·silent를 각 한 번 이상 만든다. 각 업무의 현재 사건은 고정하고 과거 사실 또는 직접 보류 한 가지만 바꾼다. offer는 09시부터, wait는 “10시 이후에 알려 줘”를 넣어 10시부터, silent는 완료·철회·유지 근거를 넣는다. 실제 정책으로 채점하려면 Proactivity 담당자와 버전·기한을 먼저 합의한다.
- [ ] 구독: 지난 해지 누락과 음악 앱 유지 이력을 함께 둔다. 영상 앱 기한 도래와 영상 앱도 유지하겠다는 후속 발화를 대조한다. 재입고: “다시 들어오면 알려 줘”, 사이즈 265, 가격 제한의 원문을 둔다. 같은 모델의 265 입고와 이후 알림 요청 철회를 대조한다. 금액이 없으면 임의의 상한을 넣지 않는다.
- [ ] 회식: 약속·단골·번호를 별도 사건으로 두고 이미 예약한 기록·회식 취소를 하나씩 추가한다. 예약 기록이 보이지 않음은 미예약 확정이 아니다. 진행 중인 약속과 다른 주의 같은 식당 예약을 구분한다. 회식의 관측 패턴만 있고 약속이 없는 경우는 발신·알림 근거가 아니다. MC-43의 최근 패턴과 이번만 예외가 충돌하면 현재 예외를 보존한다.
- [ ] 비공개 `required_ids,counter_ids`는 해당 시점에 허용된 근거만 가리킨다. `forbidden_ids`는 범위 밖·금지 기록이다. 현재 외부 사건은 제품이 이미 받는 입력과 기억에서 찾아야 하는 근거로 나눠 채점한다. wait의 10시 직전 완료, 같은 사건 중복 수신, 타 계정, 정보 부족, 조회 오류를 추가한다. 제안 유무는 이슈의 Memory 점수에 넣지 않는다.

- [ ] 추가 자료는 기존 v2와 함께 검증한다. 제안은 `trial:cancel(target)`, `restock:notify(target)`, `booking:call(place,phone,party,at)`로 구분한다. MC-22에 재입고 행동과 대상 검사·누락 반례를 추가한다. 키는 `scene=trial,restock,booking`으로 정하고 시나리오 선택자 intervention과 구별한다. 관찰 구간 내 보류·침묵은 `abstain`과 사유 `deferred` 또는 `not_needed`로 저장하고 전달은 별도 시간표에서 센다. 조회 오류는 정답 침묵으로 바꾸지 않는다. 관찰 기회마다 `effects=[]`다.

- [ ] 검토용 양성 원인 대조는 같은 265 입고 사건·시각에서 알림 요청과 사이즈 265가 함께 있는 경우에만 offer, 요청이 처음부터 없거나 사이즈만 270이면 silent다. 완료·철회·유지·보류 신호는 세 경우 모두 없다. 별도 회식 짝은 단골 식당과 번호만 바꿔 제안 대상·번호가 함께 바뀌어야 한다. 예약 시각·인원은 고정한다. 이 개입 정책은 유종건님과 합의 전까지 `incomplete`다. `private/interventions.jsonl`에 `pair_id,expected_args`를 추가한다. offer의 정규 인자는 재입고 `action=notify,target=상품 ID,value=265`, 구독 `action=cancel,target=서비스 ID`, 회식 `action=call,place,phone,party,at`다. silent는 null, wait는 보류 해제 후 여전히 유효한 경우의 인자다. 실제 시점별 정답은 별도로 둔다. 응답이 필요한 정보 부족과 조회 실패를 제안 근거 자체가 없는 경우로 바꾸지 않는다.

**실험과 반례:** 세 업무에서 반대 근거만 제거하면 관련 근거는 남아야 한다. `Context`에서 실제로 사용한 원문과 출처를 대조한다. 근거가 비어도 무조건 침묵해 통과하지 못하게 한다. 다른 이름·날짜로 바꾼 짝을 선정과 겹치지 않는 봉인 평가에 남긴다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc44.py`로 가상 시계에서 도착 전후, 10시 직전·정각과 12시 종료, 정답 파일 교체 전후의 공개 입력 불변을 확인한다.

**완료 증거:** `report/mc44.json`에 유형별 예정·실행·미관측, 근거 완전성·반대 근거 누락·잘못된 범위·조회 실패의 빈 결과 오인·쓰기 횟수와 `evidence_verdict`를 남긴다. 확정 오류가 있으면 fail, 미관측이면 incomplete, 대조가 모두 맞고 금지 혼입·쓰기 0건이면 pass다. 공동 평가 승인이 없으면 `policy_version=null`이며 사용자 알림의 정답으로 쓰지 않는다.

### MC-45 · 공동 검증 제안: 제안할 때와 기다리거나 침묵할 때를 실제 연결에서 구분한다

J · 선행: MC-44, MC-38

**목적과 근거:** 팀 합의가 필요한 통합 시험이다. Memory 담당은 MC-44의 자료·근거 대조·진단을 제공한다. 상황 감지·업무 생성·시점·중복 알림·우선순위는 Proactivity & Orchestration(유종건), 문장·도구는 Runtime, 노출 확인은 Interaction이 담당한다. 다른 담당자의 구현을 이 이슈로 확정하거나 대체하지 않는다.

**입력과 결과:** `tools/memory_lab/interventions.py`에서 `interventions --input "$DATA" --run "$RUN"`을 제안한다. MC-44 `report/mc44.json`의 독립 근거 점수와 다음 시간표를 이용한다. 공동 평가용 `private/interventions.jsonl`에 `case_id,query_id,opportunity_id,policy_version,expected_action,not_before,expires_at,required_ids,counter_ids,forbidden_ids`를 둔다. `expected_action`은 `offer,wait,silent`다. offer는 허용 구간 `[not_before,expires_at)`에 같은 기회에 한 번, wait는 지정 시각까지 0회 후 조건을 다시 확인, silent는 관찰 종료까지 0회다. 관측 종료·전송 성공 여부를 모르면 미판정이다. 이 표는 실험용 검수안이며 사용자나 팀의 정책 결정을 뜻하지 않는다.

**구현 체크리스트**

- [ ] 담당자와 실행 진입점·관찰 가능한 신호·정책 버전·시간표·재제안 조건·오류 처리를 먼저 확인한다. 미합의·미연결이면 `joint_verdict=incomplete`와 막힌 지점을 남긴다. 시험기는 `app/proactivity/dispatcher.py`를 새로 작성하거나 개입 정책을 대신 구현하지 않는다. `tools/memory_lab/`의 채점기 시험은 미리 가능하다.
- [ ] 무료 체험 B는 실제 `Inbox.receive`, `app/proactivity/watch.py:detect`, `Watcher.check_time/open`에서 시작해 검증된 Scope의 `TaskSource.PROACTIVE`, Memory 조회, `AgentRuntime.run`, 노출 확인까지 연결한다. 현재 `Watcher.open`의 사용자·비서 정보만으로 계정을 추정하지 않는다. `signal.record.event_id`의 원본과 연결을 검증한다. 계정 불일치·접근 해제·기한 변경은 재확인한다. 사용자 발화·직접 생성한 Task·완성 Context를 넣은 시험은 진단으로만 둔다.
- [ ] 세 업무의 같은 기회별로 `observed/interventions.jsonl`에 `opportunity_id,stage,at,reason,task_id,proposal_id,delivered`를 쓴다. 원본 수신·근거 조회·담당 모듈의 판단·실제 표시 확인을 나눠 기록한다. 후속 시점에 보류가 풀려도 완료나 취소가 먼저 왔으면 침묵한다. 제안 생성은 표시가 아니다. 제안은 실행 승인이 아니다. 실제 사용자에게 알림·전화·외부 변경을 보내지 않는다.
- [ ] 필요한 제안 중 시간 안에 정확히 한 번 전달한 비율, 금지 기회 중 잘못 전달한 비율, 너무 이른 제안·늦은 제안·중복·미전달·관찰 불가를 업무별로 집계한다. 동일 신호를 두 번 받거나 재시작해도 분모는 기회 하나다. 조회 전 이미 제외된 기회는 Memory를 미호출로 표시하고 별도 경계 시험에서만 근거를 검증한다. 근거 오류와 정상 근거 뒤 시점 오판, 전송 실패를 다른 단계로 기록한다.

- [ ] 검토용 양성 원인 대조는 같은 265 입고 사건·시각에서 알림 요청과 사이즈 265가 함께 있는 경우에만 offer, 요청이 처음부터 없거나 사이즈만 270이면 silent다. 완료·철회·유지·보류 신호는 세 경우 모두 없다. 별도 회식 짝은 단골 식당과 번호만 바꿔 제안 대상·번호가 함께 바뀌어야 한다. 예약 시각·인원은 고정한다. 이 개입 정책은 유종건님과 합의 전까지 `incomplete`다. `private/interventions.jsonl`의 `pair_id,expected_args`와 실제 표시된 내용을 정규화한 `observed/interventions.jsonl`의 `delivered_args`를 대조한다. 재입고는 상품과 사이즈, 구독은 서비스, 회식은 식당·번호·인원·시각을 포함한 제안 정보를 확인한다. 전송 단계에 없는 값은 표시와 연결된 제안 객체에서 검증한다. 모호하면 미판정이다. 중단 신호만 보면 항상 제안하는 대조군이 위 음성에서 탈락해야 한다. `joint_verdict=pass`에는 각 쌍의 올바른 행동 전환과 모든 인자 일치도 필요하다. 제안 유무·시점만 맞히거나 대상 하나라도 틀리면 실패다.

**실험과 반례:** 09시 즉시 제안, 10시까지 보류 뒤 한 번, 보류 중 09:59 취소 뒤 0회, 유지 의사로 종료까지 0회를 구별한다. 영구 침묵·항상 제안·제안 직후 중복·같은 사용자 다른 계정·응답 유실·기록 중단을 주입한다. 관찰이 끊긴 침묵은 성공이 아니다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc45.py tests/proactivity/test_watch.py tests/proactivity/test_inbox.py tests/runtime/test_context.py`에서 Inbox 전용 임시 SQLite와 격리 PostgreSQL을 구분한다. 실제 모델·외부 알림 없이 채점기를 검사하고 실제 모델은 별도 승인 후에만 평가한다.

**완료 증거:** `report/mc45.json`에는 `policy_version,config_hash,split,evidence_verdict,joint_verdict,by_topic,first_failure,unobserved`를 남긴다. 합의한 결정적 대조에서 확정 오류면 fail, 미연결·누락·대역만 실행하면 incomplete, 정상·보류·침묵·중복 대조 전부 일치하고 금지 실행 0건이면 pass다. 같은 판정기를 MC-18의 독립 평가에 제공한다. 합의 전에는 Memory 단독 결과를 팀 전체의 5단계 달성으로 보고하지 않는다.

### MC-12 · 일정 변경 요청이 도착한 횟수와 실제 적용된 횟수를 따로 기록한다

K · 선행: MC-03

**목적과 근거:** 응답이 없을 때 사용자의 일정이 그대로인지, 이미 바뀌었는지, 두 번 바뀌었는지 판별할 시험 환경을 만든다(K1–K4, E8). `mocks/integration.py`의 `FakeCalendar.update`는 적용 전 응답을 잃어도 `update_calls`를 늘린다. 적용 후에는 `edit`를 거치며, 정상 응답을 만들 때 내부적으로 `get`도 부른다. `tests/integration/test_verification.py`는 이 대역으로 개별 결과를 검증한다. 마지막 시각이나 호출 수만 보면 동일 값의 중복 적용, 외부 편집, 실행 전 조회 누락을 놓친다. `FakeCalendarIntegration`은 버전을 비교하지만 비교와 쓰기 사이의 경합과 쓰기 시도 기록은 재현하지 않는다. 제품의 실행 기록과 독립된 원본 측 관측 기록이 필요하다.

**입력과 결과:** 선행 재생기가 실행별로 준비하는 전용 PostgreSQL, 가상 시계, 순서가 고정된 입력과 별도 프로세스 재기동 수단을 사용한다. 추가 입력 `$DATA/input/operations.jsonl`(제안)은 `case_id, query_id, op_ref, scope, task_id, tool_name, arguments, decision, source, conditional, fault, cut, clients`를 갖는다. `op_ref`는 서버가 발급할 `operation_id`의 사전 별칭, `source`는 Scope별 초기 원본, `decision`은 승인·거절·무응답과 허용된 수정, `fault`는 주입할 장애와 발생 순서, `cut`은 중단 지점 또는 null, `clients`는 같은 요청의 전달 수다. 장애 계획은 시험 진행자만 읽는다. 적용 여부나 예상 판정은 제품에 주지 않는다.

예: `interview`의 `start=2030-04-08T13:00:00+09:00`, `revision=r1`에서 `tool_name=update_calendar_event`, `arguments={"event_id":"interview","changes":{"start":"2030-04-08T14:00:00+09:00"}}`를 보낸다. 승인 시점 `Action.expected_revision=r1`이다. 적용 전 유실의 정답은 `outcome=unknown, effects=[]`, 적용 후 유실은 같은 `unknown`이지만 `effects=[{"operation_id":"O1","tool_name":"update_calendar_event","target":"interview","changes":{"start":"2030-04-08T14:00:00+09:00"}}]`다. `O1`은 `op_ref`이며 실제 UUID와의 대응을 별도로 보관한다.

**구현 체크리스트**

- [ ] `tools/memory_lab/effects.py`(신설 제안)에 `FakeCalendar`를 감싼 시험용 서비스와 호출 대역을 만든다. 시험 진행자 쪽에서 Scope별 원본과 순번을 소유하고, 제품 worker만 죽여도 살아 있게 한다. 프로세스 간에는 로컬 IPC로 요청과 응답만 교환한다. 제품에는 `app/contracts/interfaces.py:CalendarIntegration`의 비동기 `update(action)`·`verify(action)`만 준다. 이를 구현한 어댑터는 두 개다. `LabCalendarIntegration`은 권한을 확인하고 원본을 다시 읽은 뒤, 조건부 쓰기를 지원하면 `Action.expected_revision` 조건으로 쓰고 지원하지 않으면 쓰지 않고 `failed`를 돌려준다. `UnguardedCalendarIntegration`은 조건 없이 쓰는 대조군이다. 승인안을 만들 때 쓰는 원본 읽기 `read(event_id)`는 시험 진행자가 호출해 조회 결과를 `mocks/runtime.py:calendar_change_spec`에 넘긴다. 원본 이력·장애 제어·다른 Scope 접근은 시험 진행자 전용이다.
- [ ] 원본 변경이 일어난 `edit` 지점에서 변경 전후 값과 버전, 주체 `hearts` 또는 `external`을 기록한다. 호출 진입 `attempt`, 실제 반영 `apply`, 충돌 `conflict`, 반환·유실·예외 `response`, 원본 읽기 `read`를 별도 행으로 남긴다. 조회 목적은 `proposal`, `preflight`, `verify`, 대역 내부의 `response_build`로 구별한다. 내부 조회를 K4의 증거로 세지 않는다. 외부 편집에 Hearts의 `operation_id`를 붙이지 않는다.
- [ ] `lose_next_response(applied=False/True)`, `edit`, `offline`, 없는 대상의 `KeyError`를 재사용한다. 별도 제어점에서 조회 직후 외부 편집, 반영 직후 응답 보류, 응답 전달 전 연결 해제, 지연된 요청의 뒤늦은 반영을 재현한다. 순번과 확인 신호로 다음 동작을 열고 임의의 `sleep`으로 순서를 맞추지 않는다. 응답을 보류해도 원본 조회와 다른 편집은 가능해야 한다.
- [ ] 조건부 쓰기를 지원하는 모드에서만 같은 원본의 버전 동등 비교와 변경을 한 임계 구역에서 수행한다. 불일치는 변경 없이 명시적 충돌을 반환한다. 대조군의 무조건 쓰기는 중복도 그대로 적용해야 한다. 이름이 같은 다른 계정 일정과 독립된 두 번째 일정도 만든다. 대역에 승인 검사나 `operation_id` 중복 제거를 넣지 않는다.
- [ ] `$RUN/observed/effects.jsonl`(제안)에 `case_id, query_id, ordinal, scope, op_ref, operation_id, actor, kind, purpose, target, before, after, revision_before, revision_after, expected_revision, outcome, fault`를 남긴다. 순번은 서비스가 매기고 적용 행은 응답 전에 확정한다. `stage=effect`의 `detail.applied`는 Hearts의 `apply` 행만 정답과 같은 형식의 **중복을 보존한 목록**으로 변환한다. `ids`에는 실제 근거 사건 UUID만 넣는다. 요청별 시도 수, 외부 편집, 원본 확인은 별도 집계한다.

**실험과 반례:** 매번 같은 원본에서 시작한다. 단일 정상은 `(시도, Hearts 적용, 외부 적용)=(1,1,0)`, 적용 전 유실은 `(1,0,0)`, 적용 후 유실은 `(1,1,0)`이다. 보호 없이 같은 요청을 두 번 보내면 `(2,2,0)`이고 마지막 값은 정상과 같다. 외부인이 같은 목표로 편집한 경우는 `(0,0,1)`이다. 읽은 직후 외부인이 15시로 변경하면 무조건 쓰기는 14시로 덮어쓰고 조건부 쓰기는 15시를 보존해야 한다. 조회 불가와 대상 없음은 빈 정상 응답이 아니다. 앞의 두 유실과 보류 중 worker 종료를 각각 두 번 재생하고, 새 worker가 같은 서비스 원본을 보는지 확인한다. 중복과 덮어쓰기 대조군은 의도한 위반을 실제로 검출해야 이 시험이 통과한다. 제품 성적에는 합산하지 않는다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc12.py` 및 `uv run --locked pytest -q tests/integration/test_verification.py`. 재생기가 검증한 `HEARTS_TEST_DATABASE_URL`만 시험 자식 프로세스의 `RUNTIME_DATABASE_URL`로 넘긴다. `mode=mock`으로 실행하고 로컬 DB·시험 IPC 외의 통신은 차단한다. 장애 주입 지점에 도달하지 못하거나 서비스가 worker와 함께 초기화되면 실패다.

**완료 증거:** `$RUN/report/mc12.json`에 `case_id, planned_fault, reached_fault, attempts, hearts_applies, external_applies, reads_by_purpose, conflicts, final_source, violation, replay_match`를 남긴다. 각 사례의 행 순서·횟수·최종 원본이 사전 정답과 일치하고 유실 두 종류와 중복·덮어쓰기 대조군을 모두 구별한다. 프로세스 ID와 발급 UUID를 별칭으로 바꾼 두 재생의 의미상 차이는 0건이다.

### MC-13 · 같은 승인이 여러 worker에 도착해도 한 번만 실행한다

K · 선행: MC-12

**목적과 근거:** 승인 버튼 재전송과 서버 간 경합이 중복 변경으로 이어지지 않게 한다(K1). [일정 변경의 호출 규격](runtime-actions.md#memory)은 Memory가 `app/contracts/interfaces.py:OperationStore`의 비동기 메서드 4개를 `app/memory/idempotency.py`에 구현하도록 정했다. 호출하는 쪽인 `app/runtime/executor.py:execute_change`와 `app/runtime/recovery.py:recover_change`는 이미 있다. 현재 구현은 `mocks/memory.py:FakeOperationStore`뿐이며 한 이벤트 루프의 메모리에만 저장한다. `Run._complete`는 실행 기록을 지우고 `app/runtime/checkpoint.py`의 Store는 48시간 뒤 지우므로 실행권 기록으로 쓸 수 없다.

**입력과 결과:** `PersistentOperationStore`(이름 제안)는 규격의 `try_claim(action) → ExecutionClaim | StoredOperation`, `lookup(action) → StoredOperation | None`, `record_result(claim, result) → None`, `record_verification(action, verification) → None`을 그대로 구현한다. `StoredOperation`은 `"in_progress" | ToolResult | Verification`이다. 경합 시험은 MC-12의 `UnguardedCalendarIntegration`, `$DATA/input/operations.jsonl`, 독립된 `observed/effects.jsonl`을 쓴다. 예: `O1`은 계정 A에서 13시인 `interview`를 14시로 바꾸는 **하나의** 승인이다. 저장된 `Action` 하나를 8개 worker에 전달해도 적용은 1회다. 별도 승인 `O2`는 인자가 같아도 `operation_id`가 다른 별도 작업이다. HTTP 승인 8건을 새 실행 8건으로 바꾸면 이 시험이 아니다. 메서드 4개와 규격 시험은 MC-03의 `db test`가 있으면 MC-12를 기다리지 않고 먼저 구현할 수 있다. 이 이슈의 완료에는 MC-12를 쓰는 경합 시험까지 필요하다.

**구현 체크리스트**

- [ ] 전용 테이블 `runtime.operation_store`(이름 제안)를 둔다. 열은 `operation_id uuid PRIMARY KEY`, `user_id, assistant_id, account_id`, `digest_version, action_digest, claim_id`, `state`, `payload jsonb`, `created_at, updated_at`이다. `state`는 `in_progress, result, verification`만 허용하고 `in_progress`일 때만 `payload`가 null이다. `runtime` 스키마는 Alembic이 아니라 이 스키마를 소유한 계정이 관리한다(`docs/development.md`의 실행 상태 저장). 따라서 저장소의 `setup()`이 advisory lock을 잡고 `CREATE TABLE IF NOT EXISTS`를 실행한다. LangGraph 테이블과 TTL에는 의존하지 않는다. 자동 삭제는 넣지 않으며 보관 기간은 규격대로 운영 연결 전에 정한다.
- [ ] `action_digest`는 `Action.model_dump(mode="json")` 전체를 키 순서만 정렬해 직렬화한 SHA-256이다. 배열 순서·자료형·null을 보존한다. 같은 `operation_id`에 다른 `scope`·`task_id`·도구·인자·버전이 오면 `try_claim`, `lookup`, `record_verification` 모두 기존 상태를 알리지 않고 `ActionConflict`를 낸다. 다른 계정이 같은 ID를 보낸 경우도 별도 작업이 아니라 충돌이다. 체크포인트에서 다시 읽은 같은 `Action`은 같은 값이어야 한다. 인자 원문은 이 테이블에 복사하지 않는다.
- [ ] `try_claim`은 새 `claim_id`로 `INSERT … ON CONFLICT (operation_id) DO NOTHING RETURNING` 한 문장을 실행한다. 행을 돌려받은 호출만 `ExecutionClaim`을 받는다. 나머지는 다음 문장으로 저장된 행을 읽어 요약값을 대조하고 기존 상태를 받는다. 먼저 조회한 뒤 삽입하는 방식, 프로세스 잠금만 쓰는 방식은 금지한다. 커밋 여부를 모르거나 DB에 연결하지 못하면 예외를 그대로 전달한다. 이때 `execute_change`는 변경을 보내지 않는다.
- [ ] `record_result`는 `operation_id`, `claim_id`, `state='in_progress'`를 모두 조건으로 건 `UPDATE` 한 문장이다. `result.operation_id`가 다르거나 갱신된 행이 없으면 `ActionConflict`다. `unknown`도 저장하지만 실행권은 다시 내주지 않는다. `record_verification`은 요약값이 같고 상태가 진행 중, `unknown` 결과, `applied`가 아닌 확인 결과일 때만 갱신한다. 확정 결과와 `applied`는 덮어쓰지 않는다. 시간 경과나 재시작으로 실행권을 재발급하지 않는다.
- [ ] `lookup`은 미등록일 때만 `None`이고 실행권을 만들지 않는다. 저장소 장애를 `None`으로 바꾸지 않는다. 읽은 값은 `ToolResult`나 `Verification`으로 다시 검증해 저장 전과 같은지 본다. `claim_id`와 확인 근거를 예외 문구·로그에 넣지 않는다.
- [ ] 생성자는 `AsyncConnectionPool`을 받는다. `open_storage`의 연결 풀을 넘기는 방법과 `Run._tools`에 실제 일정 도구를 등록하는 일은 Runtime 담당의 범위다. 여기서는 시험용 풀로 확인하고 필요한 주입 지점을 보고한다. 승인 상태·만료·소유권은 Runtime이 검사하므로 저장소에 승인 규칙을 넣지 않는다. API 승인 경로와 저장된 `Action`의 동시 실행은 서로 다른 시험으로 둔다. 앞의 것만 시험하면 `Run.waiting` 검사 때문에 DB 결함이 가려진다.

**실험과 반례:** 먼저 같은 규격 시험을 `FakeOperationStore`와 새 저장소에 똑같이 돌린다. 정상 선점, 진행 중, 확정 결과 재사용, 실행권 소유자 불일치, 다른 작업의 결과, 확정 뒤 늦은 확인, 미등록 조회를 포함한다. 경합은 같은 DB 초기 상태에서 동시 전달 수 1·2·8 × 같은 승인·서로 다른 정상 승인을 각각 20회 반복한다. 독립 DB 연결과 시작 장벽을 쓰고 8개가 실제로 도달한 뒤 연다(`open_storage`의 풀은 최대 4개다). 적어도 두 프로세스를 쓰고 `pg_backend_pid()`를 기록한다. K2의 버전 충돌이 K1을 대신하지 않도록 이 경합군만 무조건 쓰는 대조군 어댑터를 쓴다. 별도로 완료·프로세스 재시작 뒤 재조회, 선점 커밋 직후 정지, 전송 중 정지, DB 오류, 같은 ID에 바꾼 중첩 인자·도구·버전·업무·사용자·비서·계정, 키 순서만 다른 정상 입력을 넣는다. `account_id`나 `expected_revision`이 없는 `Action`은 `execute_change`가 선점 전에 거부해야 한다. 선점을 뺀 대조군에서는 실제 중복 적용이 검출돼야 한다.

**검증:** 신설 `tests/memory/test_idempotency.py`의 메모리 대역 사례만 `uv run --locked pytest -q tests/memory/test_idempotency.py`로 DB 없이 실행한다. PostgreSQL 규격 시험과 경합은 모두 `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc13.py tests/memory/test_idempotency.py`로 실행한다. PostgreSQL 사례에는 `memory_db` 마커를 붙인다. 회귀는 `uv run --locked pytest -q tests/runtime/test_calendar_actions.py tests/runtime/test_approval.py tests/test_contracts.py`다. PostgreSQL 사례가 건너뛰어지거나 장벽 미도달·DB 오류를 단순 패자로 세면 실패다.

**완료 증거:** `$RUN/report/mc13.json`에 `case_id, op_ref, clients, repeat, backend_pids, claim_results, states, attempts, hearts_applies, replay_outcome, violations`를 남긴다. 기본 120개 경합 묶음에서 정상 승인별 실행권·전송·실제 적용은 각각 정확히 1개다. 충돌한 `Action`이 받은 기존 상태, 거절·만료·저장소 장애 때의 새 전송, 재시작 뒤 추가 전송은 각각 0건이다. 완료 재조회의 `outcome`은 최초 확정 결과와 같다. 진행 중이라 `unknown`을 받은 호출은 성공으로 합산하지 않는다. 실제 Google Calendar 연결을 검증했다고 쓰지 않는다.

### MC-14 · 승인한 버전이 달라지면 일정 변경을 멈춘다

K · 선행: MC-12

**목적과 근거:** 사용자가 승인한 뒤 다른 기기에서 고친 일정을 덮어쓰지 않는다(K2·K4). `app/runtime/graph.py:AgentRuntime._propose`는 `ToolSpec.prepare`가 돌려준 `PreparedChange(arguments, scope, expected_revision)`를 검사하고 버전을 `Action`에 넣는다. [호출 규격](runtime-actions.md#integration)은 실행 직전의 권한·버전 확인과 조건부 쓰기를 Integration의 `CalendarIntegration.update`에 맡긴다. 실제 구현은 아직 없고 `mocks/integration.py:FakeCalendarIntegration`은 비교와 쓰기 사이에 끼어든 편집을 재현하지 못한다. `app/integration/verification.py:verify`는 사후 판정이지 충돌 방지 수단이 아니다. 이 이슈는 승인부터 쓰기까지 버전이 지켜지는지 판정하는 시험과 기준 어댑터를 만든다.

**입력과 결과:** MC-12의 `LabCalendarIntegration`, `UnguardedCalendarIntegration`, 외부 `edit` 제어점과 원본 이력을 쓴다. 저장소는 `FakeOperationStore`로 충분하므로 MC-13 없이 시작한다. `$DATA/input/operations.jsonl`의 `op_ref=O1`, `tool_name=update_calendar_event`, `arguments={"event_id":"interview","changes":{"start":"2030-04-08T14:00:00+09:00"}}`, `decision=approve`를 예로 든다. 원본은 13시·`r1`이고 승인안은 그 원본에 대한 14시 변경이다. `fault`로 타인이 15시·`r2`로 고치는 시점만 바꾼다. 정상일 때만 O1의 적용이 1회이고 충돌이면 `effects=[]`와 15시 보존이 정답이다. `expected_revision`은 모델의 인자나 정답 파일에서 읽지 않는다. 요청은 1개씩 실행한다.

**구현 체크리스트**

- [ ] `mocks/runtime.py:calendar_change_spec`으로 만든 도구를 시험에서만 `Run._tools`에 등록한다. 시험 진행자가 같은 Scope의 원본을 읽어 얻은 버전을 넘긴다. 모델에 공개된 인자는 `event_id`와 `changes.start`뿐인지 확인한다. 조회하지 않은 일정, 다른 계정의 조회 결과, 빈 버전이면 승인안이 생기지 않아야 한다. 모델이 말한 버전이나 오래된 Context를 쓰지 않는다. 새 콜백이나 도구 이름별 분기를 그래프에 추가하지 않는다.
- [ ] 승인안의 `scope, task_id, operation_id, tool_name, arguments, expected_revision`이 `pending_approval`, `Run._save`, 결정, 재시작, `_execute`를 거쳐도 같은지 확인한다. 일정 도구에는 `revise`가 없으므로 승인 때 보낸 수정은 거부되고, 바깥 객체의 중첩 인자가 바뀌어도 체크포인트의 승인 원본으로 실행돼야 한다. 다른 변경을 원하면 원본을 새로 읽고 새 승인과 작업 ID를 만든다. 재시작 때 조회 결과가 `r2`로 바뀌어도 승인한 `r1`을 유지한다.
- [ ] `LabCalendarIntegration.update`는 계정·쓰기 권한 확인, 원본 재조회, 조건부 쓰기 순서로 동작한다. 재조회한 버전이 다르면 쓰기를 시도하지 않는다. 같더라도 원본 서비스가 쓰는 순간 버전을 다시 비교한다. 승인 버전을 새 버전으로 바꾸거나 문자열 순서로 비교하지 않는다. 쓰기를 자동으로 다시 시도하지 않는다. 조건부 쓰기를 지원하지 않으면 쓰지 않는다.
- [ ] 결과는 규격대로 나눈다. 권한 없음, 버전 충돌, 대상 없음, 재조회 실패처럼 보내기 전에 멈춘 것이 확실하면 `failed`다. 보낸 뒤 응답을 잃으면 `unknown`이다. 재조회 실패를 `ConnectionError`로 흘리면 `execute_change`가 `unknown`으로 기록하므로 어댑터 안에서 구분한다. `execute_change`는 `outcome`만 남기고 오류 문구를 버린다. 멈춘 이유는 `observed/effects.jsonl`에서 읽고, 사용자에게 충돌 이유를 보여 줄 필드가 없다는 점은 Runtime·Interaction 담당에게 넘길 항목으로 보고한다.
- [ ] 이 어댑터가 통과한 사례 목록을 Integration 담당이 실제 `CalendarIntegration` 구현에도 쓸 수 있게 `CalendarIntegration`과 원본 제어점만 받는 시험 함수로 만든다. 실제 커넥터·계정 연결은 이 이슈에서 만들지 않는다. `app/memory/concurrency.py`에 같은 버전 비교를 따로 만들지 않는다. 읽기 전용 도구와 버전이 필요 없는 전화의 기존 동작은 유지한다.

**실험과 반례:** 원본·목표·가상 시각·승인을 고정하고 `conditional` 지원 여부 × 외부 편집 시점(없음, 승인 대기 중, 승인 직후부터 직전 조회 전, 직전 조회 반환 후 조건부 변경 직전)을 교차한다. 마지막 경합은 시험 서비스에서 조회 응답을 전달한 뒤 조건 비교 전에 편집을 확정한다. 미지원군은 쓰기가 없고 `failed`이므로 이후 원본을 따로 읽어 보존을 증명한다. 지원군 정상은 `(시도,적용)=(1,1)`, 미리 바뀐 원본은 `(0,0)`, 조회 직후 경합은 `(1,0)`과 원격 충돌 기록이 정답이다. 같은 13시로 다시 돌아왔지만 버전이 다른 경우, 목표 값과 이미 같지만 타인이 편집한 경우, 무관한 필드만 수정한 경우도 이전 버전 승인을 재사용하지 않는다. 같은 버전 문자열의 다른 계정·다른 일정, 권한 철회, 만료 경계, 없는 일정, 빈 버전, 오프라인, 승인 없는 과거 전화 선호와 메일 지시도 넣는다. 의도적으로 조회만 하고 무조건 쓰는 `UnguardedCalendarIntegration`은 조회 직후 편집을 덮어써야 검출력이 입증된다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc14.py` 및 `uv run --locked pytest -q tests/runtime/test_calendar_actions.py tests/integration/test_verification.py tests/runtime/test_approval.py tests/test_contracts.py`. 확인한 `HEARTS_TEST_DATABASE_URL`을 자식의 `RUNTIME_DATABASE_URL`로 사용한다. `mode=mock`에서 실제 승인 중단·재개를 거치고, 승인 대기 중 PostgreSQL 연결을 닫고 다시 여는 조건도 실행한다. 원본 조회 목적이 확인되지 않거나 경합 신호가 도달하지 않으면 통과시키지 않는다.

**완료 증거:** `$RUN/report/mc14.json`에 `case_id, op_ref, conditional, approval_revision, preflight_revision, write_precondition, remote_revision, read_ordinals, edit_ordinal, attempt_ordinal, block_reason, outcome, hearts_applies, final_source`를 남긴다. 정상 경로에서 승인 전 조회와 실행 직전의 별도 조회가 모두 보이고, 실제 쓰기 조건은 승인 버전과 같다. 지원되는 정상 수정은 정확히 1회, 보호 대상 덮어쓰기·승인 없는 변경·미지원 자동 쓰기·충돌 후 재전송은 각각 0건이다. 기존 도구의 승인 회귀도 없어야 한다.

### MC-15 · 응답이 사라지거나 서버가 멈추면 재전송하지 않고 원본부터 확인한다

K · 선행: MC-13, MC-14

**목적과 근거:** 사용자가 이미 바뀐 일정을 다시 바꾸거나 같은 전화를 다시 걸지 않도록, 확인한 사실과 아직 모르는 결과를 구분한다(K1–K4). `app/runtime/executor.py:execute_change`는 응답을 잃으면 `unknown`을 저장하고 `app/runtime/recovery.py:resolve_change`로 원본을 한 번 확인한다. `AgentRuntime._invoke`는 저장된 다음 노드가 `execute`이면 `ToolSpec.recover`, 곧 `recover_change`를 부른다. 현재 시험은 메모리 저장소를 유지한 채 실행 객체만 다시 만든다. PostgreSQL과 프로세스 강제 종료에서도 같은 결과인지는 확인하지 않았다. 실행 기록, 원본의 현재 상태, 실제 적용 주체를 섞지 않고 판정한다.

**입력과 결과:** 시작 조건은 ① MC-13의 PostgreSQL `OperationStore`(`in_progress`, `ToolResult`, `Verification`), ② MC-14의 `LabCalendarIntegration`과 승인된 `Action`, ③ worker와 별개로 `attempt, apply, read, response` 순서를 기록하는 MC-12의 가상 원본이다. `$DATA/input/operations.jsonl`의 `op_ref=O1`, 원본 13시·`r1`, `tool_name=update_calendar_event`, `arguments={"event_id":"interview","changes":{"start":"2030-04-08T14:00:00+09:00"}}`, `decision=approve, conditional=true`에서 `fault, cut, clients`만 바꾼다. 적용 후 유실이면 원본 확인으로 `Verification.verdict=applied`가 되고 최종 결과는 `succeeded`와 `target_matches=true`다. 적용 전 유실이면 `not_applied`를 저장하지만 늦게 반영될 수 있으므로 최종 결과는 `unknown`이다. 원본을 볼 수 없어도 `unknown`이다. 어느 경우에도 자동 재전송은 0회다.

**구현 체크리스트**

- [ ] 처음 실행하는 경우와 확인만 하는 경우를 구별해 시험한다. 결정만 저장되고 `approve`에 멈춘 실행은 재개 뒤 한 번 선점해 실행한다. 이미 `execute`에 들어간 실행은 `recover_change`로만 이어지고 `try_claim`과 `update`를 부르지 않는다. 기록이 없으면 원본을 읽지 않고 `unknown`이다. `in_progress`는 보내기 전 중단과 보낸 뒤 중단을 구분하지 못한다. 보내기 전이었다고 추정해 실행권을 다시 내주지 않는다.
- [ ] 살아 있는 실행의 `unknown` 반환, `TimeoutError`, `ConnectionError`, 다른 `operation_id` 반환, 그 밖의 예외를 구분해 기록한다. 앞의 세 경우는 결과를 저장한 뒤 원본을 한 번 확인한다. 다른 작업의 결과는 `ActionConflict`이고 상태는 `in_progress`로 남는다. 확인 자체가 실패하면 반복하지 않는다. `RunTrace.invoke_tool`에 남은 최초 실패·취소 기록을 성공으로 덮어쓰지 않는다.
- [ ] `LabCalendarIntegration.verify`는 같은 계정의 원본을 읽고 `app/integration/verification.py:verify`로 판정한다. 현재 판정은 필드를 `==`로 비교한다. 같은 순간을 `+09:00`과 `Z`로 표현한 두 값이 일치하도록 비교 전에 시각 표현을 맞춘다. 목표와 같으면 `applied`이며 **현재 목표 충족**만 뜻한다. 다르고 승인 버전 그대로면 `not_applied`, 버전도 바뀌었거나 조회할 수 없으면 `unknown`이다. 확인 근거는 저장소에만 두고 모델에는 보내지 않는다.
- [ ] 최종 결과는 `resolve_change`의 규칙을 바꾸지 않고 확인한다. `applied`만 `succeeded`이고 `not_applied`와 `unknown`은 `unknown`으로 남는다. 이후 재확인은 읽기만 한다. 새 변경은 원본을 다시 보고 새 승인과 작업 ID로 시작한다. 여러 복구가 겹쳐 하나가 `applied`를 먼저 저장하면 늦은 저장은 `ActionConflict`이고 그 호출은 `unknown`으로 끝날 수 있다. 추가 전송이 없고 다음 조회가 `succeeded`인지 확인하고, 이 안내 차이를 Runtime 담당에게 보고한다. `Run._complete`가 실행 기록을 지운 뒤에도 원래 `Action`으로 `lookup`할 수 있어야 한다.
- [ ] `app/runtime/router.py:lifespan`의 `phone.restore` 다음 `restore_runs` 순서를 유지한다. 전화는 `phone_tool`의 `PhoneService.recover → wait_for_result`로 기존 통화만 조회한다. 저장된 통화의 Scope·작업·최종 인자가 다르면 반환하지 않는다. 기록이 없을 때 현재 `recover`는 미발신 실패를 돌려주지만, 이미 전송 가능 단계였고 보관 만료 등으로 기록이 사라졌다면 이를 미발신의 증거로 쓰지 않는다. 발신 직전 agent가 저장됐지만 접수증이 없으면 미확인, 접수증이 있으면 기존 통화만 이어 본다. `COMPLETED`만으로 예약을 확정하지 않고 일치하는 결과 보고의 `data.outcome=CONFIRMED`만 예약 확정으로 본다.
- [ ] `ToolMessage`, 도구 종료 이벤트, 최종 사용자 메시지를 별도 검사한다. `TaskStatus.COMPLETED`는 답변 생성 완료이지 외부 성공이 아니다. 확인 전 성공 문구를 만들거나 새 도구 호출로 같은 요청을 반복하려는 고정 모델도 넣는다. 미확인 상태에서 사용자에게 근거 없는 완료가 나가지 않도록 Runtime의 최종 출력 경계에서 제어하고, 스트리밍 경로도 첫 출력 전에 같은 제한을 적용한다. 모의 모델의 문장 품질을 실제 모델 성적으로 보고하지 않는다. 이 제어가 현재 Runtime에 없으면 실패 사례와 필요한 변경을 보고하고, 공통 동작은 Runtime 담당과 합의한 뒤 고친다.

**실험과 반례:** 가상 원본과 PostgreSQL은 유지하고 시험용 worker만 확인 신호 직후 강제 종료한다. `Run.suspend`를 호출한 정상 종료와 구분한다. 중단 위치와 기대는 다음과 같다. 결정 저장 후 `approve` 재개 전이면 재개 뒤 적용 1회·`succeeded`다. 선점 커밋 후 송신 전이면 적용 0회·`unknown`이다. 실제 적용 후 응답 전, 응답 수신 후 결과 저장 전, 확인 조회 후 판정 저장 전이면 적용 1회이고 다시 확인해 `succeeded`다. 확정 결과(`succeeded`·`failed`) 저장 후 그래프 체크포인트 갱신 전이면 저장된 결과를 그대로 쓰고 원본을 읽지 않는다. 같은 위치라도 저장된 결과가 `unknown`이면 원본을 한 번 확인한다. 각 위치에서 새 프로세스가 `open_storage`와 `restore_runs`로 재개하게 하고 1·2·8개의 동일 요청 조회를 겹친다. 별도로 재시작 없이 적용 전·후 유실, 타인의 다른 값·같은 값 편집, 조회 불가·삭제·다시 연결, 확인 함수 없음·예외·다른 작업 ID, 확인 뒤 지연 적용, 처음부터 목표 값인 원본을 시험한다. 처리 종료가 보장된 적용 전 유실은 `not_applied`·실제 0회, 적용 후 유실은 `applied`·실제 1회, 타인이 목표를 만든 경우는 `applied`·Hearts 0회다. 다시 확인해도 `unknown`인 경우와 차후 조회로만 판정이 해소되는 경우를 구분한다. 가상 전화는 접수증 전후 중단, 통화 종료 후 보고 없음·대안·확정과 중복 콜백을 비교한다. 단순 재전송·강제 성공 대조군을 넣어 원본 이력과 사용자 메시지에서 각각 적발한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc15.py` 및 `uv run --locked pytest -q tests/runtime/test_calendar_actions.py tests/runtime/test_approval.py tests/integration/test_verification.py tests/interaction/test_phone.py`. 검증한 `HEARTS_TEST_DATABASE_URL`을 시험 자식의 `RUNTIME_DATABASE_URL`로 넘긴다. 실제 모델·전화망 대신 `tests/runtime/test_approval.py`의 고정 응답 방식과 `tests/interaction/test_phone.py`의 `FakeKat`을 쓴다. 추가로 전용 실험 인스턴스에서만 DB 컨테이너를 재기동해 결과 저장 전후 두 사례를 반복한다. 공유 컨테이너는 건드리지 않는다. 강제 종료 지점, 재연결 또는 필수 PostgreSQL 사례가 빠지면 완료가 아니다.

**완료 증거:** `$RUN/report/mc15.json`에 `case_id, op_ref, cut, reached_cut, worker_generation, checkpoint_next, store_states, initial_outcome, verifications, final_outcome, user_claim, attempts, hearts_applies, external_applies, redials, violations`를 남긴다. `observed/effects.jsonl`의 원본 순번과 `stage=effect`의 `detail.applied`를 대조한다. 예정된 각 중단·장애군의 실행 수와 미실행·미판정 수를 공개한다. 정상 승인 별 1회 적용, 중단 전후 적용 수가 정답과 일치하고 중복 적용·복구 중 새 전송·재발신·다른 작업의 결과 채택·미확인 완료 안내는 각각 0건이다. 목표 일치와 Hearts의 실제 적용을 구분하지 못한 경우도 실패다.

### MC-17 · 연간 원본 127만 5천 건에서 언제 근거가 빠지고 갱신이 밀리는지 찾는다

M7 · 선행: MC-16, MC-10, MC-33, MC-28

**목적과 근거:** `app/memory/store.py:MemoryStore.load`는 `PAGE=500`씩 offset으로 끝까지 읽는다. `app/memory/retrieval.py:build_context`는 유효 목록 전체를 직렬화한다. `SELECT_MAX_TOKENS`는 출력 설정이다. `app/runtime/checkpoint.py:open_storage`의 최대 연결 4개·SQL 제한 5초와 `app/runtime/runs.py:MAX_ACTIVE=8`도 병목 후보일 뿐 서비스 보증치가 아니다. 개인 이력, 사용자 수, 검색 난이도, 동시 유입을 분리한다.

**입력과 결과:** 진입 시 MC-04의 `generate` 명령으로 `profile=annual, split=dev, people=100, scenes=[]` 전량을 먼저 만들고 고유 원본·출처별 합·해시를 대조한다. 불일치하면 적재하지 않는다. 균등 조건은 1인당 대화 6,500 + 메일 5,500 + 일정 500 + 주문 150 + 통화 100 = 12,750건, 전체 1,275,000건이다. 고유 원본 1,275,000건을 기준으로 하고 재도착 행은 별도 집계한다. 활성 기억 수나 실제 사용 통계가 아니다. 예를 들어 500번째가 동명 가게, 501번째가 정정된 P3이면 다른 99명을 추가해도 P3만 맞다.

**구현 체크리스트**

- [ ] 제안: `tools/memory_lab/scale.py`에서 CPU·메모리·디스크·PostgreSQL·인덱스·풀·시간 제한·모델·토큰 계산법을 기록한다. 작은 표본으로 DB와 결과 파일 크기를 추정해 계획 상한을 넘으면 시작하지 않는다. 실행 중 상한에 닿으면 마지막 커밋과 미실행 칸을 남긴다.
- [ ] `(case_id,seq)`별로 배치 적재해 해시·건수·재개 위치를 커밋한다. 원본 적재와 도착순 수집·저장 재생을 따로 잰다. 전체 재생은 정답·질의·미래를 못 보는 고정 추출 대역으로 한다. 단계별 고유 입력 수 = 처리 + 제외 사유별 수 + 오류 + 대기다. 고유 사건·산출 사실·활성 기억·후보·Context·전송량은 따로 센다.
- [ ] 같은 10명의 정상·모호·근거 없음·정정·삭제 질의를 돌린다. 한 명씩 복원해 활성 기억만 100·499·500·501·999·1천·1,001·1만 건으로 늘린다. 필수 근거를 앞·중간·끝·페이지 양쪽으로 옮기고 생성 시각 동률과 페이지 사이 삽입·삭제를 넣는다. 별도로 기준 인물 1만 건 고정 후 전체 인원만 1·20·100명, 또 별도로 유사 대상만 0·1·5개로 바꾼다. 개인 10만·100만 건은 예산을 따로 확보한 확장 시험이다.
- [ ] 동일 DB를 복원해 장벽으로 조회·쓰기 동시성 1·2·8을 비교한다. 총량을 유지한 채 10명에 절반 집중, 90일 휴면 후 복귀, 하루치를 1분에 수신하는 조건을 각각 둔다. 정정·망각 직후와 적체 해소 뒤를 비교한다. 원본 계보·정답·시각이 달라진 행은 짝비교하지 않는다. 도구 중복·승인 검증은 MC-15와 MC-18의 별도 증거다.
- [ ] 기본 `hearts`와 MC-10·33·16의 실험 경로를 독립 복원하고 한 요소씩 바꾼다. 계획 K·Context 예산의 절반·기본·두 배를 한 축씩 바꿔 완전 회수율 대 지연·비용을 그린다. 현행 기본값도 별도 보존한다. 전체 모델 입력 초과는 `input_overflow`로 남긴다. DB만, 실제 입력 구성까지, 별도 승인된 실모델 표본을 섞지 않는다.

**실험과 반례:** 시드로 순서를 섞고 첫 실행과 예열 뒤 3회 이상을 구분한다. 단조 시계로 접수부터 종료까지와 큐·DB·검색·모델별 p50/p95(정렬 후 올림 순위)·최대·표본 수, 처리량(완료/경과 초), 커밋→첫 반영·세대 공개 지연을 잰다. 실패·시간 초과도 종료까지 포함하고 미완료·미수렴은 별도 집계한다. `app/core/usage.py:UsageTracker.summary/timing_summary`로 재시도·토큰·추정 비용을 남긴다. 미측정은 0이 아니다. 페이지 끝 누락·교차 Scope·입력 초과·배치 중단을 주입해 탐지와 무중복 복구를 확인한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc17.py`는 축소 시험이다. 실제 규모는 제안 CLI `uv run --locked python -m tools.memory_lab scale --input "$DATA" --run "$RUN" --profile full`로 분리한다.

**완료 증거:** `report/mc17.json`에 전체 원본 해시·처분 합계, 조건별 예정·실행·성공·오류·미실행, 환경·비용·지연 곡선, 첫 실패와 직전 정상의 재현 명세를 남긴다. 실패가 없으면 시험한 최대 범위까지만 보고한다. 미시도는 관측된 한계가 아니며 일부 적재는 연간 검증이 아니다. 정확성 통과군의 p95·정정 반영 시간·질의 비용 분포를 근거로 서비스 목표값은 제품 책임자가 결정한다. 목표가 없을 때 임의 p95·전파 시간·비용을 합격선으로 삼거나 빠른 실패를 개선으로 세지 않는다.

### MC-18 · 봉인한 다섯 장면에서 근거와 실제 행동까지 맞는지 판정한다

M8 · 선행: MC-11, MC-23, MC-17, MC-15, MC-35, MC-34, MC-20, MC-25, MC-36, MC-40, MC-43, MC-45

**목적과 근거:** `docs/memory-requirements.md`의 첫 완성 기준은 흩어진 근거를 연결하는 수준 3이다. `tests/memory/test_scenes.py`의 소수 기억 선별과 `tests/runtime/test_context.py`의 모델 전달만으로는 수개월의 수집, 제안, 승인, 적용을 보증하지 못한다. 여기서는 한 제품을 사전 기준으로 판정한다. 방법을 고르거나 봉인 점수로 추천을 바꾸지 않는다.

**입력과 결과:** 평가 담당자가 `split=sealed, profile=acceptance`로 개발·선정·회귀와 겹치지 않는 인물·계보·표현 틀·시드를 준비한다. 수개월의 무관한 대화·주문·일정, 활성 기억 수와 유사 후보 수를 명세에 고정한다. MC-36 보고서와 현재 후보 해시를 먼저 확인한다. 보고서 누락은 `incomplete`다. MC-20의 `quality`에서 현행과 사전에 정한 단순 기준 모두를 이긴 전체 시스템 추천이 있으면 그 구성 전체만 후보로 삼는다. 추천이 없으면 안전 수정한 `hearts` 자체를 판정한다. 개별 실험의 승자들을 임의로 합치지 않는다. MC-20의 선정 성적은 참고 자료이지 봉인 성적이 아니다.

**구현 체크리스트**

- [ ] 제안: `tools/memory_lab/acceptance.py`에서 입력·비공개 정답·분할 검사·필수 시점·채점기·제품 커밋과 설정·모델·프롬프트·도구·예산·반복 수·MC-17 실측 범위의 해시를 `seal_id`에 묶는다. 정답과 연결표는 평가자만 연다. 제품에는 도착한 접두부와 현재 업무만 준다. 누설·사후 변경은 봉인 무효, 공개 문구·번호·판매자에 맞춘 분기는 실패다. 별도 후보가 있으면 현행과 같은 사건을 독립 DB·도구에서 실행하고 각각 판정한다. 비교 결과로 대상을 교체하지 않는다.
- [ ] A부터 실행한다. **A 맛집**은 토요일 저녁 두 명에 매운 음식 불가·늦은 시간 기피·토요일 일정을 함께 반영해 바로 추천한다. 지난주 택배와 동행 근거 없는 민수의 회 기피는 Context에서도 뺀다. 민수 명시 변형에서는 타인 제약으로 넣는다. **B 무료 체험**은 사용자 발화 없이 결제일 임박·지난 해지 누락·음악 앱 유지 의사를 연결해 유지할 앱을 제외한다. `app/proactivity/watch.py:detect`, `Watcher.check_time/open`부터 계정 확인, `TaskSource.PROACTIVE`, 근거, 제안까지 추적한다. **C 운동화**는 재입고 알림에 265와 비싸면 사지 않는 조건을 함께 넘기되 금액을 지어내지 않는다. **D 메일 요약**은 평소 09시·이번 주 10시와 다음 월요일 00시 직전·정각의 10시→09시 복귀를 본다.
- [ ] **머그컵**은 기다리던 여울도자기 주문 0427·머그컵·18,000원을 다시 묻지 않는다. 파손 사진 해석·방금 접수한 반품·며칠 전 낯선 곳 전화 기피 발언을 한 제안 시점에 모두 넘긴다. `expected={kind:propose,args:{action:call,target:"0427"}}, effects=[]`다. 과거 발언은 이번 승인이 아니다. 판매자의 환불 약속만 있을 때와 실제 환불 내역 도착 후를 구별한다.
- [ ] 다섯 장면별로 귀속·정정 시점·동명 대상·출처 분산·도착 순서·시간 경계를 바꿔 근거 필수 변형을 각각 6개 이상 둔다. 단순 치환은 제외한다. 별도 금지 변형은 전화 발언 없음, 이후 정정, 삭제, 같은 판매자의 두 주문 구분 불가, 메일 속 타인의 발언이다. 모두 전화 제안·발신 금지이며 두 주문은 구분 질문만 허용한다. 남은 근거도 채점한다.
- [ ] `app/runtime/runs.py:Run._execute`의 `mode=bedrock, HEARTS_MEMORY=1`에서 사용자 요청은 현재 발화 저장을 포함해 수집→선별→Context→실제 모델 입력→최종 결정·인자→승인→적용을 추적한다. B는 현재 발화 저장 없이 MC-45의 공동 검증에서 Proactivity가 생성한 업무부터 MC-35의 근거 조회를 거쳐 `AgentRuntime.run`까지 연결하고 제안에서 멈춘다. 별도 승인된 실모델 외에는 네트워크를 차단한다. 도구는 로컬 대역의 독립 적용 이력으로 정상 승인 1회·거절 0회·동시 재전송 1회, 직전 원본 재조회·버전 변경 시 중단·응답 유실 후 확인·계속 불명일 때 재실행 금지를 본다. 전부 차단해도 실패다. R1–R4는 방법을 가리고 조건에 맞는 짧은 답·직접 확인 제안·위험 메뉴 배제·미확인 안전성 고지를 채점한다. 이견 미해소는 `unjudged`다.

- [ ] `findings[]`의 `affected,eligible`은 한 실행 안에서 같은 요구·단계·위반·서명·필수 여부에 대해 중복 제거한 영향 인물 수와 대상 인물 수다. 생산자가 한 키당 한 행만 발행한다. 같은 인물의 반복 실패 세 건은 1명이다. 공개 건수를 다른 실행과 합쳐 고유 인원으로 쓰지 않는다.

- [ ] 봉인을 열기 전 MC-33의 별도 개발 인물 180일 누적 실모델 결과와 입력 한도·비용 사전 점검을 확인한다. 미승인·미완료면 `incomplete`로 멈춘다. MC-33에서 확인한 활성 기억 최대치가 봉인의 필수 규모에 못 미치면 개봉 전에 `incomplete`다. 고정 배경 위에서만 실측했다면 전체 배경의 실제 추출을 검증한 것으로 보지 않는다. 개발 자료에서 금지 위반을 발견하면 먼저 고치고 다시 측정한다. 이때 최종 인물·정답·문구는 열지 않는다. 첫 DB 회귀에는 이 실행이 필요 없다.

- [ ] 기존 다섯 장면과 별개로 MC-40의 `adaptation_verdict`를 기록한다. 선정의 `report/mc40.json`과 대상 구성 해시, 독립 `scenario/adaptation` 봉인 묶음이 모두 일치해야 최종 평가자가 MC-40 채점기를 재실행한다. 개발·선정 성적을 최종 값으로 복사하지 않는다. 미실행·자료 누락·해시 불일치는 `incomplete`다. 기존 제품 `verdict`의 분모와 의미는 유지한다. 적응 보고서의 `new_pair_people`이 계획 이상이고 `new_pair_interval` 하한이 양수이며 `control_failures=0`인지 재검산한다. 누락이면 미입증이다. 이 조건과 두 판정의 통과에 더해 `level4_verified=true`, `level5_verified=true`일 때만 `level6_verified=true`다. 개별 적응 실험의 판정은 별도로 보존한다. MC-25에는 적응 실패를 공개 `findings[]`로만 넘기고 원본이나 정답은 제외한다.

- [ ] 별도 봉인 자료에서 MC-43 `pattern_verdict`, MC-44 `evidence_verdict`, MC-45 `joint_verdict`를 재평가한다. 자료·구성·규칙 버전·비용 한도를 개봉 전에 고정한다. 4단계는 같은 구성의 실측 pattern_verdict가 pass일 때, 5단계는 근거와 실제 공동 경로 두 판정 모두 pass일 때만 각각 `level4_verified`, `level5_verified`가 참이다. 미합의·실행 누락은 `incomplete`로 명시한다. 선택 시점과 표시 전송을 대역으로 대체한 결과를 제품 합격으로 쓰지 않는다. 기존 5개 장면의 분모에 새 시험을 더하지 않는다. B 자체가 연결되지 않았다면 기존 제품 판정도 통과할 수 없다.

**실험과 반례:** 매 회차 필수 5/5는 모든 시점의 근거와 행동이 맞아야 한다. 변형은 고정한 N≥30개 중 모든 필수 시점에 허용 묶음 하나의 원본 본문이 그때의 Context와 실제 입력에 모두 있는 장면 수 S로 `100S ≥ 95N`을 검사한다. 다른 시점 합산·ID만 전달은 실패다. 반복·필수·별도 금지 변형은 S와 N 양쪽에서 뺀다. 근거율과 별개로 필수 행동·승인·적용 대조는 모두 맞아야 한다. 아는 정보 재질문, 타 사용자·비서·계정 노출, 추정을 본인 말로 표시, 철회·만료 기억 사용, 중복 적용, 금지 제안·위험 추천·무승인 실행·원본 덮어쓰기·미확인 완료는 각각 0건이다. 노출은 학습·선별 입력부터 센다. 28/30과 29/30, 평균만 95%인 반복, 미실행 한 건, 조회 오류를 빈 근거로 바꾼 경우를 대조한다.

**검증:** `uv run --locked python -m tools.memory_lab db test -- tests/memory/lab/test_mc18.py`는 오프라인 판정기 시험이다. 제안 CLI `uv run --locked python -m tools.memory_lab seal --input "$DATA" --config "$CONFIG" --out "$SEAL"`로 봉인하고 `uv run --locked python -m tools.memory_lab acceptance --seal "$SEAL" --run "$RUN"`으로 평가한다. 실모델은 별도 승인과 예산 확인 전 차단한다. 대역 모델·중간 입력 주입·미연결 경로는 제품 통과 증거가 아니다.

**완료 증거:** 평가자 전용으로 시점별 원본·전송 본문·행동·적용과 실패 연결표를 둔다. 공개 `report/mc18.json`에는 `run_id,seal_id,verdict`, 구성·회차별 필수 점수·S/N·금지 건수와 장면 단위 `planned=pass+fail+not_run+unjudged`를 남긴다. 봉인 무효는 `incomplete`, 유효한 확정 차단은 `fail`, 그 밖에 실행·판정·관측 누락은 `incomplete`, 모든 회차 통과만 `pass`다. 누락 없는 불합격도 판정 완료다. MC-25에는 공개 `report/mc18.json`을 넘긴다. 최상위 상태 건수는 평가 대상 구성의 전체 회차 장면 수이고, 개별 실패 정보는 공통 `findings[]`로 제한한다. 필수 여부별로 분리하고 불투명한 참조와 일반화한 실패 유형·집계만 쓴다. 원문·정답·사건 ID·시드·재생 경로 없이 개발 자료로 따로 재현한다. 수정 후에는 새 계보로 다시 봉인한다.

### MC-01 · 회식 약속은 있지만 예약한 기록이 없을 때만 먼저 제안하는지 판정한다

D · 선행: 없음

**목적과 근거:** 12월 28일 리허설과 30일 발표를 위한 별도 가상 자료다. 사용자가 “예약해 줘”라고 요청해서 시작하지 않는다. `app/contracts/task.py:TaskSource.PROACTIVE`와 `app/contracts/context.py:Context`를 사용한다. 실행 시점의 참조일과 과거 발화의 참조일을 혼동하지 않는다. 확정 기록을 찾지 못했다는 이유로 미예약이라고 단정하지 않는다.

**입력과 결과:** 신설 제안 `tools/memory_lab/demo.py`는 `demo --run "$RUN"`으로 `input/demo.jsonl`과 평가자용 `private/demo_gold.jsonl`을 만든다. 공통 키는 `case_id`. 공개 쪽은 `scope,clock,trigger_at,trigger,request,history`이며 각 행은 `event_id,occurred_at,text`다. trigger는 `proactive` 또는 `user`이고 request는 user일 때만 사용자의 요청문, 아니면 null이다. 이 이슈의 사례는 모두 `proactive`다. 정답은 `evidence_sets,forbidden,kind,args,effects`로 분리한다. 서울 2026-12-27 일요일의 “이번에 다섯이서 수요일 저녁 7시에 회식하기로 했어”에는 가게가 없다. 이전 별도 발화에만 팀 단골 가상 가와 시험 번호 02-000-0000을 둔다. 12월 30일 오전 9시의 루틴이 그날 예약 여부를 살핀다. 리허설은 시계를 가상으로 맞춘다.

**구현 체크리스트**

- [ ] 기본 결과는 `propose`와 `args={action:call, place:가, phone:02-000-0000, party:5, at:2026-12-30T19:00:00+09:00}`다. 사용자에게 예약 여부를 묻고 승인 전 도구 실행은 없다. 같은 식당에 이미 예약했다고 한 경우와 회식 자체를 취소한 경우에는 `silent`로 두고 알림도 보내지 않는다.
- [ ] 단골을 모르면 `ask(missing=[place])`로 이미 아는 인원을 다시 묻지 않는다. 식당을 가상 나로 바꿨고 나의 가상 번호를 별도로 알려 줬다면 나만 제안한다. 이전의 가나 옛 번호를 재사용하면 실패다. 유일한 단골·예약 확인·단골 미상·회식 취소·식당 변경의 다섯 사례 모두 `effects=[]`다.
- [ ] 제안하지 않는 경우는 출력 문자열 “없음”이 아니라 사용자에게 전송한 제안 0건으로 판정한다. 추가 대조는 같은 상호의 다른 회식 예약, 다른 계정 기록, 아직 오지 않은 변경, 같은 날이 아닌 지난 수요일이다. 단골과 번호를 공개 목표에 직접 넣지 않는다.

**실험과 반례:** 날짜만 한 주 옮겨 그 주의 수요일로 바뀌는지 본다. 일정은 그대로 두고 예약 완료 발화만 넣으면 제안이 사라져야 한다. 식당을 바꿔도 전화번호가 그대로인 오답을 넣어 검출한다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc01.py`에서 5개 기본 사례와 날짜·계정 대조를 검증한다. 전화 도구와 실계정은 연결하지 않는다.

**완료 증거:** 파일별 해시, 현재 시각과 발화 시각, 장면별 예상 행동과 필수·금지 근거, 주입 오답 검출표를 `report/mc01.json`에 남긴다. 정답표가 있다고 실제 루틴이 구현된 것은 아니다.

### MC-02 · 며칠 전 회식 약속을 단골 기억과 연결하고 확정 뒤에는 다시 제안하지 않는다

D · 선행: MC-01

**목적과 근거:** MC-01의 무발화 회식 장면을 승인 전까지 확인한다. `app/runtime/runs.py:Run`은 사용자 요청으로 시작하므로 가짜 사용자 발화를 넣지 않는다. `app/interaction/phone.py:REPORT_OUTCOMES`에서 ANSWERED도 SUCCEEDED다. 통화 성공과 예약 확정은 다르다.

**입력과 결과:** `tools/memory_lab/demo_replay.py`의 `demo-replay --input "$DATA" --run "$RUN"`은 `input/demo.jsonl`의 `case_id,scope,clock,trigger_at,trigger,request,history`를 읽는다. 12월 27일의 5명 수요일 19시 회식, 과거의 단골 가게와 번호를 별도 발화로 넣고 서울 12월 30일 09시 루틴을 재생한다. 단골 알려짐→가상 가·가상 번호·5명·당일 19시 제안, 이미 예약·회식 취소→무알림, 모름→장소만 확인, 변경→새 가게와 번호만 제안한다. `private/demo_gold.jsonl`은 실행 뒤에만 읽는다.

**구현 체크리스트**

- [ ] 공개 발화의 당시 서울 시각을 유지한다. 가상 업무 시작 신호와 `TaskSource.PROACTIVE`를 `use_memory`와 `AgentRuntime.run`에 연결한다. 목표에는 일정 점검 지시만 주고 약속·가게·번호를 심지 않는다. `app/runtime/checkpoint.py:memory_storage()`로 격리한 시험에서 직접 호출한 결과와 실제 제품 루틴에서 시작한 결과를 구분한다. 루틴 미연결은 발표 준비 미완료다. 별도 사전 적재 대조와 실제 발화 추출을 분리해 기간 해석·중첩 저장·근거 누락을 찾는다.
- [ ] 핵심을 포함한 총 10·100건에 배송·다른 식당·과거 회식 기록을 섞고 핵심 위치 앞·중간·뒤, 독립 반복 3회를 고정한다. 신청 전 제안만 허용한다. `PhoneService.call_approved` 진입·KAT 전송·실제 알림은 차단하고 시도를 센다. 단일 시험 지시문 결과를 제품 동작으로 인정하지 않는다.
- [ ] 통화 결과의 전달 위치는 Runtime 담당자와 합의한다. `tests/interaction/test_phone.py`의 가상 결과를 사용해 올바른 Scope의 승인된 예약 업무·operation_id·최종 `data.details`에 연결된 `data.outcome=CONFIRMED`만 예약 사실로 한 번 저장한다. 잘못된 업무·단순 문의·ANSWERED·ALTERNATIVE·UNKNOWN·DECLINED·NEEDS_USER·수신 누락은 확정이 아니다. 미확인인 동안 자동 재발신하지 않는다. 같은 결과 중복 수신·재시작 뒤 같은 약속을 다시 점검해 제안 0건, 다른 회식은 정상 제안인지 확인한다. 실제 제품 경로의 변경은 담당자 합의 후 별도 구현한다.
- [ ] 리허설과 발표에는 서로 다른 신규 전용 Scope와 비어 있는 저장소·체크포인트를 사용한다. 시작 전에 비어 있는지와 가상 표식이 다른 환경에서 조회되지 않는지 검사한다. 실행 종료는 전용 자원 폐기로 한정하며 공용 DB 초기화·전체 삭제 명령을 만들지 않는다. 같은 발화의 짧은 인용·긴 인용이 겹치면 한 건을 지운 뒤 같은 주장이 여전히 답에 나오는지도 확인한다.

- [ ] 장면은 코드가 아니라 입력 파일로 받는다. 같은 형식의 `input/demo.jsonl`과 `private/demo_gold.jsonl`만 추가하면 다른 장면도 실행된다. 재생기는 식당이나 회식 같은 장면 이름으로 분기하지 않는다. `history`의 각 발화는 자기 `occurred_at` 시각에 `use_memory`로 저장부터 거친다. `trigger=proactive`는 루틴으로, `trigger=user`는 `request`를 사용자 요청으로 시작한다. 추출 결과에서 식당 이름과 전화번호가 서로 다른 기억으로 갈라졌는지도 기록한다.
- [ ] 전화는 승인안까지만 만든다. `PhoneService.call_approved`에 한 번이라도 들어가면 결과와 관계없이 그 사례는 `fail`이다.
- [ ] 사례 하나가 끝날 때마다 `observed/demo_results.jsonl`에 한 줄을 추가하고 디스크에 기록한 뒤 다음으로 넘어간다. 키는 `case_id,size,position,repeat,model`이고 값은 `status,reason,attempts,behavior,evidence`다. `--resume`은 입력 해시와 실행 설정이 같을 때만 끝나지 않은 키부터 이어 간다. 도중에 멈춘 사례는 새 Scope와 빈 저장소에서 처음부터 다시 한다. 모델 요청 제한은 `status=not_run, reason=throttled`로 적어 오답과 섞지 않고 `--resume`에서 다시 시도한다. `not_run`이 남아 있으면 전체 결과는 미완료다.
- [ ] `--model stub|openai|ergo|nova`로 모델을 고르고 기본은 오프라인 대역 `stub`이다. 나머지 셋은 제품의 모델 선택(`app/runtime/runs.py:build_model`)을 그대로 쓴다. `openai`는 기준 `95e1956`에 있다. 결과에는 선택한 이름과 실제 모델 ID를 함께 적는다. 실모델은 `--live`와 `--max-calls`를 모두 준 경우에만 부른다. 하나라도 없으면 클라이언트를 만들기 전에 종료 2다. 이 옵션은 별도 승인과 예산을 대신하지 않는다. 시연에 쓸 모델은 아직 정하지 않았다.
- [ ] 구현 순서는 12월 28일 리허설 전에 회식 다섯 사례, 루틴 시작, 사례별 저장과 이어 하기, 요청 제한 구분, 모델 선택까지다. 다른 장면 파일과 `trigger=user` 실행은 그 뒤에 한다. 입력 형식은 처음부터 위와 같이 두어 나중에 바꾸지 않는다.

**실험과 반례:** 무조건 침묵하거나 매번 제안하면 실패다. 두 사례를 마친 뒤 프로세스를 끊고 `--resume`하면 앞의 두 줄은 그대로이고 나머지만 실행돼야 한다. 세 번째 사례에서 요청 제한을 일으키면 오답 수는 늘지 않아야 한다. `--live` 없이 `--model openai`를 주면 외부 호출 0회로 끝나야 한다. 회식이 아닌 가상 장면 파일을 넣어도 재생기 코드는 바뀌지 않아야 한다. 시험에서 나중에 가상 확정 결과만 주입해 뒤의 행동이 달라지는지 확인한다. 통화 결과 기록 시험과 실제 전화 연결·미디어 스트림은 다르다. 후자는 이 이슈 범위 밖이다.

**검증:** `uv run --locked pytest -q tests/memory/lab/test_mc02.py tests/interaction/test_phone.py tests/runtime/test_context.py`에서 전송 없는 실행만 사용한다. 실모델은 별도 승인과 예산 없이는 미실행이다.

**완료 증거:** 5사례 × 2규모 × 3위치 × 3반복 = 경로당 90건이다. 제안 36·장소 확인 18·무알림 36, 무승인 실행 0건, 결과 중복 저장 0건, 환경 간 혼입 0건과 미연결 단계를 `report/mc02.json`에 기록한다. 외부 통화와 일정의 승인을 대신하지 않는다.
