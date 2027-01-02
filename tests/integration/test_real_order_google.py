"""가상 Aside 세션만 사용한다. 브라우저, 실계정, Google API는 호출하지 않는다."""

import asyncio
import json
import shutil
import subprocess
from datetime import datetime

import pytest

from tools.real_order import google

_EMAIL = "owner@example.invalid"
_NOW = datetime.fromisoformat("2030-12-31T10:00:00+09:00")


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return _NOW.astimezone(tz)


# Run the production reader against synthetic REPL globals, including the page callback.
_ASIDE = r"""
const RealDate = Date;
globalThis.Date = class extends RealDate {
  static now() { return RealDate.parse('2030-12-31T10:00:00+09:00'); }
  constructor(...args) { super(...(args.length ? args : [Date.now()])); }
};
const owner = {accountId: 2, email: 'owner@example.invalid'};
const other = {accountId: 0, email: 'other@example.invalid'};
let reads = 0, printed = false;
const googleAccounts = {
  list: () => {
    if (test === 'switch' && reads) return [other];
    if (test === 'wrong') return [{...owner, email: other.email}, {...other, email: owner.email}];
    return [other, owner];
  },
  print: () => { printed = true; console.log('PRIVATE ACCOUNT ' + owner.email); },
};
const gmail = {
  search: (uid, query) => {
    reads++;
    if (!printed || uid !== 2 || !query.startsWith('in:inbox newer_than:7d {subject:')) process.exit(81);
    const mail = (ms, subject, isUnread) => ({
      timestamp: new Date(Date.now() - ms), subject, isUnread,
      get body() { process.exit(82); }, get snippet() { process.exit(83); },
    });
    if (test === 'broken mail') return {results: [{timestamp: 'changed'}], hasMore: false};
    if (test === 'empty') return {results: [], hasMore: false};
    if (test === 'stale') return {results: [mail(172800000, '배송 PRIVATE', true)], hasMore: false};
    return {results: [mail(3600000, '회의 PRIVATE', true), mail(60000, '예약 PRIVATE', false),
                      mail(8 * 86400000, '마감 PRIVATE', true)], hasMore: true};
  },
};
function group(key, heading, events) {
  return {getAttribute: () => String(key), innerText: heading,
          querySelectorAll: () => events.map(([id, text]) => ({getAttribute: () => id, innerText: text}))};
}
const groups = [
  group(31135, test === 'date drift' ? '30\nTue, Dec' : '31\ntUE.,dEC.', [
    ['past', '9am\nPRIVATE'], ['allday', 'All day\nPRIVATE'],
    ['meeting', test === 'time drift' ? 'unknown\nPRIVATE' : '12:05pm\n회의 PRIVATE'],
    ['meeting', '12:05pm\n회의 PRIVATE'],
  ]),
  group(31266, '2\nThu, Jan', [['future', '12am\nPRIVATE']]),
  group(31267, '3\nFri, Jan', [['later', '9am\nPRIVATE']]),
];
const location = {origin: 'https://calendar.google.com', pathname: '/calendar/u/2/r/agenda'};
const document = {
  querySelectorAll(selector) {
    if (selector.includes('[role=banner]')) {
      let label = `Google Account: PRIVATE  \n(${owner.email})계정 및 서비스 관리`;
      if (test === 'legacy') label = `Google Account: PRIVATE (${owner.email})`;
      if (test === 'spoof') label = 'Google Account: PRIVATE  \n(notowner@example.invalid)관리';
      if (test === 'suffix') label = `Google Account: PRIVATE  \n(${owner.email}.evil)관리`;
      if (test === 'forged') label = `Google Account: PRIVATE  \n(${other.email})관리 (${owner.email})`;
      if (test === 'extra') label += ` ${other.email}`;
      return [{getAttribute: () => label}];
    }
    if (test === 'no agenda') return [];
    if (test === 'empty' || test === 'stale') return groups.slice(-1);
    return groups;
  },
};
function openTab(url) {
  reads++;
  if (url !== location.origin + location.pathname) process.exit(84);
  return {evaluate: (fn, arg) => fn(arg)};
}
function snapshot() { return {event: 'PRIVATE ' + owner.email}; }
"""


