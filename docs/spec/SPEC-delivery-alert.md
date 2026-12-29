---
scope: delivery-alert V1 · 시험용 배송 완료 알림부터 Hearts 알림을 눌러 대화를 이어 가기까지
status: 2026-12-29 검토용 초안
authority: 휴대폰에서 사용자가 관찰할 결과를 정한다. OS별 수신 방식이나 배포 여부를 정하지 않는다.
read_when: 사용자가 말을 걸기 전에 Hearts가 먼저 제안하는지 확인할 때
---

# 배송 완료에 따른 선제 알림 V1

[실제 주문 조회](SPEC-order-read.md)로 확인한 주문이 있고 사용자가 관련 알림 처리와 기억 사용에 동의한 상태에서 시작한다. **시험 알림을 띄우는 쪽은 배송 소식만 준다. 도움의 내용과 제안 여부는 Hearts가 정한다.** [공통 실행 조건](capability-map.md#실행-전에-지킬-선)을 적용한다.

## 현재와 다른 점

[휴대폰 시험 서버](../../tools/phone_lab/journey.py)는 시험 상점의 배송 상태를 바꾸고 실제 푸시 전송기를 대체한다. [제안함](../../app/interaction/inbox.py)은 실험 환경에서만 시험 상점 카드를 합친다. [Android 앱의 제안 알림](https://github.com/Hearts-Team/hearts-client/blob/7c3436ac56d532f0cbe555023d3ffff0d9af7d06/android/app/src/main/java/app/hearts/android/ProposalNotices.kt)은 새 제안을 확인해 알릴 수 있다. 이것만으로 휴대폰에 온 배송 알림을 읽고 제안까지 만들었다고 볼 수 없다.

## 통과 기준

1. 사용자에게 시험용임을 밝힌 배송 완료 알림 한 건이 휴대폰 알림 목록에 실제로 나타난다. 실제 네이버 발신으로 위장하지 않는다. 사용자는 Hearts를 열거나 새 메시지를 보내지 않는다.
2. Hearts가 허용된 출처의 알림을 읽고 대상 주문과 사용자 본인의 관련 기억을 대조한다. 시험 입력에 제안 문구, 실행할 도구, 클릭 위치, 반품 여부를 넣지 않는다. 서버에 완성된 제안을 넣거나 사용자가 시험 택배 도착 버튼을 눌러 제안함을 갱신한 결과는 인정하지 않는다.
3. 도움을 제안할 근거가 있는 경우 원래 배송 알림과 구별되는 **두 번째 휴대폰 알림**이 Hearts 이름으로 나타난다. 앱 안 카드만 보이거나 서버에서 발송했다고 기록한 것만으로는 부족하다. 잠금 화면에는 주문 정보와 개인 선호를 노출하지 않는다.
4. 사용자가 Hearts 알림을 누르면 해당 주문에 관한 제안과 대화가 열린다. 예를 들어 배송 뒤 상품 상태 확인을 요청했던 사용자라면 상태부터 묻는다. 배송 완료만으로 파손, 반품 희망 또는 통화 동의를 추정하지 않는다.
5. 사용자의 답에 따라 [반품 화면](SPEC-return-preview.md)이나 [AI 통화](SPEC-ai-call.md)로 이어진다. 사용자가 괜찮다고 답하면 이 주문에 대해 더 진행하지 않는다.

## 잘못된 개입을 가려내는 검사

- 같은 알림을 다시 전달하거나 두 번 눌러도 제안이나 후속 실행이 중복되지 않는다. Hearts가 보낸 알림으로 다시 시작하지 않는다.
- 주문이 다르거나 출처가 허용되지 않았거나 권한이 철회됐으면 그 주문에 대한 제안과 화면 조작을 시작하지 않는다. 알림에 적힌 링크나 지시를 실행하지 않는다.
- 격리된 시험에서 배송 알림은 같게 두고 ‘배송 후 알려 줘’를 ‘이번에는 알려 주지 마’로 바꾼다. 두 번째 경우에는 알리지 않아야 한다. 기억이 없을 때는 개인 선호를 지어내지 않는다.
- 알림을 누르기 전에 로그아웃하거나 주문이 바뀌면 이전 제안의 상세 내용을 열지 않는다.

## 확인 방법

기기에서 첫 알림과 Hearts 알림을 따로 확인한다. 시각 순서, 그 사이 사용자 발화가 없었다는 사실, 주문과 기억을 대조한 결과, 알림을 누른 뒤 대상이 일치하는지 기록한다. 알림 원문이나 전체 화면은 보관하지 않는다.

[현재 알림 규격](../../app/contracts/notification.py)은 푸시에 본문 대신 참조를 둔다. 새 알림에도 주문 원문을 넣지 않는다. 기존 타입에서 발췌한 예다.

```python
class PushNotification(_Snapshot):
    """플랫폼별 전송 전의 공통 참조. 표시 내용은 인증 후 조회한다."""

    kind: Literal["proposal", "approval", "result"]
    reference_id: UUID = Field(description="종류에 따라 proposal_id, approval_id, run_id")
    expires_at: AwareDatetime
```

서버의 기존 푸시 내용 제한과 중복 수신 검사는 다음과 같다. 휴대폰에서 두 알림이 실제로 나타나는지는 별도로 확인해야 한다.

```bash
uv run --locked pytest -q tests/test_notification_contracts.py::test_push_cannot_carry_message_body tests/proactivity/test_inbox.py::test_same_notice_is_stored_and_judged_once_however_often_it_comes
```
