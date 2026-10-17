import time

from docmind.core.errors import AppError
from docmind.core.redis import get_redis


def hit(bucket: str, limit: int, window_s: int = 60) -> tuple[bool, int]:
    """Fixed-window counter in Redis, shared by every API replica.

    Returns (allowed, seconds until the window resets).
    """
    window = int(time.time() // window_s)
    key = f"rl:{bucket}:{window}"
    r = get_redis()
    pipe = r.pipeline()
    pipe.incr(key)
    pipe.expire(key, window_s + 1)
    count, _ = pipe.execute()
    retry_after = window_s - int(time.time() % window_s)
    return int(count) <= limit, retry_after


def enforce(bucket: str, limit: int, window_s: int = 60) -> None:
    allowed, retry_after = hit(bucket, limit, window_s)
    if not allowed:
        raise AppError(
            429, "RATE_LIMITED", "Too many requests, slow down", {"retryAfterSeconds": retry_after}
        )
