import asyncio
import base64
import ipaddress
import json
import re
import time
import urllib.parse

import aiohttp

from database.repo import SystemRepo
from settings import TG_PROXY_SETTINGS


class TelegramProxyService:
    INCLUDE_SOCKS5 = bool(TG_PROXY_SETTINGS.get("include_socks5", False))
    SOURCE_URLS = list(TG_PROXY_SETTINGS.get("source_urls", [])) + (
        list(TG_PROXY_SETTINGS.get("socks5_source_urls", []))
        if bool(TG_PROXY_SETTINGS.get("include_socks5", False))
        else []
    )
    CACHE_KEY = "tg_proxy_cache"
    CHECK_TIMEOUT = float(TG_PROXY_SETTINGS.get("check_timeout", 2.5))
    CHECK_CONCURRENCY = int(TG_PROXY_SETTINGS.get("check_concurrency", 20))
    MAX_CHECK_LIMIT = int(TG_PROXY_SETTINGS.get("max_check_limit", 250))
    MAX_OUTPUT_PROXIES = int(TG_PROXY_SETTINGS.get("max_output_proxies", 100))
    MAX_MERGED_CANDIDATES = int(TG_PROXY_SETTINGS.get("max_merged_candidates", 800))
    MAX_ACCEPT_LATENCY_MS = int(TG_PROXY_SETTINGS.get("max_accept_latency_ms", 1800))
    SOCKS_TEST_HOST = str(TG_PROXY_SETTINGS.get("socks_test_host", "api.telegram.org"))
    SOCKS_TEST_PORT = int(TG_PROXY_SETTINGS.get("socks_test_port", 443))

    _HEX_RE = re.compile(r"^[0-9a-f]+$")
    _BASE64_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{22,512}$")
    _HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}[a-z0-9]$")
    _PLAIN_HOST_PORT_RE = re.compile(r"^([A-Za-z0-9.-]+):(\d{1,5})(?::.*)?$")

    @staticmethod
    def _decode_base64_secret(secret: str) -> bytes | None:
        token = (secret or "").strip()
        if not token:
            return None

        normalized = token.replace("-", "+").replace("_", "/")
        padding = len(normalized) % 4
        if padding:
            normalized += "=" * (4 - padding)

        try:
            return base64.b64decode(normalized, validate=True)
        except Exception:
            return None

    @classmethod
    def _is_valid_host(cls, host: str) -> bool:
        value = (host or "").strip().strip(".").lower()
        if not value:
            return False
        if value in {"unknown", "none", "null"}:
            return False

        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            pass

        if ".." in value:
            return False
        return bool(cls._HOST_RE.fullmatch(value))

    @classmethod
    def _normalize_secret(cls, secret_raw: str) -> tuple[str, str] | None:
        raw_value = urllib.parse.unquote(secret_raw or "").strip()
        if not raw_value:
            return None

        token = raw_value.split()[0].strip(" ,;)]}\"'")
        if not token:
            return None

        lower_token = token.lower()
        if cls._HEX_RE.fullmatch(lower_token) and len(lower_token) % 2 == 0:
            if lower_token.startswith("dd") and len(lower_token) == 34:
                return lower_token, "dd"
            if lower_token.startswith("ee") and 36 <= len(lower_token) <= 512:
                try:
                    host = bytes.fromhex(lower_token[34:]).decode("ascii", errors="strict")
                except Exception:
                    host = ""

                if cls._is_valid_host(host):
                    return lower_token, "ee"
                return None

        if cls._BASE64_SECRET_RE.fullmatch(token):
            decoded = cls._decode_base64_secret(token)
            if not decoded:
                return None

            if decoded[0] == 0xDD and len(decoded) == 17:
                return token, "dd"

            if decoded[0] == 0xEE and len(decoded) >= 18:
                try:
                    host = decoded[17:].decode("ascii", errors="strict")
                except Exception:
                    host = ""

                if cls._is_valid_host(host):
                    return token, "ee"

            return None

        return None

    @staticmethod
    def _parse_port(port_raw: str) -> int | None:
        try:
            port = int(str(port_raw or "").strip())
        except Exception:
            return None

        if 1 <= port <= 65535:
            return port
        return None

    @classmethod
    def _normalize_mtproto(
        cls,
        server_raw: str,
        port_raw: str,
        secret_raw: str,
    ) -> dict | None:
        server = (server_raw or "").strip().strip(".").lower()
        if not cls._is_valid_host(server):
            return None

        port = cls._parse_port(port_raw)
        if not port:
            return None

        secret_info = cls._normalize_secret(secret_raw)
        if not secret_info:
            return None
        secret, secret_kind = secret_info

        proxy_link = "tg://proxy?" + urllib.parse.urlencode(
            {
                "server": server,
                "port": str(port),
                "secret": secret,
            },
            quote_via=urllib.parse.quote,
        )

        return {
            "kind": "mtproto",
            "secret_kind": secret_kind,
            "server": server,
            "port": port,
            "secret": secret,
            "link": proxy_link,
        }

    @classmethod
    def _normalize_socks(cls, server_raw: str, port_raw: str) -> dict | None:
        server = (server_raw or "").strip().strip(".").lower()
        if not cls._is_valid_host(server):
            return None

        port = cls._parse_port(port_raw)
        if not port:
            return None

        proxy_link = "tg://socks?" + urllib.parse.urlencode(
            {
                "server": server,
                "port": str(port),
            },
            quote_via=urllib.parse.quote,
        )

        return {
            "kind": "socks5",
            "server": server,
            "port": port,
            "link": proxy_link,
        }

    @classmethod
    def _normalize_proxy_line(cls, line: str) -> dict | None:
        raw = (line or "").strip()
        if not raw:
            return None

        token = raw.split()[0].strip().strip(",;")
        if not token:
            return None

        if "server=" in token and "port=" in token and "secret=" in token:
            query = urllib.parse.parse_qs(token, keep_blank_values=False)
            server = (query.get("server", [""])[0] or "").strip()
            port_raw = (query.get("port", [""])[0] or "").strip()
            secret_raw = (query.get("secret", [""])[0] or "").strip()
            proxy = cls._normalize_mtproto(server, port_raw, secret_raw)
            if proxy:
                return proxy

        parsed = urllib.parse.urlparse(token)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        server = (query.get("server", [""])[0] or "").strip().strip(".")
        port_raw = (query.get("port", [""])[0] or "").strip()
        secret_raw = (query.get("secret", [""])[0] or "").strip()

        if server and port_raw and secret_raw:
            proxy = cls._normalize_mtproto(server, port_raw, secret_raw)
            if proxy:
                return proxy

        if server and port_raw and not secret_raw:
            is_socks_url = (
                parsed.netloc == "socks"
                or parsed.path.endswith("/socks")
                or parsed.scheme in {"socks", "socks5"}
            )
            if is_socks_url:
                proxy = cls._normalize_socks(server, port_raw)
                if proxy:
                    return proxy

        if parsed.scheme in {"socks", "socks5"} and parsed.hostname:
            try:
                parsed_port = parsed.port
            except ValueError:
                parsed_port = None

            if parsed_port:
                proxy = cls._normalize_socks(parsed.hostname, str(parsed_port))
                if proxy:
                    return proxy

        plain_match = cls._PLAIN_HOST_PORT_RE.fullmatch(token)
        if plain_match:
            proxy = cls._normalize_socks(
                plain_match.group(1),
                plain_match.group(2),
            )
            if proxy:
                return proxy

        return None

    @staticmethod
    def _proxy_key(proxy: dict) -> tuple:
        if str(proxy.get("kind", "")) == "mtproto":
            return (
                "mtproto",
                str(proxy.get("server", "")),
                int(proxy.get("port", 0) or 0),
                str(proxy.get("secret", "")),
            )
        return (
            "socks5",
            str(proxy.get("server", "")),
            int(proxy.get("port", 0) or 0),
        )

    @staticmethod
    async def _check_tcp(server: str, port: int, timeout: float) -> bool:
        try:
            conn = asyncio.open_connection(server, port)
            reader, writer = await asyncio.wait_for(conn, timeout=timeout)
            await asyncio.sleep(0.12)
            if reader.at_eof():
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return False
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False

    @staticmethod
    async def _read_exact(reader: asyncio.StreamReader, size: int, timeout: float) -> bytes:
        return await asyncio.wait_for(reader.readexactly(size), timeout=timeout)

    @classmethod
    async def _check_socks5(cls, server: str, port: int, timeout: float) -> tuple[bool, int]:
        writer = None
        start = time.monotonic()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(server, port),
                timeout=timeout,
            )

            writer.write(b"\x05\x01\x00")
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            greeting = await cls._read_exact(reader, 2, timeout)
            if greeting != b"\x05\x00":
                return False, 0

            host_bytes = cls.SOCKS_TEST_HOST.encode("idna")
            connect_req = (
                b"\x05\x01\x00\x03"
                + bytes([len(host_bytes)])
                + host_bytes
                + cls.SOCKS_TEST_PORT.to_bytes(2, byteorder="big")
            )
            writer.write(connect_req)
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            header = await cls._read_exact(reader, 4, timeout)
            if header[0] != 0x05 or header[1] != 0x00:
                return False, 0

            atyp = header[3]
            if atyp == 0x01:
                await cls._read_exact(reader, 4, timeout)
            elif atyp == 0x03:
                domain_len = await cls._read_exact(reader, 1, timeout)
                await cls._read_exact(reader, domain_len[0], timeout)
            elif atyp == 0x04:
                await cls._read_exact(reader, 16, timeout)
            else:
                return False, 0

            await cls._read_exact(reader, 2, timeout)

            latency_ms = int((time.monotonic() - start) * 1000)
            return True, max(latency_ms, 1)
        except Exception:
            return False, 0
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

    @classmethod
    async def _check_mtproto(cls, server: str, port: int, timeout: float) -> tuple[bool, int]:
        start = time.monotonic()
        is_alive_1 = await cls._check_tcp(server, port, timeout=timeout)
        if not is_alive_1:
            return False, 0

        is_alive_2 = await cls._check_tcp(server, port, timeout=timeout)
        if not is_alive_2:
            return False, 0

        latency_ms = int((time.monotonic() - start) * 1000)
        return True, max(latency_ms, 1)

    @classmethod
    async def _fetch_source_lines(
        cls,
        session: aiohttp.ClientSession,
        source_url: str,
    ) -> tuple[str, list[str]]:
        try:
            async with session.get(source_url, allow_redirects=True) as resp:
                if resp.status != 200:
                    return source_url, []
                text = await resp.text()
        except Exception:
            return source_url, []

        return source_url, text.splitlines()

    @classmethod
    async def fetch_raw_lines(cls) -> list[tuple[str, list[str]]]:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            tasks = [
                cls._fetch_source_lines(session, source_url)
                for source_url in cls.SOURCE_URLS
            ]
            return await asyncio.gather(*tasks, return_exceptions=False)

    @classmethod
    async def refresh_cache(cls) -> dict:
        source_payloads = await cls.fetch_raw_lines()

        source_stats = []
        source_buckets = []

        total_lines = 0
        parsed_total = 0

        for source_url, raw_lines in source_payloads:
            total_lines += len(raw_lines)
            source_local_seen = set()
            source_items = []

            parsed_in_source = 0
            for line in raw_lines:
                proxy = cls._normalize_proxy_line(line)
                if not proxy:
                    continue
                if not cls.INCLUDE_SOCKS5 and str(proxy.get("kind", "")) != "mtproto":
                    continue

                parsed_in_source += 1
                key = cls._proxy_key(proxy)
                if key in source_local_seen:
                    continue

                source_local_seen.add(key)
                source_items.append(proxy)

            parsed_total += parsed_in_source
            source_buckets.append(source_items)
            source_stats.append(
                {
                    "source": source_url,
                    "raw": len(raw_lines),
                    "parsed": parsed_in_source,
                    "unique": len(source_items),
                }
            )

        global_seen = set()
        candidates = []
        indices = [0] * len(source_buckets)

        while len(candidates) < cls.MAX_MERGED_CANDIDATES:
            progressed = False
            for bucket_idx, bucket in enumerate(source_buckets):
                pos = indices[bucket_idx]
                while pos < len(bucket):
                    proxy = bucket[pos]
                    pos += 1
                    key = cls._proxy_key(proxy)
                    if key in global_seen:
                        continue

                    global_seen.add(key)
                    candidates.append(proxy)
                    progressed = True
                    break

                indices[bucket_idx] = pos

                if len(candidates) >= cls.MAX_MERGED_CANDIDATES:
                    break

            if not progressed:
                break

        checked_candidates = candidates[: cls.MAX_CHECK_LIMIT]
        sem = asyncio.Semaphore(cls.CHECK_CONCURRENCY)

        def kind_priority(proxy: dict) -> int:
            kind = str(proxy.get("kind", ""))
            if kind == "socks5":
                return 0

            if kind == "mtproto":
                secret_kind = str(proxy.get("secret_kind", ""))
                if secret_kind == "dd":
                    return 1
                if secret_kind == "ee":
                    return 2
                return 3
            return 4

        async def check_one(proxy: dict) -> tuple[int, int, dict] | None:
            async with sem:
                if str(proxy.get("kind", "")) == "socks5":
                    is_alive, latency_ms = await cls._check_socks5(
                        proxy["server"],
                        proxy["port"],
                        timeout=cls.CHECK_TIMEOUT,
                    )
                else:
                    is_alive, latency_ms = await cls._check_mtproto(
                        proxy["server"],
                        proxy["port"],
                        timeout=cls.CHECK_TIMEOUT,
                    )

                if not is_alive:
                    return None

                if latency_ms <= 0 or latency_ms > cls.MAX_ACCEPT_LATENCY_MS:
                    return None

                return kind_priority(proxy), latency_ms, proxy

        results = await asyncio.gather(
            *(check_one(p) for p in checked_candidates),
            return_exceptions=False,
        )

        alive_items = [r for r in results if r]
        alive_items.sort(key=lambda item: (item[0], item[1]))
        alive_total = len(alive_items)
        best_items = alive_items[: cls.MAX_OUTPUT_PROXIES]
        alive_shown = len(best_items)

        proxy_items = [
            {
                "link": item[2]["link"],
                "latency_ms": int(item[1]),
                "kind": str(item[2].get("kind", "mtproto")),
                "secret_kind": str(item[2].get("secret_kind", "")),
            }
            for item in best_items
        ]
        alive_links = [item["link"] for item in proxy_items]

        payload = {
            "source": cls.SOURCE_URLS[0] if cls.SOURCE_URLS else "",
            "sources": cls.SOURCE_URLS,
            "source_stats": source_stats,
            "checked_at": int(time.time()),
            "total_lines": total_lines,
            "parsed": len(candidates),
            "parsed_total": parsed_total,
            "checked": len(checked_candidates),
            "alive": alive_total,
            "alive_shown": alive_shown,
            "output_limit": cls.MAX_OUTPUT_PROXIES,
            "proxies": alive_links,
            "proxy_items": proxy_items,
        }

        await SystemRepo.set_config(
            cls.CACHE_KEY,
            json.dumps(payload, ensure_ascii=False),
        )
        return payload

    @classmethod
    async def get_cached(cls) -> dict | None:
        raw = await SystemRepo.get_config(cls.CACHE_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except Exception:
            return None
        return None

    @classmethod
    async def get_cached_or_refresh(cls, max_age_sec: int = 3600) -> dict:
        cached = await cls.get_cached()
        now = int(time.time())
        if cached:
            checked_at = int(cached.get("checked_at", 0) or 0)
            if checked_at > 0 and (now - checked_at) <= max_age_sec:
                return cached
        return await cls.refresh_cache()
