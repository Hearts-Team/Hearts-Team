"""첨부 원본과 기록의 저장, 소유자 구분, 기한, 실패한 삭제의 재시도."""

import asyncio
import logging
import os
import re
import time
import traceback
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from langgraph.store.base import PutOp
from langgraph.store.memory import InMemoryStore
from PIL import Image

from app.contracts import Scope
from app.contracts.files import RETENTION_DAYS, UNSENT_MINUTES, FileKind, FileProblem
from app.integration import files
from app.integration.files import BlobError, LocalBlobs, S3Blobs, files_for, open_blobs

TEXT = "text/plain"


class Blobs:
    """원본 저장소 대역. 고른 동작을 실패시키거나 멈춘다."""

    def __init__(self):
        self.data = {}
        self.fail = set()
        self.log = []
        self.pause = None
        self.reached = asyncio.Event()

    async def _step(self, action):
        self.log.append(action)
        if self.pause == action:
            self.reached.set()
            await asyncio.sleep(0.02)
        if action in self.fail:
            raise BlobError("가상 장애")

    async def put(self, name, data):
        self.data[name] = data  # 저장은 됐지만 응답을 잃은 경우까지 다룬다.
        await self._step("put")

    async def get(self, name):
        await self._step("get")
        return self.data.get(name)

    async def delete(self, name):
        await self._step("delete")
        self.data.pop(name, None)


class Store(InMemoryStore):
    """lose에 적은 순서대로 기록을 저장하는 요청이나 그 응답을 잃는다."""

    lose = ()

    async def abatch(self, ops):
        ops, lost = list(ops), None
        if self.lose and any(isinstance(op, PutOp) and op.value is not None for op in ops):
            lost, *self.lose = self.lose
        if lost == "request":
            raise OSError("fictional-host refused")
        results = await super().abatch(ops)
        if lost == "reply":
            raise OSError("fictional-host closed")
        return results


def scope(**changes):
    return Scope(**{"user_id": uuid4(), "assistant_id": uuid4(), **changes})


def storage(blobs=None):
    return SimpleNamespace(store=InMemoryStore(), blobs=blobs or Blobs())


def rows(saved):
    return saved.store.search((files.NAMESPACE,), limit=100)


async def refused(code, call):
    with pytest.raises(FileProblem) as caught:
        await call
    assert caught.value.code == code


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=datetime(2026, 12, 30, 9, tzinfo=UTC))
    monkeypatch.setattr(files, "_now", lambda: now.value)
    return now


def test_upload_send_find_and_read(clock, tmp_path):
    async def scenario():
        saved = storage(LocalBlobs(tmp_path / "files"))
        mine = files_for(saved, scope())
        note, photo = uuid4(), uuid4()
        first = await mine.add(note, "메모.txt", TEXT, "가상 메모".encode())
        assert first.expires_at == clock.value + timedelta(minutes=UNSENT_MINUTES)
        assert not first.sent and await mine.recent() == []
        assert re.fullmatch(r"[0-9a-f]{32}", first.blob)
        assert [path.name for path in (tmp_path / "files").iterdir()] == [first.blob]

        clock.value += timedelta(minutes=1)
        image = BytesIO()
        Image.new("RGB", (10, 10)).save(image, "PNG")
        await mine.add(photo, "사진.png", "image/png", image.getvalue())
        sent = await mine.send([photo, note], "가" * 600 + "\0")
        until = clock.value + timedelta(days=RETENTION_DAYS)
        assert [file.file_id for file in sent] == [photo, note]
        assert all(file.sent and file.expires_at == until for file in sent)
        assert sent[0].said == "가" * 500
        # 이미 보낸 파일을 다시 붙여도 처음의 기한과 글을 지킨다.
        clock.value += timedelta(days=1)
        assert await mine.send([note], "다른 글") == [sent[1]]

        await mine.describe(note, "나" * 300)
        assert [file.file_id for file in await mine.recent()] == [photo, note]
        content = await mine.open(note)
        assert (content.text, content.data, content.truncated) == ("가상 메모", None, False)
        assert content.file.summary == "나" * 200
        content = await mine.open(photo)
        assert content.file.kind is FileKind.IMAGE and content.text is None
        assert Image.open(BytesIO(content.data)).size == (10, 10)
        assert await mine.delete(photo) and not await mine.delete(photo)
        await refused("missing", mine.open(photo))
        assert len(list((tmp_path / "files").iterdir())) == 1

    asyncio.run(scenario())


