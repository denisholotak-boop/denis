import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import requests


api_process = None
bot_process = None


def stop_children(*_):
    for process in (bot_process, api_process):
        if process and process.poll() is None:
            process.terminate()


signal.signal(signal.SIGTERM, stop_children)
signal.signal(signal.SIGINT, stop_children)

if os.getenv("LOCAL_BOT_API", "1") == "1":
    token = os.environ["TELEGRAM_TOKEN"]
    api_id = os.environ["TELEGRAM_API_ID"]
    api_hash = os.environ["TELEGRAM_API_HASH"]
    data_dir = Path("/data/telegram-bot-api")
    data_dir.mkdir(parents=True, exist_ok=True)
    logout_marker = data_dir / ".cloud-logout-done"

    if not logout_marker.exists():
        response = requests.post(
            f"https://api.telegram.org/bot{token}/logOut",
            timeout=30,
        )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(
                "Telegram cloud logOut failed: "
                + result.get("description", "unknown error")
            )
        logout_marker.touch()

    api_log = (data_dir / "server.log").open("a", encoding="utf-8")
    api_process = subprocess.Popen(
        [
            "telegram-bot-api",
            f"--api-id={api_id}",
            f"--api-hash={api_hash}",
            "--local",
            f"--dir={data_dir}",
            "--http-ip-address=127.0.0.1",
            "--http-port=8081",
        ],
        stdout=api_log,
        stderr=subprocess.STDOUT,
    )
    os.environ["TELEGRAM_API_BASE"] = "http://127.0.0.1:8081"

    ready_url = (
        f"{os.environ['TELEGRAM_API_BASE']}/bot{token}/getMe"
    )
    for _ in range(60):
        if api_process.poll() is not None:
            raise RuntimeError(
                f"Local Telegram Bot API exited; see {data_dir / 'server.log'}"
            )
        try:
            response = requests.get(ready_url, timeout=3)
            if response.ok and response.json().get("ok"):
                break
        except requests.RequestException:
            pass
        time.sleep(1)
    else:
        raise RuntimeError(
            f"Local Telegram Bot API did not become ready; see {data_dir / 'server.log'}"
        )

try:
    bot_process = subprocess.Popen([sys.executable, "/app/bot.py"])
    while bot_process.poll() is None:
        time.sleep(1)
    exit_code = bot_process.returncode
finally:
    stop_children()
    for process in (bot_process, api_process):
        if process and process.poll() is None:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
    if "api_log" in locals():
        api_log.close()

sys.exit(exit_code)
