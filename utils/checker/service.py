import asyncio
import gc
import logging
import os
import resource
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

if "uvloop" in sys.modules:
    del sys.modules["uvloop"]
asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())

import aiohttp
from aiohttp import web
from aiohttp_socks import ProxyConnector
import redis.asyncio as redis

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.append(str(BASE_DIR))

from config import config
from settings import CHECKER_SETTINGS
from utils.checker.geo_ip import GeoIP
from utils.checker.proxy_pool import ProxyPool, UpstreamProxy
from utils.checker.singbox_executor import (
    _get_semaphore as _get_singbox_semaphore,
    cleanup_singbox,
    cleanup_singbox_zombies,
    start_singbox,
)
from utils.checker.xray import XrayExecutor
from utils.redis_lock import close_redis_client

try:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
except Exception:
    pass

_redis_pool = None
_xray_semaphores: dict[int, asyncio.Semaphore] = {}
logger = logging.getLogger("CheckerService")

_AI_CACHE_VERSION = "v2"
_AI_STUDIO_BLOCK_URL_MARKERS = (
    "ai.google.dev/gemini-api/docs/available-regions",
    "/gemini-api/docs/available-regions",
)
_AI_STUDIO_BLOCK_TEXT_MARKERS = (
    "available regions for google ai studio and gemini api",
    "google ai studio is not available in your region",
    "you do not meet the minimum age requirement",
    "you haven't yet verified your age on your google account",
    "403 access restricted",
)
_AI_STUDIO_ALLOWED_URL_PREFIXES = (
    "https://aistudio.google.com",
    "https://accounts.google.com",
)
_AI_STUDIO_ALLOWED_REDIRECT_HOSTS = {
    "aistudio.google.com",
    "accounts.google.com",
}
_AI_STUDIO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_CONNECTIVITY_URL = str(CHECKER_SETTINGS.get("connectivity_url", "http://cp.cloudflare.com/generate_204"))
_DEEP_SPEED_URL = str(CHECKER_SETTINGS.get("deep_speed_url", "https://speed.cloudflare.com/__down?bytes=25000000"))
_QUICK_SPEED_URL = str(CHECKER_SETTINGS.get("quick_speed_url", "https://speed.cloudflare.com/__down?bytes=5000000"))
_RU_SPEED_URLS = tuple(
    CHECKER_SETTINGS.get(
        "ru_speed_urls",
        (
            "https://speed.cloudflare.com/__down?bytes=3000000",
            "https://speed.cloudflare.com/__down?bytes=5000000",
        ),
    )
)
_SPEED_PROBE_MAX_SEC = float(CHECKER_SETTINGS.get("speed_probe_max_sec", 4.0))
_GEO_PROBES = tuple(
    CHECKER_SETTINGS.get(
        "geo_probes",
        (
            "https://api.country.is/",
            "https://api.myip.com/",
            "https://ipwho.is/",
            "http://ip-api.com/json/?fields=countryCode,query",
            "https://api.ip.sb/geoip",
        ),
    )
)
_AD_DOMAINS = tuple(
    CHECKER_SETTINGS.get(
        "ad_domains",
        (
            "https://googleads.g.doubleclick.net/",
            "https://pagead2.googlesyndication.com/",
            "https://adservice.google.com/",
        ),
    )
)
_MAX_CONCURRENT_XRAY = max(1, int(CHECKER_SETTINGS.get("max_concurrent", 16)))
_AI_CHECK_MAX_LATENCY_MS = int(CHECKER_SETTINGS.get("ai_check_max_latency_ms", 1200))
_HY2_AI_CHECK_MAX_LATENCY_MS = int(CHECKER_SETTINGS.get("hy2_ai_check_max_latency_ms", 1500))
_AI_CHECK_TIMEOUT = float(CHECKER_SETTINGS.get("ai_check_timeout", 2.5))
_ADS_CHECK_TIMEOUT = float(CHECKER_SETTINGS.get("ads_check_timeout", 2.5))
_AI_CACHE_TTL = int(CHECKER_SETTINGS.get("ai_cache_ttl", 3600))
_ADS_CACHE_TTL = int(CHECKER_SETTINGS.get("ads_cache_ttl", 3600))
_ZOMBIE_CLEANUP_INTERVAL = max(30, int(CHECKER_SETTINGS.get("zombie_cleanup_interval", 120)))
_ZOMBIE_MAX_AGE = max(60, int(CHECKER_SETTINGS.get("zombie_max_age", 300)))
_DEFAULT_FALLBACK_SPEED = float(CHECKER_SETTINGS.get("default_fallback_speed_mbps", 30.0))


