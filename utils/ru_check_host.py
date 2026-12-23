import asyncio
import logging
import time
import urllib.parse
from typing import Any

import aiohttp

from settings import RU_CHECK_SETTINGS
from utils.checker import VlessChecker

logger = logging.getLogger("RuCheckHost")


class CheckHostRateLimitError(Exception):
    pass


class CheckHostRuChecker:
    API_BASE = str(RU_CHECK_SETTINGS.get("api_base", "https://check-host.net")).rstrip("/")
    FALLBACK_NODES = tuple(
        RU_CHECK_SETTINGS.get(
            "fallback_nodes",
            (
                "ru1.node.check-host.net",
                "ru2.node.check-host.net",
                "ru3.node.check-host.net",
                "ru4.node.check-host.net",
                "ru5.node.check-host.net",
            ),
        )
    )
    NODES_PER_CHECK = max(1, int(RU_CHECK_SETTINGS.get("nodes_per_check", 2)))
    NODES_CACHE_TTL = int(RU_CHECK_SETTINGS.get("nodes_cache_ttl", 3600))
    POLL_INITIAL_DELAY = float(RU_CHECK_SETTINGS.get("poll_initial_delay_sec", 2.5))
    POLL_RETRY_DELAY = float(RU_CHECK_SETTINGS.get("poll_retry_delay_sec", 2.0))
    POLL_MAX_ATTEMPTS = max(1, int(RU_CHECK_SETTINGS.get("poll_max_attempts", 3)))
    BETWEEN_ITEMS_DELAY = float(RU_CHECK_SETTINGS.get("between_items_delay_sec", 2.5))
    REQUEST_TIMEOUT = float(RU_CHECK_SETTINGS.get("request_timeout_sec", 12.0))

    _cached_nodes: list[str] = []
    _cached_nodes_at: float = 0.0
    _node_cursor: int = 0

    _HEADERS = {
        "Accept": "application/json",
        "User-Agent": "vless-vpn-bot-ru-checker/1.0",
    }

    @staticmethod
    def format_host_port(host: str, port: int) -> str:
        clean_host = str(host or "").strip().strip("[]")
        if ":" in clean_host:
            return f"[{clean_host}]:{int(port)}"
        return f"{clean_host}:{int(port)}"

    @staticmethod
    def parse_check_result(raw_result: Any) -> tuple[str | None, int | None, str | None]:
        """Parse check-host.net /check-result/{id} JSON payload.

        Returns `(status, latency_ms, error)`.
        If all nodes are still pending (`None`), returns `(None, None, None)`.
        """
        if not isinstance(raw_result, dict) or not raw_result:
            return None, None, None

        latencies_ms: list[int] = []
        errors: list[str] = []
        pending_count = 0

        for node_name, node_payload in raw_result.items():
            if node_payload is None:
                pending_count += 1
                continue

            entries = node_payload if isinstance(node_payload, list) else [node_payload]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if "error" in entry and entry["error"]:
                    errors.append(f"{node_name.split('.')[0]}: {str(entry['error']).strip()}")
                elif "time" in entry and entry["time"] is not None:
                    try:
                        ms = max(1, int(round(float(entry["time"]) * 1000)))
                        latencies_ms.append(ms)
                    except Exception:
                        pass

        if latencies_ms:
            return "tcp_alive", min(latencies_ms), None

        if pending_count > 0 and not errors:
            return None, None, None

        if errors:
            combined = "; ".join(errors)[:300]
            lower = combined.lower()
            if "timed out" in lower or "timeout" in lower:
                return "timeout", None, combined
            return "error", None, combined

        return None, None, None

    @classmethod
    async def get_ru_nodes(cls, session: aiohttp.ClientSession) -> list[str]:
        now = time.monotonic()
        if cls._cached_nodes and (now - cls._cached_nodes_at) < cls.NODES_CACHE_TTL:
            return list(cls._cached_nodes)

        try:
            async with session.get(f"{cls.API_BASE}/nodes/hosts") as resp:
                if resp.status == 200:
                    payload = await resp.json(content_type=None)
                    nodes_map = payload.get("nodes") if isinstance(payload, dict) else None
                    if isinstance(nodes_map, dict):
                        ru_nodes = sorted(
                            node_id
                            for node_id, meta in nodes_map.items()
                            if isinstance(meta, dict)
                            and isinstance(meta.get("location"), list)
                            and meta["location"]
                            and str(meta["location"][0]).lower() == "ru"
                        )
                        if ru_nodes:
                            cls._cached_nodes = ru_nodes
                            cls._cached_nodes_at = now
                            return list(ru_nodes)
        except Exception as e:
            logger.warning(f"Failed to fetch check-host.net RU nodes: {e}")

        return list(cls.FALLBACK_NODES)

    @classmethod
    def _pick_nodes(cls, available_nodes: list[str]) -> list[str]:
        if not available_nodes:
            return list(cls.FALLBACK_NODES[: cls.NODES_PER_CHECK])

        count = min(cls.NODES_PER_CHECK, len(available_nodes))
        chosen = []
        for _ in range(count):
            chosen.append(available_nodes[cls._node_cursor % len(available_nodes)])
            cls._node_cursor += 1
        return chosen

    @classmethod
    async def check_endpoint(
        cls,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        nodes: list[str],
    ) -> tuple[str, int | None, str | None]:
        target = cls.format_host_port(host, port)
        params: list[tuple[str, str]] = [("host", target)]
        for node in nodes:
            params.append(("node", node))

        query = urllib.parse.urlencode(params)
        init_url = f"{cls.API_BASE}/check-tcp?{query}"

        async with session.get(init_url) as resp:
            if resp.status == 429:
                raise CheckHostRateLimitError("check-host.net rate limit (429)")
            if resp.status != 200:
                return "error", None, f"check_host_http_{resp.status}"
            init_data = await resp.json(content_type=None)

        if not isinstance(init_data, dict) or not init_data.get("request_id"):
            err = init_data.get("error") if isinstance(init_data, dict) else "invalid_response"
            return "error", None, f"check_host_init:{err}"

        request_id = str(init_data["request_id"])
        result_url = f"{cls.API_BASE}/check-result/{request_id}"

        await asyncio.sleep(cls.POLL_INITIAL_DELAY)

        last_status: tuple[str | None, int | None, str | None] = (None, None, None)
        for attempt in range(cls.POLL_MAX_ATTEMPTS):
            async with session.get(result_url) as resp:
                if resp.status == 429:
                    raise CheckHostRateLimitError("check-host.net result rate limit (429)")
                if resp.status == 200:
                    raw = await resp.json(content_type=None)
                    parsed = cls.parse_check_result(raw)
                    if parsed[0] == "tcp_alive":
                        return parsed[0], parsed[1], parsed[2]
                    if parsed[0] is not None:
                        last_status = parsed
                        # Wait one more poll only if some nodes are still pending
                        if not isinstance(raw, dict) or all(v is not None for v in raw.values()):
                            return parsed[0], parsed[1], parsed[2]
            if attempt < cls.POLL_MAX_ATTEMPTS - 1:
                await asyncio.sleep(cls.POLL_RETRY_DELAY)

        if last_status[0] is not None:
            return last_status[0], last_status[1], last_status[2]
        return "timeout", None, "check_host_poll_timeout"

    @classmethod
    async def check_batch(cls, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"results": [], "rate_limited": False, "nodes_used": []}

        timeout = aiohttp.ClientTimeout(total=cls.REQUEST_TIMEOUT, connect=6.0)
        results: list[dict[str, Any]] = []
        rate_limited = False
        nodes_used: set[str] = set()

        async with aiohttp.ClientSession(
            timeout=timeout,
            headers=cls._HEADERS,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            available_nodes = await cls.get_ru_nodes(session)

            for idx, item in enumerate(items):
                sub_id = int(item.get("id") or 0)
                url = str(item.get("url") or "").strip()
                if not sub_id or not url:
                    continue

                parsed = VlessChecker.parse_config(url)
                if not parsed:
                    results.append(
                        {
                            "id": sub_id,
                            "status": "unsupported",
                            "latency_ms": None,
                            "error": "parse_failed",
                        }
                    )
                    continue

                host = str(parsed.get("server") or "").strip()
                port = int(parsed.get("port") or 0)
                if not host or port < 1 or port > 65535:
                    results.append(
                        {
                            "id": sub_id,
                            "status": "unsupported",
                            "latency_ms": None,
                            "error": "invalid_host_port",
                        }
                    )
                    continue

                nodes = cls._pick_nodes(available_nodes)
                nodes_used.update(nodes)

                try:
                    status, latency_ms, err = await cls.check_endpoint(
                        session=session,
                        host=host,
                        port=port,
                        nodes=nodes,
                    )
                    results.append(
                        {
                            "id": sub_id,
                            "status": status,
                            "latency_ms": latency_ms,
                            "error": err,
                        }
                    )
                except CheckHostRateLimitError:
                    rate_limited = True
                    logger.warning("check-host.net rate limit hit; stopping batch early")
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    results.append(
                        {
                            "id": sub_id,
                            "status": "error",
                            "latency_ms": None,
                            "error": str(e)[:250],
                        }
                    )

                if idx < len(items) - 1:
                    await asyncio.sleep(cls.BETWEEN_ITEMS_DELAY)

        return {
            "results": results,
            "rate_limited": rate_limited,
            "nodes_used": sorted(nodes_used),
        }
