"""Lightweight async Telegram Bot connector supporting text, photos, and proactive alerts."""

import asyncio
import base64
import contextlib
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.delivery import retry_connect
from neo_core.core.scheduler import ProactiveNotification
from neo_core.llm.router import ImageAttachment

logger = logging.getLogger(__name__)


class TelegramChannel:
    """Long-polling Telegram Bot API client strictly gated by allowed_telegram_ids."""

    def __init__(self, settings: Settings, agent: NeoAgent) -> None:
        self._settings = settings
        self._agent = agent
        self._base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
        self._file_url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}"
        self._client = httpx.AsyncClient(timeout=40.0)
        self._task: asyncio.Task[None] | None = None
        self._offset = 0
        self._tz = ZoneInfo(settings.timezone)
        self._lost_at: str | None = None
        self._recovered_at: str | None = None

    def connection_history(self) -> dict[str, str | None]:
        """Last connection failure seen by the existing poller, not a NIC diagnosis."""
        return {"lost_at": self._lost_at, "recovered_at": self._recovered_at}

    def _record_connection(self, connected: bool) -> None:
        if connected:
            if self._lost_at and not self._recovered_at:
                self._recovered_at = datetime.now(self._tz).isoformat(timespec="seconds")
                logger.info("Telegram connection restored")
        elif not self._lost_at or self._recovered_at:
            self._lost_at = datetime.now(self._tz).isoformat(timespec="seconds")
            self._recovered_at = None
            logger.warning("Cannot connect to Telegram")

    def start(self) -> None:
        """Start background polling loop when bot token is configured."""
        if not self._settings.telegram_configured:
            return
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        """Stop polling loop and close HTTP client."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._client.aclose()

    async def _poll_loop(self) -> None:
        while True:
            try:
                resp = await self._client.get(
                    f"{self._base_url}/getUpdates",
                    params={
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": '["message","callback_query"]',
                    },
                )
                resp.raise_for_status()
                self._record_connection(True)
                updates = resp.json().get("result") or []
                for upd in updates:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    await self._handle_update(upd)
            except asyncio.CancelledError:
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout):
                self._record_connection(False)
                await asyncio.sleep(5)
            except Exception as exc:
                # HTTP exceptions contain the bot token in the URL.
                logger.warning("Telegram polling error: %s", type(exc).__name__)
                await asyncio.sleep(5)

    async def _handle_update(self, upd: dict[str, Any]) -> None:
        if callback := upd.get("callback_query"):
            await self._handle_approval(callback)
            return
        msg = upd.get("message")
        if not msg:
            return
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if user_id is None or chat_id is None:
            return

        allowed = self._settings.allowed_telegram_ids
        if int(user_id) not in allowed:
            await self.send_text(
                int(chat_id),
                f"Acceso denegado. Tu user_id es `{user_id}`; añádelo a "
                "NEO_TELEGRAM_ALLOWED_USER_IDS para autorizarlo.",
            )
            return

        text = (msg.get("text") or msg.get("caption") or "").strip()
        images: list[ImageAttachment] = []
        photos = msg.get("photo") or []
        if photos:
            best_photo = photos[-1]
            img = await self._download_photo(best_photo["file_id"])
            if img:
                images.append(img)
                if not text:
                    text = "Analiza esta imagen, señor."

        if not text:
            return

        try:
            reply = await self._agent.chat(
                text,
                session_id=f"tg_{user_id}",
                channel="telegram",
                images=images,
                device=f"tg:{user_id}"
                if chat_id == user_id and chat.get("type") == "private"
                else "",
            )
            await self.send_text(int(chat_id), reply.text)
        except Exception as exc:
            logger.warning("Telegram request failed: %s", type(exc).__name__)
            await self.send_text(int(chat_id), "No he podido completar la petición.")

    async def send_approval(self, owner: int, key: str, text: str) -> None:
        if owner != self._agent.approvals.owner:
            raise ValueError("No approval owner")
        buttons = [
            {"text": "Aprobar una vez", "callback_data": f"neo:yes:{key}"},
            {"text": "Rechazar", "callback_data": f"neo:no:{key}"},
        ]
        result = await self._client.post(
            f"{self._base_url}/sendMessage",
            json={
                "chat_id": owner,
                "text": text,
                "protect_content": True,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {"inline_keyboard": [buttons]},
            },
            timeout=httpx.Timeout(8, connect=3),
        )
        result.raise_for_status()
        if not result.json().get("ok"):
            raise RuntimeError("Approval notification failed")

    async def _handle_approval(self, callback: dict) -> None:
        actor = (callback.get("from") or {}).get("id")
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        parts = str(callback.get("data") or "").split(":")
        if (
            not actor
            or actor != self._agent.approvals.owner
            or chat.get("id") != actor
            or chat.get("type") != "private"
            or len(parts) != 3
            or parts[0] != "neo"
            or parts[1] not in {"yes", "no"}
        ):
            return
        with contextlib.suppress(httpx.HTTPError):
            await self._client.post(
                f"{self._base_url}/answerCallbackQuery",
                json={"callback_query_id": callback["id"]},
                timeout=3,
            )
        decision = await self._agent.approvals.telegram(actor, parts[2], parts[1] == "yes")
        with contextlib.suppress(httpx.HTTPError):
            await self._client.post(
                f"{self._base_url}/editMessageReplyMarkup",
                json={
                    "chat_id": actor,
                    "message_id": message.get("message_id"),
                    "reply_markup": {"inline_keyboard": []},
                },
                timeout=3,
            )
        await self.send_text(actor, decision.message)

    async def _download_photo(self, file_id: str) -> ImageAttachment | None:
        try:
            meta = await self._client.get(f"{self._base_url}/getFile", params={"file_id": file_id})
            meta.raise_for_status()
            file_path = meta.json()["result"]["file_path"]
            raw = await self._client.get(f"{self._file_url}/{file_path}")
            raw.raise_for_status()
            media_type = "image/png" if file_path.lower().endswith(".png") else "image/jpeg"
            encoded = base64.b64encode(raw.content).decode("ascii")
            return ImageAttachment(media_type=media_type, base64_data=encoded)
        except Exception:
            return None

    async def send_text(self, chat_id: int, text: str, *, proactive: bool = False) -> None:
        """Send a message to Telegram, splitting safely above 4000 characters."""
        chunks = [text[i : i + 3900] for i in range(0, max(len(text), 1), 3900)]

        async def send(chunk: str) -> httpx.Response:
            return await self._client.post(
                f"{self._base_url}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=httpx.Timeout(10, connect=3) if proactive else self._client.timeout,
            )

        for chunk in chunks:
            response = (
                await retry_connect(lambda part=chunk: send(part))
                if proactive
                else await send(chunk)
            )
            response.raise_for_status()
            if not response.json().get("ok"):
                raise RuntimeError("Telegram rejected the message")

    async def broadcast_notification(self, notif: ProactiveNotification) -> str:
        """Deliver proactive reminders and morning briefings to authorized Telegram chats."""
        ids = self._settings.allowed_telegram_ids
        if not self._settings.telegram_configured or not ids:
            return "unavailable"
        message = f"{notif.title}\n\n{notif.body}"

        async def deliver(user_id: int) -> str:
            try:
                await self.send_text(user_id, message, proactive=True)
                return "accepted"
            except (httpx.ConnectError, httpx.ConnectTimeout):
                return "unreachable"
            except (
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.WriteError,
                httpx.WriteTimeout,
                httpx.RemoteProtocolError,
            ):
                return "unknown"
            except Exception as exc:
                logger.warning("Telegram notification failed: %s", type(exc).__name__)
                return "failed"

        results = await asyncio.gather(*(deliver(user_id) for user_id in ids))
        if len(set(results)) == 1:
            return results[0]
        return (
            "partial"
            if "accepted" in results
            else ("unknown" if "unknown" in results else "failed")
        )
