import logging
import uuid
from typing import Any, cast

import redis.asyncio as redis

from config import config

logger = logging.getLogger("RedisLock")

_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


async def close_redis_client(client: redis.Redis | None) -> None:
    if client is None:
        return
    try:
        aclose = getattr(client, "aclose", None)
        if callable(aclose):
            await aclose()
        else:
            await client.close()
    except Exception:
        pass


async def acquire_redis_lock(
    key: str,
    ttl_sec: int,
    token: str | None = None,
) -> tuple[redis.Redis | None, str | None]:
    client: redis.Redis | None = None
    try:
        client = redis.from_url(config.REDIS_URL, decode_responses=True)
        lock_token = str(token or "").strip() or uuid.uuid4().hex
        acquired = await client.set(key, lock_token, ex=int(ttl_sec), nx=True)
        if acquired:
            return client, lock_token
    except Exception as e:
        logger.warning(f"acquire_redis_lock({key}) error: {e}")

    await close_redis_client(client)
    return None, None


async def release_redis_lock(
    key: str,
    client: redis.Redis | None,
    token: str | None,
) -> None:
    if client is None or token is None:
        return

    try:
        await cast(Any, client).eval(_RELEASE_LUA, 1, key, token)
    except Exception as e:
        logger.warning(f"release_redis_lock({key}) error: {e}")
    finally:
        await close_redis_client(client)


async def is_redis_lock_active(key: str) -> bool:
    client: redis.Redis | None = None
    try:
        client = redis.from_url(config.REDIS_URL, decode_responses=True)
        return bool(await client.get(key))
    except Exception:
        return False
    finally:
        await close_redis_client(client)