def test_replacement_does_not_inherit_an_old_read_or_description(monkeypatch):
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        old = await mine.add(file_id, "old.txt", TEXT, b"old")
        read = saved.blobs.get

        async def replace_after_read(name):
            data = await read(name)
            await mine.delete(file_id)
            await mine.add(file_id, "new.txt", TEXT, b"new")
            return data

        monkeypatch.setattr(saved.blobs, "get", replace_after_read)
        await refused("missing", mine.open(file_id))
        await mine.describe(file_id, "옛 설명", revision=old.revision)
        new = await mine.get(file_id)
        assert new.revision != old.revision and not new.summary
        await mine.describe(file_id, "새 설명", revision=new.revision)
        assert (await mine.get(file_id)).summary == "새 설명"

    asyncio.run(scenario())


def test_same_upload_is_answered_once_and_other_content_conflicts():
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        # 응답을 놓친 앱이 같은 요청을 겹쳐 보내도 원본은 하나다.
        first, again = await asyncio.gather(
            mine.add(file_id, "a.txt", TEXT, b"same"), mine.add(file_id, "b.txt", TEXT, b"same")
        )
        assert first == again and len(saved.blobs.data) == 1
        await refused("conflict", mine.add(file_id, "a.txt", TEXT, b"other"))
        assert await mine.get(file_id) == first

        # 기록만 남고 원본이 없으면 저장됐다고 답하지 않는다.
        saved.blobs.data.clear()
        new = await mine.add(file_id, "a.txt", TEXT, b"same")
        assert new.blob != first.blob and list(saved.blobs.data) == [new.blob]

    asyncio.run(scenario())


def test_every_part_of_the_scope_separates_owners():
    async def scenario():
        saved = storage()
        owner = scope(account_id=uuid4())
        mine, file_id = files_for(saved, owner), uuid4()
        await mine.add(file_id, "a.txt", TEXT, b"mine")
        await mine.send([file_id], "")
        for change in (
            {"user_id": uuid4()},
            {"assistant_id": uuid4()},
            {"account_id": uuid4()},
            {"account_id": None},
        ):
            other = files_for(saved, owner.model_copy(update=change))
            for call in (other.get(file_id), other.open(file_id), other.send([file_id], "")):
                await refused("missing", call)
            await other.describe(file_id, "남의 설명")
            assert not await other.delete(file_id) and await other.recent() == []
            # 같은 번호를 쓴 다른 사람의 파일이 충돌로 드러나지 않는다.
            await other.add(file_id, "a.txt", TEXT, b"theirs")
        assert (await mine.open(file_id)).text == "mine"
        assert (await mine.get(file_id)).summary == ""

    asyncio.run(scenario())


def test_send_changes_nothing_when_one_file_is_missing():
    async def scenario():
        mine, file_id = files_for(storage(), scope()), uuid4()
        before = await mine.add(file_id, "a.txt", TEXT, b"a")
        await refused("missing", mine.send([file_id, uuid4()], "글"))
        assert await mine.get(file_id) == before

    asyncio.run(scenario())


def test_quota_holds_for_simultaneous_uploads(monkeypatch):
    async def attempt(call):
        try:
            return await call
        except FileProblem as problem:
            return problem.code

    async def scenario():
        monkeypatch.setattr(files, "MAX_STORED_FILES", 2)
        saved = storage()
        mine = files_for(saved, scope())
        results = await asyncio.gather(
            *(attempt(mine.add(uuid4(), "a.txt", TEXT, bytes([65 + n]))) for n in range(5))
        )
        assert results.count("full") == 3 and len(saved.blobs.data) == 2
        assert await attempt(files_for(saved, scope()).add(uuid4(), "a.txt", TEXT, b"a")) != "full"
        kept = next(file for file in results if file != "full")
        assert await mine.delete(kept.file_id)
        monkeypatch.setattr(files, "MAX_STORED_BYTES", 10)
        assert await attempt(mine.add(uuid4(), "a.txt", TEXT, b"0123456789")) == "full"
        assert await attempt(mine.add(uuid4(), "a.txt", TEXT, b"012345678")) != "full"

    asyncio.run(scenario())


