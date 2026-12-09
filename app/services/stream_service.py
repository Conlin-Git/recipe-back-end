"""流式生成任务管理器：生成与连接解耦，支持断网续传。

架构：
- POST /chat 只"点火"：起后台 asyncio 任务跑 LangGraph，token 事件 XADD 进
  Redis Stream（chat:stream:{cid}），生成完毕照常落库 MySQL + 更新热上下文
- GET /chat/{cid}/stream 是可重入的"订阅"端点：带 last_id 重放缓冲 + 阻塞
  跟随实时事件。客户端（终止按钮/断网/刷新）随时断开重连，不影响生成
- chat:gen:{cid} 标记"生成中"：POST 防重入（同会话同时只跑一个）、会话列表打标
  （前端刷新后据此自动续看）

手动停止：POST /chat/{cid}/stop 取消后台任务并等待清理完成，不必等待下个
graph 事件，已生成的部分输出直接抛弃、只落库
用户问题——断网重连不受影响，只有手动停止才真正中断生成。

单 worker 前提：任务注册表是进程内 dict（部署为 uvicorn 单进程，见 README）。
多 worker 需要把任务投递改成队列方案（如 arq/Dramatiq），暂不支持。
"""
import asyncio
import json
from uuid import uuid4
from weakref import WeakValueDictionary
from time import monotonic
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession
from openai import RateLimitError, APITimeoutError

from app.config import settings

from app.core.exceptions import BusinessException
from app.core.tracing import traceable
from app.crud import conversation as conv_crud
from app.database.mysql import AsyncSessionLocal
from app.database.redis import redis_client, stream_reader
from app.graph import chat_graph
from app.graph.llms import FINAL_ANSWER_TAG
from app.models.conversation import Conversation
from app.models.message import Message
from app.schemas.user import UserOut
from app.schemas.chat import ChatRequest
from app.services import chat_service, context_service
from app.utils.markdown import render_markdown
from app.utils.sse import SSE_DONE, sse_data

GEN_TTL_SECONDS = 30 * 60    # 生成中状态/缓冲的兜底 TTL（防进程崩溃残留脏标记）
REPLAY_TTL_SECONDS = 10 * 60  # done 后缓冲保留窗口：供迟到/刷新重放

_TERMINAL_TYPES = ("done", "error", "stopped")

# 进程内生成任务注册表：conversation_id -> Task（单 worker 前提）
_tasks: dict[int, asyncio.Task] = {}

# 手动停止标记：request_stop 置位，生成循环检查到即协作式退出（finally 清理）
_stop_requested: set[int] = set()
_stop_waiters: dict[int, tuple[asyncio.Task, asyncio.Task]] = {}


def _stream_key(conversation_id: int) -> str:
    return f"chat:stream:{conversation_id}"


def _gen_key(conversation_id: int) -> str:
    return f"chat:gen:{conversation_id}"


def _turn_key(conversation_id: int, client_turn_id: str) -> str:
    return f"chat:turn:{conversation_id}:{client_turn_id}"


def _client_turn_key(user_id: int, client_turn_id: str) -> str:
    return f"chat:client-turn:{user_id}:{client_turn_id}"


async def _emit(conversation_id: int, event: dict) -> None:
    """事件写入流缓冲（单字段 data 存 JSON），并续 TTL（长生成防缓冲先过期）。"""
    key = _stream_key(conversation_id)
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.xadd(key, {"data": json.dumps(event, ensure_ascii=False)})
        pipe.expire(key, GEN_TTL_SECONDS)
        await pipe.execute()


async def is_generating(conversation_id: int) -> bool:
    return bool(await redis_client.exists(_gen_key(conversation_id)))


async def generating_flags(conversation_ids: list[int]) -> list[bool]:
    """批量查生成中标记（会话列表打标用），与入参顺序一一对应。"""
    if not conversation_ids:
        return []
    async with redis_client.pipeline(transaction=False) as pipe:
        for cid in conversation_ids:
            pipe.exists(_gen_key(cid))
        return [bool(v) for v in await pipe.execute()]


