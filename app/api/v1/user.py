from fastapi import APIRouter, Depends, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.schemas.user import UserOut, UserUpdateIn
from app.services import user_service

router = APIRouter(prefix="/users", tags=["user"])


@router.get("/me", response_model=UserOut)
async def get_me(current_user: UserOut = Depends(get_current_user)):
    return current_user


@router.put("/me", response_model=UserOut)
async def update_me(
    data: UserUpdateIn,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    return await user_service.update_profile(db, current_user.id, data)


@router.post("/me/avatar", response_model=UserOut)
async def upload_avatar(
    file: UploadFile,
    current_user: UserOut = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    return await user_service.save_avatar(db, current_user.id, file)
