"""Async Celery task utilities using a persistent per-process event loop.

Reusing a single event loop per worker child process prevents SQLAlchemy/asyncpg
and aiohttp connection pools from hitting 'Event loop is closed' or leaking
sockets across consecutive Celery tasks.
"""
import asyncio
import functools
from typing import Callable

from celery import Task

_worker_loop: asyncio.AbstractEventLoop | None = None


def get_worker_event_loop() -> asyncio.AbstractEventLoop:
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)
    return _worker_loop


def close_worker_event_loop() -> None:
    global _worker_loop
    if _worker_loop is not None and not _worker_loop.is_closed():
        try:
            _worker_loop.run_until_complete(_worker_loop.shutdown_asyncgens())
        except Exception:
            pass
        try:
            _worker_loop.close()
        except Exception:
            pass
    _worker_loop = None


class AsyncTask(Task):
    def __call__(self, *args, **kwargs):
        if asyncio.iscoroutinefunction(self.run):
            loop = get_worker_event_loop()
            return loop.run_until_complete(self.run(*args, **kwargs))
        return self.run(*args, **kwargs)


def async_task(*args, **kwargs):
    from celery_app import app

    def decorator(func: Callable) -> Task:
        @functools.wraps(func)
        @app.task(*args, **kwargs, base=AsyncTask)
        def wrapper(*f_args, **f_kwargs):
            return func(*f_args, **f_kwargs)

        return wrapper

    return decorator
