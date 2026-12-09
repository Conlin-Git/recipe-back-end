import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from langchain_openai import ChatOpenAI
from openai import APITimeoutError

from app.config import settings
from app.graph import llms, nodes
from app.graph.builder import build_graph
from app.services import stream_service as stream


def model(handler):
    return ChatOpenAI(model='fixture', api_key='fixture', base_url='https://fixture.invalid/v1',
                      streaming=True, max_retries=0, timeout=1,
                      tags=[llms.FINAL_ANSWER_TAG],
                      http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def answer(request):
    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=(
        'data: ' + json.dumps({'id': 'fixture', 'object': 'chat.completion.chunk',
                              'model': 'fixture', 'choices': [{'index': 0, 'delta': {'content': '阿福收到'}, 'finish_reason': None}]}, ensure_ascii=False)
        + '\n\ndata: [DONE]\n\n').encode())


def limited(request):
    return httpx.Response(429, json={'error': {'message': 'rate limited', 'type': 'rate_limit_error', 'code': '1302'}})


def timed_out(request):
    raise httpx.ReadTimeout('fixture timeout', request=request)


def disconnected(request):
    raise httpx.ConnectError('fixture disconnected', request=request)


def interrupted_answer(request):
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield answer(request).content.split(b'data: [DONE]')[0]
            raise APITimeoutError(request=request)
    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=InterruptedStream())


def run_chat(primary_handler, fallback_handler=answer, timeout=1, domain="chat"):
    async def run():
        calls = []
        def primary(request):
            calls.append('primary')
            return primary_handler(request)
        def fallback(request):
            calls.append('fallback')
            return fallback_handler(request)
        conv = SimpleNamespace(id=900001, summary='')
        @asynccontextmanager
        async def session():
            yield SimpleNamespace(get=AsyncMock(return_value=conv))
        events = []
        async def emit(cid, event):
            events.append(event)
        async def context(state):
            return {'window': [], 'topic_state': {}, 'summary': '', 'recipe_cache': [], 'dev_cache': []}
        async def route(state):
            return {'route': {'domain': domain, 'needs_rag': False}, 'topic_state': {}}
        async def sentiment(state):
            return {'sentiment': {}}
        with patch.object(llms, '_primary_answer_llm', model(primary)), \
             patch.object(llms, '_fallback_answer_llm', model(fallback)), \
             patch.object(nodes, 'answer_llm', llms.create_answer_llm()), \
             patch.object(nodes, 'load_context', context), \
             patch.object(nodes, 'orchestrator_node', route), \
             patch.object(nodes, 'sentiment_node', sentiment):
            graph = build_graph()
            redis = SimpleNamespace(expire=AsyncMock(), eval=AsyncMock(), delete=AsyncMock())
            with patch.object(stream, 'chat_graph', graph), patch.object(stream, 'AsyncSessionLocal', session), \
                 patch.object(stream, '_emit', emit), patch.object(stream, 'redis_client', redis), \
                 patch.object(stream.conv_crud, 'add_message', AsyncMock()) as persist, \
                 patch.object(stream.context_service, 'append_turn', AsyncMock(return_value=[])), \
                 patch.object(settings, 'CHAT_GENERATION_TIMEOUT_SECONDS', timeout):
                await stream.run_generation(conv.id, 1, '你好', 'fixture-turn')
                redis.eval.assert_awaited_once_with(stream._RELEASE_OWNED, 1, 'chat:gen:900001', 'fixture-turn')
                assert conv.id not in stream._tasks
                return events, calls, persist
    return asyncio.run(run())


@pytest.mark.parametrize('primary_handler,expected_calls', [
    (answer, ['primary']), (limited, ['primary', 'fallback']),
    (timed_out, ['primary', 'fallback']), (disconnected, ['primary', 'fallback']),
])
def test_real_graph_emits_answer_and_cleans_generation(primary_handler, expected_calls):
    events, calls, persist = run_chat(primary_handler)
    assert calls == expected_calls
    assert [event['type'] for event in events] == ['meta', 'delta', 'done']
    assert 'html' not in events[1]
    assert events[1]['delta'] == '阿福收到' and '<p>阿福收到</p>' == events[-1]['html']
    assert all(event['turn_id'] == 'fixture-turn' for event in events)
    persist.assert_awaited_once()


def test_both_models_limited_emit_terminal_error_without_retries():
    events, calls, persist = run_chat(limited, limited)
    assert calls == ['primary', 'fallback']
    assert events[-1]['type'] == 'error' and '繁忙' in events[-1]['message']
    persist.assert_not_called()


