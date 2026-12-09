import asyncio
from datetime import datetime
from typing import Annotated, List

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.user import UserOut
from app.api.deps import get_current_user, get_db
from app.crud import conversation as conv_crud
from app.schemas.chat import ConversationOut, MessageOut, MessagePageOut
from app.services import conversation_service, stream_service
from app.utils.markdown import render_markdown

router = APIRouter(prefix="/conversations", tags=["conversation"])


@router.get("", response_model=List[ConversationOut])
async def list_conversations(
    ids: Annotated[list[int] | None, Query(max_length=100)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    before_updated_at: datetime | None = None,
    before_id: int | None = None,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    convs = await conv_crud.list_conversations(
        db, current_user.id, ids=ids, limit=limit, before_updated_at=before_updated_at, before_id=before_id,
    )
    conv_ids = [c.id for c in convs]
    # 批量查最新消息时间：晚于 last_read_at 即未读（后台生成完成的回答等）
    latest_times = await conv_crud.latest_message_times(db, conv_ids)
    await db.close()
    flags = await stream_service.generating_flags(conv_ids)
    return [
        ConversationOut(
            id=c.id, title=c.title, created_at=c.created_at,
            updated_at=c.updated_at, generating=flag,
            unread=latest_times.get(c.id, datetime.min)
            > (c.last_read_at or datetime.min),
        )
        for c, flag in zip(convs, flags)
    ]


@router.get("/{conversation_id}/messages", response_model=MessagePageOut)
async def get_history(
    conversation_id: int,
    before_id: int | None = None,  # 分页游标：加载比这更早的一页（下拉加载）
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    messages, has_more = await conversation_service.get_history(
        db, current_user.id, conversation_id, before_id, limit
    )
    await db.close()
    return await asyncio.to_thread(_render_history, messages, has_more)


def _render_history(messages, has_more: bool) -> MessagePageOut:
    return MessagePageOut(
        messages=[
            MessageOut(
                id=m.id,
                role=m.role,
                content=m.content,
                html=render_markdown(m.content) if m.role == "assistant" else None,
                created_at=m.created_at,
            )
            for m in messages
        ],
        has_more=has_more,
    )


@router.post("/{conversation_id}/read", status_code=204)
async def mark_read(
    conversation_id: int,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await conversation_service.mark_read(db, current_user.id, conversation_id)


@router.delete("/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: int,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await conversation_service.delete(db, current_user.id, conversation_id)