def test_expired_files_are_missing_before_and_after_the_sweep(clock):
    async def scenario():
        saved = storage()
        mine, unsent, sent = files_for(saved, scope()), uuid4(), uuid4()
        old = await mine.add(unsent, "a.txt", TEXT, b"a")
        await mine.add(sent, "b.txt", TEXT, b"b")
        await mine.send([sent], "")
        clock.value += timedelta(minutes=UNSENT_MINUTES)
        for call in (mine.get(unsent), mine.open(unsent), mine.send([unsent], "")):
            await refused("missing", call)
        await mine.describe(unsent, "설명")
        assert not await mine.delete(unsent)
        assert old.blob in saved.blobs.data

        # 정리 전에 같은 번호로 다시 올리면 이전 원본부터 지운다. 내용이 달라도 충돌이 아니다.
        new = await mine.add(unsent, "a.txt", TEXT, b"new")
        assert old.blob not in saved.blobs.data and new.blob in saved.blobs.data
        assert await files.sweep_memory(saved.store, saved.blobs) == 0
        clock.value += timedelta(minutes=UNSENT_MINUTES)
        assert await files.sweep_memory(saved.store, saved.blobs) == 1
        assert [file.file_id for file in await mine.recent()] == [sent]
        clock.value += timedelta(days=RETENTION_DAYS)
        assert await mine.recent() == []
        assert await files.sweep_memory(saved.store, saved.blobs) == 1
        assert not saved.blobs.data and not rows(saved)

    asyncio.run(scenario())


def test_failed_deletion_keeps_the_record_for_a_retry(clock):
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        file = await mine.add(file_id, "a.txt", TEXT, b"a")
        saved.blobs.fail = {"delete"}
        await refused("unavailable", mine.delete(file_id))
        assert await mine.get(file_id) == file
        clock.value += timedelta(minutes=UNSENT_MINUTES)
        with pytest.raises(BlobError):
            await files.sweep_memory(saved.store, saved.blobs)
        assert rows(saved) and saved.blobs.data
        saved.blobs.fail = set()
        assert await files.sweep_memory(saved.store, saved.blobs) == 1
        assert not rows(saved) and not saved.blobs.data

    asyncio.run(scenario())


def test_failed_upload_leaves_neither_original_nor_record(clock):
    async def scenario():
        saved = SimpleNamespace(store=Store(), blobs=Blobs())
        mine, file_id = files_for(saved, scope()), uuid4()
        saved.blobs.fail = {"put"}
        await refused("unavailable", mine.add(file_id, "a.txt", TEXT, b"a"))
        assert not saved.blobs.data and not rows(saved)

        saved.blobs.fail = set()

        # 기록이 저장된 뒤 응답만 잃었어도 원본과 기록을 함께 지운다.
        for lost in (["request"], ["reply"], [None, "request"], [None, "reply"]):
            saved.store.lose = lost
            await refused("unavailable", mine.add(file_id, "a.txt", TEXT, b"a"))
            assert not saved.blobs.data and not rows(saved) and not saved.store.lose

        # 원본도 바로 지우지 못하면 만료된 기록으로 남아 다음 정리에서 지운다.
        saved.blobs.fail = {"put", "delete"}
        await refused("unavailable", mine.add(file_id, "a.txt", TEXT, b"a"))
        assert saved.blobs.data and rows(saved)
        await refused("missing", mine.get(file_id))
        saved.blobs.fail = set()
        assert await files.sweep_memory(saved.store, saved.blobs) == 1
        assert not saved.blobs.data and not rows(saved)

    asyncio.run(scenario())


