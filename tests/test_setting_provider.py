"""가상 설정 제공자의 원본 대조와 전송 직전 경계를 검사한다."""

from asyncio import run
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Action, Scope, Verdict
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import ResourceReadError
from app.contracts.settings import SettingChoice, SettingOption, SettingSnapshot
from mocks.settings import FakeSettings

NOW = datetime(2030, 4, 8, tzinfo=UTC)
LIMIT = NOW + timedelta(minutes=5)
GATE = DispatchGate(send_before=LIMIT, stopped=lambda: False)
TARGET = "sample-report"


@pytest.fixture
def setting():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    original = SettingSnapshot(
        scope=scope,
        target_ref=TARGET,
        revision="r1",
        account_label="시험 계정",
        subject="주간 요약",
        field_label="수신 요일",
        current="mon",
        options=(
            SettingOption(key="mon", label="월요일"),
            SettingOption(key="wed", label="수요일"),
            SettingOption(key="fri", label="금요일"),
        ),
        valid_until=LIMIT,
    )
    choice = SettingChoice(target_ref=TARGET, option_id="fri", send_before=LIMIT)
    action = Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=scope,
        tool_name="change_setting",
        expected_revision=original.revision,
        arguments=choice.model_dump(mode="json"),
    )
    return FakeSettings(original, now=lambda: NOW), action


@pytest.mark.parametrize("invalid", ["label", "key", "current", "account", "extra"])
def test_ambiguous_or_incomplete_originals_cannot_create_a_preview(setting, invalid):
    fake, _ = setting
    raw = fake.snapshot.model_dump(mode="json")
    if invalid in ("label", "key"):
        first, second, _ = raw["options"]
        second[invalid] = first[invalid]
    elif invalid == "current":
        raw["current"] = "missing"
    elif invalid == "account":
        raw["scope"]["account_id"] = None
    else:
        raw["approved"] = True
    with pytest.raises(ValidationError):
        SettingSnapshot.model_validate(raw)


def test_read_and_write_require_the_original_owner_account_and_target(setting):
    fake, action = setting
    assert run(fake.inspect_target(action.scope, TARGET)) == fake.snapshot
    for key in ("user_id", "assistant_id", "account_id"):
        other = action.scope.model_copy(update={key: uuid4()})
        with pytest.raises(ResourceReadError, match="not_found"):
            run(fake.inspect_target(other, TARGET))
        changed = action.model_copy(update={"scope": other})
        result = run(fake.update_guarded(changed, expected_target_ref=TARGET, gate=GATE))
        assert result.dispatch == "not_sent"
    assert (
        run(fake.update_guarded(action, expected_target_ref="other", gate=GATE)).dispatch
        == "not_sent"
    )
    fake.can_write = False
    with pytest.raises(ResourceReadError, match="revoked"):
        run(fake.inspect_target(action.scope, TARGET))
    assert fake.update_calls == 0


@pytest.mark.parametrize("case", ["revoked", "expired", "stopped", "edited", "substituted"])
def test_recheck_immediately_after_wait(setting, case):
    fake, action = setting
    stopped = False

    async def change():
        nonlocal stopped
        if case == "revoked":
            fake.can_write = False
        elif case == "expired":
            fake.now = lambda: LIMIT
        elif case == "stopped":
            stopped = True
        elif case == "edited":
            fake.snapshot = fake.snapshot.model_copy(update={"revision": "r2"})
        else:
            action.arguments["option_id"] = "wed"

    fake.before_send = change
    gate = DispatchGate(send_before=LIMIT, stopped=lambda: stopped)
    assert (
        run(fake.update_guarded(action, expected_target_ref=TARGET, gate=gate)).dispatch
        == "not_sent"
    )
    assert fake.update_calls == 0 and fake.snapshot.current == "mon"


def test_option_and_gate_must_stay_within_the_saved_choice(setting):
    fake, action = setting
    for option in ("mon", "missing"):
        action.arguments["option_id"] = option
        result = run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
        assert result.dispatch == "not_sent"
    action.arguments.update(option_id="fri", send_before=(LIMIT - timedelta(seconds=1)).isoformat())
    assert (
        run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE)).dispatch
        == "not_sent"
    )
    assert fake.update_calls == 0


def test_a_racing_replay_cannot_turn_a_lost_reply_into_not_sent(setting):
    fake, action = setting
    fake.lose_response = True

    async def send_first():
        fake.before_send = None
        first = await fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE)
        assert first.dispatch == "sent" and first.result.outcome == "unknown"
        fake.can_write = False

    fake.before_send = send_first
    with pytest.raises(ActionConflict):
        run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    fake.can_write = True
    assert run(fake.verify(action)).verdict == Verdict.APPLIED
    assert fake.update_calls == 1


def test_only_the_original_action_and_its_written_version_can_confirm(setting):
    fake, action = setting
    before = fake.snapshot
    with pytest.raises(ResourceReadError, match="not_found"):
        run(fake.verify(action))
    run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    applied = fake.snapshot
    assert applied.current == "fri" and applied.revision != before.revision
    mutated = action.model_copy(deep=True)
    mutated.arguments["option_id"] = "wed"
    with pytest.raises(ActionConflict):
        run(fake.verify(mutated))
    assert fake.verify_calls == 0
    fake.offline = True
    assert run(fake.verify(action)).verdict == Verdict.UNKNOWN
    fake.offline = False
    fake.snapshot = before
    assert run(fake.verify(action)).verdict == Verdict.NOT_APPLIED
    fake.snapshot = applied.model_copy(update={"revision": "another-edit"})
    assert run(fake.verify(action)).verdict == Verdict.UNKNOWN
    fake.snapshot = applied
    assert run(fake.verify(action)).verdict == Verdict.APPLIED
    assert fake.update_calls == 1 and fake.verify_calls == 4
