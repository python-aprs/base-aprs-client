import asyncio
import datetime

import pytest
from aprs import APRSFrame
from sqlalchemy import select

from base_aprs_client.store import PacketRecord, PacketState, PacketStore, utcnow

STATUS = "N0CALL-1>APZ069,WIDE1-1:>hello world"
MESSAGE = "N0CALL-1>APZ069::N0CALL-2 :ping{1"


@pytest.fixture(params=["memory", "file"])
async def store(request, tmp_path):
    url = (
        "sqlite+aiosqlite:///:memory:"
        if request.param == "memory"
        else f"sqlite+aiosqlite:///{tmp_path / 'packets.db'}"
    )
    async with PacketStore(url) as s:
        yield s


async def test_record_received_and_sent(store):
    rx = await store.record_received(APRSFrame.from_str(STATUS))
    tx = await store.record_sent(MESSAGE)
    assert rx.id is not None and tx.id is not None
    assert rx.state is PacketState.RECEIVED
    assert tx.state is PacketState.SENT and tx.sent == tx.created

    history = await store.history()
    assert [r.id for r in history] == [tx.id, rx.id]
    assert [r.id for r in await store.history(state=PacketState.RECEIVED)] == [rx.id]
    assert str(history[1].frame) == STATUS


async def test_tnc2_round_trips_exactly(store):
    # trailing spaces and non-ASCII bytes in the info field are significant
    tnc2 = "N0CALL-1>APZ069::N0CALL-2 :trailing spaces   "
    record = await store.record_received(tnc2)
    fetched = await store.get(record.id)
    assert fetched is not None
    assert fetched.tnc2 == tnc2
    assert str(fetched.frame) == tnc2


async def test_datetimes_are_aware_utc(store):
    naive = datetime.datetime(2024, 1, 2, 3, 4, 5)
    pacific = datetime.datetime(
        2024, 1, 1, 19, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=-8))
    )
    a = await store.record_received(STATUS, when=naive)
    b = await store.record_received(STATUS, when=pacific)
    for record in (await store.get(a.id), await store.get(b.id)):
        assert record is not None
        assert record.created == naive.replace(tzinfo=datetime.UTC)
        assert record.created.tzinfo is datetime.UTC


async def test_schedule_due_and_scheduled(store):
    now = utcnow()
    later = await store.schedule(STATUS, delay=60)
    soon = await store.schedule(MESSAGE, delay=datetime.timedelta(seconds=30))
    past = await store.schedule(MESSAGE, at=now - datetime.timedelta(seconds=5))

    assert [r.id for r in await store.due(now)] == [past.id]
    assert [r.id for r in await store.scheduled(now)] == [soon.id, later.id]
    assert await store.next_due() == past.due

    in_45s = now + datetime.timedelta(seconds=45)
    assert [r.id for r in await store.due(in_45s)] == [past.id, soon.id]
    assert [r.id for r in await store.scheduled(in_45s)] == [later.id]


async def test_due_ties_are_fifo(store):
    at = utcnow() - datetime.timedelta(seconds=1)
    records = [await store.schedule(f"N0CALL>APZ069:>{i}", at=at) for i in range(5)]
    assert [r.id for r in await store.due()] == [r.id for r in records]


async def test_empty_queue(store):
    assert await store.next_due() is None
    assert await store.due() == []
    assert await store.scheduled() == []


async def test_transitions(store):
    a = await store.schedule(STATUS)
    b = await store.schedule(STATUS)
    c = await store.schedule(STATUS)

    assert await store.claim(a)
    assert a.state is PacketState.SENT and a.sent is not None
    assert not await store.claim(a), "a record is only sent once"

    assert await store.cancel(b.id)
    assert not await store.claim(b.id), "cancelled records are not sent"
    fetched_b = await store.get(b.id)
    assert fetched_b is not None and fetched_b.state is PacketState.CANCELLED

    assert await store.mark_error(c, "transport closed")
    fetched_c = await store.get(c.id)
    assert fetched_c is not None
    assert fetched_c.state is PacketState.ERROR
    assert fetched_c.error == "transport closed"

    assert await store.due() == []
    assert not await store.cancel(9999)


async def test_concurrent_claims_send_once(store):
    record = await store.schedule(STATUS)
    results = await asyncio.gather(*(store.claim(record.id) for _ in range(10)))
    assert results.count(True) == 1


async def test_history_filters(store):
    old = datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC)
    await store.record_received(STATUS, when=old)
    new = await store.record_received(STATUS)
    await store.record_sent(STATUS)
    since = await store.history(since=old + datetime.timedelta(days=1))
    assert len(since) == 2
    assert [r.id for r in await store.history(limit=1, state=PacketState.RECEIVED)] == [
        new.id
    ]


async def test_persists_across_reopen(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'p.db'}"
    async with PacketStore(url) as store:
        queued = await store.schedule(MESSAGE, delay=3600)
    async with PacketStore(url) as store:
        (record,) = await store.scheduled()
        assert record.id == queued.id
        assert record.due == queued.due
        assert record.tnc2 == MESSAGE


