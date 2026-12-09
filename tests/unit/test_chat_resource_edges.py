import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api import deps
from app.api.v1 import conversation as routes
from app.core.exceptions import BusinessException
from app.crud import conversation as crud
from app.models import Conversation, Message, User
from app.services import conversation_service, stream_service as stream, user_service
from app.utils.sse import SSE_DONE


@pytest.mark.asyncio
async def test_reconnect_to_finished_turn_reads_remaining_events_without_blocking(monkeypatch):
    monkeypatch.setattr(stream, "is_generating", AsyncMock(return_value=False))
    read = AsyncMock(side_effect=[[("stream", [("2-0", {"data": '{"type":"done"}'})])], []])
    monkeypatch.setattr(stream.stream_reader, "xread", read)
    events = [e async for e in stream.subscribe(7, "1-0")]
    assert json.loads(events[0].removeprefix("data: "))["id"] == "2-0"
    assert events[-1] == SSE_DONE
    assert [e async for e in stream.subscribe(7, "2-0")] == [SSE_DONE]
    assert all(call.kwargs["block"] is None for call in read.await_args_list)


@pytest.mark.asyncio
async def test_terminal_written_between_xread_timeout_and_status_lookup_is_replayed(monkeypatch):
    monkeypatch.setattr(stream, "is_generating", AsyncMock(side_effect=[True, False]))
    read = AsyncMock(side_effect=[[], [("stream", [("7-1", {"data": '{"type":"stopped"}'})])]])
    monkeypatch.setattr(stream.stream_reader, "xread", read)
    events = [e async for e in stream.subscribe(7, "2-0")]
    assert [call.kwargs["block"] for call in read.await_args_list] == [15000, None]
    assert events[0].startswith(": ping") and '"stopped"' in events[1] and events[-1] == SSE_DONE


@pytest.mark.asyncio
async def test_simultaneous_stops_and_http_disconnect_allow_terminal_cleanup(monkeypatch):
    cid = 36
    entered, finish = asyncio.Event(), asyncio.Event()
    async def generate():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            entered.set()
            await finish.wait()
        finally:
            stream._tasks.pop(cid, None)
            stream._stop_requested.discard(cid)

    monkeypatch.setattr(stream, "redis_client", SimpleNamespace(get=AsyncMock(return_value="turn")))
    task = asyncio.create_task(generate())
    stream._tasks[cid] = task
    first = asyncio.create_task(stream.request_stop(cid))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(stream.request_stop(cid))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not task.done()
        finish.set()
        assert await asyncio.wait_for(second, 1)
        assert not task.cancelled()
    finally:
        finish.set()
        await asyncio.gather(task, first, *([second] if second else []), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 101])
async def test_history_page_size_rejected_before_query(limit, monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[deps.get_current_user] = lambda: SimpleNamespace(id=7)
    app.dependency_overrides[deps.get_db] = lambda: None
    service = AsyncMock()
    monkeypatch.setattr(conversation_service, "get_history", service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/conversations/1/messages?limit={limit}")
    assert response.status_code == 422
    service.assert_not_called()


@pytest.mark.asyncio
async def test_paging_old_messages_preserves_unseen_replies_and_read_position():
    engine = create_engine("sqlite://")
    try:
        for model in (User, Conversation, Message):
            model.__table__.create(engine)
        with Session(engine, expire_on_commit=False) as session:
            db = SimpleNamespace(execute=AsyncMock(side_effect=session.execute),
                                 commit=AsyncMock(side_effect=session.commit))
            start = datetime(2026, 1, 1)
            conv = Conversation(id=1, user_id=7, last_read_at=start)
            session.add(conv)
            dates = [start + timedelta(seconds=i) for i in (1, 2, 3)]
            session.add_all(Message(conversation_id=1, role="assistant", content="回答", created_at=t)
                            for t in dates)
            session.commit()
            old, more = await conversation_service.get_history(db, 7, 1, before_id=3, limit=1)
            assert old[0].created_at == dates[1] and more
            assert conv.last_read_at == start and db.commit.await_count == 0
            await conversation_service.get_history(db, 7, 1, limit=1)
            # 模拟较早的请求较晚写入，已读位置仍停在最新展示的消息。
            await crud.mark_read(db, 1, dates[0])
            session.refresh(conv)
            assert conv.last_read_at == dates[-1]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sidebar_releases_sql_connection_before_waiting_for_redis(monkeypatch):
    db = SimpleNamespace(close=AsyncMock())
    row = SimpleNamespace(id=1, title="t", created_at=datetime.now(), updated_at=datetime.now(), last_read_at=None)
    monkeypatch.setattr(crud, "list_conversations", AsyncMock(return_value=[row]))
    monkeypatch.setattr(crud, "latest_message_times", AsyncMock(return_value={1: row.created_at}))

    async def flags(ids):
        db.close.assert_awaited_once()
        return [False]
    monkeypatch.setattr(stream, "generating_flags", flags)
    result = await routes.list_conversations(current_user=SimpleNamespace(id=7), db=db)
    assert result[0].unread


@pytest.mark.asyncio
@pytest.mark.parametrize("known_size", [None, 1000])
async def test_avatar_rejects_oversize_with_bounded_read(monkeypatch, known_size):
    from io import BytesIO
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    monkeypatch.setattr(user_service, "MAX_AVATAR_SIZE", 10)
    raw = BytesIO(b"x" * 1000)
    file = UploadFile(raw, size=known_size, headers=Headers({"content-type": "image/png"}))
    with pytest.raises(BusinessException) as error:
        await user_service.save_avatar(None, 1, file)
    assert error.value.code == 400
    assert raw.tell() == (11 if known_size is None else 0)


@pytest.mark.asyncio
async def test_retry_return_is_bound_to_the_original_conversation(monkeypatch):
    from app.schemas.chat import ChatRequest

    user = SimpleNamespace(id=7)
    conv = SimpleNamespace(id=12)
    get = AsyncMock(return_value="12:request123")
    monkeypatch.setattr(stream, "redis_client", SimpleNamespace(get=get))
    monkeypatch.setattr(crud, "get_conversation", AsyncMock(return_value=conv))
    req = ChatRequest(message="问题", client_turn_id="request123")
    for cid in (None, conv.id):
        assert await stream.start_generation(None, user, req.model_copy(update={"conversation_id": cid})) == (conv, "request123")
    with pytest.raises(BusinessException) as error:
        await stream.start_generation(None, user, req.model_copy(update={"conversation_id": 13}))
    assert error.value.code == 409


@pytest.mark.asyncio
async def test_stop_does_not_cancel_replacement_turn_during_lookup(monkeypatch):
    cid = 37
    release = asyncio.Event()
    old = asyncio.create_task(release.wait())
    new = asyncio.create_task(release.wait())

    async def lookup(key):
        stream._tasks[cid] = new
        return "new-turn"

    monkeypatch.setattr(stream, "redis_client", SimpleNamespace(get=lookup))
    stream._tasks[cid] = old
    try:
        assert not await stream.request_stop(cid)
        assert not new.cancelling() and cid not in stream._stop_requested
    finally:
        release.set()
        await asyncio.gather(old, new)
        stream._tasks.pop(cid, None)
