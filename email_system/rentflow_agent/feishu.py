from concurrent.futures import ThreadPoolExecutor
import asyncio
import logging
import os
import threading
import time

import httpx
import lark_oapi as lark
from lark_oapi.api.im.v1 import GetMessageResourceRequest


logger = logging.getLogger(__name__)
_EVENT_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rentflow-feishu")


class FeishuConfigurationError(RuntimeError):
    pass


class FeishuAdapter:
    def __init__(
        self, webhook_url="", app_id="", app_secret="", chat_id="",
        finance_open_ids=(), receipt_dir="data/feishu_receipts",
        transport=None, lark_client=None,
    ):
        self.webhook_url = webhook_url.strip()
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.chat_id = chat_id.strip()
        self.finance_open_ids = frozenset(x.strip() for x in finance_open_ids if x.strip())
        self.receipt_dir = receipt_dir
        self.transport = transport
        self.lark_client = lark_client
        self._listener_thread = None

    @classmethod
    def from_env(cls):
        return cls(
            webhook_url=os.getenv("FEISHU_BOT_WEBHOOK_URL", ""),
            app_id=os.getenv("FEISHU_APP_ID", ""),
            app_secret=os.getenv("FEISHU_APP_SECRET", ""),
            chat_id=os.getenv("FEISHU_TARGET_CHAT_ID", ""),
            finance_open_ids=os.getenv("FEISHU_FINANCE_OPEN_IDS", "").split(","),
            receipt_dir=os.getenv("FEISHU_RECEIPT_DIR", "instance/feishu_receipts"),
        )

    @property
    def listener_configured(self):
        return bool(self.app_id and self.app_secret and self.chat_id and self.finance_open_ids)

    def send_group_message(self, text):
        if not self.webhook_url:
            raise FeishuConfigurationError("FEISHU_BOT_WEBHOOK_URL is not configured")
        with httpx.Client(transport=self.transport, timeout=15) as client:
            response = client.post(
                self.webhook_url,
                json={"msg_type": "text", "content": {"text": text}},
            )
        response.raise_for_status()
        data = response.json()
        if str(data.get("StatusCode", data.get("code", 0))) != "0":
            raise RuntimeError(f"Feishu webhook returned an error: {data.get('StatusMessage', data.get('msg', 'unknown'))}")
        return True

    def payment_reminder(self, case_id, property_id, rent, payment_method):
        mentions = " ".join(
            f'<at user_id="{open_id}">Finance</at>' for open_id in sorted(self.finance_open_ids)
        )
        message = (
            f"RentFlow rent payment request\n"
            f"Case ID: {case_id}\n"
            f"Property: {property_id}\n"
            f"Rent: {rent} (rent only, excluding any compensation)\n"
            f"Payment link/method: {payment_method}\n"
            "Please verify the amount and recipient before payment. After payment, post the case ID "
            "as a text message, then reply to that message with the receipt image for manual review."
        )
        if mentions:
            message += "\n" + mentions
        return self.send_group_message(message)

    def notify_receipt(self, case_id, filename, manual=False):
        prefix = "Unmatched payment screenshot" if manual else "Payment screenshot received"
        text = (
            f"{prefix}. Case ID: {case_id or 'unmatched'}. "
            f"Stored file: {filename}. Human review and customer follow-up are required."
        )
        if self.finance_open_ids:
            text += "\n" + " ".join(
                f'<at user_id="{open_id}">Finance</at>' for open_id in sorted(self.finance_open_ids)
            )
        return self.send_group_message(text)

    def download_image(self, message_id, image_key):
        if not self.app_id or not self.app_secret:
            raise FeishuConfigurationError("FEISHU_APP_ID and FEISHU_APP_SECRET are not configured")
        client = self.lark_client or lark.Client.builder().app_id(self.app_id).app_secret(self.app_secret).build()
        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(image_key)
            .type("image")
            .build()
        )
        response = client.im.v1.message_resource.get(request)
        if response.code != 0 or response.file is None:
            raise RuntimeError(f"Feishu image download failed: {response.code} {response.msg}")
        content = response.file.read()
        if len(content) > 100 * 1024 * 1024:
            raise ValueError("Feishu image exceeds the 100 MB limit")
        name = (response.file_name or "").lower()
        suffix = next((ext for ext in (".png", ".jpg", ".jpeg", ".webp") if name.endswith(ext)), ".img")
        return content, suffix

    @staticmethod
    def normalize_event(event):
        if isinstance(event, dict):
            return event
        data = event.event
        msg = data.message
        return {
            "event_id": msg.message_id,
            "message_id": msg.message_id,
            "parent_id": msg.parent_id or "",
            "root_id": msg.root_id or "",
            "chat_id": msg.chat_id or "",
            "message_type": msg.message_type or "",
            "content": msg.content or "",
            "sender_type": data.sender.sender_type or "",
            "sender_open_id": data.sender.sender_id.open_id or "",
        }

    def start_listener(self, callback):
        if not self.listener_configured:
            logger.info("Feishu event listener disabled because its credentials/group configuration are incomplete")
            return None
        if self._listener_thread and self._listener_thread.is_alive():
            return self._listener_thread

        def run():
            import lark_oapi.ws.client as ws_module

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            ws_module.loop = loop

            def dispatch(event):
                normalized = self.normalize_event(event)
                _EVENT_POOL.submit(callback, normalized)

            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(dispatch)
                .build()
            )
            client = lark.ws.Client(
                self.app_id,
                self.app_secret,
                event_handler=handler,
                auto_reconnect=True,
            )
            while True:
                try:
                    logger.info("Starting Feishu long connection for the configured group")
                    client.start()
                except Exception:
                    logger.exception("Feishu long connection stopped; retrying")
                    time.sleep(5)

        self._listener_thread = threading.Thread(target=run, name="rentflow-feishu-ws", daemon=True)
        self._listener_thread.start()
        return self._listener_thread