async def test_record_is_a_dataclass():
    record = PacketRecord(tnc2=STATUS, state=PacketState.RECEIVED)
    assert record.id is None and record.due is None
    assert record.created.tzinfo is datetime.UTC
    assert "PacketRecord(" in repr(record)


async def test_claim_then_transmit_fails(store):
    """claim, transmit, then mark_error records the failure (#7)."""
    record = await store.schedule(STATUS)
    assert await store.claim(record)
    assert await store.mark_error(record, "tx failed")
    fetched = await store.get(record.id)
    assert fetched is not None
    assert fetched.state is PacketState.ERROR
    assert fetched.error == "tx failed"
    assert not await store.mark_error(record, "again"), "only once"


async def test_mark_error_ignores_logged_frames(store):
    logged = await store.record_sent(STATUS)
    received = await store.record_received(STATUS)
    assert not await store.mark_error(logged, "nope")
    assert not await store.mark_error(received, "nope")
    assert (await store.get(logged.id)).state is PacketState.SENT


async def test_requeue_failed_record(store):
    record = await store.schedule(MESSAGE)
    assert not await store.requeue(record), "only ERROR records are requeued"
    await store.claim(record)
    await store.mark_error(record, "transport closed")
    assert await store.requeue(record, delay=-1)
    assert record.state is PacketState.QUEUED
    assert record.error is None and record.sent is None
    assert [r.id for r in await store.due()] == [record.id]
    later = utcnow() + datetime.timedelta(hours=1)
    assert await store.claim(record)
    assert await store.mark_error(record, "x")
    assert await store.requeue(record.id, at=later)
    fetched = await store.get(record.id)
    assert fetched is not None and fetched.due == later.replace(
        microsecond=later.microsecond
    )


async def test_record_received_many(store):
    when = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
    records = await store.record_received_many(
        [APRSFrame.from_str(STATUS), (MESSAGE, when)]
    )
    assert [r.state for r in records] == [PacketState.RECEIVED] * 2
    assert len({r.id for r in records}) == 2 and None not in {r.id for r in records}
    assert records[1].created == when
    assert [r.tnc2 for r in await store.history()] == [STATUS, MESSAGE]
    assert await store.record_received_many([]) == []


async def test_add_several_records_in_one_session(store):
    # needs the primary key declared NOT NULL (SQLAlchemy's insertmanyvalues)
    async with store.session() as session:
        session.add_all(
            [PacketRecord(tnc2=STATUS, state=PacketState.RECEIVED) for _ in range(3)]
        )
    assert len(await store.history()) == 3


NOT_UTF8_INFO = b">Temp 16.4\xb0C \xd6\xb1\xc6\xb5"


async def test_frames_that_are_not_utf8_are_kept_exactly(store):
    """Latin-1/CP437/GBK comments used to fail the whole batch at commit."""
    frame = APRSFrame.ui(
        destination="APRS", source="N0CALL", path=["qAR", "K1ABC"], info=NOT_UTF8_INFO
    )
    records = await store.record_received_many([frame, APRSFrame.from_str(STATUS)])
    assert len(records) == 2
    (second, first) = await store.history()  # newest first
    assert first.tnc2 == str(frame) and second.tnc2 == STATUS
    assert bytes(first.frame.info) == NOT_UTF8_INFO


async def test_text_that_is_not_utf8_is_kept_exactly(store):
    """The same, whichever ax253 made the text: surrogate escapes round trip."""
    tnc2 = "N0CALL>APRS,qAR,K1ABC:>Temp 16.4\udcb0C"
    (record,) = await store.record_received_many([tnc2])
    assert await store.log_received([tnc2, STATUS]) == 2
    assert record.tnc2 == tnc2
    assert [r.tnc2 for r in await store.history()] == [STATUS, tnc2, tnc2]
    async with store.session() as session:
        stored = await session.scalars(
            select(PacketRecord.id).where(PacketRecord.tnc2 == tnc2)
        )
        assert len(stored.all()) == 2


async def test_log_received(store):
    earlier = utcnow() - datetime.timedelta(minutes=5)
    heard = [(APRSFrame.from_str(STATUS), earlier), MESSAGE, STATUS]
    assert await store.log_received(heard) == 3
    assert await store.log_received([]) == 0
    logged = list(reversed(await store.history(PacketState.RECEIVED)))
    assert [r.tnc2 for r in logged] == [STATUS, MESSAGE, STATUS]
    assert logged[0].created == earlier
    assert [r.id for r in logged] == sorted(r.id for r in logged)


async def test_record_received_many_without_returning(store, monkeypatch):
    """MySQL and SQLite before 3.35 have no INSERT ... RETURNING."""
    monkeypatch.setattr(store.engine.dialect, "insert_returning", False)
    monkeypatch.setattr(store.engine.dialect, "use_insertmanyvalues", False)
    records = await store.record_received_many([STATUS, MESSAGE])
    assert [r.tnc2 for r in records] == [STATUS, MESSAGE]
    assert all(r.id is not None for r in records)
    assert await store.log_received([STATUS]) == 1
    assert len(await store.history()) == 3
