import asyncio
import logging

import aiohttp

from config import config
from settings import CHECKER_SETTINGS

logger = logging.getLogger("CheckerAPI")


class CheckerAPI:
    _session: aiohttp.ClientSession | None = None
    _session_loop_id: int | None = None

    @classmethod
    async def get_session(cls) -> aiohttp.ClientSession:
        loop_id = id(asyncio.get_running_loop())
        if cls._session is not None and (cls._session.closed or cls._session_loop_id != loop_id):
            if not cls._session.closed and cls._session_loop_id == loop_id:
                await cls._session.close()
            cls._session = None

        if cls._session is None:
            timeout = aiohttp.ClientTimeout(
                total=float(CHECKER_SETTINGS.get("api_timeout", 45.0)),
                connect=float(CHECKER_SETTINGS.get("api_connect_timeout", 10.0)),
            )
            connector = aiohttp.TCPConnector(
                limit=int(CHECKER_SETTINGS.get("api_connector_limit", 32)),
                ttl_dns_cache=config.DNS_CACHE_TTL,
            )
            cls._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            cls._session_loop_id = loop_id
        return cls._session

    @staticmethod
    async def health_check() -> bool:
        try:
            session = await CheckerAPI.get_session()
            async with session.get(
                f"{config.CHECKER_URL}/",
                timeout=aiohttp.ClientTimeout(total=5.0),
            ) as resp:
                return resp.status == 200
        except Exception:
            return False

    @staticmethod
    async def check(config_url: str, skip_speed: bool = False) -> tuple:
        session = await CheckerAPI.get_session()
        try:
            payload: dict = {"config": config_url}
            if skip_speed:
                payload["skip_speed"] = True
            async with session.post(f"{config.CHECKER_URL}/check", json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json()

                    if "error" in data and not data.get("success", False):
                        err_msg = data.get("error", "Unknown Error")
                        if "Worker Busy" in err_msg and "SYS_ERR" not in err_msg:
                            err_msg = f"SYS_ERR: {err_msg}"
                        return False, "", 0, 0.0, False, False, err_msg

                    return (
                        data.get("success", False),
                        data.get("region", "🌍 UNK"),
                        data.get("latency", 9999),
                        data.get("speed_mbps", 0.0),
                        data.get("ai", False),
                        data.get("no_ads", False),
                        data.get("error", "OK"),
                    )
                if resp.status == 503:
                    return False, "", 0, 0.0, False, False, "SYS_ERR: Worker Busy (503)"
                return False, "", 0, 0.0, False, False, f"SYS_ERR: Service Error {resp.status}"

        except aiohttp.ClientConnectorError:
            return False, "", 0, 0.0, False, False, "SYS_ERR: Checker Service Offline"
        except asyncio.TimeoutError:
            return False, "", 0, 0.0, False, False, "SYS_ERR: Checker API Timeout"
        except Exception as e:
            return False, "", 0, 0.0, False, False, f"SYS_ERR: API Error: {str(e)}"

    @classmethod
    async def close(cls):
        if cls._session is not None:
            try:
                if not cls._session.closed:
                    await cls._session.close()
            except Exception:
                pass
            cls._session = None
            cls._session_loop_id = None