def test_timeout_after_output_does_not_replay_answer_with_fallback():
    events, calls, persist = run_chat(interrupted_answer)
    assert calls == ['primary']
    assert [event['type'] for event in events] == ['meta', 'delta', 'error']
    assert events[1]['delta'] == '阿福收到'
    assert '超时' in events[-1]['message']
    persist.assert_not_called()


def test_both_models_timing_out_emit_terminal_error_without_retries():
    events, calls, persist = run_chat(timed_out, timed_out)
    assert calls == ['primary', 'fallback']
    assert events[-1]['type'] == 'error' and '超时' in events[-1]['message']
    persist.assert_not_called()


def test_generation_deadline_emits_error_and_unlocks():
    async def never_finishes(request):
        await asyncio.Event().wait()
    events, calls, persist = run_chat(never_finishes, timeout=0.02)
    assert events[-1]['type'] == 'error' and '超时' in events[-1]['message']
    assert calls == ['primary']
    persist.assert_not_called()


@pytest.mark.parametrize('primary_handler', [limited, timed_out])
def test_tool_schema_is_preserved_when_switching_models(primary_handler):
    async def run():
        payloads = []
        def fallback(request):
            payloads.append(json.loads(request.content))
            return answer(request)
        tool = {'type': 'function', 'function': {'name': 'search_recipe', 'description': 'Search', 'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}}}}}
        with patch.object(llms, '_primary_answer_llm', model(primary_handler)), patch.object(llms, '_fallback_answer_llm', model(fallback)):
            result = await llms.create_answer_llm([tool]).ainvoke('查菜谱')
        assert result.content == '阿福收到'
        assert payloads[0]['tools'] == [tool]
    asyncio.run(run())


def test_gaokao_clarification_without_model_tokens_reaches_the_user():
    events, calls, persist = run_chat(answer, domain='gaokao')
    assert calls == []
    assert [event['type'] for event in events] == ['meta', 'delta', 'done']
    assert '请补充' in events[1]['delta'] and '科类' in events[1]['delta']
    assert '<p>' in events[-1]['html']
    assert persist.await_args.args[3] == events[1]['delta']


def test_naming_citations_added_after_model_stream_are_emitted():
    with patch.object(nodes, 'search_naming_knowledge', AsyncMock(return_value=[])):
        events, calls, persist = run_chat(answer, domain='naming')
    assert calls == ['primary']
    text = ''.join(event.get('delta', '') for event in events)
    assert text.startswith('阿福收到') and '参考出处' in text and '未命中' in text
    assert events[-1]['type'] == 'done'
    assert persist.await_args.args[3] == text


def test_stop_cancels_blocked_generation_and_unlocks_before_returning():
    async def check():
        started = asyncio.Event()
        async def blocked_graph(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
            yield ('updates', {})
        conv = SimpleNamespace(id=900002, summary='')
        @asynccontextmanager
        async def session():
            yield SimpleNamespace(get=AsyncMock(return_value=conv))
        events = []
        async def emit(cid, event):
            events.append(event)
        redis = SimpleNamespace(get=AsyncMock(return_value="stopped-turn"), eval=AsyncMock(), expire=AsyncMock())
        with patch.object(stream, 'chat_graph', SimpleNamespace(astream=blocked_graph)), \
             patch.object(stream, 'AsyncSessionLocal', session), patch.object(stream, '_emit', emit), \
             patch.object(stream, 'redis_client', redis), \
             patch.object(stream.conv_crud, 'add_message', AsyncMock()) as persist:
            task = asyncio.create_task(stream.run_generation(conv.id, 1, '你好', 'stopped-turn'))
            stream._tasks[conv.id] = task
            await asyncio.wait_for(started.wait(), 1)
            assert await asyncio.wait_for(stream.request_stop(conv.id), .5)
            assert task.done() and conv.id not in stream._tasks
            assert [event['type'] for event in events] == ['stopped']
            assert events[0]['turn_id'] == 'stopped-turn'
            redis.eval.assert_awaited_once_with(stream._RELEASE_OWNED, 1, 'chat:gen:900002', 'stopped-turn')
            persist.assert_not_called()
            assert not await stream.request_stop(conv.id)
    asyncio.run(check())


def test_stop_before_generation_task_starts_also_unlocks():
    async def check():
        cid = 900003
        redis = SimpleNamespace(get=AsyncMock(return_value='not-started'), eval=AsyncMock())
        with patch.object(stream, 'redis_client', redis), \
             patch.object(stream, '_emit', AsyncMock()) as emit, patch.object(stream, 'AsyncSessionLocal') as session:
            task = asyncio.create_task(stream.run_generation(cid, 1, '你好', 'not-started'))
            stream._tasks[cid] = task
            assert await stream.request_stop(cid)
            assert task.done() and cid not in stream._tasks and cid not in stream._stop_requested
            redis.eval.assert_awaited_once_with(stream._RELEASE_OWNED, 1, 'chat:gen:900003', 'not-started')
            assert emit.await_args.args[1]['type'] == 'stopped'
            session.assert_not_called()
    asyncio.run(check())


@pytest.mark.asyncio
async def test_start_rolls_back_question_and_unlocks_when_redis_setup_fails():
    from unittest.mock import MagicMock
    from app.schemas.chat import ChatRequest

    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock(return_value=True)
    redis.eval = AsyncMock()
    pipeline = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pipeline.execute = AsyncMock(side_effect=ConnectionError("fixture"))
    db = MagicMock()
    db.flush, db.rollback, db.commit = AsyncMock(), AsyncMock(), AsyncMock()
    conv = SimpleNamespace(id=73)
    req = ChatRequest(message="你好", conversation_id=73, client_turn_id="retry")
    with patch.object(stream, "redis_client", redis), patch.object(
        stream.chat_service, "get_or_create_conversation", AsyncMock(return_value=conv)
    ), patch.object(stream, "run_generation", AsyncMock()) as run:
        with pytest.raises(ConnectionError):
            await stream.start_generation(db, SimpleNamespace(id=8), req)
    db.flush.assert_awaited_once()
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()
    run.assert_not_called()
    redis.eval.assert_awaited_once_with(
        stream._RELEASE_OWNED, 3, "chat:gen:73", "chat:turn:73:retry", "chat:client-turn:8:retry", "retry"
    )


@pytest.mark.asyncio
async def test_retry_after_redis_outage_cleans_failed_setup_before_idempotency_lookup():
    from unittest.mock import MagicMock
    from app.schemas.chat import ChatRequest

    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    redis.set = AsyncMock(return_value=True)
    redis.eval = AsyncMock(side_effect=[ConnectionError("still offline"), 1])
    pipe = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipe
    pipe.execute = AsyncMock(side_effect=[ConnectionError("offline"), None])
    db = MagicMock()
    db.flush, db.rollback, db.commit = AsyncMock(), AsyncMock(), AsyncMock()
    conv, user = SimpleNamespace(id=74), SimpleNamespace(id=81)
    req = ChatRequest(message="测试", conversation_id=conv.id, client_turn_id="retry")
    try:
        with patch.object(stream, "redis_client", redis), patch.object(
            stream.chat_service, "get_or_create_conversation", AsyncMock(return_value=conv)
        ), patch.object(stream, "run_generation", AsyncMock()) as run:
            with pytest.raises(ConnectionError):
                await stream.start_generation(db, user, req)
            assert stream._start_key(user.id, req) in stream._failed_setups
            assert await stream.start_generation(db, user, req) == (conv, req.client_turn_id)
            await stream._tasks[conv.id]
            assert stream._start_key(user.id, req) not in stream._failed_setups
            assert redis.eval.await_count == 2
            db.commit.assert_awaited_once()
            run.assert_awaited_once()
    finally:
        stream._failed_setups.pop(stream._start_key(user.id, req), None)
        stream._tasks.pop(conv.id, None)


@pytest.mark.asyncio
async def test_same_account_independent_turns_start_concurrently_but_retry_waits(monkeypatch):
    from app.schemas.chat import ChatRequest

    user = SimpleNamespace(id=100)
    active = set()
    both_active = asyncio.Event()
    release = asyncio.Event()
    invocations = []

    async def setup(db, user, req, key):
        assert key not in active
        active.add(key)
        invocations.append(req.client_turn_id)
        if len(active) == 2:
            both_active.set()
        try:
            await release.wait()
            return req.conversation_id, req.client_turn_id
        finally:
            active.remove(key)

    monkeypatch.setattr(stream, "_start_generation", setup)
    first = ChatRequest(message="A", conversation_id=1, client_turn_id="first")
    second = ChatRequest(message="B", conversation_id=2, client_turn_id="second")
    tasks = [asyncio.create_task(stream.start_generation(None, user, req)) for req in (first, first, second)]
    try:
        await asyncio.wait_for(both_active.wait(), timeout=2)
        assert invocations == ["first", "second"]
        release.set()
        assert await asyncio.gather(*tasks) == [(1, "first"), (1, "first"), (2, "second")]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