def _read(monkeypatch, case):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Aside REPL 가상 실행에 Node.js가 필요합니다.")

    class Session:
        returncode = 0

        async def communicate(self, script):
            setup = f"const test = {json.dumps(case)};\n" + _ASIDE
            check = "if (test === 'wrong' && (reads || printed)) process.exit(85);"
            # Gmail과 캘린더가 공유하는 이벤트 루프에서 Node 종료를 동기로 기다리지 않는다.
            result = await asyncio.to_thread(
                subprocess.run,
                [node, "--input-type=module", "-"],
                input=setup.encode() + script + check.encode(),
                capture_output=True,
                check=True,
                env={"TZ": "Asia/Seoul"},
                # CI에서 Node 기동까지 포함한다. 멈춘 프로세스는 종료하고 실패한다.
                timeout=10,
            )
            assert b"PRIVATE" not in result.stdout.replace(b"PRIVATE ACCOUNT", b"")
            return result.stdout, None

    async def fake_aside(*args, **kwargs):
        assert _EMAIL not in " ".join(args)
        assert "HEARTS_REAL_GOOGLE_EMAIL" not in kwargs["env"]
        assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
        return Session()

    monkeypatch.setenv("HEARTS_REAL_GOOGLE_EMAIL", _EMAIL)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_aside)
    monkeypatch.setattr(google, "datetime", _Clock)
    return asyncio.run(google.GoogleSources(2, _EMAIL).read())


@pytest.mark.parametrize("case", ["localized", "legacy"])
def test_timed_highlights_deduplicate_chips_and_keep_partial_inbox_count(monkeypatch, capsys, case):
    facts = _read(monkeypatch, case)
    assert (facts.mail_count, facts.event_count) == (2, 3)
    assert "최소 2건" in facts.answer and "12/31 09:00" in facts.answer
    assert "12/31 12:05" in facts.answer and "회의" in facts.answer
    assert "같은 건인지" in facts.suggestion
    assert _EMAIL not in repr(facts) and "PRIVATE" not in repr(facts)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("case", ["wrong", "switch"])
def test_wrong_account_or_account_changed_during_read(monkeypatch, case):
    facts = _read(monkeypatch, case)
    assert facts.mail_count is facts.event_count is facts.suggestion is None
    assert "확인하지 못했어요" in facts.answer and "0건" not in facts.answer


@pytest.mark.parametrize(
    "case", ["spoof", "suffix", "forged", "extra", "date drift", "time drift", "no agenda"]
)
def test_untrusted_agenda_does_not_invalidate_gmail(monkeypatch, case):
    facts = _read(monkeypatch, case)
    assert facts.event_count is None and facts.mail_count == 2
    assert "캘린더는 확인하지 못했어요" in facts.answer
    assert "회의" in facts.suggestion and "일정이 다가와요" not in facts.suggestion


def test_changed_mail_api_does_not_invalidate_calendar(monkeypatch):
    facts = _read(monkeypatch, "broken mail")
    assert facts.mail_count is None and facts.event_count == 3
    assert "Gmail은 확인하지 못했어요" in facts.answer
    assert "12:05" in facts.suggestion


@pytest.mark.parametrize(("case", "count"), [("empty", 0), ("stale", 1)])
def test_valid_empty_window_and_old_unread_mail_do_not_prompt(monkeypatch, case, count):
    facts = _read(monkeypatch, case)
    assert (facts.mail_count, facts.event_count, facts.suggestion) == (count, 0, None)
    assert "확인하지 못했어요" not in facts.answer


def test_missing_cli_or_invalid_result_does_not_become_zero(monkeypatch):
    class BadSession:
        returncode = 0

        async def communicate(self, script):
            options = json.loads(script.split(b"\n", 1)[0].removeprefix(b"const request = ")[:-1])
            return (options["marker"] + '{"count":0,"example":null,"raw":"PRIVATE"}').encode(), None

    async def fake_aside(*args, **kwargs):
        if "Gmail" in " ".join(args):
            raise FileNotFoundError("PRIVATE")
        return BadSession()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_aside)
    facts = asyncio.run(google.GoogleSources(2, _EMAIL).read())
    assert facts.mail_count is facts.event_count is facts.suggestion is None
    assert "PRIVATE" not in repr(facts)


def test_stopping_reaps_both_pending_sessions(monkeypatch):
    async def stop():
        pending = []
        started = asyncio.Event()

        class Session:
            returncode = None

            async def communicate(self, script):
                pending.append(self)
                if len(pending) == 2:
                    started.set()
                await asyncio.Event().wait()

            def kill(self):
                self.returncode = -9

            async def wait(self):
                assert self.returncode == -9
                pending.remove(self)

        async def fake_aside(*args, **kwargs):
            return Session()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_aside)
        task = asyncio.create_task(google.GoogleSources(2, _EMAIL).read())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not pending

    asyncio.run(stop())
