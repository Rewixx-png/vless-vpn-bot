import asyncio
import base64
import logging
import re
import time
from typing import List
from urllib.parse import quote, urlparse

import aiohttp

from config import config
from database.repo import SourceRepo, SubRepo
from settings import CHECKER_SETTINGS, COLLECTOR_SETTINGS, FIXED_SOURCE_URLS
from utils.batch_processor import CpuAdaptiveProcessor
from utils.checker import VlessChecker
from utils.parser import LinkParser
from utils.protocols import ACTIVE_PROTOCOL_PATTERN, PROTOCOL_PREFIXES

logger = logging.getLogger("Collector")

DEFAULT_SOURCES = [
    *FIXED_SOURCE_URLS,
]

_LINK_RE = re.compile(rf'{ACTIVE_PROTOCOL_PATTERN}://[^\s\'"<>]+')
_SERVER_ADDR_RE = re.compile(r"@([^@:/?#\s]+):\d+", re.ASCII)
_NON_VLESS_ADDR_RE = re.compile(r"(?:hy2|hysteria2|tuic|trojan)://[^@]*@([^:/?#\s]+):(\d+)", re.ASCII)
_JP_TOKEN_RE = re.compile(r"(^|[\s._\-/])jp([\s._\-/]|$)")


class SubscriptionCollector:
    MAX_LINKS_PER_BATCH = int(COLLECTOR_SETTINGS.get("max_links_per_batch", 10000))
    MIN_ACCEPT_SPEED_MBPS = float(COLLECTOR_SETTINGS.get("min_accept_speed_mbps", 1.0))
    MAX_ACCEPT_JITTER_MS = int(COLLECTOR_SETTINGS.get("max_accept_jitter_ms", 80))
    JITTER_TIMEOUT_SEC = float(COLLECTOR_SETTINGS.get("jitter_timeout_sec", 2.4))
    JITTER_SAMPLES = int(COLLECTOR_SETTINGS.get("jitter_samples", 4))

    FETCH_CONNECTOR_LIMIT = int(COLLECTOR_SETTINGS.get("fetch_connector_limit", 12))
    FETCH_TIMEOUT_SEC = float(COLLECTOR_SETTINGS.get("fetch_timeout", 15.0))
    FETCH_CONNECT_TIMEOUT_SEC = float(COLLECTOR_SETTINGS.get("fetch_connect_timeout", 8.0))
    MAX_SOURCE_BYTES = int(COLLECTOR_SETTINGS.get("max_source_bytes", 5 * 1024 * 1024))
    ALLOW_CUSTOM_SOURCES = bool(COLLECTOR_SETTINGS.get("allow_custom_sources", False))

    CHECK_INITIAL_WORKERS = int(COLLECTOR_SETTINGS.get("initial_workers", 10))
    CHECK_MIN_WORKERS = int(COLLECTOR_SETTINGS.get("min_workers", 4))
    CHECK_MAX_WORKERS = int(COLLECTOR_SETTINGS.get("max_workers", 24))
    CHECK_TARGET_CPU = float(COLLECTOR_SETTINGS.get("target_cpu", 65.0))
    CHECK_TARGET_RAM = float(COLLECTOR_SETTINGS.get("target_ram", 75.0))

    RU_CHAIN_CHECK_INITIAL_WORKERS = int(COLLECTOR_SETTINGS.get("ru_chain_initial_workers", 8))
    RU_CHAIN_CHECK_MIN_WORKERS = int(COLLECTOR_SETTINGS.get("ru_chain_min_workers", 4))
    RU_CHAIN_CHECK_MAX_WORKERS = int(COLLECTOR_SETTINGS.get("ru_chain_max_workers", 16))
    RU_CHAIN_CHECK_TARGET_CPU = float(COLLECTOR_SETTINGS.get("ru_chain_target_cpu", 65.0))
    RU_CHAIN_CHECK_TARGET_RAM = float(COLLECTOR_SETTINGS.get("ru_chain_target_ram", 75.0))

    BLOCKED_HOSTS = set(COLLECTOR_SETTINGS.get("blocked_hosts", ["in-pl-hn.ray-proxy.ru"]))
    JAPAN_KEYWORDS = tuple(
        COLLECTOR_SETTINGS.get(
            "japan_keywords",
            (
                "japan",
                "tokyo",
                "osaka",
                "nagoya",
                "sapporo",
                "fukuoka",
                "yokohama",
                "nippon",
                "nihon",
                "япони",
                "япон",
            ),
        )
    )
    _DEFAULT_FALLBACK_SPEED = float(CHECKER_SETTINGS.get("default_fallback_speed_mbps", 30.0))
    _GITHUB_TREE_CACHE_TTL = int(COLLECTOR_SETTINGS.get("github_tree_cache_ttl", 600))
    _github_tree_cache: dict[str, dict] = {}

    @classmethod
    def _has_japan_hint(cls, value: str) -> bool:
        text = str(value or "").strip().lower()
        if not text:
            return False

        if any(keyword in text for keyword in cls.JAPAN_KEYWORDS):
            return True

        return bool(_JP_TOKEN_RE.search(text))

    @classmethod
    def _japan_priority_score(cls, link: str) -> int:
        parsed = LinkParser.parse_vless(link)
        if not parsed:
            raw = str(link or "").lower()
            score = 0
            if "%f0%9f%87%af%f0%9f%87%b5" in raw:
                score += 25
            if cls._has_japan_hint(raw):
                score += 20
            return score

        score = 0
        name = str(parsed.get("name", "") or "")
        server = str(parsed.get("server", "") or "")
        sni = str(parsed.get("sni", "") or "")
        host = str(parsed.get("host", "") or "")
        service_name = str(parsed.get("serviceName", "") or "")

        if cls._has_japan_hint(name):
            score += 55
        if cls._has_japan_hint(server):
            score += 35
        if cls._has_japan_hint(sni):
            score += 25
        if cls._has_japan_hint(host):
            score += 20
        if cls._has_japan_hint(service_name):
            score += 15

        if str(server).strip().lower().endswith(".jp"):
            score += 15

        return score

    @classmethod
    def _extract_links_from_text(cls, raw_text: str) -> list[str]:
        if not raw_text or len(raw_text) <= 10:
            return []

        links = _LINK_RE.findall(raw_text)
        decoded = cls._try_decode(raw_text)
        if decoded:
            links.extend(_LINK_RE.findall(decoded))
        return [link.strip() for link in links if link and link.strip()]

    @classmethod
    async def run_collection(cls) -> dict:
        db_sources = await SourceRepo.get_enabled_urls()
        fixed_sources_total = len(FIXED_SOURCE_URLS)
        allowed_sources_set = set(FIXED_SOURCE_URLS)

        if cls.ALLOW_CUSTOM_SOURCES:
            allowed_db_sources = list(db_sources)
            ignored_db_sources = []
        else:
            allowed_db_sources = [url for url in db_sources if url in allowed_sources_set]
            ignored_db_sources = [url for url in db_sources if url not in allowed_sources_set]

        base_sources = list(dict.fromkeys([*FIXED_SOURCE_URLS, *allowed_db_sources]))

        source_meta = {
            "fixed_sources_total": fixed_sources_total,
            "custom_sources_enabled": len(db_sources),
            "custom_sources_accepted": len(allowed_db_sources),
            "custom_sources_ignored": len(ignored_db_sources),
        }

        connector = aiohttp.TCPConnector(limit=cls.FETCH_CONNECTOR_LIMIT)
        fetch_sem = asyncio.Semaphore(max(2, cls.FETCH_CONNECTOR_LIMIT))
        unique_links_set: set[str] = set()

        async with aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            expanded_tasks = [
                cls._expand_source_url(session, source_url)
                for source_url in base_sources
            ]
            expanded_results = await asyncio.gather(*expanded_tasks, return_exceptions=True)

            all_sources: list[str] = []
            for source_url, expanded in zip(base_sources, expanded_results):
                if isinstance(expanded, Exception):
                    logger.warning(f"Source expansion failed for {source_url}: {expanded}")
                    all_sources.append(source_url)
                    continue

                if expanded:
                    all_sources.extend(expanded)
                else:
                    all_sources.append(source_url)

            all_sources = list(dict.fromkeys(all_sources))

            # Fetch and extract links per source so raw text buffers are immediately freed.
            async def _fetch_and_extract(url: str) -> None:
                async with fetch_sem:
                    raw = await cls._fetch_url(session, url)
                if raw:
                    for link in cls._extract_links_from_text(raw):
                        unique_links_set.add(link)

            await asyncio.gather(
                *(_fetch_and_extract(url) for url in all_sources),
                return_exceptions=True,
            )

        source_meta["sources_used"] = len(all_sources)
        source_meta["custom_sources_used"] = len(allowed_db_sources)

        if not unique_links_set:
            return {
                "processed": 0,
                "added": 0,
                "rejected": 0,
                "region_stats": {},
                "rejected_reasons": {},
                "discovered": 0,
                "already_known": 0,
                **source_meta,
            }

        discovered_total = len(unique_links_set)
        existing_keys = await SubRepo.get_all_keys_set()
        unique_links = [link for link in unique_links_set if link not in existing_keys]
        unique_links_set.clear()

        already_known = max(0, discovered_total - len(unique_links))

        if not unique_links:
            return {
                "processed": 0,
                "added": 0,
                "rejected": 0,
                "region_stats": {},
                "rejected_reasons": {},
                "discovered": discovered_total,
                "already_known": already_known,
                **source_meta,
            }

        def _extract_server_addr(link: str) -> str:
            m = _SERVER_ADDR_RE.search(link)
            return m.group(1).strip().lower() if m else ""

        known_servers: set[str] = set()
        for key in existing_keys:
            srv = _extract_server_addr(key)
            if srv:
                known_servers.add(srv)

        batch_seen_servers: set[str] = set()
        server_deduped: list[str] = []
        for link in unique_links:
            srv = _extract_server_addr(link)
            if not srv:
                server_deduped.append(link)
                continue
            if srv in known_servers or srv in batch_seen_servers:
                already_known += 1
                continue
            batch_seen_servers.add(srv)
            server_deduped.append(link)
        unique_links = server_deduped
        del batch_seen_servers, known_servers

        if not unique_links:
            return {
                "processed": 0,
                "added": 0,
                "rejected": 0,
                "region_stats": {},
                "rejected_reasons": {},
                "discovered": discovered_total,
                "already_known": already_known,
                **source_meta,
            }

        scored_links = [(cls._japan_priority_score(link), link) for link in unique_links]
        scored_links.sort(key=lambda item: item[0], reverse=True)
        unique_links = [link for _, link in scored_links]
        source_meta["japan_priority_candidates"] = sum(
            1 for score, _ in scored_links if score > 0
        )
        del scored_links

        if len(unique_links) > cls.MAX_LINKS_PER_BATCH:
            unique_links = unique_links[: cls.MAX_LINKS_PER_BATCH]

        result = await cls._check_and_add_batch(unique_links)
        result["discovered"] = discovered_total
        result["already_known"] = already_known
        result.update(source_meta)
        return result

    @staticmethod
    def _parse_github_tree_url(url: str) -> tuple[str, str, str, str] | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host not in {"github.com", "www.github.com"}:
            return None

        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) < 4:
            return None

        owner, repo, marker = parts[0], parts[1], parts[2].lower()
        if marker != "tree":
            return None

        branch = parts[3]
        sub_path = "/".join(parts[4:])
        return owner, repo, branch, sub_path

    @classmethod
    async def _expand_source_url(
        cls, session: aiohttp.ClientSession, source_url: str
    ) -> list[str]:
        github_tree = cls._parse_github_tree_url(source_url)
        if not github_tree:
            return [source_url]

        cached = cls._github_tree_cache.get(source_url)
        now = time.time()
        if cached and (now - cached["ts"]) < cls._GITHUB_TREE_CACHE_TTL:
            return cached["urls"]

        owner, repo, branch, root_path = github_tree
        txt_urls = await cls._discover_github_txt_urls(
            session=session,
            owner=owner,
            repo=repo,
            branch=branch,
            root_path=root_path,
        )

        if txt_urls:
            cls._github_tree_cache[source_url] = {"ts": now, "urls": txt_urls}
            logger.info(
                f"Expanded GitHub tree source {source_url} into {len(txt_urls)} txt files"
            )
            return txt_urls

        logger.warning(f"No txt files found for GitHub tree source: {source_url}")
        return [source_url]

    @staticmethod
    async def _discover_github_txt_urls(
        session: aiohttp.ClientSession,
        owner: str,
        repo: str,
        branch: str,
        root_path: str,
    ) -> list[str]:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/vnd.github+json",
        }
        timeout = aiohttp.ClientTimeout(total=25, connect=10)

        pending_paths = [root_path.strip("/")] if root_path else [""]
        seen_paths = set()
        found_urls = []

        while pending_paths:
            current_path = pending_paths.pop()
            if current_path in seen_paths:
                continue
            seen_paths.add(current_path)

            encoded_path = quote(current_path, safe="/")
            if encoded_path:
                api_url = (
                    f"https://api.github.com/repos/{owner}/{repo}/contents/{encoded_path}"
                )
            else:
                api_url = f"https://api.github.com/repos/{owner}/{repo}/contents"

            try:
                async with session.get(
                    api_url,
                    headers=headers,
                    params={"ref": branch},
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        logger.warning(
                            f"GitHub API returned {resp.status} for {api_url}"
                        )
                        continue

                    payload = await resp.json(content_type=None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"GitHub txt discovery failed for {api_url}: {e}")
                continue

            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict):
                    continue

                item_type = item.get("type")
                item_path = item.get("path")

                if item_type == "dir" and item_path:
                    pending_paths.append(item_path)
                    continue

                if item_type != "file":
                    continue

                file_name = (item.get("name") or "").lower()
                if not file_name.endswith(".txt"):
                    continue

                download_url = item.get("download_url")
                if download_url:
                    found_urls.append(download_url)

        return list(dict.fromkeys(found_urls))

    @classmethod
    async def _check_non_vless_link(cls, link: str) -> tuple[bool, dict | str]:
        m = _NON_VLESS_ADDR_RE.match(link)
        if not m:
            return False, "fmt_err"

        host = m.group(1).strip().lower()
        port = int(m.group(2))
        if not host or port < 1 or port > 65535:
            return False, "fmt_err"

        if host in cls.BLOCKED_HOSTS:
            return False, "blocked_host"

        (
            is_alive,
            region,
            latency,
            speed_mbps,
            ai_avail,
            no_ads,
            err,
            updated_link,
        ) = await VlessChecker.process_subscription(
            link,
            strict_speed=False,
            skip_speed=True,
        )

        if not is_alive:
            err_text = str(err or "")
            if err_text.startswith("SYS_ERR"):
                return False, "sys_err"
            return False, "dead"

        final_region = str(region or "").strip() or "🌍 UNK"
        try:
            final_latency = int(latency or 9999)
        except Exception:
            final_latency = 9999
        final_speed = float(speed_mbps or 0.0)
        if final_speed <= 1.05:
            final_speed = cls._DEFAULT_FALLBACK_SPEED

        added = await SubRepo.smart_add_subscription(
            vless_key=updated_link if updated_link else link,
            region=final_region,
            latency=final_latency,
            speed_mbps=final_speed,
            ai_available=bool(ai_avail),
            no_ads=bool(no_ads),
        )

        if added:
            return True, {"region": final_region}
        return False, "dup_or_bl"

    @classmethod
    async def _check_and_add_batch(cls, links: List[str]) -> dict:
        added_count = 0
        failed_count = 0
        region_stats: dict[str, int] = {}
        rejected_reasons = {
            "dead": 0,
            "high_jitter": 0,
            "blocked_host": 0,
            "dup_or_bl": 0,
            "fmt_err": 0,
            "sys_err": 0,
        }

        use_ru_chain = bool(getattr(config, "CHECKER_USE_RU_PROXY_CHAIN", False))
        if use_ru_chain:
            processor = CpuAdaptiveProcessor(
                initial_workers=cls.RU_CHAIN_CHECK_INITIAL_WORKERS,
                min_workers=cls.RU_CHAIN_CHECK_MIN_WORKERS,
                max_workers=cls.RU_CHAIN_CHECK_MAX_WORKERS,
                target_cpu=cls.RU_CHAIN_CHECK_TARGET_CPU,
                target_ram=cls.RU_CHAIN_CHECK_TARGET_RAM,
            )
        else:
            processor = CpuAdaptiveProcessor(
                initial_workers=cls.CHECK_INITIAL_WORKERS,
                min_workers=cls.CHECK_MIN_WORKERS,
                max_workers=cls.CHECK_MAX_WORKERS,
                target_cpu=cls.CHECK_TARGET_CPU,
                target_ram=cls.CHECK_TARGET_RAM,
            )

        def _record_result(ok: bool, payload: dict | str) -> tuple[bool, None]:
            nonlocal added_count, failed_count
            if ok and isinstance(payload, dict):
                added_count += 1
                reg = payload.get("region", "🌍 UNK")
                region_stats[reg] = region_stats.get(reg, 0) + 1
                return True, None
            failed_count += 1
            reason = payload if isinstance(payload, str) and payload in rejected_reasons else "sys_err"
            rejected_reasons[reason] += 1
            return False, None

        async def process_link(link: str):
            try:
                scheme = link.split("://", 1)[0].lower() if "://" in link else ""

                if scheme in ("tuic", "hy2", "hysteria2", "trojan"):
                    ok, payload = await cls._check_non_vless_link(link)
                    return _record_result(ok, payload)

                if "vless://" not in link or "@" not in link or ":" not in link:
                    return _record_result(False, "fmt_err")

                parsed = LinkParser.parse_vless(link)
                if not parsed:
                    return _record_result(False, "fmt_err")

                host = str(parsed.get("server", "") or "").strip().lower()
                if host in cls.BLOCKED_HOSTS:
                    return _record_result(False, "blocked_host")

                (
                    is_alive,
                    region,
                    latency,
                    speed_mbps,
                    ai_avail,
                    no_ads,
                    err,
                    updated_link,
                ) = await VlessChecker.process_subscription(
                    link,
                    strict_speed=False,
                    skip_speed=True,
                )

                if (not is_alive) and str(err or "").startswith("SYS_ERR"):
                    await asyncio.sleep(0.12)
                    (
                        is_alive,
                        region,
                        latency,
                        speed_mbps,
                        ai_avail,
                        no_ads,
                        err,
                        updated_link,
                    ) = await VlessChecker.process_subscription(
                        link,
                        strict_speed=False,
                        skip_speed=True,
                    )

                is_standard_err = err and any(f"Factor {i}" in str(err) for i in range(0, 7))

                if not is_alive:
                    err_text = str(err or "")
                    if err_text.startswith("SYS_ERR") or not is_standard_err:
                        return _record_result(False, "sys_err")
                    return _record_result(False, "dead")

                final_region = str(region or "").strip() or "🌍 UNK"
                try:
                    final_latency = int(latency or 9999)
                except Exception:
                    final_latency = 9999

                final_speed = float(speed_mbps or 0.0)
                if final_speed <= 1.05:
                    final_speed = cls._DEFAULT_FALLBACK_SPEED

                final_ai = bool(ai_avail)
                final_no_ads = bool(no_ads)
                final_link = updated_link if updated_link else link

                jitter_parsed = LinkParser.parse_vless(final_link)
                if not jitter_parsed:
                    return _record_result(False, "fmt_err")

                jitter_host = str(jitter_parsed.get("server", "") or "").strip()
                jitter_port = int(jitter_parsed.get("port", 0) or 0)
                if not jitter_host or jitter_port < 1 or jitter_port > 65535:
                    return _record_result(False, "fmt_err")

                jitter_ok, jitter_ms, jitter_err = await VlessChecker.measure_tcp_jitter(
                    host=jitter_host,
                    port=jitter_port,
                    samples=cls.JITTER_SAMPLES,
                    timeout=cls.JITTER_TIMEOUT_SEC,
                )
                if (not jitter_ok) and (not str(jitter_err or "").startswith("Factor 1")):
                    await asyncio.sleep(0.08)
                    jitter_ok, jitter_ms, jitter_err = await VlessChecker.measure_tcp_jitter(
                        host=jitter_host,
                        port=jitter_port,
                        samples=cls.JITTER_SAMPLES,
                        timeout=cls.JITTER_TIMEOUT_SEC,
                    )

                if not jitter_ok:
                    if str(jitter_err or "").startswith("Factor 1"):
                        return _record_result(False, "dead")
                    return _record_result(False, "sys_err")

                if int(jitter_ms) > cls.MAX_ACCEPT_JITTER_MS:
                    return _record_result(False, "high_jitter")

                if final_speed < cls.MIN_ACCEPT_SPEED_MBPS:
                    return _record_result(False, "dead")

                added = await SubRepo.smart_add_subscription(
                    vless_key=final_link,
                    region=final_region,
                    latency=final_latency,
                    speed_mbps=final_speed,
                    ai_available=final_ai,
                    no_ads=final_no_ads,
                )

                if added:
                    return _record_result(True, {"region": final_region})
                return _record_result(False, "dup_or_bl")

            except asyncio.CancelledError:
                raise
            except Exception:
                return _record_result(False, "sys_err")

        await processor.process(
            items=links,
            process_func=process_link,
            on_progress=None,
            collect_results=False,
        )

        return {
            "processed": len(links),
            "added": added_count,
            "rejected": failed_count,
            "region_stats": region_stats,
            "rejected_reasons": rejected_reasons,
        }

    @classmethod
    async def _fetch_url(cls, session: aiohttp.ClientSession, url: str) -> str:
        try:
            if "github.com" in url and "/blob/" in url:
                url = url.replace("/blob/", "/raw/")

            cache_buster = f"&t={int(time.time())}" if "?" in url else f"?t={int(time.time())}"
            fetch_url = url + cache_buster

            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            timeout = aiohttp.ClientTimeout(
                total=cls.FETCH_TIMEOUT_SEC,
                connect=cls.FETCH_CONNECT_TIMEOUT_SEC,
            )

            async with session.get(fetch_url, headers=headers, timeout=timeout) as resp:
                if resp.status == 200:
                    chunks = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        remaining = cls.MAX_SOURCE_BYTES - len(chunks)
                        if remaining <= 0:
                            break
                        chunks.extend(chunk[:remaining])
                    return chunks.decode("utf-8", errors="ignore")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return ""

    @staticmethod
    def _try_decode(text: str) -> str:
        if not text:
            return ""
        decoded_parts = []

        lines = text.replace(",", "\n").splitlines()
        for line in lines:
            line = line.strip()
            if not line or "://" in line:
                continue
            try:
                pad = len(line) % 4
                if pad:
                    line += "=" * (4 - pad)

                dec = None
                try:
                    dec = base64.b64decode(line).decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if not dec or not any(p in dec for p in PROTOCOL_PREFIXES):
                    try:
                        dec = base64.urlsafe_b64decode(line).decode("utf-8", errors="ignore")
                    except Exception:
                        pass

                if dec and any(p in dec for p in PROTOCOL_PREFIXES):
                    decoded_parts.append(dec)
            except Exception:
                pass

        if not decoded_parts:
            try:
                clean_text = re.sub(r"\s+", "", text)
                pad = len(clean_text) % 4
                if pad:
                    clean_text += "=" * (4 - pad)

                dec = None
                try:
                    dec = base64.b64decode(clean_text).decode("utf-8", errors="ignore")
                except Exception:
                    pass
                if not dec or not any(p in dec for p in PROTOCOL_PREFIXES):
                    try:
                        dec = base64.urlsafe_b64decode(clean_text).decode("utf-8", errors="ignore")
                    except Exception:
                        pass

                if dec:
                    decoded_parts.extend(_LINK_RE.findall(dec))
            except Exception:
                pass

        return "\n".join(decoded_parts)
