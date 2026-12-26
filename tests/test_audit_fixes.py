import asyncio
import inspect
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if not (ROOT_DIR / ".env").exists():
    os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
    os.environ.setdefault("ADMIN_IDS", "[12345]")
    os.environ.setdefault("DB_URL", "postgresql+asyncpg://user:pass@127.0.0.1/testdb")
    os.environ.setdefault("CRYPTO_BOT_TOKEN", "12345:TESTCRYPTO")


class SettingsAndConfigTests(unittest.TestCase):
    def test_settings_sections_and_resource_defaults(self):
        import settings

        required_dicts = [
            "COLLECTOR_SETTINGS",
            "CHECKER_SETTINGS",
            "PROXY_POOL_SETTINGS",
            "GEOIP_SETTINGS",
            "STABILITY_SETTINGS",
            "RECHECK_SETTINGS",
            "SUBSCRIPTION_SETTINGS",
            "TG_PROXY_SETTINGS",
            "DATABASE_SETTINGS",
            "BATCH_PROCESSOR_SETTINGS",
            "WORKER_SETTINGS",
            "BEAT_SCHEDULE",
            "RU_CHECK_SETTINGS",
            "BOT_SETTINGS",
            "RU_PROXY_MONITOR_SETTINGS",
        ]
        for name in required_dicts:
            self.assertTrue(hasattr(settings, name), f"Missing {name} in settings.py")
            self.assertIsInstance(getattr(settings, name), dict)

        self.assertGreater(len(settings.FIXED_SOURCE_URLS), 0)
        self.assertLessEqual(settings.DATABASE_SETTINGS["pool_size"], 10)
        self.assertLessEqual(settings.CHECKER_SETTINGS["max_concurrent"], 32)
        self.assertLessEqual(settings.COLLECTOR_SETTINGS["max_workers"], 32)
        self.assertGreaterEqual(settings.BEAT_SCHEDULE["collector_interval"], 1800)

    def test_config_derives_checker_url_from_port(self):
        from config import Settings

        s = Settings(
            _env_file=None,
            BOT_TOKEN="123:ABC",
            ADMIN_IDS=[1],
            DB_URL="postgresql+asyncpg://u:p@127.0.0.1/db",
            CRYPTO_BOT_TOKEN="123:DEF",
            CHECKER_PORT=9099,
            CHECKER_URL="",
        )
        self.assertEqual(s.CHECKER_URL, "http://127.0.0.1:9099")

        s2 = Settings(
            _env_file=None,
            BOT_TOKEN="123:ABC",
            ADMIN_IDS=[1],
            DB_URL="postgresql+asyncpg://u:p@127.0.0.1/db",
            CRYPTO_BOT_TOKEN="123:DEF",
            CHECKER_PORT=9099,
            CHECKER_URL="http://10.0.0.2:8081",
        )
        self.assertEqual(s2.CHECKER_URL, "http://10.0.0.2:8081")

    def test_ecosystem_config_uses_dynamic_paths(self):
        content = (ROOT_DIR / "ecosystem.config.js").read_text(encoding="utf-8")
        self.assertNotIn("/root/Projects/vless-vpn-bot", content)
        self.assertIn("path.resolve(__dirname)", content)
        self.assertIn("MALLOC_ARENA_MAX", content)

        if subprocess.run(["which", "node"], capture_output=True).returncode == 0:
            proc = subprocess.run(
                [
                    "node",
                    "-e",
                    "const cfg = require('./ecosystem.config.js'); "
                    "console.log(JSON.stringify(cfg.apps.map(a => ({name: a.name, cwd: a.cwd}))));",
                ],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                check=True,
            )
            apps = json.loads(proc.stdout)
            self.assertEqual(len(apps), 5)
            for app in apps:
                self.assertEqual(app["cwd"], str(ROOT_DIR))


