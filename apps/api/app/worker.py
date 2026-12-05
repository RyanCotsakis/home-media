"""Poll Telegram and deliver notifications stored by the Arr webhooks."""

import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import MediaRequest, PendingNotification, RequestStatus, TelegramPollState
from app.services.chat_history import add_message
from app.services.jellyfin import refresh_library
from app.services.telegram import TelegramClient, process_update

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# Telegram includes the bot token in its API URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def deliver_pending_notifications(telegram: TelegramClient) -> None:
    with SessionLocal() as db:
        notification_ids = db.scalars(
            select(PendingNotification.id)
            .where(PendingNotification.available_at <= datetime.now(UTC))
            .order_by(PendingNotification.id)
            .limit(25)
        ).all()
    for notification_id in notification_ids:
        with SessionLocal() as db:
            notification = db.get(PendingNotification, notification_id)
            request = db.get(MediaRequest, notification.request_id)
            try:
                if request is not None:
                    deliver_notification(db, telegram, request, notification)
                db.delete(notification)
                db.commit()
            except Exception as exc:
                logger.warning("Notification %s failed (%s); retrying", notification_id, type(exc).__name__)
                db.rollback()
                notification.available_at = datetime.now(UTC) + timedelta(seconds=10)
                db.commit()


def deliver_notification(
    db: Session, telegram: TelegramClient, request: MediaRequest, notification: PendingNotification
) -> None:
    if notification.stage == RequestStatus.DOWNLOADING:
        details = []
        if notification.resolution:
            details.append(notification.resolution)
        if notification.size_bytes:
            details.append(f"{notification.size_bytes / 1_000_000_000:.2f} GB")
        selected = f" Selected release: {', '.join(details)}." if details else ""
        message = (
            f"{request.title}: a release was found and the download has started."
            f"{selected} Ask me for its progress anytime."
        )
    else:
        if request.status != RequestStatus.IMPORTED or request.ready_notified_at is not None:
            return
        refresh_library()
        message = f"{request.title} is ready to watch in Jellyfin."

    telegram.send_message(request.chat_id, message)
    if notification.stage == RequestStatus.IMPORTED:
        db.execute(
            update(MediaRequest)
            .where(MediaRequest.id == request.id, MediaRequest.status == RequestStatus.IMPORTED)
            .values(ready_notified_at=datetime.now(UTC), status=RequestStatus.NOTIFIED)
        )
    add_message(db, request.chat_id, "assistant", message, commit=False)


def poll_telegram(telegram: TelegramClient) -> None:
    with SessionLocal() as db:
        state = db.get(TelegramPollState, 1)
        recent = state and state.updated_at > datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
        offset = state.next_offset if recent else None
    for telegram_update in telegram.get_updates(offset):
        update_id = telegram_update.get("update_id")
        if not isinstance(update_id, int) or (offset is not None and update_id < offset):
            continue
        offset = update_id + 1
        with SessionLocal() as db:
            # Record receipt before running actions so a restart cannot replay a confirmation.
            db.merge(TelegramPollState(id=1, next_offset=offset, updated_at=datetime.now(UTC).replace(tzinfo=None)))
            db.commit()
            try:
                process_update(db, telegram, telegram_update)
            except Exception as exc:
                logger.warning("Telegram update %s failed (%s)", update_id, type(exc).__name__)


def main() -> None:
    if not settings.telegram_bot_token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN before starting the worker.")
    telegram = TelegramClient(settings.telegram_bot_token)
    while True:
        try:
            deliver_pending_notifications(telegram)
            poll_telegram(telegram)
        except Exception as exc:
            logger.warning("Worker iteration failed (%s); retrying", type(exc).__name__)
            time.sleep(2)


if __name__ == "__main__":
    main()
