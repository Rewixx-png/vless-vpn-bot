from aiogram import BaseMiddleware, Router
from aiogram.types import CallbackQuery, Message

from config import config
from handlers.admin.broadcast import router as broadcast_router
from handlers.admin.inventory import router as inventory_router
from handlers.admin.menu import router as menu_router
from handlers.admin.recheck import router as recheck_router
from handlers.admin.settings import router as settings_router
from handlers.admin.sources import router as sources_router
from handlers.admin.stable import router as stable_router
from handlers.admin.stats import router as stats_router
from handlers.admin.users import router as users_router


class AdminAuthMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.id not in config.ADMIN_IDS:
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⛔ Доступ запрещён", show_alert=True)
                except Exception:
                    pass
            return None
        return await handler(event, data)


admin_router = Router()
_auth_middleware = AdminAuthMiddleware()
admin_router.message.middleware(_auth_middleware)
admin_router.callback_query.middleware(_auth_middleware)

admin_router.include_router(menu_router)
admin_router.include_router(stats_router)
admin_router.include_router(inventory_router)
admin_router.include_router(broadcast_router)
admin_router.include_router(settings_router)
admin_router.include_router(recheck_router)
admin_router.include_router(users_router)
admin_router.include_router(stable_router)
admin_router.include_router(sources_router)
