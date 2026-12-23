import asyncio
from typing import Any, Dict

from celery_app import app
from config import make_bot
from database.repo import SubRepo, SystemRepo
from settings import RU_CHECK_SETTINGS
from tasks.base import (
    OptimizedTask,
    logger,
    setup_log_rotation,
    setup_loop_exception_handler_async,
)
from utils.redis_lock import acquire_redis_lock, release_redis_lock
from utils.reporter import Reporter
from utils.ru_check_host import CheckHostRuChecker
from utils.state import BotState

RU_CHECK_LOCK_KEY = "lock:tasks:ru_check"
RU_CHECK_LOCK_TTL_SEC = int(RU_CHECK_SETTINGS.get("lock_ttl_sec", 900))


@app.task(
    name="tasks.check_ru_reachability_task",
    base=OptimizedTask,
    time_limit=600,
    soft_time_limit=540,
)
async def check_ru_reachability_task() -> Dict[str, Any]:
    setup_log_rotation()
    await setup_loop_exception_handler_async()

    if not bool(RU_CHECK_SETTINGS.get("enabled", True)):
        return {"status": "skipped", "reason": "disabled_in_settings"}

    lock_client = None
    lock_token = None
    bot = make_bot()
    try:
        if await BotState.is_maintenance():
            return {"status": "skipped", "reason": "maintenance"}

        enabled_flag = await SystemRepo.get_config("ru_check_enabled")
        if enabled_flag == "false":
            return {"status": "skipped", "reason": "admin_disabled"}

        lock_client, lock_token = await acquire_redis_lock(
            RU_CHECK_LOCK_KEY,
            RU_CHECK_LOCK_TTL_SEC,
        )
        if lock_client is None:
            return {"status": "skipped", "reason": "already_running"}

        batch_size = max(1, int(RU_CHECK_SETTINGS.get("batch_size", 15)))
        items = await SubRepo.get_ru_check_batch(limit=batch_size)
        if not items:
            return {"checked": 0, "updated": 0}

        check_res = await CheckHostRuChecker.check_batch(items)
        results = check_res.get("results") or []
        rate_limited = bool(check_res.get("rate_limited"))
        nodes_used = check_res.get("nodes_used") or []
        provider = str(check_res.get("provider") or "globalping")

        updated = await SubRepo.apply_ru_check_results(results) if results else 0
        full_alive_count = sum(1 for r in results if r.get("status") == "vpn_alive")
        partial_alive_count = sum(1 for r in results if r.get("status") in {"tcp_alive", "alive"})
        alive_count = full_alive_count + partial_alive_count
        timeout_count = sum(1 for r in results if r.get("status") in {"timeout", "vpn_timeout"})
        error_count = len(results) - alive_count - timeout_count

        logger.info(
            "RU check (%s) finished: checked=%s updated=%s full_alive=%s partial=%s timeout=%s err=%s rate_limited=%s",
            provider,
            len(results),
            updated,
            full_alive_count,
            partial_alive_count,
            timeout_count,
            error_count,
            rate_limited,
        )

        if results:
            nodes_label = ", ".join(n.split(".")[0] for n in nodes_used[:5]) or "RU ISP"
            provider_title = "Globalping RU ISP TLS" if provider == "globalping" else "check-host.net TCP"
            rl_note = f"\n⚠️ Достигнут лимит {provider}, пачка остановлена досрочно." if rate_limited else ""
            await Reporter.send_system_log(
                bot,
                (
                    f"🇷🇺 <b>RU Check ({provider_title})</b>\n"
                    f"Провайдеры: <code>{nodes_label}</code>\n"
                    f"Проверено: <b>{len(results)}</b> | Обновлено: <b>{updated}</b>\n"
                    f"✅ Прошли 2+ ISP (TLS): <b>{full_alive_count}</b> | 🟡 1 ISP: <b>{partial_alive_count}</b>\n"
                    f"🚫 Блок ТСПУ / таймаут: <b>{timeout_count}</b> | ❌ Ошибки: <b>{error_count}</b>"
                    f"{rl_note}"
                ),
            )

        return {
            "provider": provider,
            "checked": len(results),
            "updated": updated,
            "full_alive": full_alive_count,
            "alive": alive_count,
            "timeout": timeout_count,
            "errors": error_count,
            "rate_limited": rate_limited,
        }
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"RU check-host task failed: {e}")
        await Reporter.send_error(bot, f"RU check-host failed: {e}")
        raise
    finally:
        await release_redis_lock(RU_CHECK_LOCK_KEY, lock_client, lock_token)
        try:
            await bot.session.close()
        except Exception:
            pass
