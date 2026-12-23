import asyncio
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path

import aiohttp

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import config
from settings import RU_PROXY_MONITOR_SETTINGS

BOT_TOKEN = config.BOT_TOKEN.get_secret_value()
OWNER_ID = config.ADMIN_IDS[0] if config.ADMIN_IDS else 0
TELEGRAM_API_URL = config.TELEGRAM_API_URL.rstrip("/")
PUBLIC_IP = config.PUBLIC_IP

CHECK_INTERVAL = int(RU_PROXY_MONITOR_SETTINGS.get("check_interval", 30))
PROXY_HOST = str(RU_PROXY_MONITOR_SETTINGS.get("proxy_host", "127.0.0.1"))
PROXY_PORT = int(RU_PROXY_MONITOR_SETTINGS.get("proxy_port", 9998))
REMOTE_SOCKS_PORT = int(RU_PROXY_MONITOR_SETTINGS.get("remote_socks_port", 19090))
PM2_CHECKER_APP = str(RU_PROXY_MONITOR_SETTINGS.get("pm2_checker_app", "CheckerSVC"))
ENV_PATH = str(BASE_DIR / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ru_proxy_monitor")


def port_alive(host: str, port: int, timeout: float = 5.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")
            data = sock.recv(2)
            return len(data) == 2 and data[0] == 0x05
    except OSError:
        return False


def read_env_flag() -> bool:
    try:
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                if line.startswith("CHECKER_USE_RU_PROXY_CHAIN="):
                    return line.strip().split("=", 1)[1].strip().lower() == "true"
    except Exception:
        pass
    return False


def set_env_flag(value: bool) -> None:
    val_str = "True" if value else "False"
    try:
        lines = Path(ENV_PATH).read_text(encoding="utf-8").splitlines() if os.path.exists(ENV_PATH) else []
        updated = False
        new_lines = []
        for line in lines:
            if line.startswith("CHECKER_USE_RU_PROXY_CHAIN="):
                new_lines.append(f"CHECKER_USE_RU_PROXY_CHAIN={val_str}")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f"CHECKER_USE_RU_PROXY_CHAIN={val_str}")
        Path(ENV_PATH).write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception as e:
        log.error(f"Failed to update .env: {e}")


def restart_checker() -> None:
    try:
        subprocess.run(
            ["pm2", "restart", PM2_CHECKER_APP, "--update-env"],
            capture_output=True,
            timeout=30,
        )
        log.info(f"{PM2_CHECKER_APP} restarted")
    except Exception as e:
        log.error(f"Failed to restart {PM2_CHECKER_APP}: {e}")


async def send_telegram(text: str) -> None:
    if not BOT_TOKEN or not OWNER_ID:
        return
    url = f"{TELEGRAM_API_URL}/bot{BOT_TOKEN}/sendMessage"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            await s.post(
                url,
                json={
                    "chat_id": OWNER_ID,
                    "text": text,
                    "parse_mode": "HTML",
                },
            )
    except Exception as e:
        log.error(f"Telegram send failed: {e}")


async def main() -> None:
    log.info(f"RU proxy monitor started. Checking {PROXY_HOST}:{PROXY_PORT} every {CHECK_INTERVAL}s")

    proxy_was_alive: bool | None = None

    while True:
        alive = await asyncio.to_thread(port_alive, PROXY_HOST, PROXY_PORT)
        current_flag = read_env_flag()

        if proxy_was_alive is None:
            proxy_was_alive = alive
            if alive:
                log.info("Proxy UP on startup")
            else:
                log.info("Proxy DOWN on startup")
                if current_flag:
                    set_env_flag(False)
                    await asyncio.to_thread(restart_checker)
            await asyncio.sleep(CHECK_INTERVAL)
            continue

        if alive and not proxy_was_alive:
            log.info("Proxy came back UP")
            proxy_was_alive = True
            if not current_flag:
                set_env_flag(True)
                await asyncio.to_thread(restart_checker)
            await send_telegram(
                "✅ <b>RU Proxy вернулся!</b>\n\n"
                f"Порт {PROXY_PORT} снова активен — телефон подключён.\n"
                f"CHECKER_USE_RU_PROXY_CHAIN переключён в <b>True</b>, {PM2_CHECKER_APP} перезапущен."
            )

        elif not alive and proxy_was_alive:
            log.warning("Proxy went DOWN")
            proxy_was_alive = False
            if current_flag:
                set_env_flag(False)
                await asyncio.to_thread(restart_checker)
            await send_telegram(
                "⚠️ <b>RU Proxy отключился!</b>\n\n"
                f"Порт {PROXY_PORT} недоступен — телефон отвалился или Termux закрылся.\n"
                f"CHECKER_USE_RU_PROXY_CHAIN переключён в <b>False</b>, {PM2_CHECKER_APP} перезапущен.\n\n"
                "Чтобы снова включить — запусти в Termux:\n"
                f"<code>microsocks -p {REMOTE_SOCKS_PORT} &amp;\n"
                f"ssh -N -R {PROXY_HOST}:{PROXY_PORT}:127.0.0.1:{REMOTE_SOCKS_PORT} root@{PUBLIC_IP}</code>"
            )

        await asyncio.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
