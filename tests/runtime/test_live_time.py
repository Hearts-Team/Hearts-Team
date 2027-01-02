"""Synthetic account quotas on isolated PostgreSQL connections."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.budget import KST
from app.interaction import account
from app.runtime.live_time import DAILY_SECONDS, MINIMUM_SECONDS, SharedLiveTime, live_time_prefix

from .run_helpers import new_scope

pytestmark = pytest.mark.runtime_db
NOW = datetime(2027, 1, 1, 12, tzinfo=KST)


async def rejected(clock, now, status):
    with pytest.raises(HTTPException) as error:
        await clock.reserve(now)
    assert error.value.status_code == status


def test_only_one_offer_wins_and_only_one_receipt_counts(reopen):
    async def scenario():
        owner = uuid4()
        async with reopen() as storage:
            offers = [SharedLiveTime(storage.store, owner, uuid4()) for _ in range(2)]
            results = await asyncio.gather(
                *(call.reserve(NOW) for call in offers), return_exceptions=True
            )
            winner = results.index(DAILY_SECONDS)
            assert isinstance(results[1 - winner], HTTPException)
            assert results[1 - winner].status_code == 409
            first = offers[winner]
            await first.finish(DAILY_SECONDS - MINIMUM_SECONDS)
            await first.finish(0)

        async with reopen() as storage:
            await rejected(SharedLiveTime(storage.store, owner, first.request_id), NOW, 409)
            last = SharedLiveTime(storage.store, owner, uuid4())
            assert await last.reserve(NOW) == MINIMUM_SECONDS
            await last.finish(MINIMUM_SECONDS)
            await rejected(SharedLiveTime(storage.store, owner, uuid4()), NOW, 429)

    asyncio.run(scenario())


def test_missing_receipt_blocks_until_korean_midnight_without_replaying_the_offer(reopen):
    async def scenario():
        owner, request = uuid4(), uuid4()
        midnight = datetime(2027, 1, 1, 15, tzinfo=UTC)
        async with reopen() as storage:
            call = SharedLiveTime(storage.store, owner, request)
            assert await call.reserve(midnight - timedelta(seconds=21)) == 21
            with pytest.raises(ValueError):
                await call.finish(-1)

        async with reopen() as storage:
            next_call = SharedLiveTime(storage.store, owner, uuid4())
            await rejected(next_call, midnight - timedelta(seconds=16), 409)
            await rejected(SharedLiveTime(storage.store, owner, request), midnight, 409)
            assert await next_call.reserve(midnight) == DAILY_SECONDS
            await rejected(
                SharedLiveTime(storage.store, uuid4(), request),
                midnight - timedelta(seconds=14),
                429,
            )

    asyncio.run(scenario())


def test_delete_and_expire_only_the_owners_receipts(reopen, monkeypatch):
    # This isolated database has runtime.store but no external connection tables.
    monkeypatch.setattr(account, "TABLES", ())

    async def scenario():
        owner, other = new_scope(), new_scope()
        request = uuid4()
        async with reopen() as storage:
            deleted = SharedLiveTime(storage.store, owner.user_id, request)
            kept = SharedLiveTime(storage.store, other.user_id, request)
            assert await deleted.reserve(NOW) == await kept.reserve(NOW) == DAILY_SECONDS
            async with storage.store.conn.connection() as conn, conn.transaction():
                await account.erase_scope(conn, owner)
            await deleted.finish(60)
            async with storage.store.conn.connection() as conn:
                rows = await conn.execute(
                    "SELECT prefix,value,expires_at-created_at AS ttl FROM store WHERE key=%s",
                    (str(request),),
                )
                assert await rows.fetchall() == [
                    {
                        "prefix": live_time_prefix(other.user_id),
                        "value": {"day": "2027-01-01", "seconds": None},
                        "ttl": timedelta(days=1),
                    }
                ]
                await conn.execute(
                    "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                    (live_time_prefix(other.user_id), str(request)),
                )
            await storage.store.sweep_ttl()
            async with storage.store.conn.connection() as conn:
                rows = await conn.execute("SELECT 1 FROM store WHERE key=%s", (str(request),))
                assert not await rows.fetchone()

    asyncio.run(scenario())
