import json
import logging
import threading
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from typing import override

from common import Config
from controller.notification_formatters import format_discord, format_telegram
from model import IModelListener, ModelFile


class WebhookNotifier(IModelListener):
    """Sends webhook POST notifications on file state changes."""

    def __init__(self, config: Config, logger: logging.Logger):
        self._config = config
        self._logger = logger.getChild("WebhookNotifier")
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="WebhookNotifier")
        self._pending: set[Future[None]] = set()
        self._pending_lock = threading.Lock()
        # Roots being validated whose extraction, if it ends meanwhile, hasn't been
        # reported: its result only shows if the check errors. A quick extraction never
        # shows as Extracting, so Downloaded ones count too.
        self._extraction_unreported: set[tuple[str | None, str]] = set()

    def file_added(self, file: ModelFile):
        pass

    def file_removed(self, file: ModelFile):
        pass

    def file_updated(self, old_file: ModelFile, new_file: ModelFile):
        if old_file.state == new_file.state or self._is_return_from_validating(old_file, new_file):
            return

        event_type = self._resolve_event_type(new_file.state)
        if event_type:
            self._fire(event_type, new_file.name, new_file.pair_id, new_file.full_path)

    @override
    def extraction_failed(self, name: str, pair_id: str | None):
        if self._config.notifications.notify_on_extraction_failed:
            self._fire("extraction_failed", name, pair_id, name)

    def _fire(self, event_type: str, name: str, pair_id: str | None, full_path: str) -> None:
        """Send the event to every configured service."""
        timestamp = datetime.now(UTC).isoformat()
        if self._config.notifications.webhook_url:
            self._fire_webhook(event_type, name, timestamp, pair_id=pair_id, full_path=full_path)
        if self._config.notifications.discord_webhook_url:
            self._fire_discord(event_type, name, timestamp, pair_id=pair_id, full_path=full_path)
        if self._config.notifications.telegram_bot_token and self._config.notifications.telegram_chat_id:
            self._fire_telegram(event_type, name, pair_id=pair_id, full_path=full_path)

    def _is_return_from_validating(self, old_file: ModelFile, new_file: ModelFile) -> bool:
        """True if a check that ended in an error put the file back in a state it was
        already reported in. Each retry does that."""
        key = (new_file.pair_id, new_file.full_path)
        if new_file.state == ModelFile.State.VALIDATING:
            if old_file.state in (
                ModelFile.State.EXTRACTING,
                ModelFile.State.DOWNLOADED,
                ModelFile.State.EXTRACT_FAILED,
            ):
                self._extraction_unreported.add(key)
            return False
        if old_file.state != ModelFile.State.VALIDATING:
            return False
        unreported = key in self._extraction_unreported
        self._extraction_unreported.discard(key)
        if new_file.state == ModelFile.State.EXTRACTED:
            return not unreported
        return new_file.state == ModelFile.State.DOWNLOADED

    def _resolve_event_type(self, state: ModelFile.State) -> str | None:
        """Map a file state to an event type string, gated by config flags.
        Not Extract Failed: see extraction_failed()."""
        notif = self._config.notifications
        if state == ModelFile.State.DOWNLOADING and notif.notify_on_download_start:
            return "download_start"
        if state == ModelFile.State.DOWNLOADED and notif.notify_on_download_complete:
            return "download_complete"
        if state == ModelFile.State.EXTRACTED and notif.notify_on_extraction_complete:
            return "extraction_complete"
        if state == ModelFile.State.DELETED and notif.notify_on_delete_complete:
            return "delete_complete"
        return None

    def shutdown(self, timeout: float = 5):
        """Drain in-flight webhook sends and prevent new ones from being queued."""
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._pending_lock:
            pending = [f for f in self._pending if not f.done()]

        if not pending:
            self._logger.debug("Webhook notifier shutdown: no in-flight sends")
            return

        self._logger.info("Webhook notifier shutting down, waiting for %d in-flight send(s)", len(pending))
        not_done = wait(pending, timeout=timeout).not_done
        if not_done:
            self._logger.warning(
                "Webhook notifier shutdown: %d send(s) did not complete within %.1fs timeout",
                len(not_done),
                timeout,
            )
        else:
            self._logger.info("Webhook notifier shutdown: all sends completed")

    def _fire_webhook(
        self,
        event_type: str,
        filename: str,
        timestamp: str,
        *,
        pair_id: str | None = None,
        full_path: str | None = None,
    ):
        """Fire-and-forget POST of raw webhook payload."""
        url = self._config.notifications.webhook_url
        payload: dict[str, str] = {
            "event_type": event_type,
            "filename": filename,
            "timestamp": timestamp,
        }
        if pair_id:
            payload["pair_id"] = pair_id
        if full_path:
            payload["path"] = full_path
        headers = {"Content-Type": "application/json"}
        body = json.dumps(payload).encode("utf-8")
        self._fire_raw("webhook", url, headers, body)

    def _fire_discord(
        self,
        event_type: str,
        filename: str,
        timestamp: str,
        *,
        pair_id: str | None = None,
        full_path: str | None = None,
    ):
        """Fire-and-forget POST of Discord embed."""
        url = self._config.notifications.discord_webhook_url
        headers, body = format_discord(event_type, filename, timestamp=timestamp, pair_id=pair_id, full_path=full_path)
        self._fire_raw("Discord", url, headers, body)

    def _fire_telegram(
        self,
        event_type: str,
        filename: str,
        *,
        pair_id: str | None = None,
        full_path: str | None = None,
    ):
        """Fire-and-forget POST of Telegram message."""
        token = self._config.notifications.telegram_bot_token
        chat_id = self._config.notifications.telegram_chat_id
        url, headers, body = format_telegram(token, chat_id, event_type, filename, pair_id=pair_id, full_path=full_path)
        self._fire_raw("Telegram", url, headers, body)

    def _fire_raw(self, label: str, url: str, headers: dict[str, str], body: bytes):
        """Fire-and-forget POST on the executor."""
        try:
            future = self._executor.submit(self._send_post, label, url, headers, body)
        except RuntimeError:
            self._logger.debug("%s notification suppressed during shutdown", label)
            return
        with self._pending_lock:
            self._pending.add(future)
        future.add_done_callback(self._discard_pending)

    def _discard_pending(self, future: Future[None]) -> None:
        with self._pending_lock:
            self._pending.discard(future)

    def _send_post(self, label: str, url: str, headers: dict[str, str], body: bytes) -> None:
        if not url.startswith(("http://", "https://")):
            self._logger.warning("%s URL rejected: scheme is not http/https", label)
            return
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=5):
                pass
            self._logger.debug("%s notification sent", label)
        except Exception as e:
            self._logger.warning("%s notification failed: %s", label, str(e))
