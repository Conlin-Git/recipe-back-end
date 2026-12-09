"""接口层公共依赖：数据库会话、当前登录用户。"""
from fastapi import Header

from app.core.exceptions import BusinessException
from app.core.security import decode_access_token_payload, is_token_revoked
from app.crud import user as user_crud
from app.database.mysql import AsyncSessionLocal, get_db
from app.schemas.user import UserOut

__all__ = ["get_db", "get_current_user"]


async def get_current_user(
    authorization: str | None = Header(default=None),
) -> UserOut:
    """从 Authorization: Bearer <token> 解析当前用户。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise BusinessException(401, "未登录或登录已过期")
    token = authorization.removeprefix("Bearer ").strip()
    payload = decode_access_token_payload(token)
    if payload is None or await is_token_revoked(token):
        raise BusinessException(401, "未登录或登录已过期")
    user_id = int(payload["sub"])
    async with AsyncSessionLocal() as db:
        user = await user_crud.get_by_id(db, user_id)
        if not user:
            raise BusinessException(401, "用户不存在")
        return UserOut.model_validate(user)