def _get_xray_semaphore() -> asyncio.Semaphore:
    loop_key = id(asyncio.get_running_loop())
    sem = _xray_semaphores.get(loop_key)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_XRAY)
        _xray_semaphores[loop_key] = sem
    return sem


async def get_redis_pool():
    global _redis_pool
    if _redis_pool is None:
        try:
            _redis_pool = redis.from_url(config.REDIS_URL)
        except Exception:
            pass
    return _redis_pool


def custom_exception_handler(loop, context):
    msg = context.get("message", "")
    if "Task was destroyed but it is pending" in str(msg):
        return
    if "Unknown child process pid" in str(msg):
        return
    loop.default_exception_handler(context)


async def cleanup_zombie_xrays():
    try:
        tmp_dir = Path("/tmp")
        while True:
            await asyncio.sleep(_ZOMBIE_CLEANUP_INTERVAL)
            try:
                XrayExecutor.cleanup_zombies(max_age_sec=_ZOMBIE_MAX_AGE)
                cleanup_singbox_zombies(max_age_sec=_ZOMBIE_MAX_AGE)

                current_time = time.time()
                for pattern in ("xray_*.json", "sb_*.json"):
                    for file_path in tmp_dir.glob(pattern):
                        try:
                            if file_path.is_file():
                                mtime = file_path.stat().st_mtime
                                if current_time - mtime > _ZOMBIE_MAX_AGE:
                                    file_path.unlink()
                        except Exception:
                            pass

                gc.collect()
            except Exception:
                pass
    except asyncio.CancelledError:
        pass


async def refresh_proxy_pool_loop():
    try:
        await ProxyPool.refresh(force=True)
    except Exception as e:
        logger.warning(f"ProxyPool initial refresh failed: {e}")

    try:
        while True:
            await asyncio.sleep(max(60, int(getattr(ProxyPool, "REFRESH_INTERVAL_SEC", 600))))
            try:
                await ProxyPool.refresh(force=True)
            except Exception as e:
                logger.warning(f"ProxyPool periodic refresh failed: {e}")
    except asyncio.CancelledError:
        pass


def _make_proxy_session(local_port: int) -> aiohttp.ClientSession:
    connector = ProxyConnector.from_url(f"socks5://127.0.0.1:{local_port}", rdns=True)
    return aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.DummyCookieJar(),
    )


async def check_connectivity(
    local_port: int,
    extra_timeout: float = 0.0,
    session: aiohttp.ClientSession | None = None,
) -> tuple[bool, int, str]:
    timeout_sec = max(3.0, min(float(config.CONNECTIVITY_TIMEOUT), 10.0)) + extra_timeout
    connect_sec = min(7.0, timeout_sec) if extra_timeout > 0 else min(
        float(CHECKER_SETTINGS.get("connect_timeout", 3.5)), timeout_sec
    )
    timeout = aiohttp.ClientTimeout(
        total=timeout_sec,
        connect=connect_sec,
        sock_read=min(5.0, timeout_sec),
    )

    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session
    try:
        start_time = time.monotonic()
        async with active_session.get(
            _CONNECTIVITY_URL,
            allow_redirects=False,
            timeout=timeout,
        ) as response:
            if response.status in {200, 204}:
                latency = int((time.monotonic() - start_time) * 1000)
                return True, latency, "OK"
            return False, 9999, f"Factor 4: HTTP {response.status}"
    except asyncio.TimeoutError:
        return False, 9999, "Factor 4: HTTP Timeout"
    except Exception as e:
        return False, 9999, f"Factor 4: Connectivity Failed ({str(e)})"
    finally:
        if own_session:
            await active_session.close()


