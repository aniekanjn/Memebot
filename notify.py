"""Optional Telegram alerts. Leave TELEGRAM_BOT_TOKEN empty to switch off."""
from __future__ import annotations

import logging

from net import post_json

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    async def send(self, text: str) -> None:
        log.info(text.replace("\n", " | "))
        if not (self.token and self.chat_id):
            return
        status, _ = await post_json(
            f"https://api.telegram.org/bot{self.token}/sendMessage", {"chat_id": self.chat_id, "text": text}
        )
        if status != 200:
            log.warning("Telegram send failed (status %s)", status)
