"""仅识别连接/容量故障；约束冲突和 SQL 编程错误不属于可重试故障。"""
from sqlalchemy.exc import DBAPIError, TimeoutError


def database_error_code(exc: Exception) -> int | None:
    args = getattr(getattr(exc, "orig", None), "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def is_database_unavailable(exc: Exception) -> bool:
    return isinstance(exc, TimeoutError) or (
        isinstance(exc, DBAPIError)
        and (exc.connection_invalidated or database_error_code(exc) in {
            1040, 1203, 1927, 2002, 2003, 2006, 2013, 2055, 4031,
        })
    )
