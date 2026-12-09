"""短命令与长时间阻塞的聊天订阅使用独立的 Redis 连接池。"""
import redis.asyncio as redis

from app.config import settings

_options = dict(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    db=settings.REDIS_DB,
    password=settings.REDIS_PASSWORD or None,
    decode_responses=True,
)

redis_client = redis.Redis.from_pool(redis.BlockingConnectionPool(
    **_options, max_connections=settings.REDIS_COMMAND_CONNECTIONS, timeout=5,
))
stream_reader = redis.Redis.from_pool(redis.BlockingConnectionPool(
    **_options, max_connections=settings.REDIS_STREAM_CONNECTIONS,
    timeout=5, socket_timeout=20, socket_connect_timeout=5,
))