def test_killed_upload_is_found_by_the_next_sweep_but_a_running_one_is_kept(clock):
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        saved.blobs.pause = "put"
        uploading = asyncio.create_task(mine.add(file_id, "a.txt", TEXT, b"a"))
        await saved.blobs.reached.wait()
        # 원본만 저장된 순간에 꺼진 서버와 같은 상태다. 사용자에게는 보이지 않고 원본을 가리킨다.
        (row,) = rows(saved)
        await refused("missing", mine.get(file_id))
        assert [row.value["blob"]] == list(saved.blobs.data)
        restarted = storage(Blobs())
        restarted.blobs.data = dict(saved.blobs.data)
        restarted.store.put(row.namespace, row.key, row.value)

        # 올리는 중인 서버의 정리는 업로드가 끝나기를 기다린 뒤 남긴다.
        assert await files.sweep_memory(saved.store, saved.blobs) == 0
        assert (await uploading).blob in saved.blobs.data and "delete" not in saved.blobs.log
        assert (await mine.open(file_id)).text == "a"

        assert await files.sweep_memory(restarted.store, restarted.blobs) == 1
        assert not restarted.blobs.data and not rows(restarted)

    asyncio.run(scenario())


def test_deleted_file_is_not_revived_by_other_requests():
    async def scenario():
        saved = storage()
        mine = files_for(saved, scope())
        for action in ("describe", "send", "add"):
            file_id = uuid4()
            await mine.add(file_id, "a.txt", TEXT, b"a")
            saved.blobs.reached.clear()
            saved.blobs.pause = "delete"
            deleting = asyncio.create_task(mine.delete(file_id))
            await saved.blobs.reached.wait()
            # 원본을 지우는 동안 들어온 변경은 삭제가 끝난 뒤의 상태를 본다.
            if action == "describe":
                await mine.describe(file_id, "늦은 설명")
            elif action == "send":
                await refused("missing", mine.send([file_id], "늦은 글"))
            else:
                saved.blobs.pause = "put"
                uploading = asyncio.create_task(mine.add(file_id, "a.txt", TEXT, b"a"))
                saved.blobs.reached.clear()
                await saved.blobs.reached.wait()
                # 업로드가 끝나기 전에 취소해도 저장된 파일이 남지 않는다.
                assert await mine.delete(file_id)
                await uploading
            assert await deleting
            await refused("missing", mine.get(file_id))
            assert not saved.blobs.data and not rows(saved)

    asyncio.run(scenario())


def test_closed_connection_does_not_leave_half_a_file():
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        saved.blobs.pause = "put"
        request = asyncio.create_task(mine.add(file_id, "a.txt", TEXT, b"a"))
        await saved.blobs.reached.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        while files._changes:
            await asyncio.sleep(0.01)
        assert (await mine.get(file_id)).blob in saved.blobs.data

    asyncio.run(scenario())


def test_file_deleted_while_it_is_read_is_not_returned():
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        await mine.add(file_id, "a.txt", TEXT, b"a")
        saved.blobs.pause = "get"
        reading = asyncio.create_task(mine.open(file_id))
        await saved.blobs.reached.wait()
        saved.blobs.pause = None
        assert await mine.delete(file_id)
        await refused("missing", reading)

    asyncio.run(scenario())


def test_lost_original_and_unreachable_storage():
    async def scenario():
        saved = storage()
        mine, file_id = files_for(saved, scope()), uuid4()
        await mine.add(file_id, "a.txt", TEXT, b"a")
        saved.blobs.fail = {"get"}
        await refused("unavailable", mine.open(file_id))
        saved.blobs.fail = set()
        saved.blobs.data.clear()
        await refused("missing", mine.open(file_id))
        assert files_for(SimpleNamespace(store=saved.store, blobs=None), scope()) is None

    asyncio.run(scenario())


def test_stuck_file_does_not_block_the_request_forever(monkeypatch):
    async def scenario():
        monkeypatch.setattr(files, "WORK_SECONDS", 0.01)
        monkeypatch.setattr(files, "prepare", lambda *_: time.sleep(0.1))
        mine = files_for(storage(), scope())
        await refused("unavailable", mine.add(uuid4(), "a.txt", TEXT, b"a"))

    asyncio.run(scenario())