# 串行化同一轮请求的短启动事务，覆盖无会话 ID 的首次请求重试。
_start_locks: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()
# Redis 离线时补偿操作本身也可能失败。恢复后先补偿再判断幂等命中。
_failed_setups: dict[tuple, tuple[list[str], str, float]] = {}
_RELEASE_OWNED = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', unpack(KEYS))
end
return 0
"""


async def start_generation(db: AsyncSession, user: UserOut, req: ChatRequest) -> tuple[Conversation, str]:
    # 按插入时间清理无人重试的补偿记录，避免故障后每个 turn 都常驻内存。
    now = monotonic()
    while _failed_setups:
        oldest = next(iter(_failed_setups))
        if _failed_setups[oldest][2] > now:
            break
        del _failed_setups[oldest]
    key = _start_key(user.id, req)
    lock = _start_locks.setdefault(key, asyncio.Lock())
    async with lock:
        await _retry_start_cleanup(key)
        return await _start_generation(db, user, req, key)


def _start_key(user_id: int, req: ChatRequest) -> tuple:
    if req.client_turn_id:
        return user_id, "turn", req.client_turn_id
    return user_id, "conversation", req.conversation_id


async def _retry_start_cleanup(key: tuple) -> None:
    failed = _failed_setups.get(key)
    if failed is None:
        return
    keys, turn_id, deadline = failed
    if monotonic() < deadline:
        await redis_client.eval(_RELEASE_OWNED, len(keys), *keys, turn_id)
    _failed_setups.pop(key, None)


async def _start_generation(
    db: AsyncSession, user: UserOut, req: ChatRequest, setup_key: tuple
) -> tuple[Conversation, str]:
    """点火：防重入 → 建/取会话 → 起后台生成任务 → 立即返回（不等生成）。"""
    user_id = user.id
    if req.client_turn_id:
        existing = await redis_client.get(_client_turn_key(user_id, req.client_turn_id))
        if existing:
            try:
                existing_conversation_id, existing_turn_id = str(existing).split(":", 1)
                existing_conv = await conv_crud.get_conversation(
                    db, int(existing_conversation_id), user.id
                )
                if existing_conv:
                    if req.conversation_id is not None and req.conversation_id != existing_conv.id:
                        raise BusinessException(409, "本次请求标识已用于其他会话")
                    return existing_conv, existing_turn_id
            except (ValueError, TypeError):
                pass
    conv = await chat_service.get_or_create_conversation(db, user, req)
    turn_id = req.client_turn_id or uuid4().hex
    if req.client_turn_id:
        existing_turn = await redis_client.get(_turn_key(conv.id, req.client_turn_id))
        if existing_turn:
            return conv, str(existing_turn)
    key = _gen_key(conv.id)
    cleanup_keys = [key]
    if req.client_turn_id:
        cleanup_keys.extend((_turn_key(conv.id, turn_id), _client_turn_key(user.id, turn_id)))
    try:
        acquired = await redis_client.set(key, turn_id, ex=GEN_TTL_SECONDS, nx=True)
        if not acquired:
            raise BusinessException(409, "上一条还在生成中，等它说完吧")
        question = Message(conversation_id=conv.id, role="user", content=req.message)
        db.add(question)
        await db.flush()
        # 新会话与问题在同一个事务内；Redis 准备失败时一起回滚。
        async with redis_client.pipeline(transaction=True) as pipe:
            if req.client_turn_id:
                pipe.set(cleanup_keys[1], turn_id, ex=GEN_TTL_SECONDS)
                pipe.set(cleanup_keys[2], f"{conv.id}:{turn_id}", ex=GEN_TTL_SECONDS)
            pipe.delete(_stream_key(conv.id))
            await pipe.execute()
        await db.commit()
    except BusinessException:
        await db.rollback()
        raise
    except BaseException:
        _failed_setups[setup_key] = (cleanup_keys, turn_id, monotonic() + GEN_TTL_SECONDS)
        try:
            await db.rollback()
        finally:
            await _retry_start_cleanup(setup_key)
        raise
    _tasks[conv.id] = asyncio.create_task(
        run_generation(conv.id, user.id, req.message, turn_id, question.id)
    )
    return conv, turn_id


async def request_stop(conversation_id: int) -> bool:
    """手动停止生成：取消任务并等待生成状态清理完成。

    返回 False 表示该会话没有在跑的任务（已结束/从未生成），调用方据此提示。
    """
    task = _tasks.get(conversation_id)
    stopping = _stop_waiters.get(conversation_id)
    if stopping is not None and (task is None or stopping[0] is task):
        await asyncio.shield(stopping[1])
        return True
    if task is None or task.done():
        return False
    turn_id = await redis_client.get(_gen_key(conversation_id))
    # 等 Redis 期间，旧任务可能已经结束，甚至已换成下一轮。
    if not turn_id or _tasks.get(conversation_id) is not task or task.done():
        return False
    stopping = _stop_waiters.get(conversation_id)
    if stopping is not None and stopping[0] is task:
        waiter = stopping[1]
    else:
        _stop_requested.add(conversation_id)
        task.cancel()
        waiter = asyncio.create_task(_finish_stop(conversation_id, task, turn_id))
        _stop_waiters[conversation_id] = task, waiter
    # HTTP 请求取消不能中断终态通知和释放生成标记。
    await asyncio.shield(waiter)
    return True


async def _finish_stop(conversation_id: int, task: asyncio.Task, turn_id: str) -> None:
    try:
        try:
            await task
        except asyncio.CancelledError:
            pass
        # 尚未运行就被取消的协程没有机会进入自己的 finally。
        if _tasks.get(conversation_id) is task:
            try:
                await _emit(conversation_id, {
                    "type": "stopped", "conversation_id": conversation_id, "turn_id": turn_id,
                })
            finally:
                _tasks.pop(conversation_id, None)
                _stop_requested.discard(conversation_id)
                await redis_client.eval(_RELEASE_OWNED, 1, _gen_key(conversation_id), turn_id)
    finally:
        if _stop_waiters.get(conversation_id) == (task, asyncio.current_task()):
            _stop_waiters.pop(conversation_id, None)


def _chunk_text(chunk) -> str:
    """AIMessageChunk.content 可能是 str 或 content blocks，统一取文本。"""
    content = chunk.content
    if isinstance(content, str):
        return content
    return "".join(
        block.get("text", "") for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


@traceable(run_type="chain", name="run_generation",
           reduce_fn=lambda result: {"finished": result is None})
async def run_generation(
    conversation_id: int, user_id: int, message: str, turn_id: str, user_message_id: int | None = None
) -> None:
    """后台生成任务：跑图 → 事件进 Redis Stream → 落库 + 热上下文。

    与请求生命周期完全无关（独立 db session），客户端断开不影响生成。
    事件序列：meta（编排决策后，rag 可能修正重发）→ delta*N → done / stopped / error。
    """
    full_text = ""
    meta_sent = False
    rag_hit = False
    route_state: dict = {}
    route_decision: dict = {}
    stopped = False  # 手动停止：协作式退出循环，已生成的部分照常落库

    async def emit_meta(rag: bool) -> None:
        await _emit(conversation_id, {
            "type": "meta",
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "rag": rag,
            "domain": route_decision.get("domain", "chat"),
            "confidence": route_decision.get("confidence", 0.0),
            # 重放时使用已提交的消息 ID 与历史合并。
            "question": message,
            "user_message_id": user_message_id,
        })

    try:
        async with asyncio.timeout(settings.CHAT_GENERATION_TIMEOUT_SECONDS):
            # 读取快照后立即归还连接，模型生成期间不持有事务。
            async with AsyncSessionLocal() as db:
                conv = await db.get(Conversation, conversation_id)
                if not conv:
                    return  # 会话已被删除（cancel 已取消任务，这里是双保险）

                init_state = {
                    "question": message,
                    "conversation_id": conv.id,
                    "turn_id": turn_id,
                    "summary_hint": conv.summary or "",
                    "messages": [],
                }
            async for mode, payload in chat_graph.astream(
                init_state, stream_mode=["messages", "updates"]
            ):
                # 手动停止标记：下一个事件处退出（断网重连不会置位，只有 stop 接口会）
                if conversation_id in _stop_requested:
                    stopped = True
                    break
                if mode == "updates":
                    if "orchestrator" in payload and not meta_sent:
                        route = payload["orchestrator"].get("route") or {}
                        route_decision = route
                        route_state = payload["orchestrator"].get("topic_state") or {}
                        rag_hit = bool(route.get("needs_rag"))
                        await emit_meta(rag_hit)
                        meta_sent = True
                    if ("recipe_tools" in payload or "dev_tools" in payload) and not rag_hit:
                        # 追问时 agent 自行兜底检索（菜谱/书籍）：修正 rag 标志
                        rag_hit = True
                        if meta_sent:
                            await emit_meta(True)
                    local = payload.get("fortune_agent") or {}
                    if local.get("topic_state"):
                        route_state = local["topic_state"]
                    # 规则补全提示没有模型 token；命名出处等在模型流结束后追加。
                    # 只接收最终答复节点，不能把编排、情感或工具的中间信息透出。
                    answer = local.get("local_answer") or ""
                    for node in ("chat_agent", "recipe_agent", "dev_agent", "naming_agent", "gaokao_agent"):
                        update = payload.get(node) or {}
                        messages = update.get("messages") or update.get("dev_messages") or []
                        if messages and getattr(messages[-1], "type", "") == "ai":
                            answer = _chunk_text(messages[-1])
                            break
                    prefix = full_text if answer.startswith(full_text) else full_text.rstrip()
                    delta = answer[len(prefix):] if answer.startswith(prefix) else ""
                    if delta:
                        full_text += delta
                        await _emit(conversation_id, {
                            "type": "delta", "conversation_id": conversation_id,
                            "turn_id": turn_id, "delta": delta,
                        })
                    continue

                chunk, metadata = payload
                if FINAL_ANSWER_TAG not in (metadata.get("tags") or []):
                    continue
                delta = _chunk_text(chunk)
                if not delta:
                    continue
                full_text += delta
                await _emit(conversation_id, {
                    "type": "delta",
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "delta": delta,
                })

            # 编排都没跑到的极端场景（断流等）也要把 meta 补上
            if not meta_sent:
                await emit_meta(rag_hit)

            if not full_text and not stopped:
                raise ValueError("model returned no answer")

            # 生成结束后重新加载会话，避免沿用长事务和过期快照。
            async with AsyncSessionLocal() as db:
                conv = await db.get(Conversation, conversation_id)
                if not conv:
                    return
                # 用户消息已在 start_generation 点火时落库，这里只追加助手答案。
                # 手动停止：抛弃已生成的部分输出，只留用户问题——不落库也不进
                # 热上下文，否则半成品回答会污染后续对话
                if full_text and not stopped:
                    await conv_crud.add_message(db, conv.id, "assistant", full_text)
                    overflow = await context_service.append_turn(
                        db, conv, message, full_text
                    )
                    # 窗口溢出 → 后台压缩摘要（不阻塞 done 事件）
                    if overflow:
                        summary = await context_service.load_summary(
                            conv.id, conv.summary or ""
                        )
                        asyncio.create_task(
                            chat_service.compress_context(conv.id, summary, overflow)
                        )
                if route_state:
                    route_state["last_turn_id"] = turn_id
                    await context_service.save_topic_state(db, conv.id, route_state)
            print(
                f"📌 对话完成 turn={turn_id} conv={conversation_id} "
                f"domain={route_decision.get('domain', 'chat')} "
                f"rag={rag_hit} answer_chars={len(full_text)} stopped={stopped}"
            )

            # 终态事件：手动停止发 stopped（前端按 done 处理，只落库了用户问题）
            await _emit(conversation_id, {
                "type": "stopped" if stopped else "done",
                **({} if stopped else {"html": render_markdown(full_text)}),
                "conversation_id": conversation_id,
                "turn_id": turn_id,
            })
            # 生成完毕：缓冲只需保留短窗口供迟到重放
            await redis_client.expire(
                _stream_key(conversation_id), REPLAY_TTL_SECONDS
            )
    except asyncio.CancelledError:
        if conversation_id in _stop_requested:
            await _emit(conversation_id, {
                "type": "stopped", "conversation_id": conversation_id,
                "turn_id": turn_id,
            })
            await redis_client.expire(_stream_key(conversation_id), REPLAY_TTL_SECONDS)
            return
        # 会话删除或服务退出触发的取消：不写入已删除的会话。
        raise
    except Exception as e:
        print(f"❌ 对话生成异常（conv={conversation_id}）：{e}")
        if isinstance(e, RateLimitError):
            error_message = "模型请求繁忙，请稍后重新发送"
        elif isinstance(e, (TimeoutError, APITimeoutError)):
            error_message = "本次回复超时，请重新发送或稍后再试"
        else:
            error_message = "服务出了点问题，请稍后重试"
        await _emit(conversation_id, {
            "type": "error", "conversation_id": conversation_id,
            "turn_id": turn_id, "message": error_message,
        })
    finally:
        _tasks.pop(conversation_id, None)
        _stop_requested.discard(conversation_id)
        await redis_client.eval(_RELEASE_OWNED, 1, _gen_key(conversation_id), turn_id)


async def subscribe(conversation_id: int, last_id: str) -> AsyncGenerator[str, None]:
    """SSE 订阅生成过程：last_id 之后的事件重放 + 阻塞跟随，直到终态事件。

    事件 payload 内嵌 "id"（流 entry id）作为下次断点——前端手动解析 SSE，
    只读 data: 行，不走原生 id: 字段。
    """
    key = _stream_key(conversation_id)
    current = last_id or "0"

    # 已结束的轮次仍可能有未读的终态；用非阻塞 XREAD 读尽剩余事件。
    block_ms = 15000 if await is_generating(conversation_id) else None
    while True:
        entries = await stream_reader.xread({key: current}, block=block_ms, count=200)
        if not entries:
            if block_ms is None:
                yield SSE_DONE
                return
            yield ": ping\n\n"
            if not await is_generating(conversation_id):
                # 心跳超时与终态写入可能交错，结束前再读一次。
                block_ms = None
            continue

        for _stream, messages in entries:
            for entry_id, fields in messages:
                current = entry_id
                payload = json.loads(fields.get("data", "{}"))
                payload["id"] = entry_id
                yield sse_data(payload)
                if payload.get("type") in _TERMINAL_TYPES:
                    yield SSE_DONE
                    return


async def cancel(conversation_id: int) -> None:
    """删除会话时清理：取消生成任务 + 删缓冲和标记。"""
    waiter = _stop_waiters.get(conversation_id)
    task = _tasks.get(conversation_id)
    try:
        if waiter is not None:
            await asyncio.shield(waiter[1])
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        if task is not None and _tasks.get(conversation_id) is task:
            _tasks.pop(conversation_id, None)
        await redis_client.delete(_stream_key(conversation_id), _gen_key(conversation_id))
