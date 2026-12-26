import logging
import os
import warnings

from celery import Celery, signals
from celery.exceptions import SecurityWarning
from kombu import Exchange, Queue

from config import config
from settings import BEAT_SCHEDULE, RU_CHECK_SETTINGS, WORKER_SETTINGS
from utils.async_celery import AsyncTask, close_worker_event_loop

warnings.simplefilter("ignore", SecurityWarning)
os.environ.setdefault("C_FORCE_ROOT", "1")


app = Celery(
    "vless_bot_worker",
    broker=config.REDIS_URL,
    backend=config.REDIS_URL,
    include=["tasks"],
    task_cls=AsyncTask,
)

app.conf.task_queues = (
    Queue("high_priority", Exchange("high_priority"), routing_key="high_priority"),
    Queue("low_priority", Exchange("low_priority"), routing_key="low_priority"),
)

app.conf.task_routes = {
    "tasks.check_subs_batch_task": {"queue": "high_priority"},
    "tasks.run_admin_recheck_task": {"queue": "high_priority"},
    "tasks.run_collector_task": {"queue": "low_priority"},
    "tasks.check_stability_task": {"queue": "low_priority"},
    "tasks.check_ru_reachability_task": {"queue": "high_priority"},
    "tasks.update_geoip_task": {"queue": "low_priority"},
    "tasks.resolve_unk_regions_task": {"queue": "low_priority"},
    "tasks.run_backup_snapshot_task": {"queue": "low_priority"},
    "tasks.update_tg_proxy_task": {"queue": "high_priority"},
    "tasks.probe_blocked_users_task": {"queue": "low_priority"},
}

app.conf.beat_schedule = {
    "run-collector-periodic": {
        "task": "tasks.run_collector_task",
        "schedule": float(BEAT_SCHEDULE.get("collector_interval", 3600.0)),
        "options": {"expires": 1800},
    },
    "check-stability-periodic": {
        "task": "tasks.check_stability_task",
        "schedule": float(BEAT_SCHEDULE.get("stability_interval", 3600.0)),
        "options": {"expires": 1800},
    },
    "update-geoip-biweekly": {
        "task": "tasks.update_geoip_task",
        "schedule": float(BEAT_SCHEDULE.get("geoip_update_interval", 1209600.0)),
        "options": {"expires": 86400},
    },
    "resolve-unk-regions-daily": {
        "task": "tasks.resolve_unk_regions_task",
        "schedule": float(BEAT_SCHEDULE.get("resolve_unk_interval", 86400.0)),
        "options": {"expires": 43200},
    },
    "backup-db-daily": {
        "task": "tasks.run_backup_snapshot_task",
        "schedule": float(BEAT_SCHEDULE.get("backup_interval", 86400.0)),
        "options": {"expires": 43200},
    },
    "update-tg-proxy-hourly": {
        "task": "tasks.update_tg_proxy_task",
        "schedule": float(BEAT_SCHEDULE.get("tg_proxy_interval", 3600.0)),
        "options": {"expires": 1800},
    },
    "probe-blocked-users-periodic": {
        "task": "tasks.probe_blocked_users_task",
        "schedule": float(BEAT_SCHEDULE.get("user_probe_interval", 21600.0)),
        "options": {"expires": 10800},
    },
}

if RU_CHECK_SETTINGS.get("enabled", False):
    app.conf.beat_schedule["check-ru-reachability-periodic"] = {
        "task": "tasks.check_ru_reachability_task",
        "schedule": float(BEAT_SCHEDULE.get("ru_check_interval", 600.0)),
        "options": {"expires": 300},
    }

app.conf.update(
    timezone=str(WORKER_SETTINGS.get("timezone", "Europe/Moscow")),
    enable_utc=True,
    worker_concurrency=int(WORKER_SETTINGS.get("concurrency", 1)),
    worker_prefetch_multiplier=int(WORKER_SETTINGS.get("prefetch_multiplier", 1)),
    worker_max_tasks_per_child=int(WORKER_SETTINGS.get("max_tasks_per_child", 20)),
    worker_max_memory_per_child=int(WORKER_SETTINGS.get("max_memory_per_child_kb", 180000)),
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    result_expires=3600,
    worker_redirect_stdouts=False,
    broker_connection_retry_on_startup=True,
    task_default_queue="low_priority",
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_pool_restarts=True,
    task_time_limit=int(WORKER_SETTINGS.get("task_time_limit", 300)),
    task_soft_time_limit=int(WORKER_SETTINGS.get("task_soft_time_limit", 240)),
)


@signals.after_setup_logger.connect
def setup_loggers(logger, *args, **kwargs):
    noisy = ["celery", "kombu", "asyncio", "aiogram", "aiohttp"]
    for name in noisy:
        logging.getLogger(name).setLevel(logging.WARNING)


@signals.worker_process_shutdown.connect
def on_worker_process_shutdown(*args, **kwargs):
    close_worker_event_loop()


if __name__ == "__main__":
    app.start()
