import asyncio
import logging
from datetime import datetime, timezone

import redis.asyncio as redis
from aiogram import Bot

from config import config, make_bot
from database.repo import UserRepo
from settings import BOT_SETTINGS
from utils.redis_lock import close_redis_client

logger = logging.getLogger("SmartAlerts")

_ADDS_REDIS_KEY = "smart_alerts:adds"
_DROPS_REDIS_KEY = "smart_alerts:drops"
_MIN_ADDED_THRESHOLD = int(BOT_SETTINGS.get("smart_alert_min_added", 20))


class SmartAlerts:
    _accumulated_adds: dict[str, int] = {}
    _accumulated_drops: set[str] = set()
    _locks: dict[int, asyncio.Lock] = {}

    @classmethod
    def _get_lock(cls) -> asyncio.Lock:
        loop_key = id(asyncio.get_running_loop())
        lock = cls._locks.get(loop_key)
        if lock is None:
            lock = asyncio.Lock()
            cls._locks[loop_key] = lock
        return lock

    @classmethod
    async def process_changes(cls, old_counts: dict, new_counts: dict):
        all_regions = set(old_counts.keys()).union(set(new_counts.keys()))
        adds_delta: dict[str, int] = {}
        drops_delta: set[str] = set()

        for region in all_regions:
            if "UNK" in region.upper():
                continue

            old_c = old_counts.get(region, 0)
            new_c = new_counts.get(region, 0)

            if old_c > 0 and new_c == 0:
                drops_delta.add(region)
                logger.info(f"📉 Region {region} marked as down (accumulated)")

            added = new_c - old_c
            if added >= _MIN_ADDED_THRESHOLD:
                adds_delta[region] = adds_delta.get(region, 0) + added
                logger.info(f"📈 Added {added} servers in {region} (accumulated)")

        if not adds_delta and not drops_delta:
            return

        # Persist in Redis so Celery workers and the Bot process share daily digest state.
        persisted = False
        r_client = None
        try:
            r_client = redis.from_url(config.REDIS_URL, decode_responses=True)
            pipe = r_client.pipeline()
            for region, added in adds_delta.items():
                pipe.hincrby(_ADDS_REDIS_KEY, region, int(added))
            if drops_delta:
                pipe.sadd(_DROPS_REDIS_KEY, *drops_delta)
            await pipe.execute()
            persisted = True
        except Exception as e:
            logger.warning(f"SmartAlerts Redis persist fallback to memory: {e}")
        finally:
            await close_redis_client(r_client)

        if not persisted:
            async with cls._get_lock():
                for region, added in adds_delta.items():
                    cls._accumulated_adds[region] = cls._accumulated_adds.get(region, 0) + added
                cls._accumulated_drops.update(drops_delta)

    @classmethod
    async def _pop_accumulated(cls) -> tuple[dict[str, int], set[str]]:
        adds: dict[str, int] = {}
        drops: set[str] = set()

        r_client = None
        try:
            r_client = redis.from_url(config.REDIS_URL, decode_responses=True)
            pipe = r_client.pipeline()
            pipe.hgetall(_ADDS_REDIS_KEY)
            pipe.smembers(_DROPS_REDIS_KEY)
            pipe.delete(_ADDS_REDIS_KEY, _DROPS_REDIS_KEY)
            raw_adds, raw_drops, _ = await pipe.execute()
            if isinstance(raw_adds, dict):
                for region, count_str in raw_adds.items():
                    try:
                        adds[str(region)] = int(count_str)
                    except Exception:
                        pass
            if isinstance(raw_drops, set):
                drops.update(str(r) for r in raw_drops)
        except Exception as e:
            logger.warning(f"SmartAlerts Redis pop failed, using memory: {e}")
        finally:
            await close_redis_client(r_client)

        async with cls._get_lock():
            for region, count in cls._accumulated_adds.items():
                adds[region] = adds.get(region, 0) + count
            drops.update(cls._accumulated_drops)
            cls._accumulated_adds.clear()
            cls._accumulated_drops.clear()

        return adds, drops

    @classmethod
    async def send_daily_digest(cls, bot: Bot | None = None):
        accumulated_adds, accumulated_drops = await cls._pop_accumulated()

        if not accumulated_adds and not accumulated_drops:
            logger.info("📭 No notifications to send in daily digest")
            return

        all_users = await UserRepo.get_all_users()
        all_ids = {
            int(u.id) if hasattr(u, "id") else int(u)
            for u in all_users
            if (getattr(u, "id", None) if hasattr(u, "id") else u)
        }

        if not all_ids:
            logger.warning("⚠️ No users to notify")
            return

        messages = [
            "🚀 <b>Ежедневная сводка по серверам</b>\n",
            f"📅 <i>{datetime.now(timezone.utc).strftime('%d.%m.%Y')}</i>\n",
            "━" * 20 + "\n\n",
        ]

        if accumulated_adds:
            total_added = sum(accumulated_adds.values())
            messages.append(f"📈 <b>Добавлено серверов:</b> {total_added}\n\n")

            sorted_regions = sorted(accumulated_adds.items(), key=lambda x: x[1], reverse=True)
            for region, count in sorted_regions:
                messages.append(f"  • {region}: +{count} серверов\n")
            messages.append("\n")

        if accumulated_drops:
            messages.append(f"⚠️ <b>Стали недоступны регионы:</b> {len(accumulated_drops)}\n\n")
            for region in sorted(accumulated_drops):
                messages.append(f"  • {region}\n")
            messages.append("\n")

        messages.append("━" * 20 + "\n")
        messages.append("💡 <i>Обновите подписку в вашем приложении для получения новых серверов</i>")

        max_length = 3500
        message_parts = []
        current_part = ""

        for line in messages:
            if len(current_part) + len(line) > max_length:
                message_parts.append(current_part)
                current_part = line
            else:
                current_part += line

        if current_part:
            message_parts.append(current_part)

        if bot is None:
            bot = make_bot()
            close_bot = True
        else:
            close_bot = False

        try:
            sent_count = 0
            failed_count = 0

            for user_id in all_ids:
                try:
                    for part in message_parts:
                        await bot.send_message(user_id, part, parse_mode="HTML")
                        await asyncio.sleep(0.05)
                    sent_count += 1
                except Exception as e:
                    logger.debug(f"Failed to send digest to {user_id}: {e}")
                    failed_count += 1

            logger.info(f"📬 Daily digest sent: {sent_count} users, {failed_count} failed")
        finally:
            if close_bot:
                await bot.session.close()