def test_originals_disappear_with_the_memory_store(tmp_path, monkeypatch, caplog):
    async def scenario():
        blobs = LocalBlobs(tmp_path)
        saved = storage(blobs)
        async with files.memory_files(saved.store, blobs):
            await files_for(saved, scope()).add(uuid4(), "a.txt", TEXT, b"a")
            assert list(tmp_path.iterdir())
        assert not list(tmp_path.iterdir()) and not rows(saved)

        # 한 번 실패한 정리는 다음 주기에 이어진다. 로그에 원본의 이름을 남기지 않는다.
        monkeypatch.setattr(files, "SWEEP_SECONDS", 0.005)
        monkeypatch.setattr(files, "UNSENT_MINUTES", 0)
        broken = storage()
        broken.blobs.fail = {"delete"}
        async with files.memory_files(broken.store, broken.blobs):
            file = await files_for(broken, scope()).add(uuid4(), "a.txt", TEXT, b"a")
            while not caplog.records:
                await asyncio.sleep(0.005)
            broken.blobs.fail = set()
            while broken.blobs.data:
                await asyncio.sleep(0.005)
        assert file.blob not in caplog.text and str(file.file_id) not in caplog.text

    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(scenario(), 5))


def test_blob_store_is_chosen_from_the_environment(monkeypatch, tmp_path):
    def choose(bucket="", folder="", durable=True):
        monkeypatch.setenv("HEARTS_FILES_BUCKET", bucket)
        monkeypatch.setenv("HEARTS_FILES_DIR", folder)
        return open_blobs(durable=durable)

    assert choose() is None
    local = choose(folder=str(tmp_path / "new" / "files"), durable=False)
    assert isinstance(local, LocalBlobs) and local.folder.is_dir()
    for options in (
        {"bucket": "fictional-files", "folder": str(tmp_path)},
        {"folder": "relative/files"},
        {"bucket": "s3://fictional-files"},
        {"bucket": "fictional-files", "durable": False},
    ):
        with pytest.raises(RuntimeError):
            choose(**options)
    # 값이 없으면 클라이언트를 만들 때 인스턴스 역할을 조회하느라 기다린다.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fictional")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fictional")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    remote = choose(bucket="fictional-files")
    assert isinstance(remote, S3Blobs) and remote.client.meta.region_name == "us-west-2"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fictional")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fictional")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    blobs = S3Blobs("fictional-files", "ap-northeast-2")
    with Stubber(blobs.client) as stub:
        yield blobs, stub
        stub.assert_no_pending_responses()


def test_s3_requests_are_encrypted_and_errors_hide_the_name(s3):
    blobs, stub = s3
    name = "0" * 32
    target = {"Bucket": "fictional-files", "Key": name}
    stub.add_response(
        "put_object", {}, {**target, "Body": b"data", "ServerSideEncryption": "AES256"}
    )
    stub.add_response("get_object", {"Body": StreamingBody(BytesIO(b"data"), 4)}, target)
    stub.add_client_error("get_object", "NoSuchKey", expected_params=target)
    stub.add_response("delete_object", {}, target)
    for operation in ("put_object", "get_object", "delete_object"):
        stub.add_client_error(operation, "AccessDenied", f"denied {name}")

    async def scenario():
        await blobs.put(name, b"data")
        assert await blobs.get(name) == b"data"
        assert await blobs.get(name) is None
        await blobs.delete(name)
        for call in (blobs.put(name, b""), blobs.get(name), blobs.delete(name)):
            with pytest.raises(BlobError) as caught:
                await call
            assert name not in "".join(traceback.format_exception(caught.value))

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="POSIX 파일 권한")
def test_local_store_creates_private_files_and_preserves_existing_folder(tmp_path):
    folder = tmp_path / "files"
    assert LocalBlobs(folder).folder.stat().st_mode & 0o077 == 0
    folder.chmod(0o750)
    blobs = LocalBlobs(folder)
    name = "a" * 32

    async def scenario():
        await blobs.put(name, b"first")
        assert (folder / name).stat().st_mode & 0o077 == 0
        assert folder.stat().st_mode & 0o777 == 0o750
        await blobs.put(name, b"next")
        assert await blobs.get(name) == b"next"
        await blobs.delete(name)
        assert await blobs.get(name) is None

    asyncio.run(scenario())


def test_local_store_refuses_names_outside_its_folder(tmp_path):
    async def scenario():
        blobs = LocalBlobs(tmp_path / "files")
        for name in ("../secret", "note.txt", ""):
            with pytest.raises(BlobError):
                await blobs.put(name, b"data")
        await blobs.delete("0" * 32)
        assert await blobs.get("0" * 32) is None
        assert [path.name for path in tmp_path.iterdir()] == ["files"]

    asyncio.run(scenario())
