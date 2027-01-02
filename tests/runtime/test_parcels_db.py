"""서버를 다시 시작해도 택배 조회 횟수와 결과가 PostgreSQL에 남고 기한이 지나면 지워진다."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.integration import parcels
from app.integration.connectors import sweettracker


@pytest.mark.runtime_db
def test_result_survives_restart_and_expires(reopen, monkeypatch):
    # 저장 키가 다른 시험과 겹치지 않게 한다.
    monkeypatch.setenv("SWEETTRACKER_API_KEY", f"fixture-{uuid4()}")
    number = "000011112222"
    delivered = sweettracker.Parcel(level=6, item="가상 책", estimate=None, scans=[])
    track = AsyncMock(return_value=delivered)
    monkeypatch.setattr(sweettracker, "track", track)

    async def find(storage):
        return await parcels.Parcels().find(storage.store, uuid4(), "04", number)

    async def rows(storage, key):
        async with storage.store.conn.connection() as conn:
            cursor = await conn.execute(
                "SELECT value::text AS value, expires_at - updated_at AS kept "
                "FROM runtime.store WHERE prefix='parcels_v1' AND key=%s",
                (key,),
            )
            return await cursor.fetchall()

    async def scenario():
        async with reopen() as storage:
            before = {i.key for i in await storage.store.asearch(parcels.NAMESPACE, limit=1000)}
            assert (await find(storage)).parcel == delivered
            after = {i.key for i in await storage.store.asearch(parcels.NAMESPACE, limit=1000)}
            (key,) = after - before
        async with reopen() as storage:
            assert (await find(storage)).parcel == delivered
            assert track.await_count == 1
            (row,) = await rows(storage, key)
            assert number not in key + row["value"]
            assert abs(row["kept"] - timedelta(days=30)) < timedelta(minutes=1)
            async with storage.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE runtime.store SET expires_at=now() WHERE prefix='parcels_v1' AND key=%s",
                    (key,),
                )
            await storage.store.sweep_ttl()
            assert not await rows(storage, key)

    asyncio.run(scenario())
