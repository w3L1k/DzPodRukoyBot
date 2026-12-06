import json

from .http import ServiceError, request_json
from .telemetry import log
from .telegram_format import format_markdown, legacy_parts


class Telegram:
    def __init__(self, token, chat, store):
        self.url = f"https://api.telegram.org/bot{token}/"
        self.chat = chat
        self.store = store

    def call(self, method, body, timeout=15):
        result, _ = request_json(self.url + method, service="Telegram", body=body, timeout=timeout)
        if not result.get("ok"):
            raise ServiceError("Telegram")
        return result["result"]

    def receive(self, stop):
        offset = int(self.store.get_meta("telegram_offset", "0"))
        while not stop.is_set():
            try:
                updates = self.call("getUpdates", {
                    "offset": offset, "timeout": 12, "allowed_updates": ["message"], "limit": 25,
                }, timeout=17)
                for update in updates:
                    message = update.get("message", {})
                    chat = message.get("chat", {})
                    text = message.get("text", "").strip()
                    if str(chat.get("id")) == self.chat and chat.get("type") == "private" and 0 < len(text) <= 8000:
                        self.store.enqueue(text, "telegram", self.chat, f"tg:{update['update_id']}")
                    offset = update["update_id"] + 1
                    self.store.set_meta("telegram_offset", str(offset))
            except (ServiceError, ValueError, KeyError) as exc:
                log("telegram_poll_error", error=str(exc))
                stop.wait(max(3, getattr(exc, "retry_after", 0)))

    def deliver(self, stop):
        while not stop.is_set():
            job = self.store.next_delivery(self.chat)
            if not job:
                stop.wait(0.5)
                continue
            try:
                parts = self.delivery_parts(job)
                for i in range(job["telegram_parts_sent"], len(parts)):
                    self.send_part(parts[i])
                    self.store.delivery_progress(job["id"], i + 1, i + 1 == len(parts))
            except (ServiceError, ValueError) as exc:
                self.store.delay_delivery(job, getattr(exc, "retry_after", 0))
                log("telegram_delivery_error", error=str(exc), job_id=job["id"])

    def delivery_parts(self, job):
        key = f"telegram_delivery:{job['id']}"
        saved = self.store.get_meta(key)
        if saved:
            return json.loads(saved)
        text = job["reply"] or "Запрос завершился без ответа."
        if job["telegram_parts_sent"]:
            # Resume the original boundaries for deliveries started before formatting was added.
            prefix = "Напоминание\n" if job["kind"] == "reminder" else ""
            return legacy_parts(prefix + text)
        if job["kind"] == "reminder":
            text = "**Напоминание**\n\n" + text
        parts = format_markdown(text)
        if len(parts) > 1:
            self.store.set_meta(key, json.dumps(parts, ensure_ascii=False))
        return parts

    def send_part(self, part):
        try:
            self.call("sendMessage", {"chat_id": self.chat, **part})
        except ServiceError as exc:
            if exc.status != 400 or not part.get("entities"):
                raise
            self.call("sendMessage", {"chat_id": self.chat, "text": part["text"]})