class CheckerAndProtocolFixTests(unittest.IsolatedAsyncioTestCase):
    def test_vless_checker_parse_config_all_protocols(self):
        from utils.checker import VlessChecker

        vless = "vless://f189684b-6213-4c0d-a2e3-cb8860f5d4c5@1.2.3.4:443?security=tls#v"
        trojan = "trojan://pass@1.2.3.4:443?security=tls#t"
        hy2 = "hy2://pass@1.2.3.4:443?sni=example.com#h"
        hysteria2 = "hysteria2://pass@1.2.3.4:443?sni=example.com#h2"
        tuic = "tuic://uuid-val:pass@1.2.3.4:443?sni=example.com#tu"

        for link in (vless, trojan, hy2, hysteria2, tuic):
            parsed = VlessChecker.parse_config(link)
            self.assertIsNotNone(parsed, f"Failed to parse: {link}")
            self.assertEqual(parsed["server"], "1.2.3.4")
            self.assertEqual(parsed["port"], 443)

    async def test_quic_protocols_skip_tcp_precheck(self):
        from utils.checker import VlessChecker

        hy2 = "hy2://secret@1.2.3.4:443?sni=example.com#test"
        with (
            patch.object(VlessChecker, "_check_tcp", new_callable=AsyncMock) as mock_tcp,
            patch.object(
                VlessChecker,
                "_check_via_checker",
                new_callable=AsyncMock,
                return_value=(True, "🇩🇪 Germany", 42, 30.0, True, False, "OK", hy2),
            ) as mock_checker,
        ):
            res = await VlessChecker.process_subscription(hy2, skip_speed=True)
            mock_tcp.assert_not_awaited()
            mock_checker.assert_awaited_once_with(hy2, skip_speed=True)
            self.assertTrue(res[0])
            self.assertEqual(res[1], "🇩🇪 Germany")

    async def test_skip_speed_true_skips_quick_speed_probe(self):
        from aiohttp.test_utils import make_mocked_request
        from config import config
        from utils.checker import service

        fake_proc = SimpleNamespace(returncode=0)
        fake_session = AsyncMock()
        fake_session.__aenter__ = AsyncMock(return_value=fake_session)
        fake_session.__aexit__ = AsyncMock(return_value=False)

        req = make_mocked_request("POST", "/check")
        req.json = AsyncMock(
            return_value={
                "config": "vless://f189684b-6213-4c0d-a2e3-cb8860f5d4c5@1.2.3.4:443?security=tls",
                "skip_speed": True,
            }
        )

        with (
            patch.object(config, "CHECKER_USE_RU_PROXY_CHAIN", False),
            patch.object(
                service.XrayExecutor,
                "start_xray",
                new_callable=AsyncMock,
                return_value=(fake_proc, 12345, "/tmp/xray_test.json"),
            ),
            patch.object(service.XrayExecutor, "cleanup", new_callable=AsyncMock),
            patch.object(service, "_make_proxy_session", return_value=fake_session),
            patch.object(
                service,
                "check_connectivity",
                new_callable=AsyncMock,
                return_value=(True, 120, "OK"),
            ),
            patch.object(service, "quick_speed_probe", new_callable=AsyncMock) as mock_quick,
            patch.object(service, "_ru_speed_probe", new_callable=AsyncMock) as mock_ru_speed,
            patch.object(
                service,
                "probe_geoip",
                new_callable=AsyncMock,
                return_value={"region": "🇩🇪 Germany", "ip": "1.2.3.4"},
            ),
            patch.object(service, "_populate_ai_and_ads", new_callable=AsyncMock),
        ):
            resp = await service.check_handler(req)
            body = json.loads(resp.text)
            self.assertTrue(body["success"])
            self.assertEqual(body["latency"], 120)
            mock_quick.assert_not_awaited()
            mock_ru_speed.assert_not_awaited()

    def test_singbox_generator_supports_tuic(self):
        from utils.checker.singbox_executor import _parse_tuic
        from utils.singbox import SingBoxGenerator

        parsed = _parse_tuic("tuic://11111111-2222-3333-4444-555555555555:pw@1.2.3.4:443?sni=test.com#MyTuic")
        self.assertIsNotNone(parsed)
        parsed["name"] = "MyTuic"
        raw = SingBoxGenerator.generate([parsed])
        cfg = json.loads(raw)
        tuic_obs = [o for o in cfg["outbounds"] if o.get("type") == "tuic"]
        self.assertEqual(len(tuic_obs), 1)
        self.assertEqual(tuic_obs[0]["server"], "1.2.3.4")
        self.assertEqual(tuic_obs[0]["uuid"], "11111111-2222-3333-4444-555555555555")

    def test_xray_generates_flat_vless_trojan_and_dialer_proxy_for_v26(self):
        from utils.checker.xray import XrayExecutor
        from utils.parser import LinkParser

        vless = LinkParser.parse_vless(
            "vless://f189684b-6213-4c0d-a2e3-cb8860f5d4c5@1.2.3.4:443?security=tls&type=xhttp#v"
        )
        cfg = XrayExecutor._generate_config(
            vless,
            23456,
            upstream_proxy={"scheme": "socks5", "host": "127.0.0.1", "port": 1080},
        )
        ob = cfg["outbounds"][0]
        self.assertIn("address", ob["settings"])
        self.assertNotIn("vnext", ob["settings"])
        self.assertEqual(ob["streamSettings"]["network"], "xhttp")
        self.assertIn("xhttpSettings", ob["streamSettings"])
        self.assertEqual(ob["streamSettings"]["sockopt"]["dialerProxy"], "ru-upstream")
        self.assertNotIn("proxySettings", ob)
        self.assertEqual(cfg["outbounds"][1]["settings"]["address"], "127.0.0.1")

        trojan = LinkParser.parse_trojan("trojan://secret@1.2.3.4:443?security=tls#t")
        tcfg = XrayExecutor._generate_config(trojan, 23457)
        self.assertEqual(tcfg["outbounds"][0]["settings"]["password"], "secret")
        self.assertNotIn("servers", tcfg["outbounds"][0]["settings"])


class BatchAndCollectorOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cpu_adaptive_processor_collect_results_false(self):
        from utils.batch_processor import CpuAdaptiveProcessor

        processed = []

        async def worker_fn(x):
            processed.append(x)
            return True, x * 2

        proc = CpuAdaptiveProcessor(initial_workers=2, min_workers=1, max_workers=4)
        res = await proc.process(list(range(20)), worker_fn, collect_results=False)
        self.assertEqual(res.total, 20)
        self.assertEqual(res.success, 20)
        self.assertEqual(res.failed, 0)
        self.assertEqual(res.items, [])
        self.assertEqual(len(processed), 20)

    def test_collector_reexports_fixed_sources_from_settings(self):
        import settings
        from utils.collector import FIXED_SOURCE_URLS

        self.assertIs(FIXED_SOURCE_URLS, settings.FIXED_SOURCE_URLS)

    async def test_smart_alerts_extracts_user_ids_from_orm_objects(self):
        from utils.smart_alerts import SmartAlerts

        fake_users = [SimpleNamespace(id=101), SimpleNamespace(id=202)]
        fake_bot = AsyncMock()
        fake_bot.send_message = AsyncMock()

        with (
            patch.object(
                SmartAlerts,
                "_pop_accumulated",
                new_callable=AsyncMock,
                return_value=({"🇩🇪 Germany": 25}, set()),
            ),
            patch(
                "utils.smart_alerts.UserRepo.get_all_users",
                new_callable=AsyncMock,
                return_value=fake_users,
            ),
        ):
            await SmartAlerts.send_daily_digest(bot=fake_bot)

        sent_ids = {call.args[0] for call in fake_bot.send_message.await_args_list}
        self.assertEqual(sent_ids, {101, 202})


class HandlerBugFixTests(unittest.IsolatedAsyncioTestCase):
    def test_no_hardcoded_contacts_or_ips_in_handlers(self):
        start_src = (ROOT_DIR / "handlers/user/start.py").read_text(encoding="utf-8")
        self.assertNotIn("@RewiX_X", start_src)
        self.assertNotIn("@RewFeedBackBot", start_src)
        self.assertIn("config.SUPPORT_USERNAME", start_src)
        self.assertIn("config.FEEDBACK_BOT_USERNAME", start_src)

        mon_src = (ROOT_DIR / "utils/ru_proxy_monitor.py").read_text(encoding="utf-8")
        self.assertNotIn("94.156.179.21", mon_src)

        bc_src = (ROOT_DIR / "handlers/admin/broadcast.py").read_text(encoding="utf-8")
        self.assertNotIn('"admin_menu"', bc_src)
        self.assertNotIn("assert from_chat", bc_src)

    def test_delete_sub_accepts_state_and_does_not_mutate_callback(self):
        from handlers.admin.inventory import delete as delete_mod

        sig = inspect.signature(delete_mod.delete_sub)
        self.assertIn("state", sig.parameters)
        src = inspect.getsource(delete_mod.delete_sub)
        self.assertNotIn("callback.data =", src)

    def test_user_router_has_no_duplicate_donate_router(self):
        src = (ROOT_DIR / "handlers/user/router.py").read_text(encoding="utf-8")
        self.assertNotIn("donate", src)

    async def test_admin_auth_middleware_blocks_non_admin(self):
        from aiogram.types import CallbackQuery
        from handlers.admin.router import AdminAuthMiddleware

        mw = AdminAuthMiddleware()
        called = False

        async def next_handler(event, data):
            nonlocal called
            called = True
            return "ok"

        fake_cb = SimpleNamespace(
            from_user=SimpleNamespace(id=999999999),
            answer=AsyncMock(),
        )
        # Non-admin should be blocked
        res = await mw(next_handler, fake_cb, {})
        self.assertIsNone(res)
        self.assertFalse(called)

        # Admin (from configured ADMIN_IDS) should pass
        from config import config

        admin_id = config.ADMIN_IDS[0]
        fake_admin_cb = SimpleNamespace(
            from_user=SimpleNamespace(id=admin_id),
            answer=AsyncMock(),
        )
        res2 = await mw(next_handler, fake_admin_cb, {})
        self.assertEqual(res2, "ok")
        self.assertTrue(called)


class CheckHostRuCheckerTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_check_result_alive_picks_min_latency(self):
        from utils.ru_check_host import CheckHostRuChecker

        payload = {
            "ru1.node.check-host.net": [{"address": "1.1.1.1", "time": 0.042}],
            "ru2.node.check-host.net": [{"address": "1.1.1.1", "time": 0.015}],
        }
        status, latency, err = CheckHostRuChecker.parse_check_result(payload)
        self.assertEqual(status, "tcp_alive")
        self.assertEqual(latency, 15)
        self.assertIsNone(err)

    def test_parse_check_result_mixed_alive_and_timeout(self):
        from utils.ru_check_host import CheckHostRuChecker

        payload = {
            "ru1.node.check-host.net": [{"error": "Connection timed out"}],
            "ru2.node.check-host.net": [{"address": "1.1.1.1", "time": 0.088}],
        }
        status, latency, err = CheckHostRuChecker.parse_check_result(payload)
        self.assertEqual(status, "tcp_alive")
        self.assertEqual(latency, 88)
        self.assertIsNone(err)

    def test_parse_check_result_timeout_and_pending(self):
        from utils.ru_check_host import CheckHostRuChecker

        status, latency, err = CheckHostRuChecker.parse_check_result(
            {"ru1.node.check-host.net": [{"error": "Connection timed out"}]}
        )
        self.assertEqual(status, "timeout")
        self.assertIsNone(latency)
        self.assertIn("timed out", err)

        pending = CheckHostRuChecker.parse_check_result(
            {"ru1.node.check-host.net": None, "ru2.node.check-host.net": None}
        )
        self.assertEqual(pending, (None, None, None))

    def test_format_host_port_ipv4_and_ipv6(self):
        from utils.ru_check_host import CheckHostRuChecker

        self.assertEqual(CheckHostRuChecker.format_host_port("1.2.3.4", 443), "1.2.3.4:443")
        self.assertEqual(CheckHostRuChecker.format_host_port("2001:db8::1", 443), "[2001:db8::1]:443")

    async def test_nekobox_sub64_returns_base64_links_not_singbox_json(self):
        import base64
        from aiohttp.test_utils import make_mocked_request
        from utils.sub_server import SubscriptionServer

        fake_user = SimpleNamespace(
            use_fragment=False,
            subscription_limit=0,
            country_filter=None,
            tags_filter=None,
            protocol_filter=None,
        )
        fake_sub = SimpleNamespace(
            vless_key="vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443?security=tls&type=tcp#DE",
            region="🇩🇪 Германия",
            speed_mbps=25.0,
            ai_available=True,
            no_ads=False,
            is_ru_available=True,
            latency_ms=40,
        )
        req = make_mocked_request(
            "GET",
            "/sub64?id=7485721661",
            headers={"User-Agent": "NekoBox/Android/1.3.4"},
        )
        with (
            patch("utils.sub_server.UserRepo.get_user", new_callable=AsyncMock, return_value=fake_user),
            patch("utils.sub_server.SubRepo.get_smart_keys", new_callable=AsyncMock, return_value=[fake_sub]),
            patch.object(SubscriptionServer, "_get_external_links", new_callable=AsyncMock, return_value=[]),
        ):
            resp = await SubscriptionServer.handle_subscription(req)

        self.assertEqual(resp.status, 200)
        self.assertIn("text/plain", resp.headers.get("Content-Type", ""))
        decoded = base64.b64decode(resp.text).decode("utf-8")
        self.assertTrue(decoded.startswith("vless://"))

    def test_globalping_result_parser_distinguishes_tspu_tls_drop(self):
        from utils.ru_check_host import CheckHostRuChecker

        both_ok = {
            "status": "finished",
            "results": [
                {
                    "probe": {"network": "MTS", "city": "Rostov-on-Don"},
                    "result": {"status": "finished", "statusCode": 400, "timings": {"tcp": 40, "tls": 55, "total": 110}},
                },
                {
                    "probe": {"network": "Rostelecom", "city": "Kostroma"},
                    "result": {"status": "finished", "statusCode": 400, "timings": {"tcp": 35, "tls": 45, "total": 95}},
                },
            ],
        }
        status, lat, err, probes, done = CheckHostRuChecker.parse_globalping_result(both_ok)
        self.assertEqual(status, "vpn_alive")
        self.assertEqual(lat, 80)
        self.assertIsNone(err)
        self.assertTrue(done)
        self.assertEqual(probes, ["MTS", "Rostelecom"])

        one_ok = {
            "status": "finished",
            "results": [
                {
                    "probe": {"network": "MTS", "city": "Novosibirsk"},
                    "result": {"status": "failed", "timings": {"tcp": 60, "tls": None}, "rawOutput": "Request timed out during the TLS handshake."},
                },
                {
                    "probe": {"network": "Rostelecom", "city": "Kostroma"},
                    "result": {"status": "finished", "statusCode": 301, "timings": {"tcp": 50, "tls": 70, "total": 150}},
                },
            ],
        }
        status2, lat2, err2, _, done2 = CheckHostRuChecker.parse_globalping_result(one_ok)
        self.assertEqual(status2, "tcp_alive")
        self.assertEqual(lat2, 120)
        self.assertIsNone(err2)
        self.assertTrue(done2)

        tspu_blocked = {
            "status": "finished",
            "results": [
                {
                    "probe": {"network": "MTS", "city": "Rostov-on-Don"},
                    "result": {"status": "failed", "timings": {"tcp": 59, "tls": None}, "rawOutput": "Request timed out during the TLS handshake."},
                },
                {
                    "probe": {"network": "Rostelecom", "city": "Ilanskiy"},
                    "result": {"status": "failed", "timings": {"tcp": 106, "tls": None}, "rawOutput": "Request timed out during the TLS handshake."},
                },
            ],
        }
        status3, lat3, err3, _, done3 = CheckHostRuChecker.parse_globalping_result(tspu_blocked)
        self.assertEqual(status3, "timeout")
        self.assertIsNone(lat3)
        self.assertIn("TLS handshake", err3)
        self.assertTrue(done3)

    def test_ru_check_task_routed_to_high_priority_queue(self):
        from celery_app import app

        self.assertEqual(
            app.conf.task_routes["tasks.check_ru_reachability_task"]["queue"],
            "high_priority",
        )

    async def test_sub_server_fills_empty_reality_fp_and_caps_clusters(self):
        import base64
        from aiohttp.test_utils import make_mocked_request
        from utils.sub_server import SubscriptionServer

        fake_user = SimpleNamespace(
            use_fragment=False,
            subscription_limit=0,
            country_filter=None,
            tags_filter=None,
            protocol_filter=None,
        )
        # 12 clones from the same uuid:port cluster with empty fp=
        fake_subs = [
            SimpleNamespace(
                vless_key=f"vless://652c1a22-1b2a-42f0-8b01-16de5ca99da3@1.2.3.{i}:52014?security=reality&fp=&sni=cloudflare.com#S{i}",
                region="🇩🇪 Germany",
                speed_mbps=30.0,
                ai_available=True,
                no_ads=False,
                is_ru_available=True,
                latency_ms=30 + i,
            )
            for i in range(1, 13)
        ]
        req = make_mocked_request(
            "GET",
            "/sub64?id=7485721661",
            headers={"User-Agent": "NekoBox/Android/1.3.4"},
        )
        with (
            patch("utils.sub_server.UserRepo.get_user", new_callable=AsyncMock, return_value=fake_user),
            patch("utils.sub_server.SubRepo.get_smart_keys", new_callable=AsyncMock, return_value=fake_subs),
            patch.object(SubscriptionServer, "_get_external_links", new_callable=AsyncMock, return_value=[]),
        ):
            resp = await SubscriptionServer.handle_subscription(req)

        self.assertEqual(resp.status, 200)
        decoded_lines = [l for l in base64.b64decode(resp.text).decode("utf-8").splitlines() if l.strip()]
        self.assertEqual(len(decoded_lines), 8)
        self.assertTrue(all("fp=chrome" in l for l in decoded_lines))

    async def test_nekobox_filters_xhttp_and_fills_ws_host(self):
        import base64
        from aiohttp.test_utils import make_mocked_request
        from utils.sub_server import SubscriptionServer

        fake_user = SimpleNamespace(
            use_fragment=False,
            subscription_limit=0,
            country_filter=None,
            tags_filter=None,
            protocol_filter=None,
        )
        fake_subs = [
            SimpleNamespace(
                vless_key="vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443?security=tls&type=xhttp&sni=example.com#XHTTP",
                region="🇩🇪 Germany",
                speed_mbps=30.0,
                ai_available=True,
                no_ads=False,
                is_ru_available=True,
                latency_ms=40,
            ),
            SimpleNamespace(
                vless_key="vless://22222222-2222-2222-2222-222222222222@40.180.36.153:443?security=tls&type=ws&path=/ws&sni=ws.example.com#WS",
                region="🇮🇪 Ireland",
                speed_mbps=30.0,
                ai_available=True,
                no_ads=False,
                is_ru_available=True,
                latency_ms=50,
            ),
        ]
        req = make_mocked_request(
            "GET",
            "/sub64?id=7485721661",
            headers={"User-Agent": "NekoBox/Android/1.3.4"},
        )
        with (
            patch("utils.sub_server.UserRepo.get_user", new_callable=AsyncMock, return_value=fake_user),
            patch("utils.sub_server.SubRepo.get_smart_keys", new_callable=AsyncMock, return_value=fake_subs),
            patch.object(SubscriptionServer, "_get_external_links", new_callable=AsyncMock, return_value=[]),
        ):
            resp = await SubscriptionServer.handle_subscription(req)

        self.assertEqual(resp.status, 200)
        decoded_lines = [l for l in base64.b64decode(resp.text).decode("utf-8").splitlines() if l.strip()]
        self.assertEqual(len(decoded_lines), 1)
        self.assertNotIn("type=xhttp", decoded_lines[0])
        self.assertIn("host=ws.example.com", decoded_lines[0])

    def test_reporter_trim_preserves_balanced_html_tags(self):
        from utils.reporter import Reporter

        lines = ["🧩 <b>TG Proxy Update</b>"] + [
            f"{i}. <code>tg://proxy?server=1.2.3.{i}&amp;port=443&amp;secret={'a' * 64}</code>"
            for i in range(1, 60)
        ]
        trimmed = Reporter._trim("\n".join(lines), max_len=1200)
        self.assertLessEqual(len(trimmed), 1200)
        self.assertEqual(trimmed.count("<code>"), trimmed.count("</code>"))
        self.assertEqual(trimmed.count("<b>"), trimmed.count("</b>"))

    async def test_xray_rejects_vless_without_tls_before_spawning_and_uses_v26_ws_host(self):
        from utils.checker.xray import XrayExecutor

        proc, port, err = await XrayExecutor.start_xray(
            "vless://11111111-1111-1111-1111-111111111111@1.2.3.4:80?security=none&type=tcp#NoTLS"
        )
        self.assertIsNone(proc)
        self.assertEqual(port, 0)
        self.assertIn("CONFIG_ERR", err)

        ws_cfg = XrayExecutor._generate_config(
            {
                "_protocol": "vless",
                "server": "1.2.3.4",
                "port": 443,
                "uuid": "11111111-1111-1111-1111-111111111111",
                "security": "tls",
                "type": "ws",
                "path": "/ws",
                "host": "ws.example.com",
                "sni": "ws.example.com",
            },
            23458,
        )
        ws_settings = ws_cfg["outbounds"][0]["streamSettings"]["wsSettings"]
        self.assertEqual(ws_settings["host"], "ws.example.com")
        self.assertNotIn("headers", ws_settings)

    def test_beat_schedule_entries_have_expires_to_prevent_backlog(self):
        from celery_app import app

        for name, entry in app.conf.beat_schedule.items():
            opts = entry.get("options") or {}
            self.assertGreater(int(opts.get("expires", 0)), 0, f"Missing expires on {name}")


if __name__ == "__main__":
    unittest.main()
