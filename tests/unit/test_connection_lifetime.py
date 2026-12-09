"""用真实的单连接 SQLAlchemy 池验证长任务不会阻塞其他查询。"""
import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from app.services import stream_service as stream


def load_chat_route():
    spec = importlib.util.spec_from_file_location(
        'chat_lifetime_fixture', Path(__file__).resolve().parents[2] / 'app/api/v1/chat.py',
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_100_waiting_generations_leave_the_only_connection_available():
    async def run():
        engine = create_engine('sqlite://', poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=.02)
        started = 0
        all_started = asyncio.Event()
        release = asyncio.Event()
        events = []
        @asynccontextmanager
        async def session():
            connection = None
            async def get(model, cid):
                nonlocal connection
                connection = engine.connect()
                connection.exec_driver_sql('SELECT 1')
                return SimpleNamespace(id=cid, summary='')
            try:
                yield SimpleNamespace(get=get)
            finally:
                if connection is not None:
                    connection.close()
        async def graph(*args, **kwargs):
            nonlocal started
            started += 1
            if started == 100:
                all_started.set()
            await release.wait()
            yield 'updates', {'chat_agent': {'messages': [SimpleNamespace(type='ai', content='完成')]}}
        async def emit(cid, event):
            events.append(event)
        tasks = []
        try:
            with patch.object(stream, 'AsyncSessionLocal', session), \
                 patch.object(stream, 'chat_graph', SimpleNamespace(astream=graph)), \
                 patch.object(stream, '_emit', emit), \
                 patch.object(stream, 'redis_client', SimpleNamespace(delete=AsyncMock(), eval=AsyncMock(), expire=AsyncMock())), \
                 patch.object(stream.conv_crud, 'add_message', AsyncMock()) as persist, \
                 patch.object(stream.context_service, 'append_turn', AsyncMock(return_value=[])):
                try:
                    tasks = [asyncio.create_task(stream.run_generation(cid, 1, '你好', str(cid))) for cid in range(100)]
                    await asyncio.wait_for(all_started.wait(), 2)
                    assert engine.pool.checkedout() == 0
                    # 模拟认证的 SQL 查询：所有模型仍阻塞，此处必须能拿到连接。
                    with engine.connect() as conn:
                        assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
                    release.set()
                    await asyncio.gather(*tasks)
                    assert persist.await_count == 100
                    assert sum(e['type'] == 'done' for e in events) == 100
                    assert not any(e['type'] == 'error' for e in events)
                    assert engine.pool.checkedout() == 0
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            engine.dispose()
    asyncio.run(run())


def test_sse_returns_connection_before_subscription_begins():
    async def run():
        route = load_chat_route()
        engine = create_engine('sqlite://', poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=.02)
        connection = engine.connect()
        db = SimpleNamespace(close=AsyncMock(side_effect=connection.close))
        async def subscription(*args):
            assert engine.pool.checkedout() == 0
            with engine.connect() as other:
                assert other.exec_driver_sql('SELECT 1').scalar_one() == 1
            yield 'data: [DONE]\n\n'
        try:
            with patch.object(route.conv_crud, 'get_conversation', AsyncMock(return_value=SimpleNamespace(id=1))), \
                 patch.object(route.stream_service, 'subscribe', subscription):
                response = await route.chat_stream(1, '0', SimpleNamespace(id=1), db)
                assert [part async for part in response.body_iterator] == ['data: [DONE]\n\n']
                db.close.assert_awaited_once()
        finally:
            connection.close()
            engine.dispose()
    asyncio.run(run())


def test_conversation_page_and_poll_status_are_scoped_to_owner():
    from datetime import datetime
    from sqlalchemy.orm import Session
    from app.crud.conversation import list_conversations
    from app.models.conversation import Conversation
    from app.models.user import User

    async def check():
        engine = create_engine("sqlite://")
        User.__table__.create(engine)
        Conversation.__table__.create(engine)
        with Session(engine) as session:
            timestamp = datetime(2026, 1, 1)
            session.add_all([Conversation(id=i, user_id=owner, updated_at=timestamp)
                             for i, owner in [(1, 7), (2, 7), (3, 8)]])
            session.commit()
            db = SimpleNamespace(scalars=AsyncMock(side_effect=session.scalars))
            first = await list_conversations(db, 7, limit=1)
            assert [c.id for c in first] == [2]
            following = await list_conversations(db, 7, limit=1, before_updated_at=timestamp, before_id=2)
            assert [c.id for c in following] == [1]
            assert [c.id for c in await list_conversations(db, 7, ids=[2, 3])] == [2]
        engine.dispose()
    asyncio.run(check())


def test_100_sse_readers_leave_command_pool_available():
    async def run():
        from app.utils.sse import SSE_DONE
        readers = stream.stream_reader.connection_pool
        commands = stream.redis_client.connection_pool
        assert readers is not commands
        waiting = asyncio.Barrier(101)
        release = asyncio.Event()

        async def xread(streams, **kwargs):
            conn = await readers.get_connection()
            try:
                await waiting.wait()
                await release.wait()
                key = next(iter(streams))
                return [(key, [("1-0", {"data": '{"type":"done"}'})])]
            finally:
                await readers.release(conn)

        async def consume(cid):
            return [event async for event in stream.subscribe(cid, "0")]

        # 保留 redis-py 的实际连接分配与归还，只替换网络握手与读取。
        with patch.object(readers, "ensure_connection", AsyncMock()), \
             patch.object(commands, "ensure_connection", AsyncMock()), \
             patch.object(stream.redis_client, "exists", AsyncMock(return_value=True)), \
             patch.object(stream.stream_reader, "xread", xread):
            tasks = [asyncio.create_task(consume(cid)) for cid in range(100)]
            try:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                command = await asyncio.wait_for(commands.get_connection(), timeout=1)
                await commands.release(command)
                release.set()
                responses = await asyncio.gather(*tasks)
                assert all(len(events) == 2 and events[-1] == SSE_DONE for events in responses)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(run())