def _is_reset_like_error(err: Exception) -> bool:
    if isinstance(err, ConnectionResetError):
        return True

    text = str(err or "").strip().lower()
    if not text:
        return False

    markers = (
        "connection reset",
        "reset by peer",
        "broken pipe",
        "connection aborted",
        "eof",
        "server disconnected",
    )
    return any(marker in text for marker in markers)


async def deep_traffic_test(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> tuple[bool, int, float, str]:
    warmup_sec = 1.5
    measure_sec = max(8.0, float(getattr(config, "SPEED_TEST_TIMEOUT", 10.0)))
    window_sec = 1.0
    min_windows = 2

    timeout = aiohttp.ClientTimeout(
        total=warmup_sec + measure_sec + 6.0,
        connect=5.0,
        sock_read=4.0,
    )

    window_speeds: list[float] = []
    first_byte_at: float | None = None

    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session
    try:
        connect_at = time.monotonic()
        async with active_session.get(
            _DEEP_SPEED_URL,
            allow_redirects=True,
            timeout=timeout,
        ) as response:
            if response.status != 200:
                return False, 9999, 0.0, f"Factor 4: Deep HTTP {response.status}"

            started = time.monotonic()
            window_start = started
            window_bytes = 0

            while True:
                now = time.monotonic()
                elapsed = now - started
                if elapsed > warmup_sec + measure_sec:
                    break

                try:
                    chunk = await asyncio.wait_for(
                        response.content.read(131072),
                        timeout=3.0,
                    )
                except asyncio.TimeoutError:
                    break

                if not chunk:
                    break

                if first_byte_at is None:
                    first_byte_at = now

                if elapsed >= warmup_sec:
                    window_bytes += len(chunk)
                    win_elapsed = now - window_start
                    if win_elapsed >= window_sec:
                        window_speeds.append(
                            (window_bytes * 8) / (win_elapsed * 1_000_000)
                        )
                        window_start = now
                        window_bytes = 0
                else:
                    window_start = now
                    window_bytes = 0

    except asyncio.TimeoutError:
        if len(window_speeds) < min_windows:
            return False, 9999, 0.0, "Factor 4: Deep Traffic Timeout"
    except Exception as e:
        if _is_reset_like_error(e):
            return False, 9999, 0.0, "Factor 4: Deep Traffic Reset"
        return False, 9999, 0.0, f"Factor 4: Deep Traffic Failed ({str(e)})"
    finally:
        if own_session:
            await active_session.close()

    if len(window_speeds) < min_windows:
        return False, 9999, 0.0, "Factor 4: Deep Traffic Too Short"

    latency_ms = max(1, int((first_byte_at - connect_at) * 1000)) if first_byte_at else 9999
    window_speeds.sort()
    speed_mbps = window_speeds[len(window_speeds) // 2]
    return True, latency_ms, max(1.0, round(speed_mbps, 2)), "OK"


async def _run_speed_probe(
    local_port: int,
    urls: tuple[str, ...],
    total_timeout: float,
    session: aiohttp.ClientSession | None = None,
) -> float:
    timeout = aiohttp.ClientTimeout(total=total_timeout, connect=4.0, sock_read=4.0)
    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session

    try:
        for url in urls:
            try:
                async with active_session.get(url, allow_redirects=True, timeout=timeout) as response:
                    if response.status not in (200, 204):
                        continue

                    start_time = None
                    total_bytes = 0

                    while True:
                        try:
                            chunk = await asyncio.wait_for(
                                response.content.read(65536), timeout=3.0
                            )
                        except asyncio.TimeoutError:
                            break
                        if not chunk:
                            break
                        if start_time is None:
                            start_time = time.monotonic()
                        total_bytes += len(chunk)

                        if start_time and (time.monotonic() - start_time > _SPEED_PROBE_MAX_SEC):
                            break

                    if start_time and total_bytes > 0:
                        duration = time.monotonic() - start_time
                        if duration > 0.01:
                            speed_mbps = (total_bytes * 8) / (duration * 1_000_000)
                            return round(max(1.0, speed_mbps), 2)
            except Exception:
                continue
    finally:
        if own_session:
            await active_session.close()

    return 0.0


async def _ru_speed_probe(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> float:
    return await _run_speed_probe(local_port, _RU_SPEED_URLS, total_timeout=8.0, session=session)


async def quick_speed_probe(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> float:
    return await _run_speed_probe(local_port, (_QUICK_SPEED_URL,), total_timeout=6.0, session=session)


async def _classify_vless_failure_with_proxy_recheck(
    upstream_proxy: UpstreamProxy,
    factor_error: str,
) -> str:
    proxy_ok, proxy_err = await ProxyPool.probe_proxy(upstream_proxy, force=True)
    if proxy_ok:
        return factor_error

    ProxyPool.mark_bad(upstream_proxy)
    return f"SYS_ERR: RU Proxy Dead ({proxy_err})"


async def probe_geoip(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> dict:
    timeout = aiohttp.ClientTimeout(total=5.0, connect=3.0)
    result = {"region": "🌍 UNK", "ip": None}

    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session
    try:
        for url in _GEO_PROBES:
            try:
                async with active_session.get(url, allow_redirects=True, timeout=timeout) as response:
                    if response.status == 200:
                        data = await response.json(content_type=None)
                        code = (
                            data.get("countryCode")
                            or data.get("country_code")
                            or data.get("country_iso")
                            or (
                                data.get("country")
                                if isinstance(data.get("country"), str)
                                and len(data.get("country", "")) == 2
                                else None
                            )
                        )
                        ip = data.get("query") or data.get("ip")
                        if code:
                            result["region"] = GeoIP.code_to_region(code)
                        if ip:
                            result["ip"] = ip
                        return result
            except Exception:
                continue
    except Exception:
        pass
    finally:
        if own_session:
            await active_session.close()
    return result


def _normalize_probe_text(value: str) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _get_allowed_redirect_target(current_url: str, location: str | None) -> str | None:
    target = str(location or "").strip()
    if not target:
        return None

    resolved = urljoin(current_url, target)
    parsed = urlparse(resolved)
    host = str(parsed.netloc or "").strip().lower()
    if parsed.scheme != "https" or host not in _AI_STUDIO_ALLOWED_REDIRECT_HOSTS:
        return None

    return resolved


def _is_ai_studio_response_usable(
    status: int,
    visited_urls: list[str],
    body_text: str,
) -> bool:
    normalized_urls = [_normalize_probe_text(url) for url in visited_urls if url]
    normalized_body = _normalize_probe_text(body_text)

    if status == 403:
        return False

    if any(
        marker in url
        for url in normalized_urls
        for marker in _AI_STUDIO_BLOCK_URL_MARKERS
    ):
        return False

    if any(marker in normalized_body for marker in _AI_STUDIO_BLOCK_TEXT_MARKERS):
        return False

    return any(
        url.startswith(prefix)
        for url in normalized_urls
        for prefix in _AI_STUDIO_ALLOWED_URL_PREFIXES
    )


async def check_ai_availability(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> bool:
    timeout = aiohttp.ClientTimeout(total=5.0)
    openai_ok = False
    google_ok = False

    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session
    try:
        try:
            async with active_session.get(
                "https://api.openai.com/v1/models",
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status in [200, 401, 403]:
                    openai_ok = True
        except Exception:
            pass

        if not openai_ok:
            return False

        try:
            current_url = "https://aistudio.google.com/"
            visited_urls: list[str] = []
            max_redirects = 4

            for _ in range(max_redirects + 1):
                async with active_session.get(
                    current_url,
                    allow_redirects=False,
                    headers=_AI_STUDIO_HEADERS,
                    timeout=timeout,
                ) as resp:
                    response_url = str(resp.url)
                    visited_urls.append(response_url)

                    if resp.status in {301, 302, 303, 307, 308}:
                        redirect_target = _get_allowed_redirect_target(
                            current_url=response_url,
                            location=resp.headers.get("Location"),
                        )
                        if not redirect_target:
                            break
                        current_url = redirect_target
                        continue

                    body_text = await resp.text(errors="ignore")
                    if _is_ai_studio_response_usable(
                        status=resp.status,
                        visited_urls=visited_urls,
                        body_text=body_text[:12000],
                    ):
                        google_ok = True
                    break
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if own_session:
            await active_session.close()

    return openai_ok and google_ok


async def check_no_ads(
    local_port: int,
    session: aiohttp.ClientSession | None = None,
) -> bool:
    timeout = aiohttp.ClientTimeout(total=4.0, connect=2.0)
    fails = 0
    own_session = session is None
    active_session = _make_proxy_session(local_port) if own_session else session
    try:
        for domain in _AD_DOMAINS:
            try:
                async with active_session.get(
                    domain,
                    allow_redirects=False,
                    timeout=timeout,
                ) as resp:
                    if resp.status in [200, 301, 302, 400, 403, 404]:
                        return False
            except Exception:
                fails += 1
    except Exception:
        fails = len(_AD_DOMAINS)
    finally:
        if own_session:
            await active_session.close()

    return fails == len(_AD_DOMAINS)


async def _populate_ai_and_ads(
    local_port: int,
    session: aiohttp.ClientSession,
    ip: str | None,
    response_data: dict,
    ai_timeout: float,
    ads_timeout: float,
) -> None:
    r_client = await get_redis_pool()
    cached_ai = None
    cached_ads = None

    if ip and r_client:
        try:
            vals = await r_client.mget(
                [f"chk:ai:{_AI_CACHE_VERSION}:{ip}", f"chk:ads:{ip}"]
            )
            if vals[0] is not None:
                cached_ai = vals[0].decode() == "1"
            if vals[1] is not None:
                cached_ads = vals[1].decode() == "1"
        except Exception:
            pass

    async def _probe_ai() -> bool:
        try:
            return await asyncio.wait_for(
                check_ai_availability(local_port, session=session),
                timeout=ai_timeout,
            )
        except Exception:
            return False

    async def _probe_ads() -> bool:
        try:
            return await asyncio.wait_for(
                check_no_ads(local_port, session=session),
                timeout=ads_timeout,
            )
        except Exception:
            return False

    if cached_ai is None and cached_ads is None:
        ai_res, ads_res = await asyncio.gather(_probe_ai(), _probe_ads())
        response_data["ai"] = ai_res
        response_data["no_ads"] = ads_res
    else:
        response_data["ai"] = cached_ai if cached_ai is not None else await _probe_ai()
        response_data["no_ads"] = cached_ads if cached_ads is not None else await _probe_ads()

    if ip and r_client:
        try:
            if cached_ai is None:
                await r_client.setex(
                    f"chk:ai:{_AI_CACHE_VERSION}:{ip}",
                    _AI_CACHE_TTL,
                    "1" if response_data["ai"] else "0",
                )
            if cached_ads is None:
                await r_client.setex(
                    f"chk:ads:{ip}",
                    _ADS_CACHE_TTL,
                    "1" if response_data["no_ads"] else "0",
                )
        except Exception:
            pass


async def check_hy2(config_url: str, skip_speed: bool) -> dict:
    response_data = {
        "success": False,
        "region": "🌍 UNK",
        "latency": 9999,
        "speed_mbps": 0.0,
        "ai": False,
        "no_ads": False,
        "error": "Init",
    }
    process = None
    cfg_path = None
    async with _get_singbox_semaphore():
        try:
            process, local_port, cfg_path = await start_singbox(config_url)
            if not process:
                response_data["error"] = cfg_path or "SYS_ERR: sing-box failed"
                return response_data

            async with _make_proxy_session(local_port) as proxy_session:
                is_alive, latency, err = await check_connectivity(
                    local_port,
                    extra_timeout=float(CHECKER_SETTINGS.get("hy2_extra_timeout", 2.0)),
                    session=proxy_session,
                )
                if not is_alive:
                    response_data["error"] = err
                    return response_data

                response_data["latency"] = latency

                if not skip_speed:
                    speed = await _ru_speed_probe(local_port, session=proxy_session)
                    if speed <= 0.0:
                        speed = await quick_speed_probe(local_port, session=proxy_session)
                    response_data["speed_mbps"] = max(1.0, speed) if speed > 0 else _DEFAULT_FALLBACK_SPEED
                else:
                    response_data["speed_mbps"] = _DEFAULT_FALLBACK_SPEED

                geo_info = await probe_geoip(local_port, session=proxy_session)
                response_data["region"] = geo_info["region"]
                ip = geo_info.get("ip")

                if latency < _HY2_AI_CHECK_MAX_LATENCY_MS:
                    await _populate_ai_and_ads(
                        local_port=local_port,
                        session=proxy_session,
                        ip=ip,
                        response_data=response_data,
                        ai_timeout=max(_AI_CHECK_TIMEOUT, 3.0),
                        ads_timeout=max(_ADS_CHECK_TIMEOUT, 3.0),
                    )

            response_data["success"] = True
            response_data["error"] = "OK"

        except Exception as e:
            response_data["error"] = f"SYS_ERR: HY2 Checker Exception ({e})"
        finally:
            await cleanup_singbox(process, cfg_path)

    return response_data


async def check_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    config_url = data.get("config")
    if not config_url:
        return web.json_response({"error": "No config provided"}, status=400)

    skip_speed = bool(data.get("skip_speed", False))

    scheme = config_url.split("://", 1)[0].lower() if "://" in config_url else ""
    if scheme in ("hy2", "hysteria2", "tuic"):
        return web.json_response(await check_hy2(config_url, skip_speed))

    process = None
    config_path = None
    local_port = 0
    upstream_proxy: UpstreamProxy | None = None
    use_ru_proxy_chain = bool(getattr(config, "CHECKER_USE_RU_PROXY_CHAIN", False))

    response_data = {
        "success": False,
        "region": "🌍 UNK",
        "latency": 9999,
        "speed_mbps": 0.0,
        "ai": False,
        "no_ads": False,
        "error": "Init",
    }

    async with _get_xray_semaphore():
        try:
            if use_ru_proxy_chain:
                upstream_proxy, proxy_err = await ProxyPool.acquire_working_proxy(max_attempts=6)
                if not upstream_proxy:
                    err_text = str(proxy_err or "SYS_ERR: RU Proxy Pool Empty")
                    if not err_text.startswith("SYS_ERR"):
                        err_text = f"SYS_ERR: {err_text}"
                    response_data["error"] = err_text
                    return web.json_response(response_data)

            process, local_port, config_path = await XrayExecutor.start_xray(
                config_url,
                upstream_proxy=(upstream_proxy.to_xray_dict() if upstream_proxy else None),
            )

            if not process:
                err_text = str(config_path or "SYS_ERR: Checker Init Failed")
                if "SYS_ERR" not in err_text and (
                    "Xray Crashed" in err_text
                    or "Port Bind Timeout" in err_text
                    or "Worker Busy" in err_text
                ):
                    err_text = f"SYS_ERR: {err_text}"
                response_data["error"] = err_text
                return web.json_response(response_data)

            async with _make_proxy_session(local_port) as proxy_session:
                extra_timeout = (
                    float(CHECKER_SETTINGS.get("ru_extra_timeout", 5.0))
                    if use_ru_proxy_chain
                    else 0.0
                )
                is_alive, latency, error_msg = await check_connectivity(
                    local_port,
                    extra_timeout=extra_timeout,
                    session=proxy_session,
                )

                if not is_alive:
                    if use_ru_proxy_chain and upstream_proxy:
                        classified_err = await _classify_vless_failure_with_proxy_recheck(
                            upstream_proxy,
                            error_msg,
                        )
                    else:
                        classified_err = error_msg
                    response_data["error"] = classified_err
                    return web.json_response(response_data)

                deep_latency = latency
                deep_speed = 0.0
                geo_info = None
                if not skip_speed:
                    if use_ru_proxy_chain:
                        deep_speed = await _ru_speed_probe(local_port, session=proxy_session)
                        if deep_speed <= 0.0:
                            probe_ok, probe_err = await ProxyPool.probe_proxy(
                                upstream_proxy, force=True
                            )
                            if not probe_ok:
                                ProxyPool.mark_bad(upstream_proxy)
                                response_data["error"] = f"SYS_ERR: RU Proxy Dead ({probe_err})"
                                return web.json_response(response_data)
                            response_data["error"] = "Factor 4: RU Speed Test Failed"
                            return web.json_response(response_data)
                    else:
                        deep_speed, geo_info = await asyncio.gather(
                            quick_speed_probe(local_port, session=proxy_session),
                            probe_geoip(local_port, session=proxy_session),
                        )

                if deep_speed <= 0.0:
                    deep_speed = _DEFAULT_FALLBACK_SPEED if skip_speed else 1.0

                response_data["success"] = True
                response_data["latency"] = latency
                if not isinstance(response_data["latency"], int) or response_data["latency"] <= 0:
                    response_data["latency"] = deep_latency
                response_data["speed_mbps"] = max(1.0, float(deep_speed or 1.0))
                response_data["rkn_mode"] = "ru_proxy" if use_ru_proxy_chain else "ru_direct"
                response_data["error"] = "OK"

                if geo_info is None:
                    geo_info = await probe_geoip(local_port, session=proxy_session)
                response_data["region"] = geo_info["region"]
                ip = geo_info.get("ip")

                if latency < _AI_CHECK_MAX_LATENCY_MS:
                    await _populate_ai_and_ads(
                        local_port=local_port,
                        session=proxy_session,
                        ip=ip,
                        response_data=response_data,
                        ai_timeout=_AI_CHECK_TIMEOUT,
                        ads_timeout=_ADS_CHECK_TIMEOUT,
                    )

        except Exception as e:
            response_data["success"] = False
            response_data["error"] = f"SYS_ERR: Checker Handler Exception ({str(e)})"
        finally:
            await XrayExecutor.cleanup(process, config_path)

    return web.json_response(response_data)


async def health_check(request):
    return web.Response(text="OK")


async def start_background_tasks(app):
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(custom_exception_handler)
    app["cleanup_task"] = asyncio.create_task(cleanup_zombie_xrays())
    if bool(getattr(config, "CHECKER_USE_RU_PROXY_CHAIN", False)):
        app["proxy_pool_task"] = asyncio.create_task(refresh_proxy_pool_loop())


async def cleanup_background_tasks(app):
    global _redis_pool
    for task_key in ("cleanup_task", "proxy_pool_task"):
        task = app.get(task_key)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except Exception:
                pass
    await close_redis_client(_redis_pool)
    _redis_pool = None
    await GeoIP.close()


def app_factory():
    asyncio.run(GeoIP.initialize())
    app = web.Application()
    app.router.add_post("/check", check_handler)
    app.router.add_get("/", health_check)
    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(cleanup_background_tasks)
    return app


def main():
    app = app_factory()
    web.run_app(app, host="0.0.0.0", port=config.CHECKER_PORT, shutdown_timeout=10)


if __name__ == "__main__":
    if os.name != "nt":
        main()
