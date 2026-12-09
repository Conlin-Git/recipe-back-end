"""进程内 HTTP 并发场景。使用临时 SQLite、真实计算进程和离线外部依赖。"""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session


class LocalSession:
    """让生产 CRUD 对临时 SQLite 执行相同的 SQLAlchemy 语句。"""
    def __init__(self, engine, slots=None):
        self.session = Session(engine, expire_on_commit=False)
        self.slots = slots
        self.leased = False

    async def checkout(self):
        if self.slots is not None and not self.leased:
            await self.slots.acquire()
            self.leased = True

    def checkin(self):
        if self.leased:
            self.leased = False
            self.slots.release()

    def __getattr__(self, key):
        return getattr(self.session, key)

    async def execute(self, *args):
        await self.checkout()
        return self.session.execute(*args)

    async def flush(self):
        await self.checkout()
        self.session.flush()

    async def commit(self):
        await self.checkout()
        self.session.commit()
        self.checkin()

    async def refresh(self, obj):
        await self.checkout()
        self.session.refresh(obj)

    async def get(self, *args):
        await self.checkout()
        return self.session.get(*args)

    async def rollback(self):
        self.session.rollback()
        self.checkin()

    async def close(self):
        self.session.close()
        self.checkin()


def local_guide(db_url, data):
    # spawn 子进程使用自己新建的连接，数据库仅在本机测试目录内。
    from app.agents.gaokao_planner import plan_gaokao
    engine = create_engine(db_url)
    db = LocalSession(engine)
    try:
        return asyncio.run(plan_gaokao(db, data))
    finally:
        db.session.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_100_users_mix_long_tasks_and_queries(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from app.agents import gaokao_planner
    from app.api import deps
    from app.api.v1 import api_v1_router, chat
    from app.core.responses import register_envelope_middleware
    from app.core.security import create_access_token
    from app.database.mysql import Base
    from app.fortune import interpretation as ai
    from app.models import GaokaoAdmission, Message, User
    from app.services import stream_service as stream

    db_url = f"sqlite:///{tmp_path / 'load.sqlite'}"
    engine = create_engine(db_url, pool_size=4, max_overflow=0, pool_timeout=.2)
    Base.metadata.create_all(engine)
    with Session(engine) as seed:
        seed.add_all(User(id=i, username=f"user{i}", hashed_password="fixture") for i in range(1, 101))
        seed.add_all(GaokaoAdmission(
            province="四川", school_province="四川", track="物理类", batch="本科普通批", year=2026,
            university_code=str(i), university_name=f"院校{i}", source_id=1, min_rank=1000+i,
            verification_status="verified",
        ) for i in range(1000))
        seed.commit()

    checkout_slots = asyncio.Semaphore(4)

    @asynccontextmanager
    async def session():
        db = LocalSession(engine, checkout_slots)
        try:
            yield db
        finally:
            await db.close()

    async def db_dep():
        async with session() as db:
            yield db

    app = FastAPI()
    register_envelope_middleware(app)
    app.include_router(api_v1_router)
    app.dependency_overrides[deps.get_db] = db_dep
    monkeypatch.setattr(deps, "AsyncSessionLocal", session)
    monkeypatch.setattr(stream, "AsyncSessionLocal", session)
    monkeypatch.setattr(gaokao_planner, "_guide_job", partial(local_guide, db_url))

    # 所有身份同时抵达鉴权；在慢任务释放前，轻请求必须独立完成。
    start = asyncio.Barrier(100)
    arrivals = 0

    async def is_revoked(token):
        nonlocal arrivals
        arrivals += 1
        if arrivals <= 100:
            await start.wait()
        return False

    release = asyncio.Event()
    chats_ready = asyncio.Event()
    reading_ready = asyncio.Event()
    started_chats = set()
    events = []

    async def graph(state, **kwargs):
        started_chats.add(state["conversation_id"])
        if len(started_chats) == 20:
            chats_ready.set()
        await release.wait()
        yield "updates", {"chat_agent": {"messages": [SimpleNamespace(type="ai", content="完成")]}}

    async def prose(*args):
        reading_ready.set()
        await release.wait()
        return "测试解读。"

    async def emit(cid, event):
        events.append(event)

    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock(return_value=True)
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    redis.pipeline.return_value.__aenter__.return_value = pipe
    redis.expire = redis.eval = AsyncMock()
    monkeypatch.setattr(deps, "is_token_revoked", is_revoked)
    monkeypatch.setattr(chat.rate_limit, "check_chat_rate", AsyncMock())
    monkeypatch.setattr(stream, "redis_client", redis)
    monkeypatch.setattr(stream, "_emit", emit)
    monkeypatch.setattr(stream.context_service, "append_turn", AsyncMock(return_value=[]))
    monkeypatch.setattr(stream.chat_graph, "astream", graph)
    monkeypatch.setattr(ai, "_batch_cache", {})
    monkeypatch.setattr(ai, "settings", SimpleNamespace(LLM_API_KEY="fixture", LLM_BASE_URL="fixture", LLM_MODEL="fixture"))
    monkeypatch.setattr(ai, "online_references", AsyncMock(return_value=([], "unavailable")))
    monkeypatch.setattr(ai, "generate_prose", prose)

    birth = dict(calendar_type="solar", birth_date="1990-05-17", birth_time="14:30", gender="female")
    guide = dict(candidate_province="四川", track="物理类", rank=2000, limit=2)
    calls = ([("chat", {"message": "你好"})] * 20
             + [("fortune/interpret", {"birth": birth, "question": "工作"})] * 20
             + [("fortune/analyze", birth)] * 10 + [("gaokao/guide", guide)] * 10
             + [("naming/score", {"birth_date": "1990-01-01", "name": "陈清"})] * 10
             + [("gaokao/catalog", {"admission_province": "四川", "page_size": 5})] * 10
             + [("users/me", None)] * 20)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def call(path, body, uid):
            return await client.request("POST" if body else "GET", f"/api/v1/{path}", json=body,
                                        headers={"Authorization": "Bearer " + create_access_token(uid)})

        monkeypatch.setattr(ai, "_http_client", client)
        tasks = [asyncio.create_task(call(path, body, uid)) for uid, (path, body) in enumerate(calls, 1)]
        try:
            async with asyncio.timeout(60):
                await asyncio.gather(chats_ready.wait(), reading_ready.wait())
                light = await asyncio.gather(*tasks[-20:])
                assert [r.json()["data"]["id"] for r in light] == list(range(81, 101))
                probe = await call("users/me", None, 1)
                assert probe.json()["data"]["id"] == 1
                # 等其余纯计算完成，只留下聊天与解读等待上游。
                await asyncio.gather(*tasks[40:80])
                assert engine.pool.checkedout() == 0
                release.set()
                responses = await asyncio.gather(*tasks)
                assert all(r.status_code == 200 and r.json()["code"] == 0 for r in responses)
                data = [r.json()["data"] for r in responses]
                assert all(item["status"] == "ready" for item in data[20:40])
                assert all(len(item["palaces"]) == 12 for item in data[40:50])
                assert all(item["summary"]["matched_count"] == 1000 for item in data[50:60])
                assert all(item["result"]["mode"] == "score" for item in data[60:70])
                assert all(item["total"] == 1000 for item in data[70:80])
                await asyncio.gather(*list(stream._tasks.values()))
                assert Counter(e["type"] for e in events)["done"] == 20
                with Session(engine) as verify:
                    roles = verify.scalars(select(Message.role)).all()
                    assert Counter(roles) == {"user": 20, "assistant": 20}
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*list(stream._tasks.values()), return_exceptions=True)
            engine.dispose()
