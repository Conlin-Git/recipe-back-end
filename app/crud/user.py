"""users 表的纯数据库操作，不含业务规则。"""
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.errors import is_database_unavailable
from app.models.user import User


async def _read_user(db: AsyncSession, statement) -> User | None:
    # 只重试从空闲会话开始的只读查询；不回滚调用方已有的事务或重放写入。
    can_retry = not db.in_transaction() and not (db.new or db.dirty or db.deleted)
    try:
        result = await db.execute(statement)
    except DBAPIError as exc:
        if not can_retry or not is_database_unavailable(exc):
            raise
        await db.invalidate()
        result = await db.execute(statement)
    return result.scalar_one_or_none()


async def get_by_id(db: AsyncSession, user_id: int) -> User | None:
    return await _read_user(db, select(User).where(User.id == user_id))


async def get_by_username(db: AsyncSession, username: str) -> User | None:
    return await _read_user(db, select(User).where(User.username == username))


async def create(db: AsyncSession, user: User) -> User:
    db.add(user)
    await db.commit()
    # expire_on_commit=False，主键和 Python 默认字段已在 INSERT 时加载。
    # 不在提交成功后再查询，避免账号已创建却因 refresh 断线报注册失败。
    return user


async def update(db: AsyncSession, user: User) -> User:
    await db.commit()
    await db.refresh(user)
    return user
