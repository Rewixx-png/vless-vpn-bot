import asyncio
import logging
import os
import time
import urllib.parse
from typing import Any

import aiohttp

from settings import RU_CHECK_SETTINGS
from utils.checker import VlessChecker

logger = logging.getLogger("RuCheckHost")


class CheckHostRateLimitError(Exception):
    pass


class GlobalpingRateLimitError(Exception):
    pass


class CheckHostRuChecker:
    """Free 24/7 RU reachability checker.

    Primary provider: Globalping.io (`https://api.globalping.io/v1`) running real
    HTTPS/TLS handshakes (exact target host, port, and SNI) from Russian residential
    and telecom ISP probes (MTS, Rostelecom, Vimpelcom/Beeline, ER-Telecom/Dom.ru)
    to detect actual TSPU/DPI TLS blocks.

    Fallback provider: check-host.net Russian TCP nodes.
    """

    PROVIDER = str(RU_CHECK_SETTINGS.get("provider", "globalping")).strip().lower()
    GLOBALPING_API_BASE = str(
        RU_CHECK_SETTINGS.get("globalping_api_base", "https://api.globalping.io/v1")
    ).rstrip("/")
    GLOBALPING_ISP_PAIRS = tuple(
        RU_CHECK_SETTINGS.get(
            "globalping_isp_pairs",
            (
                (
                    {"country": "RU", "asn": 8359, "limit": 1},   # MTS
                    {"country": "RU", "asn": 12389, "limit": 1},  # Rostelecom
                ),
                (
                    {"country": "RU", "asn": 3216, "limit": 1},   # Vimpelcom (Beeline)
                    {"country": "RU", "network": "ER-Telecom Holding", "limit": 1},  # Dom.ru
                ),
            ),
        )
    )
    GLOBALPING_POLL_INITIAL = float(RU_CHECK_SETTINGS.get("globalping_poll_initial_sec", 9.0))
    GLOBALPING_POLL_RETRY = float(RU_CHECK_SETTINGS.get("globalping_poll_retry_sec", 4.0))
    GLOBALPING_POLL_MAX_ATTEMPTS = max(1, int(RU_CHECK_SETTINGS.get("globalping_poll_max_attempts", 2)))
    GLOBALPING_POST_CONCURRENCY = max(1, int(RU_CHECK_SETTINGS.get("globalping_post_concurrency", 5)))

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
    REQUEST_TIMEOUT = float(RU_CHECK_SETTINGS.get("request_timeout_sec", 15.0))

    _cached_nodes: list[str] = []
    _cached_nodes_at: float = 0.0
    _node_cursor: int = 0
    _gp_pair_cursor: int = 0

    _HEADERS = {
        "Accept": "application/json",
        "User-Agent": "vless-vpn-bot-ru-checker/2.0",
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

    @staticmethod
    def parse_globalping_result(
        payload: Any,
        require_tls: bool = True,
    ) -> tuple[str | None, int | None, str | None, list[str], bool]:
        """Parse Globalping `/v1/measurements/{id}` payload.

        Returns `(status, latency_ms, error, probes_used, is_finished)`.
        - `vpn_alive`: 2+ Russian ISP probes completed TLS/HTTP handshake through TSPU.
        - `tcp_alive`: 1 Russian ISP probe completed TLS/HTTP handshake.
        - `timeout`: probes timed out during TCP or TLS handshake (TSPU/DPI drop).
        - `error`: non-timeout error on all probes.
        """
        if not isinstance(payload, dict):
            return "error", None, "globalping_invalid_payload", [], True

        overall_status = str(payload.get("status") or "").lower()
        results = payload.get("results") or []
        if not isinstance(results, list) or not results:
            if overall_status == "in-progress":
                return None, None, None, [], False
            return "error", None, "globalping_empty_results", [], True

        ok_latencies: list[int] = []
        errors: list[str] = []
        probes_used: list[str] = []
        in_progress = 0

        for item in results:
            if not isinstance(item, dict):
                continue
            probe = item.get("probe") or {}
            net = str(probe.get("network") or probe.get("city") or "RU").strip()
            probes_used.append(net)

            res = item.get("result") or {}
            st = str(res.get("status") or "").lower()
            timings = res.get("timings") if isinstance(res.get("timings"), dict) else {}
            status_code = res.get("statusCode")
            raw_out = str(res.get("rawOutput") or "").strip()
            first_line = raw_out.splitlines()[0][:120] if raw_out else ""

            if st == "in-progress":
                in_progress += 1
                continue

            tls_ms = timings.get("tls")
            tcp_ms = timings.get("tcp")
            total_ms = timings.get("total")

            handshake_ok = False
            if st == "finished":
                if require_tls:
                    handshake_ok = (tls_ms is not None) or (status_code is not None)
                else:
                    handshake_ok = (tcp_ms is not None) or (status_code is not None)

            if handshake_ok:
                latency_val = None
                if tcp_ms is not None and tls_ms is not None:
                    latency_val = int(round(float(tcp_ms) + float(tls_ms)))
                elif total_ms is not None:
                    latency_val = int(round(float(total_ms)))
                elif tcp_ms is not None:
                    latency_val = int(round(float(tcp_ms)))
                ok_latencies.append(max(1, latency_val or 1))
            else:
                reason = first_line or st or "failed"
                errors.append(f"{net}: {reason}")

        is_finished = overall_status == "finished" and in_progress == 0

        if len(ok_latencies) >= 2:
            return "vpn_alive", min(ok_latencies), None, probes_used, True

        if len(ok_latencies) == 1:
            if not is_finished:
                return None, min(ok_latencies), None, probes_used, False
            return "tcp_alive", min(ok_latencies), None, probes_used, True

        if not is_finished:
            return None, None, None, probes_used, False

        combined_err = "; ".join(errors)[:300] if errors else "ru_tls_timeout"
        lower = combined_err.lower()
        if (
            "timed out" in lower
            or "timeout" in lower
            or "tls" in lower
            or "reset" in lower
            or "econnreset" in lower
            or "closed" in lower
            or "in-progress" in lower
        ):
            return "timeout", None, combined_err, probes_used, True
        return "error", None, combined_err, probes_used, True

    @classmethod
    def _build_globalping_headers(cls) -> dict[str, str]:
        headers = dict(cls._HEADERS)
        headers["Content-Type"] = "application/json"
        token = str(os.getenv("GLOBALPING_TOKEN", "") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @classmethod
    def _pick_globalping_locations(cls) -> list[dict[str, Any]]:
        if not cls.GLOBALPING_ISP_PAIRS:
            return [{"country": "RU", "limit": 2}]
        pair = cls.GLOBALPING_ISP_PAIRS[cls._gp_pair_cursor % len(cls.GLOBALPING_ISP_PAIRS)]
        cls._gp_pair_cursor += 1
        return [dict(loc) for loc in pair]

    @classmethod
    async def _post_globalping_measurement(
        cls,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        sni: str,
        require_tls: bool,
        locations: list[dict[str, Any]],
    ) -> tuple[str | None, int | None, str | None]:
        protocol = "HTTPS" if require_tls else "HTTP"
        req_host = (sni or host).strip()
        # Strip protocol/path garbage if malformed SNI came from a public source
        if "://" in req_host:
            req_host = urllib.parse.urlparse(req_host).hostname or host
        req_host = req_host.split("/", 1)[0].strip() or host

        payload = {
            "type": "http",
            "target": host,
            "locations": locations,
            "measurementOptions": {
                "protocol": protocol,
                "port": int(port),
                "request": {
                    "method": "HEAD",
                    "path": "/",
                    "host": req_host,
                },
            },
        }
        url = f"{cls.GLOBALPING_API_BASE}/measurements"
        async with session.post(url, json=payload) as resp:
            rem_raw = resp.headers.get("X-RateLimit-Remaining")
            remaining = int(rem_raw) if rem_raw and rem_raw.isdigit() else None

            if resp.status == 429:
                raise GlobalpingRateLimitError("globalping_rate_limit_429")

            if resp.status == 422:
                # Specific ASN probe might be offline; retry once with generic RU locations
                fallback_payload = dict(payload, locations=[{"country": "RU", "limit": 2}])
                async with session.post(url, json=fallback_payload) as resp2:
                    rem_raw2 = resp2.headers.get("X-RateLimit-Remaining")
                    remaining = int(rem_raw2) if rem_raw2 and rem_raw2.isdigit() else remaining
                    if resp2.status == 429:
                        raise GlobalpingRateLimitError("globalping_rate_limit_429")
                    if resp2.status not in (200, 202):
                        body = (await resp2.text())[:160]
                        return None, remaining, f"globalping_http_{resp2.status}:{body}"
                    data2 = await resp2.json(content_type=None)
                    return str(data2.get("id") or ""), remaining, None

            if resp.status not in (200, 202):
                body = (await resp.text())[:160]
                return None, remaining, f"globalping_http_{resp.status}:{body}"

            data = await resp.json(content_type=None)
            return str(data.get("id") or ""), remaining, None

    @classmethod
    async def check_batch_globalping(cls, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"results": [], "rate_limited": False, "nodes_used": [], "provider": "globalping"}

        timeout = aiohttp.ClientTimeout(total=cls.REQUEST_TIMEOUT, connect=6.0)
        results: list[dict[str, Any]] = []
        pending_checks: list[dict[str, Any]] = []
        rate_limited = False
        probes_used: set[str] = set()
        server_errors = 0

        async with aiohttp.ClientSession(
            timeout=timeout,
            headers=cls._build_globalping_headers(),
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            for item in items:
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

                host = str(parsed.get("server") or "").strip().strip("[]")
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

                security = str(parsed.get("security") or "tls").strip().lower()
                require_tls = security != "none"
                sni = str(parsed.get("sni") or parsed.get("host") or host).strip()
                locations = cls._pick_globalping_locations()

                try:
                    mid, remaining, err = await cls._post_globalping_measurement(
                        session=session,
                        host=host,
                        port=port,
                        sni=sni,
                        require_tls=require_tls,
                        locations=locations,
                    )
                except GlobalpingRateLimitError:
                    rate_limited = True
                    logger.warning("Globalping rate limit hit (429); stopping batch early")
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    server_errors += 1
                    results.append(
                        {
                            "id": sub_id,
                            "status": "error",
                            "latency_ms": None,
                            "error": f"globalping_post:{str(e)[:180]}",
                        }
                    )
                    continue

                if mid:
                    pending_checks.append(
                        {
                            "id": sub_id,
                            "mid": mid,
                            "require_tls": require_tls,
                        }
                    )
                else:
                    if err and ("http_5" in err):
                        server_errors += 1
                    results.append(
                        {
                            "id": sub_id,
                            "status": "error",
                            "latency_ms": None,
                            "error": err or "globalping_no_id",
                        }
                    )

                if remaining is not None and remaining < 4:
                    rate_limited = True
                    logger.info("Globalping remaining quota low (%s); stopping batch early", remaining)
                    break

            if pending_checks:
                await asyncio.sleep(cls.GLOBALPING_POLL_INITIAL)

                unresolved = list(pending_checks)
                sem = asyncio.Semaphore(cls.GLOBALPING_POST_CONCURRENCY)

                for attempt in range(cls.GLOBALPING_POLL_MAX_ATTEMPTS):
                    if not unresolved:
                        break
                    next_unresolved: list[dict[str, Any]] = []

                    async def _fetch_one(entry: dict[str, Any]):
                        async with sem:
                            m_url = f"{cls.GLOBALPING_API_BASE}/measurements/{entry['mid']}"
                            async with session.get(m_url) as resp:
                                if resp.status != 200:
                                    return entry, None, f"globalping_poll_http_{resp.status}"
                                data = await resp.json(content_type=None)
                                return entry, data, None

                    fetched = await asyncio.gather(
                        *(_fetch_one(e) for e in unresolved),
                        return_exceptions=True,
                    )

                    is_last_attempt = attempt == cls.GLOBALPING_POLL_MAX_ATTEMPTS - 1
                    for outcome in fetched:
                        if isinstance(outcome, Exception):
                            continue
                        entry, data, fetch_err = outcome
                        if fetch_err or data is None:
                            if is_last_attempt:
                                results.append(
                                    {
                                        "id": entry["id"],
                                        "status": "error",
                                        "latency_ms": None,
                                        "error": fetch_err or "globalping_poll_failed",
                                    }
                                )
                            else:
                                next_unresolved.append(entry)
                            continue

                        status, lat, err, p_used, is_fin = cls.parse_globalping_result(
                            data,
                            require_tls=entry["require_tls"],
                        )
                        probes_used.update(p_used)

                        if status is not None and is_fin:
                            results.append(
                                {
                                    "id": entry["id"],
                                    "status": status,
                                    "latency_ms": lat,
                                    "error": err,
                                }
                            )
                        elif is_last_attempt:
                            # If 1 probe succeeded while the other hung, count it as tcp_alive
                            if lat is not None:
                                final_status = "tcp_alive"
                                final_err = None
                            else:
                                final_status = "timeout"
                                final_err = err or "ru_isp_tls_timeout"
                            results.append(
                                {
                                    "id": entry["id"],
                                    "status": final_status,
                                    "latency_ms": lat,
                                    "error": final_err,
                                }
                            )
                        else:
                            next_unresolved.append(entry)

                    unresolved = next_unresolved
                    if unresolved and not is_last_attempt:
                        await asyncio.sleep(cls.GLOBALPING_POLL_RETRY)

        return {
            "results": results,
            "rate_limited": rate_limited,
            "nodes_used": sorted(probes_used),
            "provider": "globalping",
            "server_errors": server_errors,
        }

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
                        if not isinstance(raw, dict) or all(v is not None for v in raw.values()):
                            return parsed[0], parsed[1], parsed[2]
            if attempt < cls.POLL_MAX_ATTEMPTS - 1:
                await asyncio.sleep(cls.POLL_RETRY_DELAY)

        if last_status[0] is not None:
            return last_status[0], last_status[1], last_status[2]
        return "timeout", None, "check_host_poll_timeout"

    @classmethod
    async def check_batch_checkhost(cls, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"results": [], "rate_limited": False, "nodes_used": [], "provider": "check-host"}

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
            "provider": "check-host",
        }

    @classmethod
    async def check_batch(cls, items: list[dict[str, Any]]) -> dict[str, Any]:
        if not items:
            return {"results": [], "rate_limited": False, "nodes_used": [], "provider": cls.PROVIDER}

        if cls.PROVIDER == "check-host":
            return await cls.check_batch_checkhost(items)

        gp_res = await cls.check_batch_globalping(items)
        # Fallback to check-host only if Globalping completely failed with server errors
        if (
            not gp_res.get("rate_limited")
            and gp_res.get("server_errors", 0) >= max(1, len(items))
        ):
            logger.warning("Globalping unavailable; falling back to check-host.net")
            return await cls.check_batch_checkhost(items)
        return gp_res
